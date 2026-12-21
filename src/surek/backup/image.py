"""Build context of the backup runner image.

The runner is the Surek code itself running in a container, so the image is built
from whatever Surek is installed. That keeps the runner and the CLI talking to it
at the same version without publishing an image.
"""

import re
import shutil
from importlib import metadata
from pathlib import Path

import surek

RUNNER_CONTEXT_DIR = "runner"

# The only third-party packages the runner imports; the rest of Surek's
# dependencies serve the CLI and TUI and would only make the image larger.
RUNNER_PACKAGES = ("pydantic", "docker", "httpx")


def runner_requirements() -> list[str]:
    """Requirement lines for the runner, with the version bounds Surek itself declares."""
    declared: dict[str, str] = {}
    try:
        for requirement in metadata.requires("surek") or []:
            if ";" in requirement:
                continue
            name = re.split(r"[\s<>=!~\[(]", requirement, maxsplit=1)[0].lower()
            declared[name] = requirement
    except metadata.PackageNotFoundError:
        pass
    return [declared.get(name, name) for name in RUNNER_PACKAGES]


def write_runner_context(project_dir: Path) -> Path:
    """Complete the runner's build context inside the system stack's project directory.

    The Dockerfile is already there, copied with the rest of the system stack files.
    """
    context = project_dir / RUNNER_CONTEXT_DIR
    context.mkdir(parents=True, exist_ok=True)

    (context / "requirements.txt").write_text("\n".join(runner_requirements()) + "\n")

    package_copy = context / "surek"
    if package_copy.exists():
        shutil.rmtree(package_copy)
    shutil.copytree(
        Path(surek.__file__).parent,
        package_copy,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    return context
