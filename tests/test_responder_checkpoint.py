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
    assert said(ev) == [] and "error" in problem and c["todo"] == [{"cursor": "200", "until": ago(544)}]
    ev, c, problem = ds.feed_resumable(c, NOW, NOW)
    assert said(ev) == ["STOP"] and not problem and c["todo"] == []


def test_error_on_the_first_page_keeps_the_whole_stretch():
    ds = DS(feed(texts=[(5, "STOP")]), fail=[1])
    _, c, problem = ds.feed_resumable({"read_to": ago(30)}, NOW, NOW)
    assert problem and c["todo"] == [{"cursor": None, "until": ago(90)}]
    assert said(ds.feed_resumable(c, NOW, NOW)[0]).count("STOP") >= 1


def test_backlog_longer_than_one_budget_finishes_over_several_runs(monkeypatch):
    ds = DS(feed(n=3000, texts=[(2900, "STOP")])); c, got, runs = {"read_to": ago(2900)}, [], 0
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
    assert r.CHECKPOINT_FALLBACK_MIN == 1440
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


# --- f5 review of a64ce83 ---
import pytest  # noqa: E402


class Resp:
    def __init__(self, code, body=None): self.status_code, self._b, self.text = code, body or {}, ""
    def json(self): return self._b


def unmatched(text="STOP", m=400):
    return {"timestamp": ago(m), "event_type": "owner.sms.received", "resource": "ghost",
            "payload": {"sms": {"uuid": "abcdef12-0", "origin_number": "8165550101", "destination_number": "8165550102", "message": text}}}


def run_real(monkeypatch, tmp_path, ds, alerts, delivered=True):
    def fake_slack(text, needs_human=False):
        alerts.append(text); return delivered
    real_set = monkeypatch.setattr
    for k in ("REISIFT_API_KEY", "ANTHROPIC_API_KEY"): monkeypatch.setenv(k, "k")
    monkeypatch.setenv("OUR_LINES", "5550000000")
    real_set(r, "DataSift", lambda k: ds); real_set(r, "OUT_DIR", tmp_path / "o"); real_set(r, "slack", fake_slack)
    real_set(r, "manual_send_exits", lambda *a: []); real_set(r, "load_rules", lambda: "")
    real_set(sys, "argv", ["x", "--checkpoint", str(tmp_path / "c.json")])
    return r.main()


def test_1_overnight_unmatched_stop_is_flagged_once(monkeypatch, tmp_path):
    ds = DS([unmatched()]); ds.search = lambda *a, **k: []; alerts = []
    (tmp_path / "c.json").write_text(json.dumps({"read_to": ago(484)}))
    assert run_real(monkeypatch, tmp_path, ds, alerts, delivered=False) == 4   # nobody got it: retried
    assert run_real(monkeypatch, tmp_path, ds, alerts) == 0 and len(alerts) == 2
    assert run_real(monkeypatch, tmp_path, ds, alerts) == 0 and len(alerts) == 2
    saved = (tmp_path / "c.json").read_text()
    assert "8165550101" not in saved and "STOP" not in saved


def test_2_failed_search_is_retried_not_no_record(monkeypatch, tmp_path):
    ds = DS([unmatched()]); ds._req = lambda *a, **k: Resp(429); alerts = []
    with pytest.raises(RuntimeError): ds.search({})
    (tmp_path / "c.json").write_text(json.dumps({"read_to": ago(484)}))
    assert run_real(monkeypatch, tmp_path, ds, alerts) == 4 and alerts == []
    ds.search = lambda *a, **k: []
    assert run_real(monkeypatch, tmp_path, ds, alerts) == 0 and len(alerts) == 1


def test_2_failed_sent_log_and_drip_reads_raise():
    ds = r.DataSift("k"); ds.get = lambda *a, **k: {}
    with pytest.raises(RuntimeError): ds.sent_from_line("1", NOW, NOW)
    with pytest.raises(RuntimeError): ds.running_drips("p")
    assert "check by hand" in r.stop_drip_if_needed(ds, "p", {"category": "stop"}, True)


def test_3_failed_note_tells_a_human_and_raises(monkeypatch):
    said_, ds = [], r.DataSift("k"); monkeypatch.setattr(r.time, "sleep", lambda s: None)
    monkeypatch.setattr(r, "slack", lambda t, needs_human=False: said_.append(t) or True)
    ds.post_message = lambda *a: False; ds.messages = lambda u: []
    with pytest.raises(RuntimeError): r.post_note(ds, "p", "DNC: FAILED, mark it by hand")
    assert len(said_) == 1 and "mark it by hand" in said_[0]
    ds.post_message = lambda *a: True; r.post_note(ds, "p", "x"); assert len(said_) == 1


def test_4_rejected_marker_blocks_nothing_and_restarts():
    class Bad(DS):
        def get(self, path, **p): return {} if p.get("cursor") == "bad" else super().get(path, **p)
    ds = Bad(feed(texts=[(400, "STOP"), (700, "WRONG")]))
    c = {"read_to": ago(0), "todo": [{"cursor": "bad", "until": ago(720)}, {"cursor": "300", "until": ago(450)}]}
    ev, c, problem = ds.feed_resumable(c, NOW, NOW)
    assert said(ev) == ["STOP"] and problem and c["todo"] == [{"cursor": "bad", "until": ago(720), "fails": 1}]
    got = []
    for _ in range(3): ev, c, problem = ds.feed_resumable(c, NOW, NOW); got += said(ev)
    assert "WRONG" in got and not problem and c["todo"] == []


def test_6_text_that_always_fails_alerts_once_then_stops(monkeypatch, tmp_path):
    ds = DS([unmatched(m=5)]); alerts = []
    def boom(*a, **k): raise RuntimeError("x")
    ds.search = boom; codes = [run_real(monkeypatch, tmp_path, ds, alerts) for _ in range(8)]
    assert codes == [4] * 6 + [0, 0] and len(alerts) == 1 and "needs a human" in alerts[0]


def test_7_outages_do_not_pile_up():
    ds = DS(feed(n=300), fail=range(1, 13)); c = {"read_to": ago(30)}
    for _ in range(12): _, c, _ = ds.feed_resumable(c, NOW, NOW)
    assert len(c["todo"]) == 1 and c["todo"][0]["until"] == ago(90)
    ds.calls = 100; _, c, problem = ds.feed_resumable(c, NOW, NOW)
    assert ds.calls == 101 and not problem and c["todo"] == []


def test_resend_gets_one_alert_across_runs(monkeypatch, tmp_path):
    first, again = unmatched(m=30), unmatched(m=29); alerts = []   # 60 s apart, same words
    (tmp_path / "c.json").write_text(json.dumps({"read_to": ago(35)}))
    both = DS([again, first]); both.search = lambda *a, **k: []
    assert [run_real(monkeypatch, tmp_path, both, alerts) for _ in range(3)] == [0] * 3 and len(alerts) == 1


def test_resend_logged_only_by_the_next_run_gets_one_alert(monkeypatch, tmp_path):
    first, again = unmatched(m=30), unmatched(m=29); alerts = []
    (tmp_path / "c.json").write_text(json.dumps({"read_to": ago(35)}))
    for ev in ([first], [again, first], [again, first]):
        ds = DS(ev); ds.search = lambda *a, **k: []
        assert run_real(monkeypatch, tmp_path, ds, alerts) == 0
    assert len(alerts) == 1


@pytest.mark.parametrize("how", ["timeout", "http 500"])
def test_saferetry_unclear_post_that_was_saved_is_not_posted_twice(monkeypatch, how):
    board, alerts, ds = [], [], r.DataSift("k"); monkeypatch.setattr(r.time, "sleep", lambda s: None)
    monkeypatch.setattr(r, "slack", lambda *a, **k: alerts.append(1) or True)
    def post(uuid, text):
        board.append({"message": text})   # it WAS saved
        if how == "timeout": raise r.requests.Timeout()
        return False
    ds.post_message, ds.messages = post, lambda u: board
    r.post_note(ds, "p", "[auto-reply abcdef12] DRAFT")
    assert len(board) == 1 and not alerts


def test_saferetry_unreadable_board_never_reposts_on_a_guess(monkeypatch):
    n, ds = [], r.DataSift("k"); monkeypatch.setattr(r.time, "sleep", lambda s: None)
    ds.post_message = lambda *a: n.append(1) and False
    def unreadable(u): raise RuntimeError("board read failed")
    ds.messages = unreadable
    with pytest.raises(RuntimeError): r.post_note(ds, "p", "[auto-reply abcdef12] DRAFT")
    assert len(n) == 1
