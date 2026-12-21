"""Thin wrapper around restic, the tool that stores backups.

Everything Surek knows about a backup lives in snapshot tags, so the repository can
be listed and restored from without any local state.
"""

import json
import os
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

# restic exit codes that are part of its documented interface
EXIT_INCOMPLETE_SNAPSHOT = 3
EXIT_NO_REPOSITORY = 10

# Fixed so restic finds the previous snapshot of a path even though the hostname of
# the container it runs in changes whenever the container is recreated.
HOST = "surek"

# Present on every snapshot Surek writes, to tell them from anything else in the bucket
BASE_TAG = "surek"


# Commands that change the repository wait for its lock instead of failing when
# another restic process (a listing, or restic used by hand) holds it for a moment.
WAIT_FOR_LOCK = ["--retry-lock", "5m"]

# Read-only queries skip the lock, so that listing backups can neither fail because
# of a running backup nor make that backup's cleanup fail.
NO_LOCK = ["--no-lock"]

# Seconds between progress reports of one long-running backup
PROGRESS_INTERVAL = 30

# Called with (bytes done, total bytes or None when the total is unknown)
ProgressCallback = Callable[[int, int | None], None]


class EngineError(Exception):
    """A restic command failed."""


@dataclass
class SnapshotResult:
    """Outcome of storing one snapshot."""

    snapshot_id: str
    bytes_added: int
    bytes_total: int
    # Set when the snapshot was saved although some files could not be read
    warning: str | None = None


def _tag_args(tags: list[str]) -> list[str]:
    args: list[str] = []
    for tag in [BASE_TAG, *tags]:
        args += ["--tag", tag]
    return args


def _last_lines(text: str, count: int = 12) -> str:
    return "\n".join(text.strip().splitlines()[-count:])


class Engine:
    """Runs restic against the repository configured in the environment."""

    def __init__(self, cache_dir: Path | None = None) -> None:
        self.env = dict(os.environ)
        # In JSON mode restic reports progress 60 times a second by default
        self.env.setdefault("RESTIC_PROGRESS_FPS", "0.2")
        if cache_dir is not None:
            cache_dir.mkdir(parents=True, exist_ok=True)
            self.env["RESTIC_CACHE_DIR"] = str(cache_dir)

    def _run(
        self,
        args: list[str],
        *,
        check: bool = True,
        lock: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            ["restic", *(WAIT_FOR_LOCK if lock else NO_LOCK), *args],
            env=self.env,
            capture_output=True,
            text=True,
        )
        if check and result.returncode != 0:
            raise EngineError(_last_lines(result.stderr or result.stdout) or f"restic {args[0]} failed")
        return result

    def ensure_repository(self) -> None:
        """Create the repository on first use."""
        result = self._run(["cat", "config"], check=False, lock=False)
        if result.returncode == 0:
            return
        if result.returncode != EXIT_NO_REPOSITORY:
            raise EngineError(_last_lines(result.stderr) or "cannot open the backup repository")
        self._run(["init"])

    def unlock(self) -> None:
        """Remove locks left behind by a run that died."""
        self._run(["unlock"], check=False)

    def _backup(
        self,
        args: list[str],
        input_text: str | None = None,
        progress: ProgressCallback | None = None,
    ) -> SnapshotResult:
        summary: dict[str, Any] | None = None
        errors: list[str] = []
        last_report = time.monotonic()

        with tempfile.TemporaryFile("w+") as stdin, tempfile.TemporaryFile("w+") as stderr:
            if input_text is not None:
                stdin.write(input_text)
                stdin.seek(0)
            process = subprocess.Popen(
                ["restic", *WAIT_FOR_LOCK, "backup", "--json", "--host", HOST, *args],
                env=self.env,
                stdin=stdin if input_text is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=stderr,
                text=True,
            )
            assert process.stdout is not None
            for line in process.stdout:
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    continue
                kind = message.get("message_type")
                if kind == "summary":
                    summary = message
                elif kind in ("error", "exit_error"):
                    errors.append(_error_text(message))
                elif (
                    kind == "status"
                    and progress is not None
                    and time.monotonic() - last_report >= PROGRESS_INTERVAL
                ):
                    last_report = time.monotonic()
                    progress(int(message.get("bytes_done", 0)), message.get("total_bytes"))
            returncode = process.wait()
            stderr.seek(0)
            stderr_text = stderr.read()

        if returncode not in (0, EXIT_INCOMPLETE_SNAPSHOT):
            raise EngineError(_last_lines("\n".join(errors) + "\n" + stderr_text))
        if summary is None or not summary.get("snapshot_id"):
            raise EngineError("restic reported no snapshot")

        warning = None
        if returncode == EXIT_INCOMPLETE_SNAPSHOT:
            warning = _last_lines("\n".join(errors), 3) or "some files could not be read"
        return SnapshotResult(
            snapshot_id=summary["snapshot_id"],
            bytes_added=int(summary.get("data_added_packed", summary.get("data_added", 0))),
            bytes_total=int(summary.get("total_bytes_processed", 0)),
            warning=warning,
        )

    def backup_path(
        self, path: Path, tags: list[str], progress: ProgressCallback | None = None
    ) -> SnapshotResult:
        """Store a directory tree."""
        return self._backup([*_tag_args(tags), str(path)], progress=progress)

    def backup_command(
        self,
        filename: str,
        command: list[str],
        tags: list[str],
        progress: ProgressCallback | None = None,
    ) -> SnapshotResult:
        """Store the output of a command as a single file.

        Nothing is saved if the command exits non-zero, so a dump that died halfway
        never looks like a backup.
        """
        return self._backup(
            [*_tag_args(tags), "--stdin-from-command", "--stdin-filename", filename, "--", *command],
            progress=progress,
        )

    def backup_text(self, filename: str, text: str, tags: list[str]) -> SnapshotResult:
        """Store a string as a single file."""
        return self._backup(
            [*_tag_args(tags), "--stdin", "--stdin-filename", filename], input_text=text
        )

    def snapshots(self, tags: list[str] | None = None) -> list[dict[str, Any]]:
        """List Surek's snapshots that carry all of the given tags."""
        tag_filter = ",".join([BASE_TAG, *(tags or [])])
        result = self._run(["snapshots", "--json", "--tag", tag_filter], lock=False)
        snapshots: list[dict[str, Any]] = json.loads(result.stdout or "[]") or []
        return snapshots

    def forget(self, snapshot_ids: list[str]) -> None:
        """Drop snapshots. Their data is reclaimed by the next prune."""
        # Batched to stay well within the command line length limit
        for start in range(0, len(snapshot_ids), 200):
            self._run(["forget", *snapshot_ids[start : start + 200]])

    def prune(self) -> None:
        """Delete data no snapshot refers to any more."""
        self._run(["prune"])

    def check(self, read_data_subset: str | None = None) -> None:
        """Verify the repository's structure, and optionally a sample of its data."""
        args = ["check"]
        if read_data_subset:
            args.append(f"--read-data-subset={read_data_subset}")
        self._run(args)

    def restore_in_place(self, snapshot_id: str, path: Path) -> str:
        """Make a directory identical to its copy in a snapshot.

        Files that already match are left alone, and files the snapshot does not
        contain are deleted. Returns restic's one-line summary.

        The restore goes through the parent directory, narrowed to this one entry.
        Restoring the directory itself would leave its own owner and mode as they
        are, and would delete nothing at all if the snapshot holds it empty.
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        result = self._run(
            [
                "restore",
                f"{snapshot_id}:{path.parent}",
                "--target",
                str(path.parent),
                "--include",
                f"/{path.name}",
                "--delete",
                "--overwrite",
                "if-changed",
            ]
        )
        return _summary(result.stdout)

    def extract_directory(self, snapshot_id: str, source: str, target: Path) -> str:
        """Copy a directory stored in a snapshot into a new location."""
        target.mkdir(parents=True, exist_ok=True)
        result = self._run(["restore", f"{snapshot_id}:{source}", "--target", str(target)])
        return _summary(result.stdout)

    def read_file(self, snapshot_id: str, filename: str) -> str:
        """Read a small file out of a snapshot."""
        return self._run(["dump", snapshot_id, filename]).stdout

    def open_file(self, snapshot_id: str, filename: str) -> "subprocess.Popen[bytes]":
        """Start streaming a file out of a snapshot; the caller reads stdout."""
        return subprocess.Popen(
            ["restic", *WAIT_FOR_LOCK, "dump", snapshot_id, filename],
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def write_file(self, snapshot_id: str, filename: str, out: IO[bytes]) -> None:
        """Copy a file out of a snapshot into an open file."""
        result = subprocess.run(
            ["restic", *WAIT_FOR_LOCK, "dump", snapshot_id, filename], env=self.env, stdout=out, stderr=subprocess.PIPE
        )
        if result.returncode != 0:
            raise EngineError(_last_lines(result.stderr.decode(errors="replace")))


def _summary(stdout: str) -> str:
    lines = [line for line in stdout.splitlines() if line.startswith("Summary:")]
    return lines[-1].removeprefix("Summary: ") if lines else ""


def _error_text(message: dict[str, Any]) -> str:
    """Flatten one of restic's JSON error messages into a line."""
    detail = message.get("error")
    text = detail.get("message") if isinstance(detail, dict) else detail
    text = text or message.get("message") or ""
    item = message.get("item")
    return f"{item}: {text}" if item else str(text)
