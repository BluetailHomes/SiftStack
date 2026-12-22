"""Shared brain loader for the ops server.

ONE source of truth for "load 75's brain text". Both the Flask app
(``app.brain()``) and the QA scan job (``qa_jobs._brain()``) delegate here so
they can never diverge again.

History / why this module exists
--------------------------------
The brain used to be loaded in two places with two different rules:

  * ``app.brain()`` preferred base64 in ``OPS_BRAIN_B64`` (decoded in memory,
    no file written), falling back to a disk file at ``OPS_BRAIN_PATH``.
  * ``qa_jobs._brain()`` read ONLY ``OPS_BRAIN_PATH``.

The deploy delivers the brain exclusively as ``OPS_BRAIN_B64`` (a Fly secret)
and never writes a file, so ``OPS_BRAIN_PATH`` is unset at runtime. Result:
``/health`` and ``/chat`` saw the brain, but ``qa_scan_job`` saw "" every run
and posted nothing ("brain not loaded"). Unifying both callers onto this loader
fixes that class of bug permanently.

Delivery order (unchanged from the old ``app.brain()``):
  1. ``OPS_BRAIN_B64`` — base64, decoded in memory, normalized, cached.
  2. ``OPS_BRAIN_PATH`` — disk file, read + normalized + cached.
  3. "" if neither is set / the file is missing.

Base64 that fails to decode is fail-closed to "" (logged once per value via the
cache key), never raised, so a bad secret can never crash a request or a job.
"""
from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path

from logging_config import get_logger, log_event

LOG = get_logger("ops.brain")

# Module-level cache, keyed by source identity ("b64:<sha>" or the path string),
# so a brain value is decoded/read at most once per process. ``app`` re-exports
# this exact object as ``app._BRAIN_CACHE`` so existing tests that clear the
# cache keep working.
_BRAIN_CACHE: dict[str, str] = {}


def _normalize_brain(text: str) -> str:
    """Match ``Path.read_text`` universal-newline behavior so the sha256 is
    stable no matter whether the brain arrives via file or base64 env
    (CRLF -> LF)."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def load_brain() -> str:
    """Return 75's brain text, or "" if no brain source is configured.

    Preferred delivery: base64 in ``OPS_BRAIN_B64`` (staged as a Fly secret at
    deploy). Keeps 75's private brain out of the public repo and the image, and
    never writes a brain file to disk. Falls back to ``OPS_BRAIN_PATH``.
    """
    b64 = os.environ.get("OPS_BRAIN_B64", "")
    if b64:
        key = "b64:" + hashlib.sha256(b64.encode("utf-8")).hexdigest()[:16]
        if key not in _BRAIN_CACHE:
            try:
                raw = base64.b64decode(b64, validate=True)
                _BRAIN_CACHE[key] = _normalize_brain(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                log_event(LOG, "brain_b64_decode_failed")
                _BRAIN_CACHE[key] = ""
        return _BRAIN_CACHE[key]
    path = os.environ.get("OPS_BRAIN_PATH", "")
    if path and path not in _BRAIN_CACHE:
        p = Path(path)
        _BRAIN_CACHE[path] = (
            _normalize_brain(p.read_text(encoding="utf-8")) if p.exists() else ""
        )
    return _BRAIN_CACHE.get(path, "")


def brain_sha256() -> str:
    """First 12 hex chars of the loaded brain's sha256, or "" if no brain."""
    text = load_brain()
    if not text:
        return ""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
