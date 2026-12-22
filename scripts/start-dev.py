"""Check or run the local Orbit API, frontend and chat worker together."""

import argparse
import asyncio
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess


ROOT = Path(__file__).resolve().parents[1]
WORKER = ["bash", "scripts/start-runtime-worker.sh"]


async def run(env: dict[str, str]) -> None:
    processes = []
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for event in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(event, stopped.set)
    try:
        for command in (["bash", "scripts/start-backend.sh"], ["bash", "scripts/start-frontend.sh"],
                        [*WORKER, "--run"]):
            if stopped.is_set():
                return
            processes.append(await asyncio.create_subprocess_exec(
                *command, cwd=ROOT, env=env, start_new_session=True,
            ))
        waits = [asyncio.create_task(process.wait()) for process in processes]
        await asyncio.wait([*waits, asyncio.create_task(stopped.wait())], return_when=asyncio.FIRST_COMPLETED)
        if not stopped.is_set():
            raise SystemExit("An Orbit service exited. Stopping the local stack.")
    finally:
        for event in (signal.SIGTERM, signal.SIGKILL):
            for process in processes:
                try:
                    os.killpg(process.pid, event)
                except ProcessLookupError:
                    pass
            if not processes:
                break
            _, pending = await asyncio.wait([asyncio.create_task(process.wait()) for process in processes], timeout=5)
            if not pending:
                break


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Only check prerequisites (default)")
    mode.add_argument("--run", action="store_true", help="Start all three services and consume chat tasks")
    args = parser.parse_args()
    if not shutil.which("npm") or not (ROOT / "frontend/node_modules/.bin/vite").is_file():
        parser.error("Install Node.js and run npm ci in frontend first.")
    env = dict(os.environ, ORBIT_BACKEND_CREATE_DATABASE="false", ORBIT_BACKEND_MIGRATE="false",
               ORBIT_AUTO_MIGRATE_ON_STARTUP="false", ORBIT_BACKEND_RELOAD="false",
               ORBIT_FRONTEND_HOST="127.0.0.1", ORBIT_BACKEND_HOST="127.0.0.1",
               VITE_API_BASE_URL="/api/v1", ORBIT_DEV_STRICT_PORT="true")
    ports = set()
    for key, default in (("ORBIT_BACKEND_PORT", "8000"), ("ORBIT_FRONTEND_PORT", "5173")):
        value = env.setdefault(key, default)
        if not value.isdecimal() or not 1 <= int(value) <= 65535 or int(value) in ports:
            parser.error(f"Invalid or duplicate port: {key}")
        ports.add(int(value))
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", int(value)))
            except OSError as error:
                parser.error(f"{key} unavailable: {error}")
    subprocess.run([*WORKER, "--check"], cwd=ROOT, env=env, check=True)
    if args.run:
        asyncio.run(run(env))


if __name__ == "__main__":
    main()