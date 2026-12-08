#!/bin/sh
# Container entrypoint. Runs database migrations before starting the requested process,
# so a fresh `docker compose up` has a working schema. Only the web container migrates;
# workers wait for it to finish (see `depends_on` in docker-compose.yml).
set -e

if [ "$1" = "uvicorn" ]; then
  echo "Applying database migrations..."
  alembic upgrade head
fi

exec "$@"
