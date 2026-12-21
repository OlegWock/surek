"""Built-in dump strategies for common databases.

A preset is a dump strategy with the commands filled in. Each command runs inside
the database container through `sh -c`, so credentials come from the environment
the container already has and never pass through Surek.
"""

import shlex
from dataclasses import dataclass

from surek.backup.plan import DumpSpec


@dataclass(frozen=True)
class Preset:
    """Shell snippets for one database engine, run inside its container."""

    dump: str
    restore: str
    ready: str
    # Image name fragments that identify the engine, used only for suggestions
    image_hints: tuple[str, ...]
    # Where the engine keeps its data inside the container, used only for warnings
    data_dirs: tuple[str, ...]


def _postgres(user: str | None) -> tuple[str, str, str]:
    u = shlex.quote(user) if user else '"${POSTGRES_USER:-postgres}"'
    return (
        # --clean makes the dump recreate each database with its recorded encoding and
        # owner instead of reusing the empty one the image created on first start.
        f"exec pg_dumpall --clean --if-exists -U {u}",
        # Statements that touch the connected role or database fail harmlessly on a
        # fresh server, so errors must not stop the load.
        f"exec psql -q -v ON_ERROR_STOP=0 -U {u} -d postgres",
        # Over TCP on purpose: while initialising, the image runs a temporary server
        # that listens on the Unix socket only and is shut down again afterwards.
        f"exec pg_isready -q -h 127.0.0.1 -U {u}",
    )


def _mysql_like(dump_tool: str, client: str, admin: str, password: str) -> tuple[str, str, str]:
    env = f'MYSQL_PWD="{password}"'
    return (
        f"{env} exec {dump_tool} -uroot --all-databases --single-transaction "
        "--routines --events --triggers --flush-privileges",
        f"{env} exec {client} -uroot",
        # Over TCP on purpose: the image's initialisation server has networking off.
        f"{env} exec {admin} -uroot -h127.0.0.1 ping --silent",
    )


PRESETS: dict[str, Preset] = {
    "postgres": Preset(
        *_postgres(None),
        image_hints=("postgres", "pgvector", "postgis", "timescale"),
        data_dirs=("/var/lib/postgresql",),
    ),
    "mysql": Preset(
        *_mysql_like("mysqldump", "mysql", "mysqladmin", "$MYSQL_ROOT_PASSWORD"),
        image_hints=("mysql", "percona"),
        data_dirs=("/var/lib/mysql",),
    ),
    "mariadb": Preset(
        *_mysql_like(
            "mariadb-dump",
            "mariadb",
            "mariadb-admin",
            "${MARIADB_ROOT_PASSWORD:-$MYSQL_ROOT_PASSWORD}",
        ),
        image_hints=("mariadb",),
        data_dirs=("/var/lib/mysql",),
    ),
}

# Images whose volumes are usually not worth backing up
CACHE_IMAGE_HINTS: tuple[str, ...] = ("redis", "valkey", "memcached", "dragonfly")


def preset_dump_spec(strategy: str, service: str, user: str | None) -> DumpSpec:
    """Build the dump commands of a preset for one service."""
    if strategy == "postgres":
        dump, restore, ready = _postgres(user)
    else:
        preset = PRESETS[strategy]
        dump, restore, ready = preset.dump, preset.restore, preset.ready
        if user:
            flag = f"-u{shlex.quote(user)}"
            dump, restore, ready = (c.replace("-uroot", flag) for c in (dump, restore, ready))
    return DumpSpec(
        service=service,
        dump=["sh", "-c", dump],
        restore=["sh", "-c", restore],
        ready=["sh", "-c", ready],
    )


def image_name(image: str) -> str:
    """Reduce an image reference to its repository name, without registry, tag or digest."""
    name = image.split("@", 1)[0]
    last = name.rsplit("/", 1)[-1]
    return last.split(":", 1)[0].lower()


def suggest_strategy(image: str | None) -> str:
    """Guess a sensible strategy for a volume from the image of the service mounting it."""
    if not image:
        return "live"
    name = image_name(image)
    for strategy, preset in PRESETS.items():
        if any(hint in name for hint in preset.image_hints):
            return strategy
    if any(hint in name for hint in CACHE_IMAGE_HINTS):
        return "skip"
    return "live"
