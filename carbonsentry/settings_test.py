from carbonsentry.settings import *   # inherit everything from main settings

# Use SQLite instead of Postgres — no server needed, runs in RAM
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": ":memory:",   # wiped after every test run
    }
}

# No real emails sent — mail.outbox captures them instead
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"

# MD5 is weak but ~100x faster than bcrypt — fine for tests
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

# No Redis needed
CHANNEL_LAYERS = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}
CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}

# Celery never leaves the process: in-memory broker/result backend, tasks run eagerly
CELERY_BROKER_URL = "memory://"
CELERY_RESULT_BACKEND = "cache+memory://"
CELERY_TASK_ALWAYS_EAGER = True
CELERY_TASK_EAGER_PROPAGATES = True
CELERY_BROKER_USE_SSL = None
CELERY_REDIS_BACKEND_USE_SSL = None
CELERY_BROKER_TRANSPORT_OPTIONS = {}
CELERY_RESULT_BACKEND_TRANSPORT_OPTIONS = {}
REDIS_URL = ""

# An unmocked Gemini call must fail fast instead of reaching the real API
GEMINI_API_KEY = ""
os.environ.pop("GOOGLE_API_KEY", None)
os.environ.pop("GEMINI_API_KEY", None)


GRAFANA_URL    = ""

# Tests never touch R2, and need no collectstatic manifest
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}

# Tests never need the metrics token
METRICS_TOKEN = ""
