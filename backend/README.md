# Orbit Backend

MVP backend for user, LLM configuration, conversation, and message storage.

## Runtime chat deployment

Run the API and chat worker as separate processes against the same PostgreSQL database, with the same application secrets and access to the same uploaded files. Use Python 3.11+ for the worker. The base install alone does not include LangGraph. From the repository root on macOS/Linux:

```bash
Orbit/bin/python -m pip install -e './backend[runtime]'
bash scripts/start-runtime-worker.sh --check
```

The script defaults to `--check`. It checks dependencies, Alembic head, selected Runtime tables and the checkpoint schema version without claiming work. This does not test write permissions, provider credentials or model availability. The direct module command `python -m app.services.runtime_dispatch` from `backend/` still starts consumption.

For a new installation or upgrade, confirm the target database and backups **before** these write operations. Run them once per database, not per replica:

```bash
(cd backend && ../Orbit/bin/python -m alembic upgrade head)
bash scripts/start-runtime-worker.sh --setup-checkpoints
bash scripts/start-runtime-worker.sh --check
```

The setup command initializes or upgrades `orbit_langgraph` using the installed saver. Do not downgrade a newer checkpoint schema. Start the API and worker in separate terminals or supervised services:

```bash
ORBIT_BACKEND_CREATE_DATABASE=false ORBIT_BACKEND_MIGRATE=false ORBIT_AUTO_MIGRATE_ON_STARTUP=false ORBIT_BACKEND_RELOAD=false bash scripts/start-backend.sh
```

```bash
bash scripts/start-runtime-worker.sh --run
```

`--run` consumes queued tasks and can incur provider charges. Without a worker, accepted jobs stay pending. Disable reverse proxy buffering for SSE and set the read timeout above the 15-second heartbeat (e.g. 60 seconds). Allow at least the model timeout (120 seconds) for draining. Stop new submissions and wait for active jobs to finish before stopping the worker with Ctrl+C or SIGTERM. After an abrupt stop, another worker can claim an expired lease; unresolved calls become unknown, not automatic retries.

### Local stack (macOS/Linux)

After installing frontend dependencies and preparing the database as above, run from the repository root:

```bash
Orbit/bin/python scripts/start-dev.py --check
Orbit/bin/python scripts/start-dev.py --run
```

The default is check only. The local stack binds to loopback, disables database creation, automatic migrations and API reload, and starts the API, Vite and a **task-consuming worker**. Confirm the database and queued work first. Override `ORBIT_BACKEND_PORT` (8000) and `ORBIT_FRONTEND_PORT` (5173) for both commands if needed. Vite proxies `/api` to that backend. Ctrl+C or a service exit stops the stack. Drain jobs first. Keep production processes separately supervised.

### Expired chat data

Set `USER_ID` to the intended account UUID. Confirm the database and backups, then preview before deleting:

```bash
bash scripts/start-runtime-worker.sh --preview-prune "$USER_ID"
bash scripts/start-runtime-worker.sh --prune "$USER_ID"
```

Each invocation considers up to 100 ordinary chat turns closed at least seven days ago. Apply skips locked turns; repeat preview after each batch. The preview is a count, not a reservation. Apply permanently removes events, root checkpoint references and LangGraph thread data in one transaction. The database role needs delete permissions in both schemas. Messages, snapshots and receipts remain. Neither command consumes tasks; no automatic schedule is installed.

### Manual DeepSeek check

Use a dedicated test account and a database without unrelated queued work. Configure DeepSeek in the app, select an available model, and send a prompt requesting several paragraphs. Confirm that text appears before completion, reload mid-answer and check for repeated text. Verify that the final answer survives another reload. In a second request, stop after the first paragraph and confirm that the prefix remains without late additions. Check that private reasoning is absent from public events. Real requests may be billed; never paste credentials or authenticated requests into tickets.

## Local environment

Use the repository-root virtual environment:

```powershell
..\Orbit\Scripts\Activate.ps1
```

Useful checks from `backend/`:

```powershell
..\Orbit\Scripts\python310.exe -B -c "from app.main import app; print(app.title)"
..\Orbit\Scripts\alembic.exe upgrade head --sql
```

