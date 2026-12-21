# Surek

Surek is a Docker Compose orchestration tool for self-hosted services.

It manages Caddy reverse proxy for your containers with automatic HTTPS, backs up your stacks to S3-compatible storage, and includes Portainer and Netdata for container management and server monitoring.

## Features

- **Reverse proxy**: Automatic Caddy configuration with Let's Encrypt HTTPS
- **Backups**: Nightly, incremental, encrypted backups to S3-compatible storage, with database-aware strategies and per-stack restore
- **Shared networking**: All stacks on a common network for easy inter-service communication
- **Interactive TUI**: Terminal UI for managing stacks and backups
- **GitHub integration**: Pull stacks from public or private repositories

## Installation

Surek requires Python 3.12+, Docker with Compose plugin, and a domain pointed to your server.

If you have Surek v1 installed, remove it first:

```bash
npm uninstall -g surek
# or
sudo npm uninstall -g surek
```

Then install v2:

```bash
# Using uv (recommended)
uv tool install surek

# Using pip
pip install surek
```

If your Docker requires `sudo`, install and run Surek with `sudo` as well.

### Shell Completion

Enable tab completion for commands and stack names:

```bash
surek --install-completion
```

Restart your shell after installation.

## Concepts

### How Surek Works

Surek acts as a layer on top of Docker Compose. Main entity in Surek is "stack". Stack is a collection of related services. Each stack lives in its own directory under `stacks/`.

Minimally, stack consist of config file `surek.stack.yml` which describes where files should be pulled from (GitHub or local filesystem), which services should be exposed and on which subdomains, and how each of its volumes is backed up.

Another important piece is `docker-compose.yml`. If you're pulling project from GitHub and it already has `docker-compose.yml` in the repository (and you're happy with configuration in it), you can use it. Surek allows you to pass environment variables to containers directly in stack config, but if you need bigger customization you'll need to write your own `docker-compose.yml`.

Good news is: you can write your compose file as you used to. Surek doesn't require any special format except couple of conventions (see below).

Surek then will use stack config and `docker-compose.yml` to deploy described services according to config and expose them on pre-defined subdomains, and will take care of backup.

### System Stack

Surek includes a special **system stack** that provides core infrastructure:

- **Caddy** - Reverse proxy with automatic HTTPS
- **Portainer** - Web UI for container management (optional)
- **Netdata** - Server monitoring dashboard (optional)
- **Backup** - Runs the scheduled backups to S3 (if configured)

You'll need to start the system stack before deploying your own stacks.

## Quick Start

Surek works great with LLM agents. So if you'd prefer to outsource the work to them, here is prompt template for you. Just add to it what you want to deploy.

```plaintext
Deploy <you service name and details> using `surek`. 

Surek is a Docker Compose orchestration tool for self-hosted services. Run `surek --help-readme` to get quickstart documentation or `surek --help-llm` to get full documentation. Check whether current folder is already initialized as Surek project. Initialize if not. If you require additional data from me (like root domain) —pause and ask. Then create new stack and configure it according to deployed service. Make no mistake. 
```

You can make your favorite LLM agent do the work for you. Agents can get complete Surek documentation by running `surek --help-llm`. Just tell it what you want to deploy and let metal head figure out the rest. Here is prompt template for you.


Initialize a new Surek project. This creates `surek.yml` where you'll configure your root domain, default credentials, and optional backup settings.

```bash
surek init
```

If you need to edit this configuration later, just edit `surek.yml` file. Now start the system stack. This launches Caddy (reverse proxy), Portainer, and Netdata. Required before deploying your own stacks.

```bash
surek start system
```

**Visit `portainer.<your domain>` within 5 minutes after first start to complete setup or it will lock you out and require removing volume and re-installing it.**

Next step is to create your first stack. You can use interactive wizard to prefil basic info. This scaffolds a stack directory with `surek.stack.yml` and optionally a `docker-compose.yml`.

```bash
surek new
```

Or you can manually create the folder `stacks/my-stack` and `surek.stack.yml` inside it.

After configuring your stack, deploy it. This pulls sources (if stack source is GitHub), transforms the compose file, and starts containers. 

Content of stack folder will be available to be used in your `docker-compose.yml`. You can use this to provide additional files that can be used by stack (e.g. service-specific configuration files). For stacks pulled from GitHub, content of stack folder will be recursively merged with repository content. You can use this to provide additional files or override existing files in the repository.

```bash
surek deploy my-stack
```

If your stack exposes any public services, you can now visit respective subdomain and see your service running.

Check the status of all stacks, or launch the interactive TUI for a dashboard view.

```bash
surek status

# Or launch TUI
surek
```

## Configuration schemas

### Main Config (`surek.yml`)

Create this file in your project directory:

```yaml
# Required: Root domain for all services
root_domain: example.com

# Required: Default auth in "user:password" format
default_auth: admin:${SUREK_PASSWORD}

# Optional: S3 backup configuration (see "Backups" below)
backup:
  # Required: encrypts the backups. Keep a copy somewhere other than this server.
  password: ${BACKUP_PASSWORD}
  s3_endpoint: s3.example.com
  s3_bucket: my-backups
  s3_access_key: ${AWS_ACCESS_KEY}
  s3_secret_key: ${AWS_SECRET_KEY}
  # Optional, shown with defaults
  schedule: "0 2 * * *"   # cron expression, server local time
  retention:
    last: 3               # most recent backups, whatever their age
    daily: 7
    weekly: 8
    monthly: 24
  notify:
    on_failure: https://ntfy.sh/my-topic        # HTTP POST with a text message
    heartbeat: https://hc-ping.com/<uuid>       # HTTP GET after each fully successful run

# Optional: GitHub access for private repos
github:
  pat: ${GITHUB_PAT}

# Optional: Enable/disable system services
system_services:
  portainer: true
  netdata: true

# Optional: default log rotation for services that don't set their own
log_rotation:
  enabled: true
  driver: json-file
  max_size: 10m
  max_file: 3
```

### Stack Config (`stacks/<name>/surek.stack.yml`)

```yaml
name: my-app

# Source: local files or GitHub
source:
  type: local
  # OR
  # type: github
  # slug: owner/repo#branch

# Path to compose file (default: ./docker-compose.yml)
compose_file_path: ./docker-compose.yml

# Public endpoints for reverse proxy
public:
  - domain: app.<root>
    target: myapp:8080
    auth: <default_auth>  # Optional: basic auth

# Environment variables
env:
  shared:
    - TZ=UTC
  by_container:
    myapp:
      - DATABASE_URL=postgres://...

# Backup settings: one strategy per named volume (see "Backups" below)
backup:
  volumes:
    uploads: live
    pgdata: postgres
    cache_data: skip
```

## Commands

| Command | Description |
|---------|-------------|
| `surek` | Launch interactive TUI |
| `surek init` | Create surek.yml interactively |
| `surek new` | Create a new stack interactively |
| `surek schema` | Generate JSON schemas for editor autocompletion |
| `surek deploy <stack>` | Deploy a stack (use `system` for system containers) |
| `surek deploy <stack> --pull` | Deploy and force re-pull sources and Docker images |
| `surek start <stack>` | Start an already deployed stack |
| `surek stop <stack>` | Stop a running stack |
| `surek status` | Show status of all stacks |
| `surek status --stats` | Include CPU/memory usage (slower) |
| `surek info <stack>` | Show detailed stack information |
| `surek logs <stack> [service]` | View stack logs (`-f` to follow) |
| `surek validate <path>` | Validate a stack config |
| `surek reset <stack>` | Delete a stack's containers and all its data; it can be deployed again |
| `surek remove <stack>` | Remove a stack from the host for good: containers, data, images and files |
| `surek prune` | Remove unused Docker resources |
| `surek prune --volumes` | Also remove unused volumes |
| `surek backup plan [stack]` | Show how each volume would be backed up, without running anything |
| `surek backup run [stack]` | Back up now (all stacks if none is named) |
| `surek backup list [stack]` | List backups |
| `surek backup restore <stack>` | Restore a stack's volumes in place (`--at`, `--volume`, `--yes`) |
| `surek backup export <stack> --to <dir>` | Write a backup's files and dumps to a directory |
| `surek backup check` | Verify the integrity of the backup repository |

**Note:** The `system` stack name is reserved for Surek's system containers (Caddy, Portainer, Netdata, Backup). Use `surek start system`, `surek stop system`, etc.

## Backups

With a `backup` section in `surek.yml`, Surek backs up every stack on a schedule (02:00 server time by default) into the S3 bucket. Backups are incremental and deduplicated, so a nightly run uploads only what changed, and they are encrypted with `backup.password`. Each stack is backed up and restored on its own.

**Keep the password somewhere other than the server.** Without it the backups cannot be read by anyone, including you.

### Strategies

Copying the files of a running database gives a backup that may not start. So each named volume gets a strategy that says how to capture it safely:

| Strategy | What happens | Use for |
|----------|--------------|---------|
| `live` | Files are copied while the services keep running | Uploads, media, config: files that are written once and not modified in place |
| `offline` | Services using the volume are stopped, the files are copied, the services are started again | Embedded databases (SQLite and similar) and anything else that is only consistent when stopped |
| `postgres` | `pg_dumpall` runs in the database container and its output is stored | PostgreSQL |
| `mysql` | `mysqldump --all-databases` runs in the container | MySQL |
| `mariadb` | `mariadb-dump --all-databases` runs in the container | MariaDB |
| `custom` | Your own dump and restore commands | Any other database |
| `skip` | Not backed up | Caches, anything that can be regenerated |

```yaml
backup:
  volumes:
    uploads: live
    app_state: offline
    redis_data: skip
    pgdata: postgres
    # Options, all optional for the database presets:
    other_db:
      strategy: postgres
      service: db        # needed only when several services mount the volume
      user: app          # database superuser; defaults to $POSTGRES_USER
```

When backups are configured, every named volume must be listed: `surek deploy` refuses a stack with an unassigned volume and suggests a strategy for it. A stack with nothing worth keeping can say `backup: false`. Without a `backup` section in `surek.yml` none of this is enforced.

The database presets take credentials from the environment the container already has (`POSTGRES_USER`, `MYSQL_ROOT_PASSWORD`, `MARIADB_ROOT_PASSWORD`). If the stack is stopped when a backup runs, a database volume is copied as files instead, which is safe because nothing is writing to it.

`offline` causes a short downtime every night for the services using the volume: as long as copying the changed files takes, usually seconds.

### Custom dumps

`custom` covers anything that can write a dump to stdout and load one from stdin. Commands run inside the service's container, without a shell unless you start one:

```yaml
backup:
  volumes:
    mongo_data:
      strategy: custom
      service: mongo
      dump: [sh, -c, 'mongodump --archive -u root -p "$MONGO_INITDB_ROOT_PASSWORD"']
      restore: [sh, -c, 'mongorestore --archive --drop -u root -p "$MONGO_INITDB_ROOT_PASSWORD"']
      ready: [mongosh, --quiet, --eval, 'db.runCommand({ping: 1})']   # optional
```

A dump that exits non-zero is discarded and the backup is marked failed. On restore the volume is emptied, the service is started on its own, `ready` is polled until it succeeds (the container's healthcheck is used if there is no `ready`), and the dump is piped into `restore`.

Write container variables as `$VAR`, without braces: `${VAR}` in a stack config is expanded by Surek from the environment of the machine running it.

### Hooks

Commands to run in a stack's containers around a backup or after a restore:

```yaml
backup:
  hooks:
    before_backup:
      - service: app
        command: [app-cli, maintenance, "on"]
    after_backup:          # runs even if the backup failed
      - service: app
        command: [app-cli, maintenance, "off"]
    after_restore:
      - service: app
        command: [app-cli, reindex]
        timeout: 1800      # seconds, default 600
        user: www-data     # optional
```

If a `before_backup` hook fails, the stack is not backed up in that run.

### Restoring

```bash
surek backup list my-app                     # what is there
surek backup restore my-app                  # latest successful backup
surek backup restore my-app --at 2026-12-14  # last backup taken up to that day
surek backup restore my-app --at 20261214T020003Z --volume uploads
```

A restore stops the stack, replaces the data of its backed-up volumes, starts the stack and runs the `after_restore` hooks. It works in place: only files that differ from the backup are rewritten, so it is fast and needs no spare disk space, but **the current data is gone afterwards**. If you may want it back, run `surek backup run my-app` first. Volumes marked `skip` are left alone.

If a restore fails, the stack is left stopped so that nothing runs on half-restored data; a database volume whose dump could not be loaded is put back the way it was.

To look at a backup without touching the stack, use `surek backup export my-app --to ./somewhere`. It writes the files of each volume, the raw database dumps and the stack's config as they were at backup time.

### Recovering on a new machine

The repository in the bucket is self-contained. On a fresh server: install Surek, restore `surek.yml` (with the same `backup` section) and your `stacks/` directory, run `surek start system`, then for each stack `surek deploy <stack>` followed by `surek backup restore <stack>`.

### What else to know

- Each stack keeps its 3 most recent backups, plus one per day for 7 days, one per week for 8 weeks and one per month for 24 months (`backup.retention`). Space is reclaimed weekly, and the repository is verified weekly; `surek backup check` does that on demand.
- `surek status` shows each stack's last backup, in red if it failed. For anything unattended, set `notify.on_failure` (works with [ntfy](https://ntfy.sh) and anything else that accepts a POST) and `notify.heartbeat` (for a dead man's switch such as healthchecks.io, which also catches the case where backups stop running at all).
- The repository lives under `surek-repository/` in the bucket and is a standard [restic](https://restic.net) repository. It can be read with plain `restic` and the backup password, without Surek.
- The first backup uploads everything and can take long; an `offline` volume keeps its services stopped for that long once.
- A database dump is stored whole whenever rows were changed all over the table, so heavily updated databases grow the repository more than append-mostly ones.

## Template Variables

Use these in stack configs (e.g. in `public.domain`, `public.auth`, `env`) or `docker-compose.yml`:

| Variable | Description |
|----------|-------------|
| `<root>` | Root domain from surek.yml |
| `<default_auth>` | Default auth (user:password) |
| `<default_user>` | Username from default_auth |
| `<default_password>` | Password from default_auth |
| `<backup_password>` | Backup encryption password |
| `<backup_s3_endpoint>` | S3 endpoint URL |
| `<backup_s3_bucket>` | S3 bucket name |
| `<backup_s3_access_key>` | S3 access key |
| `<backup_s3_secret_key>` | S3 secret key |

## Directory Structure

```
project/
├── surek.yml              # Main configuration
├── stacks/                # User-defined stacks
│   └── my-app/
│       ├── surek.stack.yml
│       └── docker-compose.yml
└── surek-data/            # Generated (add to .gitignore)
    ├── projects/          # Deployed stack files
    ├── volumes/           # Data of every named volume: volumes/<stack>/<volume>
    └── backup/            # Backup plans, last-run state, local cache
```

## Writing Compose Files

When writing Docker Compose files for Surek:

1. **Use named volumes**: Surek stores every named volume under `surek-data/volumes/<stack>/<volume>` and backs it up according to the strategy you give it. Bind mounts written directly in the compose file, and volumes with their own driver or options, still work but are not backed up.

2. **Unique service names**: since all stacks share same network, each of services in your `docker-compose.yml` have to have unique name. For example, if you have two separate web apps both of which use Postgres, and you want to use separate Postgres instance for each, you have to give each of them unique name, they can't both be `postgres`. You can name them something like `postgres-foo` and `postgres-bar`.

3. **No port exposure needed**: Caddy will route incoming traffic directly through shared network, so there is no need to expose ports from container (though doing that won't brake anything either).

## Examples

See the [example-stacks](example-stacks/) folder for sample configurations.

## LLM Integration

For AI assistants, run `surek --help-llm` to get complete documentation.

## Upgrading from v2

Surek v3 replaces the backup system, and that is the one breaking change. `surek.yml` keeps its `backup` keys, except that `password` is now required. Before deploying with v3:

1. Give every named volume of every stack a strategy (`surek backup plan` lists what is missing). `backup.exclude_volumes` is still read and means `skip`.
2. Run `surek start system` to replace the backup container, then `surek deploy <stack>` for each stack.

Volumes that were listed in `exclude_volumes` used to stay in Docker's own storage. On the first deploy with v3 their data is moved to `surek-data/volumes/<stack>/<volume>` and the Docker volume is removed; make sure the disk holding `surek-data` has room for them.

Archives written by v2 stay in the bucket untouched. `surek backup list --legacy` lists them and `surek backup restore --legacy` restores from one. Nothing deletes them any more, so remove them once the new backups cover the period you care about.

Source code for v1 can be found in the `v1` branch.

## Development

```bash
# Install dependencies
uv sync

# Run from source
uv run surek

# Install local copy as a tool
uv tool install -e .

# Type checking
uv run mypy src/surek

# Linting
uv run ruff check src/surek

# Unit tests
uv run pytest

# Integration tests: real backups and restores against a throwaway Docker daemon
# (Docker-in-Docker, so nothing on your machine is touched)
tests/integration/run.sh
```

### Publishing to PyPI

```bash
uv build
uv publish
```