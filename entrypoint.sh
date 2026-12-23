#!/bin/bash
set -e

echo "Waiting for database..."
python - <<'PYEOF'
import os, time, psycopg2

def connect():
    # Hosted (Render) gives one DATABASE_URL; local Docker uses the DB_* variables
    if os.getenv("DATABASE_URL"):
        return psycopg2.connect(os.environ["DATABASE_URL"])
    return psycopg2.connect(
        dbname=os.getenv("DB_NAME"), user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD"), host=os.getenv("DB_HOST"),
        port=os.getenv("DB_PORT"),
    )

for _ in range(30):
    try:
        connect().close()
        break
    except psycopg2.OperationalError:
        time.sleep(1)
else:
    raise SystemExit("Database not reachable")
PYEOF

if [ "$1" = "web" ]; then
    python manage.py migrate --noinput
    python manage.py collectstatic --noinput
    # Render passes the port in $PORT; local Docker uses 8000
    exec daphne -b 0.0.0.0 -p "${PORT:-8000}" --access-log /dev/null carbonsentry.asgi:application
elif [ "$1" = "celery" ]; then
    python -c "from ai_validation.worker_metrics import reset_multiprocess_dir; reset_multiprocess_dir()"
    if [ "${CELERY_EMBED_BEAT:-False}" = "True" ]; then
        # One worker that also runs the beat schedule (saves a paid Render service)
        exec celery -A carbonsentry worker -B -l info --concurrency="${CELERY_CONCURRENCY:-2}"
    fi
    exec celery -A carbonsentry worker -l info --concurrency="${CELERY_CONCURRENCY:-2}"
elif [ "$1" = "beat" ]; then
    exec celery -A carbonsentry beat -l info
else
    exec "$@"
fi
