# Orbit

Orbit is a self-hosted AI chat application with a React frontend, a FastAPI API
and a separate Runtime worker. PostgreSQL stores conversations, execution events
and LangGraph checkpoints. The API accepts chat requests; the worker runs them.

## Versioning

See the [changelog](./CHANGELOG.md) for the current target and historical
baseline, and the [release guide](./docs/versioning.md) for version checks
and the manual release process.

See [AGENTS.md](./AGENTS.md) for repository conventions and local checks.

## Quick Start

### Requirements

- Python 3.11 for the chat worker and CI (the base API supports Python 3.10+)
- Node.js 22 and npm to match CI
- PostgreSQL 17 with a dedicated database and permission to create schemas
- macOS or Linux for the local startup scripts

### Install

Clone the repository, enter the project root, and run:

```bash
PYTHON_BIN=python3.11 ./scripts/install-env.sh
Orbit/bin/python -m pip install -e './backend[runtime]'
```

The installer sets up both environments. The second command adds the worker dependencies:

- Backend dependencies in a Python virtual environment at `./Orbit`
- Frontend dependencies with npm in `./frontend`

### First-time database setup

Create an empty PostgreSQL database. Use [the backend example](./backend/.env.example)
as a template for `backend/.env` without overwriting an existing configuration.
Set `ORBIT_DATABASE_URL` to your `postgresql+asyncpg://` URL and configure distinct,
private `ORBIT_AUTH_SECRET_KEY` and `ORBIT_ENCRYPTION_SECRET_KEY` values. Keep these
stable across API and worker restarts. Exported environment variables take precedence.

Confirm the target database before running these **write operations**. For upgrades,
drain active jobs and back up the database first. Run once per database from the repository root:

```bash
(cd backend && ../Orbit/bin/python -m alembic upgrade head)
bash scripts/start-runtime-worker.sh --setup-checkpoints
```

### Run locally

```bash
Orbit/bin/python scripts/start-dev.py --check
Orbit/bin/python scripts/start-dev.py --run
```

The check does not claim tasks. `--run` starts the API, frontend and worker without
creating a database or running migrations. It consumes queued jobs and can incur
model charges. Open [Orbit](http://127.0.0.1:5173/), sign in or register, then add
a model provider in Settings. Vite proxies `/api` to the API on port 8000.
Set `ORBIT_FRONTEND_PORT` and `ORBIT_BACKEND_PORT` in your shell before both commands
to change ports. Stop the stack with Ctrl+C after active jobs finish.

For separate services, upgrades and maintenance, see the
[deployment guide](./backend/README.md#runtime-chat-deployment).

### Common Options

Install and build the frontend:

```bash
./scripts/install-env.sh --build-frontend
```

The optional installer flag below creates the configured database if needed and
runs Alembic migrations. Verify the target first. It does not install the Runtime
extra or initialize checkpoints:

```bash
./scripts/install-env.sh --migrate
```

Install only one side of the project:

```bash
./scripts/install-env.sh --backend-only
./scripts/install-env.sh --frontend-only
```

Use a custom virtual environment path:

```bash
./scripts/install-env.sh --venv /path/to/orbit-venv
```

The default `./Orbit` virtual environment is recommended because the existing backend start script expects it there.
