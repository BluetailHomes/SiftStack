"""Checkpointed inbound read (CEO-1216-IDEMP): nothing skipped overnight, after an error, or after a killed run."""
import datetime as dt
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import sms_auto_responder as r  # noqa: E402

F = "%Y-%m-%d %H:%M:%S"
NOW = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
ago = lambda m: (NOW - dt.timedelta(minutes=m)).strftime(F)  # noqa: E731


def feed(n=900, texts=()):
    ev = [{"timestamp": ago(i), "event_type": "property.updated"} for i in range(n)]
    ev += [{"timestamp": ago(m), "event_type": "owner.sms.received", "payload": {"sms": {"message": t}}} for m, t in texts]
    return sorted(ev, key=lambda e: e["timestamp"], reverse=True)


class DS(r.DataSift):
    def __init__(self, events, fail=()):
        super().__init__("k"); self.events, self.fail, self.calls = events, set(fail), 0

    def get(self, path, **p):
        self.calls += 1
        if self.calls in self.fail:
            return {}
        i = int(p.get("cursor") or 0); n = i + p["limit"]
        return {"results": self.events[i:n], "next_cursor": str(n) if n < len(self.events) else None}


def said(ev):
    return [e["payload"]["sms"]["message"] for e in ev]


def test_overnight_stop_is_read_by_the_first_morning_run():
    ds = DS(feed(texts=[(400, "STOP")]))
    assert said(ds.feed(NOW - dt.timedelta(minutes=180))) == []   # today's behaviour: missed
    ev, c, problem = ds.feed_resumable({"read_to": ago(484)}, NOW, NOW - dt.timedelta(minutes=180))
    assert (said(ev), problem, c) == (["STOP"], "", {"read_to": NOW.strftime(F), "todo": []})


def test_error_midway_resumes_at_that_page():
    ds = DS(feed(texts=[(400, "STOP")]), fail=[3])
    ev, c, problem = ds.feed_resumable({"read_to": ago(484)}, NOW, NOW)
    assert said(ev) == [] and "error" in problem and c["todo"] == [{"cursor": "200", "until": ago(494)}]
    ev, c, problem = ds.feed_resumable(c, NOW, NOW)
    assert said(ev) == ["STOP"] and not problem and c["todo"] == []


def test_error_on_the_first_page_keeps_the_whole_stretch():
    ds = DS(feed(texts=[(5, "STOP")]), fail=[1])
    _, c, problem = ds.feed_resumable({"read_to": ago(30)}, NOW, NOW)
    assert problem and c["todo"] == [{"cursor": None, "until": ago(40)}]
    assert said(ds.feed_resumable(c, NOW, NOW)[0]).count("STOP") >= 1


def test_backlog_longer_than_one_budget_finishes_over_several_runs(monkeypatch):
    ds = DS(feed(n=3000, texts=[(2900, "STOP")])); c, got, runs = {"read_to": ago(2950)}, [], 0
    clock = iter(range(10 ** 6)); monkeypatch.setattr(r.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(r.DataSift, "FEED_BUDGET_S", 8)
    while True:
        ev, c, problem = ds.feed_resumable(c, NOW, NOW); got += said(ev); runs += 1
        if not problem: break
        assert runs < 20
    assert got == ["STOP"] and runs > 2 and c["todo"] == []


def test_missing_or_broken_checkpoint_falls_back(tmp_path):
    p = tmp_path / "c.json"; assert r.load_checkpoint(p) == {}
    p.write_text("{bro"); assert r.load_checkpoint(p) == {}
    ev, _, _ = DS(feed(texts=[(100, "hi"), (400, "old")])).feed_resumable({}, NOW, NOW - dt.timedelta(minutes=180))
    assert said(ev) == ["hi"]


def _main(monkeypatch, tmp_path, ds, handle, *extra):
    monkeypatch.setenv("REISIFT_API_KEY", "k"); monkeypatch.setenv("ANTHROPIC_API_KEY", "k"); monkeypatch.setenv("OUR_LINES", "5550000000")
    monkeypatch.setattr(r, "DataSift", lambda k: ds); monkeypatch.setattr(r, "handle", handle); monkeypatch.setattr(r, "OUT_DIR", tmp_path / "o")
    monkeypatch.setattr(r, "slack", lambda *a, **k: None); monkeypatch.setattr(r, "manual_send_exits", lambda *a: [])
    monkeypatch.setattr(r, "log_line", lambda x: "x"); monkeypatch.setattr(r, "load_rules", lambda: "")
    monkeypatch.setattr(sys, "argv", ["x", "--since-minutes", "180", "--checkpoint", str(tmp_path / "c.json"), *extra])
    return r.main()


def test_failed_text_is_retried_and_the_run_is_not_green(monkeypatch, tmp_path):
    ds = DS(feed(texts=[(50, "STOP")])); tries = []
    def flaky(*a):
        tries.append(1)
        if len(tries) == 1: raise RuntimeError("429")
        return {"ts": "t", "action": "draft"}
    (tmp_path / "c.json").write_text(json.dumps({"read_to": ago(60), "todo": []}))
    assert _main(monkeypatch, tmp_path, ds, flaky) == 4
    assert json.loads((tmp_path / "c.json").read_text())["todo"]
    assert _main(monkeypatch, tmp_path, ds, flaky) == 0 and len(tries) == 2
    assert json.loads((tmp_path / "c.json").read_text())["todo"] == []
    assert _main(monkeypatch, tmp_path, ds, flaky) == 0 and len(tries) == 2   # not handled twice


def test_killed_run_and_dry_run_leave_the_checkpoint_alone(monkeypatch, tmp_path):
    before = json.dumps({"read_to": ago(60), "todo": []}); (tmp_path / "c.json").write_text(before)
    def die(*a): raise KeyboardInterrupt
    try: _main(monkeypatch, tmp_path, DS(feed(texts=[(50, "STOP")])), die)
    except KeyboardInterrupt: pass
    assert (tmp_path / "c.json").read_text() == before
    _main(monkeypatch, tmp_path, DS(feed(texts=[(50, "STOP")])), lambda *a: {"ts": "t", "action": "draft"}, "--dry-run")
    assert (tmp_path / "c.json").read_text() == before
