"""Unpacking source archives downloaded from GitHub."""

import zipfile
from io import BytesIO
from pathlib import Path

from surek.core.github import extract_keeping_executables


def _archive(entries: dict[str, int]) -> zipfile.ZipFile:
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, mode in entries.items():
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            info.external_attr = mode << 16
            zf.writestr(info, "content")
    return zipfile.ZipFile(buffer)


def test_executable_files_stay_executable(tmp_path: Path) -> None:
    archive = _archive(
        {
            "repo-abc/entrypoint.sh": 0o100755,
            "repo-abc/README.md": 0o100644,
            # GitHub leaves the mode out for some entries
            "repo-abc/Dockerfile": 0,
        }
    )

    extract_keeping_executables(archive, tmp_path)

    assert (tmp_path / "repo-abc/entrypoint.sh").stat().st_mode & 0o111 == 0o111
    assert (tmp_path / "repo-abc/README.md").stat().st_mode & 0o111 == 0
    assert (tmp_path / "repo-abc/Dockerfile").stat().st_mode & 0o111 == 0


def test_symlink_entries_are_not_made_executable(tmp_path: Path) -> None:
    # zipfile writes a symlink entry out as a plain file holding the link target
    archive = _archive({"repo-abc/link": 0o120777})

    extract_keeping_executables(archive, tmp_path)

    assert (tmp_path / "repo-abc/link").stat().st_mode & 0o111 == 0
