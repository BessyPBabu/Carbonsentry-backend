import logging
import os
from pathlib import Path

from celery.signals import worker_process_shutdown, worker_ready
from prometheus_client import CollectorRegistry, multiprocess, start_http_server

logger = logging.getLogger(__name__)

MULTIPROC_ENV = "PROMETHEUS_MULTIPROC_DIR"
DEFAULT_PORT = 9808

_server_started = False


def multiproc_dir():
    return os.environ.get(MULTIPROC_ENV, "").strip() or None


def reset_multiprocess_dir(path=None):
    path = path or multiproc_dir()
    if path is None:
        return 0

    directory = Path(path)
    directory.mkdir(parents=True, exist_ok=True)
    removed = 0
    for entry in directory.glob("*.db"):
        try:
            entry.unlink()
            removed += 1
        except OSError:
            logger.warning("reset_multiprocess_dir: could not remove %s", entry, exc_info=True)
    return removed


@worker_process_shutdown.connect
def mark_child_dead(pid=None, **kwargs):
    if multiproc_dir() is None or pid is None:
        return
    try:
        multiprocess.mark_process_dead(pid)
    except Exception:
        logger.warning("mark_child_dead: failed for pid %s", pid, exc_info=True)


@worker_ready.connect
def serve_worker_metrics(**kwargs):
    global _server_started

    if multiproc_dir() is None or _server_started:
        return

    port = int(os.environ.get("CELERY_METRICS_PORT", DEFAULT_PORT))
    try:
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)
        start_http_server(port, addr="0.0.0.0", registry=registry)
        _server_started = True
        logger.info("serve_worker_metrics: serving worker metrics on port %s", port)
    except Exception:
        logger.exception("serve_worker_metrics: could not start metrics server on port %s", port)
