#!/usr/bin/env bash
# Backend tests run on the host, not in a container: the backend image
# does not contain tests/. This entry point only delegates to the host
# runner in backend/. It must never run `docker compose down -v` (or any
# other Docker command) against the default Compose project, which would
# delete the live PostgreSQL/Redis volumes.
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$script_dir/../backend"
exec bash ./scripts/test.sh "$@"
