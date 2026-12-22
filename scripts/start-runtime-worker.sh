#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${ROOT_DIR}/Orbit/bin/python"
cd "${ROOT_DIR}/backend"

if [[ ! -x "${PYTHON}" ]] || ! "${PYTHON}" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
  echo 'Runtime requires Python 3.11+ in Orbit/.' >&2
  exit 1
fi
if ! "${PYTHON}" -c 'import langgraph.graph, langgraph.checkpoint.postgres.aio, psycopg'; then
  echo 'Install the backend runtime extra before starting a worker.' >&2
  exit 1
fi

if [[ $# -eq 0 ]]; then
  set -- --check
fi
exec "${PYTHON}" -m app.services.runtime_dispatch "$@"