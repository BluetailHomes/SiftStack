"""Minimal DataSift (REISift) Open API client for the Fly ops server.

Vendored from the proven `src/pm_text_sender.py:Sift` pattern (adaptive 429
pacing) so the Fly image stays self-contained and does not need the whole
`src/` tree. Read-only by default; the only write is `add_note`, and the ops
server never calls it against a seller record until the Saturday demo
(CEO-1218-SATSETUP). Notes-only at launch (e8 R-Chat-write): this client
exposes NO status/stage/task/tag/phone mutation at all.

Auth: REISIFT_API_KEY in the environment (reused GitHub repo secret, pushed to
Fly by the deploy workflow). Shared account rate limit (120/min, 5000/hr) is
shared with f5/98 jobs, so pacing is deliberately conservative.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://apiv2.reisift.io"


class SiftError(RuntimeError):
    """A DataSift API call failed after retries."""


class Sift:
    MIN_GAP, MAX_GAP = 0.7, 3.0  # 0.7s ~= 85 req/min, under the 120/min account cap

    def __init__(self, key: str | None = None):
        key = key or os.environ.get("REISIFT_API_KEY", "")
        if not key:
            raise SiftError("REISIFT_API_KEY missing")
        self.key = key
        self._last = 0.0
        self.gap = self.MIN_GAP

    def call(self, path: str, method: str = "GET", body: dict | None = None,
             override: str | None = None):
        wait = self.gap - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.time()
        data = json.dumps(body).encode() if body is not None else None
        h = {"authorization": "Api-Key " + self.key,
             "accept": "application/json",
             "user-agent": "SiftStack ops_server/1.0"}
        if data is not None:
            h["content-type"] = "application/json"
        if override:
            h["x-http-method-override"] = override
        req = urllib.request.Request(API + path, data=data, method=method, headers=h)
        for attempt in range(12):
            try:
                with urllib.request.urlopen(req, timeout=90) as r:
                    t = r.read().decode()
                    self.gap = max(self.MIN_GAP, self.gap * 0.95)
                    return json.loads(t) if t.strip().startswith(("{", "[")) else t
            except urllib.error.HTTPError as e:
                txt = e.read().decode(errors="replace")
                if e.code == 429 and attempt < 11:
                    self.gap = min(self.MAX_GAP, self.gap * 2)
                    m = re.search(r"available in (\d+)\s*second", txt, re.I)
                    hint = int(m.group(1)) + 1 if m else 0
                    time.sleep(min(max(hint, 3 * (attempt + 1)), 300))
                    self._last = time.time()
                    continue
                if e.code >= 500 and attempt < 3:
                    time.sleep(2 ** attempt)
                    continue
                raise SiftError(f"HTTP {e.code} {method} {path}: {txt[:300]}")
            except urllib.error.URLError as e:
                if attempt < 3:
                    time.sleep(2 ** attempt)
                    continue
                raise SiftError(f"URL error {method} {path}: {e}")
        raise SiftError("gave up " + path)

    # -------- reads --------
    def get_property(self, uuid: str) -> dict:
        return self.call(f"/api/internal/property/{uuid}/") or {}

    def messages(self, uuid: str, max_rows: int = 200) -> list[dict]:
        """A record's notes/messages, newest first. Each row has .id and .message."""
        out: list[dict] = []
        while len(out) < max_rows:
            r = self.call(
                f"/api/internal/property/{uuid}/message/?limit=100&offset={len(out)}") or {}
            rows = r.get("results") or r.get("data") or []
            out.extend(rows)
            if len(rows) < 100:
                break
        return out[:max_rows]

    @staticmethod
    def _task_property(t: dict) -> str:
        """The record uuid a task is attached to. The field is normally a flat
        uuid string but may arrive as a nested object."""
        a = t.get("assigned_to_property")
        if isinstance(a, dict):
            return a.get("uuid") or a.get("id") or ""
        return a or ""

    def tasks(self, uuid: str, max_rows: int = 100) -> list[dict]:
        """OPEN tasks for one record, newest-relevant first.

        The per-property sub-resource (`/property/{uuid}/task/`) 404s on this
        account, which is why open tasks silently came back empty. The working
        path is the account-level task list filtered to the record. `completed`
        is a TIMESTAMP (null == open), so we both ask the server for
        `completed=false` AND drop any row that still carries a completed value.
        We ALWAYS client-filter to this uuid as well, so that if the server ever
        ignores the `property` filter it cannot leak another record's tasks."""
        out: list[dict] = []
        off = 0
        while len(out) < max_rows:
            r = self.call(
                f"/api/internal/task/?limit=100&offset={off}"
                f"&completed=false&property={uuid}") or {}
            rows = r.get("results") or r.get("data") or (r if isinstance(r, list) else [])
            if not rows:
                break
            for t in rows:
                if self._task_property(t) == uuid and not t.get("completed"):
                    out.append(t)
            if len(rows) < 100:
                break
            off += 100
        return out[:max_rows]

    def account_logs(self, max_pages: int = 50):
        """Yield account-wide property-log events, newest first, following the
        feed's cursor (`next_cursor`/`next`). A FREE in-account read (not
        charge-bearing). Caller decides when to stop (high-water timestamp)."""
        path = "/api/internal/property/logs/?limit=100"
        for _ in range(max_pages):
            r = self.call(path) or {}
            rows = r.get("results") or []
            for e in rows:
                yield e
            cur, nxt = r.get("next_cursor"), r.get("next")
            if not rows or not (cur or nxt):
                return
            if cur:
                path = ("/api/internal/property/logs/?limit=100&cursor="
                        + urllib.parse.quote(str(cur)))
            else:
                path = nxt if str(nxt).startswith("/") else path
                if not str(nxt).startswith("/"):
                    return

    def search(self, must: dict, limit: int = 200) -> list[dict]:
        out, off = [], 0
        while True:
            r = self.call("/api/internal/property/", "POST",
                          {"limit": limit, "offset": off, "query": {"must": must}},
                          override="GET")
            rows = r.get("results") or r.get("data") or []
            out.extend(rows)
            off += limit
            if len(rows) < limit or off > 20000:
                return out

    # -------- the ONLY write (notes-only, e8 R-Chat-write) --------
    def add_note(self, uuid: str, text: str) -> dict:
        """Append a note to a property. The sole mutating call this client makes.
        Guardrail: the ops server must never call this against a seller record
        before the Saturday demo, and never for a seller-facing send."""
        return self.call(f"/api/internal/property/{uuid}/message/", "POST",
                         {"message": text})
