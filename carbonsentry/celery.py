import os
from celery import Celery

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'carbonsentry.settings')

app = Celery('carbonsentry')
app.config_from_object('django.conf:settings', namespace='CELERY')
app.autodiscover_tasks()

from ai_validation import worker_metrics  # noqa: E402,F401
