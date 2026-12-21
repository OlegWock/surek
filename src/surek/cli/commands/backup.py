"""Backup management commands."""

import json
import os
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import docker
import typer
from rich.console import Console
from rich.prompt import Confirm, Prompt
from rich.table import Table

from surek.backup import client
from surek.backup.legacy import decrypt_and_extract_backup, download_backup, list_backups
from surek.backup.plan import StackPlan, read_plan
from surek.backup.resolve import resolve_plan
from surek.core.compose import read_compose_file, transform_system_compose
from surek.core.config import load_config, load_stack_config
from surek.core.deploy import deploy_system_stack, start_stack, stop_stack
from surek.core.docker import (
    ensure_surek_network,
    move_managed_path,
    move_out_of_data_dir,
    remove_extracted_archive,
    remove_managed_path,
    run_docker_compose,
)
from surek.core.stacks import (
    RESERVED_STACK_NAMES,
    SYSTEM_STACK_NAME,
    get_available_stacks,
    get_stack_by_name,
    get_stack_source_dir,
)
from surek.exceptions import BackupError, SurekError
from surek.models.config import BackupConfig, SurekConfig
from surek.models.stack import StackBackupConfig, StackConfig
from surek.utils.logging import format_bytes
from surek.utils.paths import get_data_dir, get_stack_project_dir, get_system_dir

console = Console()
app = typer.Typer(help="Backup management commands")

SYSTEM_ALIAS = "system"


def _require_backup_config() -> tuple[SurekConfig, BackupConfig]:
    """Load the config, exiting if backups are not configured."""
    config = load_config()
    if not config.backup:
        console.print("[yellow]Backup is not configured in surek.yml[/yellow]")
        raise typer.Exit(1)
    return config, config.backup


def _project_name(stack_name: str) -> str:
    """Translate a stack name given on the command line to its project name."""
    return SYSTEM_STACK_NAME if stack_name.lower() in RESERVED_STACK_NAMES else stack_name


def _display_name(project_name: str) -> str:
    return SYSTEM_ALIAS if project_name == SYSTEM_STACK_NAME else project_name


def _local_time(iso_time: str) -> str:
    return datetime.fromisoformat(iso_time).astimezone().strftime("%Y-%m-%d %H:%M")


def _contents(run: dict[str, Any]) -> str:
    return ", ".join(f"{v['name']}: {v['strategy']}" for v in run["volumes"]) or "-"


@app.callback(invoke_without_command=True)
def backup_default(ctx: typer.Context) -> None:
    """List backups (default command)."""
    if ctx.invoked_subcommand is None:
        list_backups_cmd(stack_name=None, json_output=False, legacy=False)


# --- plan --------------------------------------------------------------------------


def _system_plan(config: SurekConfig) -> tuple[StackPlan, list[str]]:
    """Resolve the plan of the system stack as it would be deployed."""
    system_dir = get_system_dir()
    stack_config = load_stack_config(system_dir / "surek.stack.yml")
    spec = transform_system_compose(
        read_compose_file(system_dir / stack_config.compose_file_path), config
    )
    backup = stack_config.backup
    if isinstance(backup, StackBackupConfig):
        present = spec.get("volumes") or {}
        backup = StackBackupConfig(
            volumes={n: v for n, v in backup.volumes.items() if n in present}
        )
    resolved = resolve_plan(stack_config.name, backup, spec)
    return resolved.plan, resolved.warnings


def _stack_compose_file(stack_config: StackConfig, source_dir: Path) -> Path | None:
    """Find a stack's compose file: next to its config, or in its deployed copy."""
    for base in (source_dir, get_stack_project_dir(stack_config.name)):
        candidate = base / stack_config.compose_file_path
        if candidate.exists():
            return candidate
    return None


def _strategy_details(plan: StackPlan, volume_name: str) -> str:
    volume = plan.volume(volume_name)
    if volume is None:
        return ""
    services = ", ".join(volume.services) or "no service"
    if volume.mode == "live":
        return "files copied while services run"
    if volume.mode == "offline":
        return f"files copied while stopped: {services}"
    if volume.mode == "dump" and volume.dump:
        kind = "custom dump" if volume.strategy == "custom" else f"{volume.strategy} dump"
        return f"{kind} from {volume.dump.service}"
    return "not backed up"


def _deployment_note(plan: StackPlan, deploy_name: str) -> str | None:
    """Say so when the plan in effect is not the one the current config resolves to.

    Backups follow the plan written at the last deploy, so an edited config changes
    nothing until the stack is deployed again.
    """
    deployed = read_plan(get_data_dir(), plan.stack)
    if deployed is None:
        if not plan.backed_up_volumes:
            return None
        return f"Not deployed yet, so not being backed up. Run `surek deploy {deploy_name}`."
    if deployed != plan:
        return f"Differs from what is deployed. Run `surek deploy {deploy_name}` to apply it."
    return None


def _print_plan(name: str, plan: StackPlan, warnings: list[str], note: str | None = None) -> None:
    console.print(f"\n[bold]{name}[/bold]")
    if not plan.volumes:
        console.print("  [dim]no named volumes[/dim]")
    width = max((len(v.name) for v in plan.volumes), default=0)
    for volume in plan.volumes:
        style = "dim" if volume.mode == "skip" else "cyan"
        console.print(
            f"  {volume.name:<{width}}  [{style}]{volume.strategy:<8}[/{style}]  "
            f"{_strategy_details(plan, volume.name)}",
            highlight=False,
        )
    for event in ("before_backup", "after_backup", "after_restore"):
        for hook in getattr(plan.hooks, event):
            console.print(
                f"  [dim]{event}:[/dim] {hook.service}: {' '.join(hook.command)}", highlight=False
            )
    for warning in warnings:
        console.print(f"  [yellow]Warning:[/yellow] {warning}", highlight=False)
    if note:
        console.print(f"  [yellow]{note}[/yellow]", highlight=False)


@app.command(name="plan")
def plan_cmd(
    stack_name: str | None = typer.Argument(None, help="Stack to show; all stacks if omitted"),
) -> None:
    """Show how each volume of a stack would be backed up, without running anything."""
    try:
        config = load_config()
        if not config.backup:
            console.print(
                "[yellow]Backup is not configured in surek.yml, so stack backup settings "
                "are not enforced.[/yellow]"
            )

        failed = False
        wanted = _project_name(stack_name) if stack_name else None

        if wanted in (None, SYSTEM_STACK_NAME):
            plan, warnings = _system_plan(config)
            note = _deployment_note(plan, SYSTEM_ALIAS) if config.backup else None
            _print_plan(SYSTEM_ALIAS, plan, warnings, note)

        if wanted != SYSTEM_STACK_NAME:
            stacks = [get_stack_by_name(wanted)] if wanted else get_available_stacks()
            for stack in stacks:
                if not stack.valid or not stack.config:
                    console.print(f"\n[bold]{stack.name}[/bold]\n  [red]{stack.error}[/red]")
                    failed = True
                    continue
                compose_file = _stack_compose_file(stack.config, get_stack_source_dir(stack))
                if compose_file is None:
                    console.print(
                        f"\n[bold]{stack.config.name}[/bold]\n  [dim]compose file not available "
                        "until the stack is deployed[/dim]"
                    )
                    continue
                try:
                    resolved = resolve_plan(
                        stack.config.name, stack.config.backup, read_compose_file(compose_file)
                    )
                    note = (
                        _deployment_note(resolved.plan, stack.config.name)
                        if config.backup
                        else None
                    )
                    _print_plan(stack.config.name, resolved.plan, resolved.warnings, note)
                except SurekError as e:
                    console.print(f"\n[bold]{stack.config.name}[/bold]\n[red]{e}[/red]", highlight=False)
                    failed = True

        if failed:
            raise typer.Exit(1)
    except SurekError as e:
        console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(1) from None


# --- list --------------------------------------------------------------------------


def _print_legacy_backups(backup_config: BackupConfig, json_output: bool) -> None:
    backups = list_backups(backup_config)
    if json_output:
        data = [
            {
                "name": b.name,
                "type": b.backup_type,
                "size": b.size,
                "created": b.created.isoformat(),
            }
            for b in backups
        ]
        console.print_json(json.dumps(data))
        return
    if not backups:
        console.print("No legacy backups found")
        return
    table = Table(title="Legacy backups (tar archives)")
    table.add_column("Backup", style="cyan")
    table.add_column("Type")
    table.add_column("Size")
    table.add_column("Created")
    for backup in backups:
        table.add_row(
            backup.name,
            backup.backup_type,
            format_bytes(backup.size),
            backup.created.strftime("%Y-%m-%d %H:%M"),
        )
    console.print(table)


@app.command(name="list")
def list_backups_cmd(
    stack_name: str | None = typer.Argument(None, help="Only list backups of this stack"),
    json_output: bool = typer.Option(False, "--json", help="Output as JSON"),
    legacy: bool = typer.Option(
        False, "--legacy", help="List tar archives written by Surek 2 instead"
    ),
) -> None:
    """List backups, newest first."""
    try:
        _config, backup_config = _require_backup_config()

        if legacy:
            _print_legacy_backups(backup_config, json_output)
            return

        runs = client.list_runs(_project_name(stack_name) if stack_name else None)

        if json_output:
            print(json.dumps(runs, indent=2))
            return
        if not runs:
            console.print("No backups found")
            return

        table = Table(title="Backups")
        table.add_column("Stack", style="cyan")
        table.add_column("Backup")
        table.add_column("Taken")
        table.add_column("Contents")
        table.add_column("New data", justify="right")
        table.add_column("Status")
        for run in runs:
            status = run["status"]
            status_text = f"[green]{status}[/green]" if status == "ok" else f"[red]{status}[/red]"
            table.add_row(
                _display_name(run["stack"]),
                run["run"],
                _local_time(run["time"]),
                _contents(run),
                format_bytes(run["bytes_added"]),
                status_text,
            )
        console.print(table)

    except SurekError as e:
        console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(1) from None


# --- run ---------------------------------------------------------------------------


@app.command(name="run")
def run_backup(
    stack_name: str | None = typer.Argument(None, help="Stack to back up; all stacks if omitted"),
) -> None:
    """Back up now."""
    try:
        _require_backup_config()
        args = ["run"]
        if stack_name:
            args += ["--stack", _project_name(stack_name)]
        exit_code = client.run_in_runner(args)
        if exit_code == client.EXIT_BUSY:
            console.print("[yellow]Another backup operation is in progress.[/yellow]")
        if exit_code != 0:
            raise typer.Exit(exit_code)
    except SurekError as e:
        console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(1) from None


@app.command(name="check")
def check_backups() -> None:
    """Verify the integrity of the backup repository."""
    try:
        _require_backup_config()
        exit_code = client.run_in_runner(["check"])
        if exit_code != 0:
            raise typer.Exit(exit_code)
    except SurekError as e:
        console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(1) from None


# --- restore -----------------------------------------------------------------------


def _system_services_except_runner() -> list[str]:
    """Services of the deployed system stack other than the backup runner itself."""
    compose_file = get_stack_project_dir(SYSTEM_STACK_NAME) / "docker-compose.surek.yml"
    services = (read_compose_file(compose_file).get("services") or {}).keys()
    return [s for s in services if s != client.RUNNER_SERVICE]


def _stop_for_restore(project: str) -> None:
    if project == SYSTEM_STACK_NAME:
        # The runner does the restoring, so it is the one service that keeps running
        project_dir = get_stack_project_dir(SYSTEM_STACK_NAME)
        run_docker_compose(
            compose_file=project_dir / "docker-compose.surek.yml",
            project_dir=project_dir,
            command="stop",
            args=_system_services_except_runner(),
            silent=True,
        )
    else:
        stack = get_stack_by_name(project)
        if stack.config:
            stop_stack(stack.config, silent=True)


def _start_after_restore(project: str, config: SurekConfig) -> None:
    if project == SYSTEM_STACK_NAME:
        ensure_surek_network()
        deploy_system_stack(config)
    else:
        stack = get_stack_by_name(project)
        if stack.config:
            start_stack(stack.config)


def _restore(project: str, at: str, volume: str | None, assume_yes: bool, config: SurekConfig) -> None:
    name = _display_name(project)
    if not (get_stack_project_dir(project) / "docker-compose.surek.yml").exists():
        raise BackupError(
            f"Stack '{name}' is not deployed. Deploy it first; a restore fills the volumes "
            "of an existing deployment."
        )

    run = client.show_run(project, at)
    contents = _contents(run)
    if volume:
        if volume not in [v["name"] for v in run["volumes"]]:
            raise BackupError(f"Backup {run['run']} of '{name}' has no volume '{volume}' ({contents})")
        contents = next(f"{v['name']}: {v['strategy']}" for v in run["volumes"] if v["name"] == volume)

    console.print(
        f"Backup: {name}, {_local_time(run['time'])} ({contents})", highlight=False
    )
    if run["status"] != "ok":
        console.print(
            f"[yellow]This backup is marked '{run['status']}': it may not contain every "
            "volume.[/yellow]"
        )
    if not assume_yes and not Confirm.ask(
        f"This stops '{name}' and replaces its current data, which cannot be undone. Continue?",
        default=False,
    ):
        console.print("[yellow]Aborted[/yellow]")
        raise typer.Exit(0)

    console.print(f"Stopping {name}")
    _stop_for_restore(project)

    args = ["restore", "--stack", project, "--run", run["run"]]
    if volume:
        args += ["--volume", volume]
    exit_code = client.run_in_runner(args)
    if exit_code != 0:
        # Starting services on half-restored data could make things worse
        console.print(
            f"\n[red]Restore failed.[/red] '{name}' is left stopped. Fix the cause and run "
            f"the restore again, or start it as it is with `surek start {name}`."
        )
        raise typer.Exit(exit_code)

    console.print(f"Starting {name}")
    _start_after_restore(project, config)

    hooks_exit_code = client.run_in_runner(
        ["restore-hooks", "--stack", project, "--run", run["run"]]
    )
    if hooks_exit_code != 0:
        console.print(
            "\n[red]Data was restored, but an after_restore hook failed.[/red] "
            "The restored data was kept."
        )
        raise typer.Exit(hooks_exit_code)

    console.print("\n[green]Restore complete.[/green]")


@app.command(name="restore")
def restore_backup(
    stack_name: str | None = typer.Argument(None, help="Stack to restore"),
    at: str = typer.Option(
        "latest",
        "--at",
        help="Backup to restore: 'latest', a backup id, or a date (2026-12-14) or "
        "date and time (2026-12-14T02:00) to take the last backup up to then",
    ),
    volume: str | None = typer.Option(None, "--volume", help="Restore only this volume"),
    assume_yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt"),
    legacy: bool = typer.Option(
        False, "--legacy", help="Restore from a tar archive written by Surek 2"
    ),
    backup_id: str | None = typer.Option(
        None, "--id", help="With --legacy: archive filename to restore"
    ),
    password: str | None = typer.Option(
        None, "--password", help="With --legacy: password of an encrypted archive"
    ),
) -> None:
    """Restore a stack's volumes from a backup, in place."""
    try:
        config, backup_config = _require_backup_config()

        if legacy:
            _legacy_restore(config, backup_config, backup_id, stack_name, volume, password)
            return

        if not stack_name:
            console.print("[red]Error:[/red] Name the stack to restore: surek backup restore <stack>")
            raise typer.Exit(1)

        _restore(_project_name(stack_name), at, volume, assume_yes, config)

    except SurekError as e:
        console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(1) from None


# --- export ------------------------------------------------------------------------


@app.command(name="export")
def export_backup(
    stack_name: str = typer.Argument(..., help="Stack whose backup to export"),
    to: Path = typer.Option(..., "--to", help="Directory to create with the exported data"),
    at: str = typer.Option("latest", "--at", help="Backup to export, as for restore"),
    volume: str | None = typer.Option(None, "--volume", help="Export only this volume"),
) -> None:
    """Write a backup's files and dumps to a directory, without touching the stack."""
    try:
        _require_backup_config()
        project = _project_name(stack_name)

        target = to.expanduser().resolve()
        if target.exists():
            raise BackupError(f"'{target}' already exists")
        if not target.parent.is_dir():
            raise BackupError(f"'{target.parent}' does not exist")

        run = client.show_run(project, at)
        console.print(
            f"Backup: {_display_name(project)}, {_local_time(run['time'])} ({_contents(run)})",
            highlight=False,
        )

        export_name = f"{project}-{run['run']}-{uuid.uuid4().hex[:8]}"
        args = [
            "export", "--stack", project, "--run", run["run"], "--name", export_name,
            "--owner", f"{os.getuid()}:{os.getgid()}",
        ]  # fmt: skip
        if volume:
            args += ["--volume", volume]
        staged = get_data_dir() / "backup" / "exports" / export_name
        try:
            exit_code = client.run_in_runner(args)
            if exit_code != 0:
                raise typer.Exit(exit_code)
            move_out_of_data_dir(staged, target)
        finally:
            if staged.exists():
                remove_managed_path(staged)

        console.print(f"[green]Exported to {target}[/green]")
        console.print(
            "[dim]Volume files keep the ownership they had in their containers, so reading "
            "some of them may need sudo.[/dim]"
        )
    except SurekError as e:
        console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(1) from None


# --- legacy restore ----------------------------------------------------------------


def _is_stack_running(name: str) -> bool:
    try:
        containers = docker.from_env().containers.list(
            filters={"label": f"com.docker.compose.project={name}"}
        )
        return len(containers) > 0
    except Exception:
        return False


def _legacy_restore(
    config: SurekConfig,
    backup_config: BackupConfig,
    backup_id: str | None,
    stack: str | None,
    volume: str | None,
    password: str | None,
) -> None:
    """Restore volumes from a tar archive written by Surek 2."""
    if backup_id is None:
        backups = list_backups(backup_config)
        if not backups:
            console.print("No legacy backups found")
            raise typer.Exit(1)

        console.print("\n[bold]Available legacy backups:[/bold]")
        for i, b in enumerate(backups[:20], 1):
            console.print(
                f"  {i}. {b.name} ({format_bytes(b.size)}, {b.created.strftime('%Y-%m-%d %H:%M')})"
            )

        choice = Prompt.ask("\nEnter backup number to restore", default="1")
        try:
            idx = int(choice) - 1
            if idx < 0 or idx >= len(backups):
                raise ValueError()
            backup_id = backups[idx].name
        except ValueError:
            console.print("[red]Invalid selection[/red]")
            raise typer.Exit(1) from None

    console.print(f"\nRestoring from legacy backup: {backup_id}", highlight=False)

    restore_password = password or backup_config.password
    temp_root = backup_config.temp_dir
    if temp_root is not None and not Path(temp_root).is_dir():
        console.print(f"[red]backup.temp_dir '{temp_root}' does not exist[/red]")
        raise typer.Exit(1)

    if not Confirm.ask("This will stop affected stacks. Continue?", default=False):
        console.print("[yellow]Aborted[/yellow]")
        raise typer.Exit(0)

    stopped_stacks: list[str] = []

    try:
        if stack:
            console.print(f"Stopping stack {stack}...")
            stack_info = get_stack_by_name(stack)
            if stack_info.config and _is_stack_running(stack):
                stop_stack(stack_info.config, silent=True)
                stopped_stacks.append(stack)
        else:
            console.print("Stopping all stacks...")

            try:
                system_config = load_stack_config(get_system_dir() / "surek.stack.yml")
                if _is_stack_running(system_config.name):
                    stop_stack(system_config, silent=True)
                    stopped_stacks.append(SYSTEM_ALIAS)
            except SurekError:
                pass

            try:
                for s in get_available_stacks():
                    if s.valid and s.config and _is_stack_running(s.config.name):
                        stop_stack(s.config, silent=True)
                        stopped_stacks.append(s.config.name)
            except SurekError:
                pass

        with tempfile.TemporaryDirectory(dir=temp_root) as temp_dir:
            temp_path = Path(temp_dir)
            backup_path = temp_path / backup_id

            console.print(f"Downloading backup {backup_id}...", highlight=False)
            download_backup(backup_config, backup_id, backup_path)

            console.print("Decrypting and extracting...")
            extract_dir = temp_path / "extracted"
            try:
                decrypt_and_extract_backup(backup_path, restore_password, extract_dir)

                volumes_dir = get_data_dir() / "volumes"
                backup_volumes = extract_dir / "backup"  # layout of the old backup container

                if backup_volumes.exists():
                    for stack_dir in backup_volumes.iterdir():
                        if stack and stack_dir.name != stack:
                            continue

                        target_stack_dir = volumes_dir / stack_dir.name
                        target_stack_dir.mkdir(parents=True, exist_ok=True)

                        for volume_dir in stack_dir.iterdir():
                            if volume and volume_dir.name != volume:
                                continue

                            target_volume_dir = target_stack_dir / volume_dir.name
                            console.print(f"  Restoring {stack_dir.name}/{volume_dir.name}...")

                            if target_volume_dir.exists():
                                remove_managed_path(target_volume_dir)
                            move_managed_path(volume_dir, target_volume_dir)
            finally:
                # What is left of the extracted tree is owned by other users, which
                # would make the cleanup of the scratch directory fail.
                remove_extracted_archive(extract_dir)
    finally:
        # Runs on failure too. A restore that dies partway (bad password, S3 error,
        # full disk) would otherwise leave every stack stopped, including Caddy.
        if stopped_stacks:
            console.print("\nRestarting stacks...")
            for stopped in stopped_stacks:
                try:
                    if stopped == SYSTEM_ALIAS:
                        ensure_surek_network()
                        deploy_system_stack(config)
                    else:
                        stack_info = get_stack_by_name(stopped)
                        if stack_info.config:
                            start_stack(stack_info.config)
                    console.print(f"  Started {stopped}")
                except Exception as e:
                    # Caught broadly on purpose: an error escaping here would replace
                    # the restore failure being propagated with a confusing one.
                    console.print(f"  [yellow]Failed to start {stopped}: {e}[/yellow]")

    console.print("\n[green]Restore completed.[/green]")
