"""WSGI entry point for production servers (gunicorn).

Usage:
    gunicorn ta_organizerr.wsgi:app

The scheduler thread is started here on import so that under gunicorn it runs
exactly once per worker (we run a single worker by default — see Dockerfile).
"""
from __future__ import annotations

import os
import threading

from . import source_health
from .app import create_app
from .scheduler import scheduler_loop


app = create_app()


_scheduler_enabled = os.getenv("DISABLE_SCHEDULER", "false").lower() != "true"
if _scheduler_enabled:
    threading.Thread(target=scheduler_loop, daemon=True).start()

# The health worker always runs so a re-download started by hand advances.
# Its automatic sweeps and background decodes follow the scheduler switch.
source_health.start_worker(detect=_scheduler_enabled)
