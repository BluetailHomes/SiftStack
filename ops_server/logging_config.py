"""Structured JSON logging for the Fly ops server.

One JSON object per line to stdout -> Fly log drains / `flyctl logs`. Secrets
are never logged (the deploy workflow sets them with `fly secrets set` via
stdin and no `set -x`; this module logs only event names and non-sensitive
fields). CEO-1218-HOLIDAYOPS wants production evidence: every scheduled run,
every Q:/A: answer and every Chat turn emits a structured line with a run id.
"""
from __future__ import annotations

import json
import logging
import sys
import time
import uuid as _uuid


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(record.created)),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        extra = getattr(record, "fields", None)
        if isinstance(extra, dict):
            payload.update(extra)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def get_logger(name: str = "ops") -> logging.Logger:
    log = logging.getLogger(name)
    if not log.handlers:
        h = logging.StreamHandler(sys.stdout)
        h.setFormatter(JsonFormatter())
        log.addHandler(h)
        log.setLevel(logging.INFO)
        log.propagate = False
    return log


def new_run_id() -> str:
    return _uuid.uuid4().hex[:12]


def log_event(log: logging.Logger, event: str, **fields) -> None:
    """Emit one structured line. Never pass raw secrets as fields."""
    log.info(event, extra={"fields": {"event": event, **fields}})
