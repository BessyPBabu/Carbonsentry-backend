from urllib.parse import urlparse

import pytest
from django.conf import settings
from django.db import connection

LOCAL_HOSTS = {"", "localhost", "127.0.0.1", "::1"}


def host_of(url):
    return (urlparse(url).hostname or "").lower()


def test_celery_broker_and_result_backend_are_in_memory():
    assert settings.CELERY_BROKER_URL == "memory://"
    assert settings.CELERY_RESULT_BACKEND == "cache+memory://"
    assert host_of(settings.CELERY_BROKER_URL) in LOCAL_HOSTS
    assert host_of(settings.CELERY_RESULT_BACKEND) in LOCAL_HOSTS


def test_celery_app_uses_the_in_memory_broker_and_runs_eagerly():
    from carbonsentry.celery import app

    assert app.conf.broker_url == "memory://"
    assert app.conf.result_backend == "cache+memory://"
    assert app.conf.task_always_eager is True
    assert app.conf.task_eager_propagates is True


def test_email_backend_is_local_memory():
    assert settings.EMAIL_BACKEND == "django.core.mail.backends.locmem.EmailBackend"


def test_database_is_local_sqlite_memory():
    database = settings.DATABASES["default"]
    assert database["ENGINE"] == "django.db.backends.sqlite3"
    assert "memory" in database["NAME"]
    assert not database.get("HOST")
    assert connection.vendor == "sqlite"


def test_cache_and_channel_layers_are_in_process():
    assert settings.CACHES["default"]["BACKEND"] == "django.core.cache.backends.locmem.LocMemCache"
    assert settings.CHANNEL_LAYERS["default"]["BACKEND"] == "channels.layers.InMemoryChannelLayer"
    assert settings.REDIS_URL == ""


@pytest.mark.real_llm_builder
def test_gemini_key_is_cleared_and_unmocked_client_fails_fast():
    from ai_validation.services import langchain_client

    assert not settings.GEMINI_API_KEY
    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        langchain_client._build_llm("gemini-2.5-flash")


def test_no_setting_points_at_an_external_host():
    urls = [settings.CELERY_BROKER_URL, settings.CELERY_RESULT_BACKEND]
    assert all(host_of(url) in LOCAL_HOSTS for url in urls)
    assert settings.DATABASES["default"].get("HOST", "") in LOCAL_HOSTS
