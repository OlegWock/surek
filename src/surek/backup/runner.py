"""The backup runner: the process inside the system stack's backup container.

It is the only place backups are taken, listed and restored. As the container's
main process it fires the schedule; the Surek CLI reaches the same code through
`docker exec`. It reads stack plans written at deploy time and never needs the
stack configs, compose files or host environment.
"""

import argparse
import contextlib
import fcntl
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from surek.backup import containers
from surek.backup.cron import CronSchedule
from surek.backup.engine import Engine, EngineError, ProgressCallback
from surek.backup.plan import (
    DumpSpec,
    HookPlan,
    StackPlan,
    VolumePlan,
    definition_dir,
    read_all_plans,
    read_plan,
)
from surek.backup.retention import RetentionPolicy, RunRef, select_runs_to_keep

DATA_DIR = Path(os.environ.get("SUREK_DATA_DIR", "/surek-data"))
BACKUP_DIR = DATA_DIR / "backup"
STATE_PATH = BACKUP_DIR / "state.json"
LOCK_PATH = BACKUP_DIR / "lock"
EXPORTS_DIR = BACKUP_DIR / "exports"

EXIT_FAILED = 1
EXIT_BUSY = 2

MAINTENANCE_INTERVAL = timedelta(days=7)
# Share of the stored data read back during the periodic integrity check
CHECK_DATA_SUBSET = "2%"


class RunnerError(Exception):
    """A backup operation could not be carried out."""


class BusyError(RunnerError):
    """Another backup operation holds the lock."""


def log(message: str = "") -> None:
    """Print progress for whoever is watching: the CLI user or the container log."""
    print(message, flush=True)


def volume_dir(stack: str, volume: str) -> Path:
    """Directory holding a volume's data."""
    return DATA_DIR / "volumes" / stack / volume


def dump_filename(stack: str, volume: str) -> str:
    """Name under which a volume's dump is stored in the repository."""
    return f"/dumps/{stack}/{volume}"


def manifest_filename(stack: str) -> str:
    """Name under which a stack's run manifest is stored in the repository."""
    return f"/manifests/{stack}.json"


def new_run_id() -> str:
    """Identifier of a run: its start time in UTC, sortable as text."""
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def run_time(run_id: str) -> datetime:
    """Start time encoded in a run id."""
    return datetime.strptime(run_id, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)


def format_size(num_bytes: int) -> str:
    """Human-readable size."""
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


@contextlib.contextmanager
def exclusive_lock() -> Iterator[None]:
    """Hold the lock that keeps backup operations from overlapping."""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOCK_PATH, "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BusyError("another backup operation is in progress") from None
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


# --- results -----------------------------------------------------------------------


@dataclass
class VolumeResult:
    """Outcome of capturing one volume."""

    name: str
    strategy: str
    kind: str = ""  # "files" or "dump"
    snapshot: str = ""
    bytes_added: int = 0
    bytes_total: int = 0
    error: str = ""
    note: str = ""


@dataclass
class StackResult:
    """Outcome of backing up one stack."""

    stack: str
    run: str
    trigger: str
    started: str = ""
    finished: str = ""
    volumes: list[VolumeResult] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """Whether everything in the stack was captured."""
        return not self.errors and all(not v.error for v in self.volumes)

    @property
    def status(self) -> str:
        """Status as recorded on the run."""
        return "ok" if self.ok else "failed"

    def all_errors(self) -> list[str]:
        """Every error of the run, one line each."""
        return [*self.errors, *(f"{v.name}: {v.error}" for v in self.volumes if v.error)]


# --- state -------------------------------------------------------------------------


def load_state() -> dict[str, Any]:
    """Read the local record of past runs."""
    try:
        state: dict[str, Any] = json.loads(STATE_PATH.read_text())
        return state
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(state: dict[str, Any]) -> None:
    """Write the local record of past runs, readable by the host user."""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    temp = STATE_PATH.with_suffix(".tmp")
    temp.write_text(json.dumps(state, indent=2))
    os.chmod(temp, 0o644)
    os.replace(temp, STATE_PATH)


def record_result(state: dict[str, Any], result: StackResult) -> None:
    """Note a stack's latest run in the state."""
    entry = state.setdefault("stacks", {}).setdefault(result.stack, {})
    entry.update(
        {
            "run": result.run,
            "time": result.finished,
            "status": result.status,
            "errors": result.all_errors(),
            "bytes_added": sum(v.bytes_added for v in result.volumes),
        }
    )
    if result.ok:
        entry["last_ok"] = result.finished


# --- backup ------------------------------------------------------------------------


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _stack_is_up(stack: str) -> bool:
    return any(c.status == "running" for c in containers.stack_containers(stack))


def _run_hooks(plan: StackPlan, hooks: list[HookPlan], event: str) -> list[str]:
    """Run a stack's hooks for an event and return the errors."""
    errors: list[str] = []
    for hook in hooks:
        description = f"{event} hook in '{hook.service}' ({' '.join(hook.command)})"
        container = containers.service_container(plan.stack, hook.service)
        if container is None or not containers.is_running(container):
            errors.append(f"{description}: service is not running")
            continue
        log(f"  running {event} hook in {hook.service}")
        try:
            result = containers.run_in_container(
                container, hook.command, user=hook.user, timeout=hook.timeout
            )
        except subprocess.TimeoutExpired:
            errors.append(f"{description}: timed out after {hook.timeout}s")
            continue
        if result.returncode != 0:
            output = (result.stderr or result.stdout).strip().splitlines()[-3:]
            errors.append(f"{description}: exit code {result.returncode}: {' | '.join(output)}")
    return errors


def _progress_logger(volume: str) -> ProgressCallback:
    def report(done: int, total: int | None) -> None:
        if total:
            log(f"    {volume}: {format_size(done)} of {format_size(total)} ({done * 100 // total}%)")
        else:
            log(f"    {volume}: {format_size(done)} so far")

    return report


def _capture_files(
    engine: Engine, plan: StackPlan, volume: VolumePlan, tags: list[str], note: str = ""
) -> VolumeResult:
    result = VolumeResult(name=volume.name, strategy=volume.strategy, kind="files", note=note)
    path = volume_dir(plan.stack, volume.name)
    if not path.is_dir():
        result.error = f"volume directory {path} does not exist"
        return result
    try:
        snapshot = engine.backup_path(
            path,
            [*tags, "kind=files", f"volume={volume.name}", f"strategy={volume.strategy}"],
            progress=_progress_logger(volume.name),
        )
    except EngineError as e:
        result.error = str(e)
        return result
    result.snapshot = snapshot.snapshot_id
    result.bytes_added = snapshot.bytes_added
    result.bytes_total = snapshot.bytes_total
    if snapshot.warning:
        result.note = f"{note}; {snapshot.warning}" if note else snapshot.warning
    return result


def _capture_dump(
    engine: Engine, plan: StackPlan, volume: VolumePlan, tags: list[str]
) -> VolumeResult:
    assert volume.dump is not None
    container = containers.service_container(plan.stack, volume.dump.service)

    if container is None or not containers.is_running(container):
        # With the service down nothing is writing its files, so copying them is safe.
        return _capture_files(
            engine,
            plan,
            volume,
            tags,
            note=f"service '{volume.dump.service}' was not running, so its files were copied instead of a dump",
        )

    result = VolumeResult(name=volume.name, strategy=volume.strategy, kind="dump")
    try:
        snapshot = engine.backup_command(
            dump_filename(plan.stack, volume.name),
            containers.exec_command(container, volume.dump.dump),
            [*tags, "kind=dump", f"volume={volume.name}", f"strategy={volume.strategy}"],
            progress=_progress_logger(volume.name),
        )
    except EngineError as e:
        result.error = f"dump failed: {e}"
        return result
    result.snapshot = snapshot.snapshot_id
    result.bytes_added = snapshot.bytes_added
    result.bytes_total = snapshot.bytes_total
    return result


def _describe(result: VolumeResult) -> str:
    if result.error:
        return f"FAILED: {result.error}"
    text = f"{result.kind}, {format_size(result.bytes_total)}, {format_size(result.bytes_added)} new"
    return f"{text} ({result.note})" if result.note else text


def backup_stack(engine: Engine, plan: StackPlan, run_id: str, trigger: str) -> StackResult:
    """Back up one stack according to its plan."""
    result = StackResult(stack=plan.stack, run=run_id, trigger=trigger, started=_now())
    tags = [f"stack={plan.stack}", f"run={run_id}", f"trigger={trigger}"]
    log(f"Backing up {plan.stack}")

    # A stopped stack cannot run hooks, and has nothing for them to protect.
    hooks_apply = _stack_is_up(plan.stack)
    before_errors = _run_hooks(plan, plan.hooks.before_backup, "before_backup") if hooks_apply else []
    result.errors += before_errors

    if not before_errors:
        width = max((len(v.name) for v in plan.backed_up_volumes), default=0)

        def capture(volume: VolumePlan, as_dump: bool) -> None:
            captured = (
                _capture_dump(engine, plan, volume, tags)
                if as_dump
                else _capture_files(engine, plan, volume, tags)
            )
            result.volumes.append(captured)
            log(f"  {volume.name:<{width}}  {volume.strategy:<8}  {_describe(captured)}")

        # Dumps first: a file created in between then exists without a database row
        # pointing at it, which is harmless. The other order leaves dangling rows.
        for volume in plan.volumes:
            if volume.mode == "dump":
                capture(volume, as_dump=True)
        for volume in plan.volumes:
            if volume.mode == "live":
                capture(volume, as_dump=False)

        offline = [v for v in plan.volumes if v.mode == "offline"]
        if offline:
            services = {service for v in offline for service in v.services}
            stopped = []
            try:
                for service in sorted(services):
                    for container in containers.stack_containers(plan.stack, service):
                        if container.status == "running":
                            log(f"  stopping {service}")
                            container.stop()
                            stopped.append((service, container))
                for volume in offline:
                    capture(volume, as_dump=False)
            finally:
                for service, container in reversed(stopped):
                    log(f"  starting {service}")
                    try:
                        container.start()
                    except Exception as e:
                        result.errors.append(f"could not start '{service}' again: {e}")
    else:
        log("  skipped: a before_backup hook failed")

    if hooks_apply:
        result.errors += _run_hooks(plan, plan.hooks.after_backup, "after_backup")

    definition = definition_dir(DATA_DIR, plan.stack)
    if definition.is_dir():
        try:
            engine.backup_path(definition, [*tags, "kind=definition"])
        except EngineError as e:
            result.errors.append(f"could not store the stack definition: {e}")

    result.finished = _now()
    manifest = {**asdict(result), "status": result.status, "plan": plan.model_dump()}
    try:
        engine.backup_text(
            manifest_filename(plan.stack),
            json.dumps(manifest, indent=2),
            [*tags, "kind=manifest", f"status={result.status}"],
        )
    except EngineError as e:
        result.errors.append(f"could not store the run manifest: {e}")

    for error in result.errors:
        log(f"  ERROR: {error}")
    return result


# --- listing -----------------------------------------------------------------------


def _parse_tags(tags: list[str]) -> dict[str, str]:
    parsed = {}
    for tag in tags:
        key, separator, value = tag.partition("=")
        if separator:
            parsed[key] = value
    return parsed


def list_runs(engine: Engine, stack: str | None = None) -> list[dict[str, Any]]:
    """Group the repository's snapshots into stack backups, newest first."""
    snapshots = engine.snapshots([f"stack={stack}"] if stack else None)
    runs: dict[tuple[str, str], dict[str, Any]] = {}

    for snapshot in snapshots:
        tags = _parse_tags(snapshot.get("tags") or [])
        if "stack" not in tags or "run" not in tags:
            continue
        run = runs.setdefault(
            (tags["stack"], tags["run"]),
            {
                "stack": tags["stack"],
                "run": tags["run"],
                "time": run_time(tags["run"]).isoformat(),
                "status": "incomplete",
                "trigger": tags.get("trigger", ""),
                "volumes": [],
                "bytes_added": 0,
                "manifest": "",
                "definition": "",
                "snapshots": [],
            },
        )
        run["snapshots"].append(snapshot["id"])
        summary = snapshot.get("summary") or {}
        kind = tags.get("kind")
        if kind == "manifest":
            run["status"] = tags.get("status", "incomplete")
            run["manifest"] = snapshot["id"]
        elif kind == "definition":
            run["definition"] = snapshot["id"]
        elif kind in ("files", "dump"):
            added = int(summary.get("data_added_packed", 0))
            run["bytes_added"] += added
            run["volumes"].append(
                {
                    "name": tags.get("volume", ""),
                    "kind": kind,
                    "strategy": tags.get("strategy", ""),
                    "snapshot": snapshot["id"],
                    "bytes_added": added,
                    "bytes_total": int(summary.get("total_bytes_processed", 0)),
                }
            )

    for run in runs.values():
        run["volumes"].sort(key=lambda v: v["name"])
    return sorted(runs.values(), key=lambda r: (r["run"], r["stack"]), reverse=True)


def resolve_run(engine: Engine, stack: str, at: str) -> dict[str, Any]:
    """Find the backup of a stack that `at` refers to.

    `at` is "latest" (the newest successful backup), a run id, or a date or date and
    time, which selects the newest successful backup taken no later than that.
    """
    runs = list_runs(engine, stack)
    if not runs:
        raise RunnerError(f"there are no backups of stack '{stack}'")

    for run in runs:
        if run["run"] == at:
            return run

    ok_runs = [r for r in runs if r["status"] == "ok"]
    if at == "latest":
        if not ok_runs:
            raise RunnerError(
                f"stack '{stack}' has no successful backup. Pass a run id from "
                f"`surek backup list {stack}` to restore a failed one."
            )
        return ok_runs[0]

    try:
        moment = datetime.fromisoformat(at)
    except ValueError:
        raise RunnerError(
            f"'{at}' is not a backup id of stack '{stack}', a date (2026-12-14) "
            "or a date and time (2026-12-14T02:00)"
        ) from None
    if len(at) <= 10:
        moment += timedelta(days=1)
    else:
        moment += timedelta(minutes=1)
    if moment.tzinfo is None:
        moment = moment.astimezone()

    for run in ok_runs:
        if datetime.fromisoformat(run["time"]) < moment:
            return run
    raise RunnerError(f"stack '{stack}' has no successful backup taken on or before {at}")


# --- retention and maintenance -----------------------------------------------------


def retention_policy() -> RetentionPolicy:
    """Retention as configured in the environment."""
    return RetentionPolicy(
        last=int(os.environ.get("SUREK_BACKUP_KEEP_LAST", "3")),
        daily=int(os.environ.get("SUREK_BACKUP_KEEP_DAILY", "7")),
        weekly=int(os.environ.get("SUREK_BACKUP_KEEP_WEEKLY", "8")),
        monthly=int(os.environ.get("SUREK_BACKUP_KEEP_MONTHLY", "24")),
    )


def apply_retention(engine: Engine, stack: str) -> int:
    """Forget the backups of a stack that retention no longer keeps."""
    runs = list_runs(engine, stack)
    refs = [RunRef(r["run"], datetime.fromisoformat(r["time"]).astimezone(), r["status"] == "ok") for r in runs]
    keep = select_runs_to_keep(refs, retention_policy())
    expired = [r for r in runs if r["run"] not in keep]
    snapshot_ids = [s for r in expired for s in r["snapshots"]]
    if snapshot_ids:
        engine.forget(snapshot_ids)
    return len(expired)


def _is_due(state: dict[str, Any], key: str) -> bool:
    last = state.get(key)
    if not last:
        return True
    return datetime.now(UTC) - datetime.fromisoformat(last) >= MAINTENANCE_INTERVAL


def run_maintenance(
    engine: Engine, state: dict[str, Any], *, prune: bool, check: bool
) -> list[str]:
    """Reclaim space from expired backups and verify the repository."""
    errors = []
    if prune:
        log("Reclaiming space from expired backups")
        try:
            engine.prune()
            state["last_prune"] = _now()
        except EngineError as e:
            errors.append(f"prune failed: {e}")
    if check:
        log("Verifying the repository")
        try:
            engine.check(CHECK_DATA_SUBSET)
            state["last_check"] = _now()
            state["last_check_error"] = ""
        except EngineError as e:
            state["last_check_error"] = str(e)
            errors.append(f"repository check failed: {e}")
    return errors


# --- notifications -----------------------------------------------------------------


def _http(method: str, url: str, body: str | None = None) -> None:
    import httpx

    try:
        httpx.request(method, url, content=body, timeout=30, follow_redirects=True)
    except Exception as e:
        log(f"Could not reach notification URL: {e}")


def notify(failures: list[str]) -> None:
    """Report the outcome of a run to the configured URLs."""
    instance = os.environ.get("SUREK_INSTANCE", "")
    if failures:
        url = os.environ.get("SUREK_BACKUP_NOTIFY_FAILURE_URL")
        if url:
            title = f"Surek backup failed{f' on {instance}' if instance else ''}"
            _http("POST", url, title + "\n\n" + "\n".join(failures))
    else:
        url = os.environ.get("SUREK_BACKUP_HEARTBEAT_URL")
        if url:
            _http("GET", url)


# --- running backups ---------------------------------------------------------------


def run_backups(stacks: list[str], trigger: str, maintenance: bool) -> int:
    """Back up the given stacks, or all of them, and return the process exit code."""
    plans = read_all_plans(DATA_DIR)
    if stacks:
        known = {p.stack for p in plans}
        unknown = [s for s in stacks if s not in known]
        if unknown:
            raise RunnerError(
                f"no backup plan for: {', '.join(unknown)}. A plan is written when a stack "
                "is deployed."
            )
        plans = [p for p in plans if p.stack in stacks]

    with exclusive_lock():
        engine = Engine(BACKUP_DIR / "cache")
        engine.ensure_repository()
        engine.unlock()

        run_id = new_run_id()
        state = load_state()
        failures: list[str] = []
        backed_up = 0

        for plan in plans:
            if not plan.backed_up_volumes:
                if stacks:
                    log(f"Skipping {plan.stack}: none of its volumes are backed up")
                continue
            try:
                result = backup_stack(engine, plan, run_id, trigger)
            except Exception as e:
                # One stack going wrong in an unforeseen way must not cost the others
                # their backup.
                result = StackResult(plan.stack, run_id, trigger, _now(), _now(), errors=[str(e)])
                log(f"  ERROR: {e}")
            backed_up += 1
            record_result(state, result)
            failures += [f"{plan.stack}: {error}" for error in result.all_errors()]
            try:
                apply_retention(engine, plan.stack)
            except EngineError as e:
                failures.append(f"{plan.stack}: applying retention failed: {e}")

        if maintenance:
            failures += run_maintenance(
                engine,
                state,
                prune=_is_due(state, "last_prune"),
                check=_is_due(state, "last_check"),
            )

        state["last_run"] = {"run": run_id, "time": _now(), "trigger": trigger, "failures": failures}
        save_state(state)

    if failures:
        log(f"\nBackup finished with {len(failures)} error(s):")
        for failure in failures:
            log(f"  {failure}")
    else:
        log(f"\nBackup finished: {backed_up} stack(s), run {run_id}")
    notify(failures)
    return EXIT_FAILED if failures else 0


# --- restore -----------------------------------------------------------------------


def _own_container_id() -> str:
    # Docker sets a container's hostname to the start of its id
    return socket.gethostname()


def _load_manifest_plan(engine: Engine, run: dict[str, Any]) -> StackPlan | None:
    """The plan a backup was taken with, as stored in its manifest."""
    if not run.get("manifest"):
        return None
    try:
        manifest = json.loads(engine.read_file(run["manifest"], manifest_filename(run["stack"])))
        return StackPlan.model_validate(manifest["plan"])
    except (EngineError, KeyError, ValueError):
        return None


def _restore_dump(engine: Engine, stack: str, volume: str, snapshot: str, spec: DumpSpec) -> None:
    """Rebuild a service's data by loading a dump into a freshly initialised instance."""
    target = volume_dir(stack, volume)
    previous = target.parent / f".{volume}.surek-previous"
    if previous.exists():
        raise RunnerError(
            f"an earlier restore of '{volume}' was interrupted and left the data it was "
            f"replacing at {previous}. Move it back to {target} or delete it, then retry."
        )

    container = containers.service_container(stack, spec.service)
    if container is None:
        raise RunnerError(
            f"service '{spec.service}' has no container; deploy the stack before restoring it"
        )

    # A dump cannot be loaded over existing data. The old directory is kept until the
    # load has succeeded so a failed restore leaves the stack as it was.
    had_data = target.exists()
    if had_data:
        ownership = target.stat()
        target.rename(previous)
    target.mkdir(parents=True)
    if had_data:
        os.chown(target, ownership.st_uid, ownership.st_gid)
        os.chmod(target, ownership.st_mode & 0o7777)

    try:
        container.start()
        if not containers.wait_until(container, spec.ready, spec.ready_timeout):
            raise RunnerError(
                f"service '{spec.service}' did not become ready within {spec.ready_timeout}s"
            )

        source = engine.open_file(snapshot, dump_filename(stack, volume))
        assert source.stdout is not None and source.stderr is not None
        load = subprocess.run(
            containers.exec_command(container, spec.restore),
            stdin=source.stdout,
            capture_output=True,
            text=True,
        )
        source.stdout.close()
        source_error = source.stderr.read().decode(errors="replace")
        if source.wait() != 0:
            raise RunnerError(f"could not read the dump from the repository: {source_error.strip()}")
        if load.returncode != 0:
            tail = " | ".join((load.stderr or load.stdout).strip().splitlines()[-5:])
            raise RunnerError(f"restore command exited with code {load.returncode}: {tail}")
        messages = [line for line in load.stderr.splitlines() if line.strip()]
        if messages:
            log(f"    restore command reported {len(messages)} message(s), last ones:")
            for line in messages[-5:]:
                log(f"      {line}")
        container.stop()
    except BaseException:
        with contextlib.suppress(Exception):
            container.stop()
        shutil.rmtree(target, ignore_errors=True)
        if had_data:
            previous.rename(target)
        raise

    if had_data:
        shutil.rmtree(previous)


def restore_stack(engine: Engine, stack: str, run_id: str, only_volume: str | None) -> None:
    """Restore a stack's volumes from one of its backups, in place.

    The caller stops the stack beforehand and starts it afterwards.
    """
    run = resolve_run(engine, stack, run_id)
    volumes = run["volumes"]
    if only_volume:
        volumes = [v for v in volumes if v["name"] == only_volume]
        if not volumes:
            available = ", ".join(v["name"] for v in run["volumes"]) or "none"
            raise RunnerError(
                f"backup {run['run']} of '{stack}' does not contain volume '{only_volume}' "
                f"(it has: {available})"
            )
    if not volumes:
        raise RunnerError(f"backup {run['run']} of '{stack}' contains no volumes")

    plan = _load_manifest_plan(engine, run) or read_plan(DATA_DIR, stack)

    own_id = _own_container_id()
    for container in containers.stack_containers(stack):
        if container.status == "running" and not container.id.startswith(own_id):
            log(f"  stopping {container.name}")
            container.stop()

    for volume in volumes:
        name = volume["name"]
        if volume["kind"] == "files":
            log(f"  restoring {name}")
            summary = engine.restore_in_place(volume["snapshot"], volume_dir(stack, name))
            if summary:
                log(f"    {summary}")
        else:
            volume_plan = plan.volume(name) if plan else None
            if volume_plan is None or volume_plan.dump is None:
                raise RunnerError(
                    f"volume '{name}' was backed up as a dump, but neither the backup nor "
                    "the current stack config says how to load it"
                )
            log(f"  loading {volume['strategy']} dump of {name} into {volume_plan.dump.service}")
            _restore_dump(engine, stack, name, volume["snapshot"], volume_plan.dump)


def run_restore_hooks(engine: Engine, stack: str, run_id: str) -> int:
    """Run a stack's after_restore hooks, as recorded in the restored backup."""
    run = resolve_run(engine, stack, run_id)
    plan = _load_manifest_plan(engine, run) or read_plan(DATA_DIR, stack)
    if plan is None or not plan.hooks.after_restore:
        return 0
    errors = _run_hooks(plan, plan.hooks.after_restore, "after_restore")
    for error in errors:
        log(f"  ERROR: {error}")
    return EXIT_FAILED if errors else 0


def _hand_over(path: Path, owner: tuple[int, int] | None, recursive: bool = False) -> None:
    """Make a directory created during an export usable by the user who asked for it."""
    targets = [path, *path.rglob("*")] if recursive else [path]
    for target in targets:
        if owner is not None:
            os.chown(target, *owner)
        if target.is_dir():
            os.chmod(target, 0o755)


def export_run(
    engine: Engine,
    stack: str,
    run_id: str,
    only_volume: str | None,
    name: str,
    owner: tuple[int, int] | None,
) -> None:
    """Write a backup's contents into a directory under the exports folder.

    Volume contents keep the ownership they were backed up with. The directories
    around them, the dumps and the definition files are given to `owner`, since
    they would otherwise belong to root and be unreadable to the caller.
    """
    run = resolve_run(engine, stack, run_id)
    destination = EXPORTS_DIR / name
    if destination.exists():
        raise RunnerError(f"{destination} already exists")
    destination.mkdir(parents=True)
    _hand_over(EXPORTS_DIR, None)
    _hand_over(destination, owner)

    for volume in run["volumes"]:
        if only_volume and volume["name"] != only_volume:
            continue
        if volume["kind"] == "files":
            log(f"  exporting {volume['name']}")
            engine.extract_directory(
                volume["snapshot"],
                str(volume_dir(stack, volume["name"])),
                destination / "volumes" / volume["name"],
            )
            _hand_over(destination / "volumes", owner)
            _hand_over(destination / "volumes" / volume["name"], owner)
        else:
            log(f"  exporting {volume['strategy']} dump of {volume['name']}")
            (destination / "dumps").mkdir(exist_ok=True)
            with open(destination / "dumps" / f"{volume['name']}.dump", "wb") as out:
                engine.write_file(volume["snapshot"], dump_filename(stack, volume["name"]), out)
            _hand_over(destination / "dumps", owner, recursive=True)

    if run.get("definition") and not only_volume:
        engine.extract_directory(
            run["definition"], str(definition_dir(DATA_DIR, stack)), destination / "definition"
        )
        _hand_over(destination / "definition", owner, recursive=True)


# --- scheduler ---------------------------------------------------------------------


def serve() -> int:
    """Run scheduled backups forever."""

    def stop(_signum: int, _frame: Any) -> None:
        raise SystemExit(0)

    # As PID 1 the process gets no default signal handling, so without this a
    # `docker stop` would wait out its timeout and kill it.
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    schedule = CronSchedule(os.environ.get("SUREK_BACKUP_SCHEDULE", "0 2 * * *"))
    log(f"Backup scheduler started, schedule '{schedule.expression}'")

    try:
        Engine(BACKUP_DIR / "cache").ensure_repository()
    except EngineError as e:
        log(f"Could not open the backup repository: {e}")

    while True:
        due = schedule.next_after(datetime.now())
        log(f"Next backup at {due:%Y-%m-%d %H:%M}")
        while (remaining := (due - datetime.now()).total_seconds()) > 0:
            time.sleep(min(remaining, 30))
        try:
            run_backups([], trigger="scheduled", maintenance=True)
        except BusyError:
            log("Skipping the scheduled backup: another backup operation is in progress")
        except Exception as e:
            log(f"Scheduled backup failed: {e}")
            notify([str(e)])


# --- command line ------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="surek-backup-runner")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("serve")

    run = commands.add_parser("run")
    run.add_argument("--stack", action="append", default=[])
    run.add_argument("--trigger", default="manual")
    run.add_argument("--maintenance", action="store_true")

    listing = commands.add_parser("list")
    listing.add_argument("--stack")

    show = commands.add_parser("show")
    show.add_argument("--stack", required=True)
    show.add_argument("--at", default="latest")

    restore = commands.add_parser("restore")
    restore.add_argument("--stack", required=True)
    restore.add_argument("--run", required=True)
    restore.add_argument("--volume")

    hooks = commands.add_parser("restore-hooks")
    hooks.add_argument("--stack", required=True)
    hooks.add_argument("--run", required=True)

    export = commands.add_parser("export")
    export.add_argument("--stack", required=True)
    export.add_argument("--run", required=True)
    export.add_argument("--volume")
    export.add_argument("--name", required=True)
    export.add_argument("--owner", help="uid:gid to give the exported directories to")

    commands.add_parser("check")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Entry point of the runner."""
    args = _build_parser().parse_args(argv)

    try:
        if args.command == "serve":
            return serve()
        if args.command == "run":
            return run_backups(args.stack, args.trigger, args.maintenance)

        engine = Engine(BACKUP_DIR / "cache")
        if args.command == "list":
            engine.ensure_repository()
            print(json.dumps(list_runs(engine, args.stack)))
            return 0
        if args.command == "show":
            print(json.dumps(resolve_run(engine, args.stack, args.at)))
            return 0
        if args.command == "restore":
            with exclusive_lock():
                restore_stack(engine, args.stack, args.run, args.volume)
            return 0
        if args.command == "restore-hooks":
            return run_restore_hooks(engine, args.stack, args.run)
        if args.command == "export":
            owner = None
            if args.owner:
                uid, gid = args.owner.split(":")
                owner = (int(uid), int(gid))
            with exclusive_lock():
                export_run(engine, args.stack, args.run, args.volume, args.name, owner)
            return 0
        if args.command == "check":
            with exclusive_lock():
                state = load_state()
                errors = run_maintenance(engine, state, prune=False, check=True)
                save_state(state)
            for error in errors:
                log(f"ERROR: {error}")
            if not errors:
                log("Repository is intact")
            return EXIT_FAILED if errors else 0
    except BusyError as e:
        print(f"Error: {e}", file=sys.stderr)
        return EXIT_BUSY
    except (RunnerError, EngineError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return EXIT_FAILED
    return 0


if __name__ == "__main__":
    sys.exit(main())
