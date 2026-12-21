"""Removing and resetting stacks: what is left on the host afterwards."""

import shutil

from conftest import Instance, dexec, sh

COMPOSE = """
services:
  app:
    build: .
    init: true
    command: sleep infinity
    volumes:
      - data:/data
  side:
    image: busybox:stable
    init: true
    command: sleep infinity
volumes:
  data: {}
"""

BACKUP = "backup:\n  volumes:\n    data: live\n"


def deploy(instance: Instance, stack: str) -> None:
    instance.write_stack(stack, COMPOSE, BACKUP)
    (instance.path / "stacks" / stack / "Dockerfile").write_text(
        f"FROM alpine:3\nRUN echo {stack} > /built-for\n"
    )
    instance.surek("deploy", stack)
    dexec(stack, "app", "sh", "-c", "echo kept > /data/file")


def docker_leftovers(stack: str) -> list[str]:
    """Names of everything Docker still holds for a stack's Compose project."""
    label = f"label=com.docker.compose.project={stack}"
    found = []
    for kind, listing in (
        ("container", ["docker", "ps", "-a", "--filter", label, "--format", "{{.Names}}"]),
        ("volume", ["docker", "volume", "ls", "--filter", label, "--format", "{{.Name}}"]),
        ("network", ["docker", "network", "ls", "--filter", label, "--format", "{{.Name}}"]),
    ):
        found += [f"{kind}:{name}" for name in sh(*listing).stdout.split()]
    return found


def images() -> set[str]:
    return set(sh("docker", "images", "--format", "{{.Repository}}:{{.Tag}}").stdout.split())


def data_paths(instance: Instance, stack: str) -> list[str]:
    data = instance.path / "surek-data"
    candidates = [
        data / "projects" / stack,
        data / "volumes" / stack,
        data / "backup" / "plans" / f"{stack}.json",
        data / "backup" / "definitions" / stack,
    ]
    return [str(path) for path in candidates if path.exists()]


def test_remove_leaves_nothing_but_backups(instance: Instance) -> None:
    stack = "leaving"
    deploy(instance, stack)
    run = instance.backup(stack)
    assert docker_leftovers(stack)
    assert f"{stack}-app:latest" in images()
    sh("docker", "run", "-d", "--name", "bystander", "busybox:stable", "sleep", "infinity")

    try:
        result = instance.surek("remove", stack, "--force")

        assert docker_leftovers(stack) == []
        assert data_paths(instance, stack) == []
        assert f"{stack}-app:latest" not in images()
        # Still used by a container outside the stack, so Docker keeps it
        assert "busybox:stable" in images()
    finally:
        sh("docker", "rm", "-f", "bystander")

    assert [r["run"] for r in instance.runs(stack)] == [run["run"]]
    assert (instance.path / "stacks" / stack).is_dir()
    assert "definition is still in" in result.stdout.replace("\n", " ")


def test_remove_works_after_the_definition_was_deleted(instance: Instance) -> None:
    stack = "orphaned"
    deploy(instance, stack)
    shutil.rmtree(instance.path / "stacks" / stack)

    instance.surek("remove", stack, "--force")

    assert docker_leftovers(stack) == []
    assert data_paths(instance, stack) == []
    assert not {f"{stack}-app:latest", "busybox:stable"} & images()


def test_remove_refuses_unknown_and_system_stacks(instance: Instance) -> None:
    unknown = instance.surek("remove", "never-existed", "--force", check=False)
    assert unknown.returncode != 0
    assert "not found" in unknown.stdout

    system = instance.surek("remove", "system", "--force", check=False)
    assert system.returncode != 0
    assert "cannot be removed" in system.stdout
    assert sh("docker", "inspect", "-f", "{{.State.Running}}", "surek-system-backup-1").stdout.strip() == "true"


def test_reset_keeps_images_and_allows_a_clean_redeploy(instance: Instance) -> None:
    stack = "resetme"
    deploy(instance, stack)

    instance.surek("reset", stack, "--force")

    assert docker_leftovers(stack) == []
    assert data_paths(instance, stack) == []
    assert f"{stack}-app:latest" in images()

    instance.surek("deploy", stack)
    assert dexec(stack, "app", "ls", "/data") == ""
