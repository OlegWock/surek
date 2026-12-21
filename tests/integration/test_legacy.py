"""Tar archives written by Surek 2 stay listable and restorable."""

import io
import tarfile

from conftest import BUCKET, Instance, dexec

STACK = "legacy"
ARCHIVE = "daily-2026-01-05T02-00-00.tar.gz"

COMPOSE = """
services:
  app:
    image: alpine:3
    init: true
    command: sleep infinity
    volumes:
      - data:/data
volumes:
  data: {}
"""


def archive() -> bytes:
    """An archive laid out the way the old backup container wrote them."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        content = b"from the old archive\n"
        info = tarfile.TarInfo(f"backup/{STACK}/data/file")
        info.size = len(content)
        info.uid = info.gid = 1234
        tar.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def test_old_archive_is_listed_and_restored(instance: Instance) -> None:
    instance.deploy(STACK, COMPOSE, "backup:\n  volumes:\n    data: live\n")
    dexec(STACK, "app", "sh", "-c", "echo current > /data/file && echo extra > /data/extra")
    instance.backup(STACK)
    instance.s3().put_object(Bucket=BUCKET, Key=ARCHIVE, Body=archive())

    listing = instance.surek("backup", "list", "--legacy").stdout
    assert ARCHIVE in listing
    # The repository of current backups shares the bucket but is not an archive
    assert "surek-repository" not in listing
    assert ARCHIVE not in instance.surek("backup", "list").stdout

    instance.surek(
        "backup", "restore", "--legacy", "--id", ARCHIVE, STACK, input="y\n"
    )

    assert dexec(STACK, "app", "cat", "/data/file") == "from the old archive"
    assert dexec(STACK, "app", "stat", "-c", "%u", "/data/file") == "1234"
    assert dexec(STACK, "app", "ls", "/data") == "file"
