"""Stack deployment and lifecycle management."""

import shutil
from pathlib import Path
from typing import Any

from surek.backup.image import write_runner_context
from surek.backup.plan import StackPlan, definition_dir, plan_path, write_plan
from surek.backup.resolve import is_managed_volume, resolve_plan
from surek.core.compose import (
    configure_backup_runner,
    read_compose_file,
    transform_compose_file,
    transform_system_compose,
    write_compose_file,
)
from surek.core.docker import (
    adopt_docker_volume,
    docker_volume_needs_adoption,
    remove_managed_path,
    run_docker_compose,
)
from surek.core.github import (
    get_cached_commit,
    get_latest_commit,
    pull_github_repo,
    save_cached_commit,
)
from surek.core.stacks import StackInfo, get_stack_source_dir
from surek.exceptions import SurekError
from surek.models.config import SurekConfig
from surek.models.stack import GitHubSource, StackBackupConfig, StackConfig
from surek.utils.logging import console, print_dim, print_success, print_warning, run_command
from surek.utils.paths import (
    get_data_dir,
    get_stack_project_dir,
    get_stack_volumes_dir,
    get_system_dir,
)


def deploy_stack(
    stack: StackInfo,
    surek_config: SurekConfig,
    pull: bool = False,
) -> None:
    """Deploy a stack.

    This performs the full deployment pipeline:
    1. Resolve source (download from GitHub if needed)
    2. Copy files to project directory
    3. Transform compose file
    4. Start containers

    Args:
        stack: The stack to deploy.
        surek_config: The main Surek configuration.
        pull: If True, force re-pull sources and Docker images.

    Raises:
        SurekError: If deployment fails.
    """
    if not stack.valid or not stack.config:
        raise SurekError(f"Cannot deploy invalid stack: {stack.error}")

    config = stack.config
    source_dir = get_stack_source_dir(stack)
    project_dir = get_stack_project_dir(config.name)

    console.print(f"Deploying stack '{config.name}'")

    # A local stack's compose file is at hand, so a missing backup strategy is
    # reported before anything of the running deployment is touched.
    local_compose = source_dir / config.compose_file_path
    if surek_config.backup and not isinstance(config.source, GitHubSource) and local_compose.exists():
        resolve_plan(config.name, config.backup, read_compose_file(local_compose))

    if isinstance(config.source, GitHubSource):
        _handle_github_source(config, project_dir, surek_config, pull)
    else:
        if project_dir.exists():
            shutil.rmtree(project_dir)
        project_dir.mkdir(parents=True)

    _copy_folder_recursive(source_dir, project_dir)

    compose_file_path = project_dir / config.compose_file_path
    if not compose_file_path.exists():
        raise SurekError(f"Couldn't find compose file at {compose_file_path}")

    compose_spec = read_compose_file(compose_file_path)

    plan: StackPlan | None = None
    if surek_config.backup:
        resolved = resolve_plan(config.name, config.backup, compose_spec)
        plan = resolved.plan
        for warning in resolved.warnings:
            print_warning(warning)

    transformed = transform_compose_file(compose_spec, config, surek_config)
    patched_path = project_dir / "docker-compose.surek.yml"
    write_compose_file(patched_path, transformed)
    print_dim(f"Saved patched compose file at {patched_path}")

    adopt_docker_volumes(config.name, compose_spec)
    _save_backup_plan(config.name, plan, [stack.path, compose_file_path, patched_path])

    # Start containers
    start_stack(config, pull=pull)


def adopt_docker_volumes(stack_name: str, compose_spec: dict[str, Any]) -> None:
    """Move volumes that Docker still manages into Surek's volume directory.

    Every named volume lives under surek-data, but a volume that an older version
    left to Docker (because it was excluded from backups) still has its data in
    Docker's storage under the same name. Starting the stack as is would either keep
    using that volume or come up on an empty directory, so the data is moved first.

    Args:
        stack_name: Name of the stack, also its Compose project name.
        compose_spec: The stack's compose specification before transformation.
    """
    to_adopt = [
        name
        for name, volume_config in (compose_spec.get("volumes") or {}).items()
        if is_managed_volume(volume_config)
        and docker_volume_needs_adoption(f"{stack_name}_{name}")
    ]
    if not to_adopt:
        return

    console.print(
        f"Moving {len(to_adopt)} Docker-managed volume(s) of '{stack_name}' into surek-data"
    )
    # The volumes can only be removed once no container refers to them
    run_command(
        ["docker", "compose", "--project-name", stack_name, "down", "--remove-orphans"],
        capture_output=True,
        silent=True,
    )
    for name in to_adopt:
        target = get_stack_volumes_dir(stack_name) / name
        console.print(f"  {name} -> {target}")
        adopt_docker_volume(f"{stack_name}_{name}", target)


def _save_backup_plan(stack_name: str, plan: StackPlan | None, definition_files: list[Path]) -> None:
    """Publish a stack's backup plan to the runner, or withdraw it.

    Args:
        stack_name: Name of the stack.
        plan: The resolved plan, or None when backups are not configured.
        definition_files: Files describing the stack, stored alongside each backup.
    """
    data_dir = get_data_dir()
    definition = definition_dir(data_dir, stack_name)
    if definition.exists():
        shutil.rmtree(definition)

    if plan is None:
        plan_path(data_dir, stack_name).unlink(missing_ok=True)
        return

    definition.mkdir(parents=True)
    for file in definition_files:
        if file.exists():
            shutil.copy2(file, definition / file.name)
    write_plan(data_dir, plan)


def remove_backup_plan(stack_name: str) -> None:
    """Stop backing up a stack that is being removed. Existing backups are kept."""
    data_dir = get_data_dir()
    plan_path(data_dir, stack_name).unlink(missing_ok=True)
    definition = definition_dir(data_dir, stack_name)
    if definition.exists():
        remove_managed_path(definition)


def teardown_stack(stack_name: str, remove_images: bool = False) -> None:
    """Remove what Docker holds for a stack: its containers, networks and volumes.

    Goes by the labels Compose puts on everything it creates instead of by a compose
    file, so it also clears what is left of a stack whose project files are gone.
    Images that another stack still uses are kept by Docker.
    """
    command = ["docker", "compose", "--project-name", stack_name, "down"]
    command += ["--volumes", "--remove-orphans"]
    if remove_images:
        command += ["--rmi", "all"]
    run_command(command, capture_output=True, silent=True)


def delete_stack_data(stack_name: str, remove_images: bool = False) -> None:
    """Delete a deployed stack from the host: containers, volume data and project files.

    Backups already taken stay in the repository.
    """
    teardown_stack(stack_name, remove_images=remove_images)

    # Volumes first: they are the part that can fail, and leaving the project
    # directory behind keeps the stack redeployable if they do.
    volumes_dir = get_stack_volumes_dir(stack_name)
    if volumes_dir.exists():
        console.print(f"Removing {volumes_dir}...")
        remove_managed_path(volumes_dir)

    project_dir = get_stack_project_dir(stack_name)
    if project_dir.exists():
        console.print(f"Removing {project_dir}...")
        remove_managed_path(project_dir)

    remove_backup_plan(stack_name)


def deploy_system_stack(surek_config: SurekConfig) -> None:
    """Deploy the system stack.

    Args:
        surek_config: The main Surek configuration.
    """
    from surek.core.config import load_stack_config

    system_dir = get_system_dir()
    system_config_path = system_dir / "surek.stack.yml"
    system_config = load_stack_config(system_config_path)

    filtered_public = []
    for endpoint in system_config.public:
        service_name = endpoint.service_name
        if service_name == "portainer" and not surek_config.system_services.portainer:
            continue
        if service_name == "netdata" and not surek_config.system_services.netdata:
            continue
        filtered_public.append(endpoint)

    system_config = StackConfig(
        name=system_config.name,
        source=system_config.source,
        compose_file_path=system_config.compose_file_path,
        public=filtered_public,
        env=system_config.env,
        backup=system_config.backup,
    )

    project_dir = get_stack_project_dir(system_config.name)

    console.print("Deploying system containers")

    if project_dir.exists():
        shutil.rmtree(project_dir)
    project_dir.mkdir(parents=True)

    _copy_folder_recursive(system_dir, project_dir)

    compose_file_path = project_dir / system_config.compose_file_path
    compose_spec = read_compose_file(compose_file_path)
    compose_spec = transform_system_compose(compose_spec, surek_config)

    plan: StackPlan | None = None
    if surek_config.backup:
        write_runner_context(project_dir)
        # Disabled services take their volumes with them, so their strategies go too
        backup_config = system_config.backup
        if isinstance(backup_config, StackBackupConfig):
            present = compose_spec.get("volumes") or {}
            backup_config = StackBackupConfig(
                volumes={n: v for n, v in backup_config.volumes.items() if n in present}
            )
        plan = resolve_plan(system_config.name, backup_config, compose_spec).plan

    transformed = transform_compose_file(compose_spec, system_config, surek_config)
    configure_backup_runner(transformed, surek_config)
    patched_path = project_dir / "docker-compose.surek.yml"
    write_compose_file(patched_path, transformed)
    print_dim(f"Saved patched compose file at {patched_path}")

    _save_backup_plan(system_config.name, plan, [])

    start_stack(system_config)


def start_stack(config: StackConfig, pull: bool = False) -> None:
    """Start a deployed stack.

    Args:
        config: The stack configuration.
        pull: If True, force re-pull Docker images before starting.

    Raises:
        SurekError: If start fails.
    """
    project_dir = get_stack_project_dir(config.name)
    patched_path = project_dir / "docker-compose.surek.yml"

    if not patched_path.exists():
        raise SurekError(f"Couldn't find compose file for stack '{config.name}'. Deploy it first.")

    console.print("Starting containers...")
    args = ["-d", "--build"]
    if pull:
        args.extend(["--pull", "always"])
    run_docker_compose(
        compose_file=patched_path,
        project_dir=project_dir,
        command="up",
        args=args,
    )
    print_success("Containers started")


def stop_stack(config: StackConfig, silent: bool = False) -> None:
    """Stop a running stack.

    Args:
        config: The stack configuration.
        silent: If True, don't raise error if compose file doesn't exist.

    Raises:
        SurekError: If stop fails (unless silent is True).
    """
    project_dir = get_stack_project_dir(config.name)
    patched_path = project_dir / "docker-compose.surek.yml"

    if not patched_path.exists():
        if silent:
            return
        raise SurekError(f"Couldn't find compose file for stack '{config.name}'")

    if not silent:
        console.print("Stopping containers...")

    run_docker_compose(
        compose_file=patched_path,
        project_dir=project_dir,
        command="stop",
        silent=silent,
    )

    if not silent:
        print_success("Containers stopped")


def _handle_github_source(
    config: StackConfig,
    project_dir: Path,
    surek_config: SurekConfig,
    pull: bool,
) -> bool:
    """Handle GitHub source for a stack.

    Downloads from GitHub if not cached or pull is True.

    Args:
        config: The stack configuration.
        project_dir: The project directory to extract into.
        surek_config: The main Surek configuration.
        pull: If True, force re-download.

    Returns:
        True if cached version was used (project_dir preserved), False if fresh download.
    """
    if not isinstance(config.source, GitHubSource):
        return False

    source = config.source

    if not pull:
        # Check if we can use cached version
        cached_commit = get_cached_commit(config.name)
        if cached_commit and project_dir.exists():
            try:
                latest_commit = get_latest_commit(source, surek_config)
                if cached_commit == latest_commit:
                    print_dim("No changes detected, using cached version")
                    return True
            except Exception:
                # If we can't check, just download fresh
                pass

    # Clean and download from GitHub
    if project_dir.exists():
        shutil.rmtree(project_dir)
    project_dir.mkdir(parents=True)

    commit = pull_github_repo(source, project_dir, surek_config)
    save_cached_commit(config.name, commit)
    return False


def _copy_folder_recursive(source: Path, destination: Path) -> None:
    """Copy folder contents recursively with overwrite.

    Args:
        source: Source directory.
        destination: Destination directory.
    """
    destination.mkdir(parents=True, exist_ok=True)

    for item in source.iterdir():
        src_path = item
        dst_path = destination / item.name

        if item.is_dir():
            _copy_folder_recursive(src_path, dst_path)
        else:
            shutil.copy2(src_path, dst_path)
