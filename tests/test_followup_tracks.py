"""Follow-up tracks (CEO-1213-MAXTXT D2) + plain-language wrong number (item 7). Fictional data only."""
import datetime as dt
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
os.environ.setdefault("OUR_LINES", "8165550101,8165550102")

import followup_tracks as ft  # noqa: E402
import sms_auto_responder as R  # noqa: E402
import drip_exit_guard as G  # noqa: E402

CT = dt.timezone(dt.timedelta(hours=-6))


def at(y, m, d, h=11):
    return dt.datetime(y, m, d, h, 0, tzinfo=CT)


# ---------------------------------------------------------------- schedule
def test_every_step_of_every_track_lands_on_a_weekday_from_each_allowed_start():
    for track in ft.TRACKS:
        starts = ft.allowed_starts(track)
        assert starts, track
        for s in starts:
            start = dt.date(2026, 12, 14) + dt.timedelta(days=s)   # Mon 12-14 + s
            assert all(d.weekday() < 5 for d in ft.send_dates(track, start)), (track, s)


def test_retuned_days_give_75s_start_days():
    assert ft.allowed_starts("E") == {0, 1, 2, 3}          # 1/7/15: Mon-Thu
    assert ft.allowed_starts("W") == {0, 1, 4}             # 3/10/24/45 + 42-day cycle
    assert ft.allowed_starts("WD") == {0, 1, 2, 3, 4}      # 0/21 + 42-day cycle
    assert ft.allowed_starts("C") == {0, 1, 2, 3, 4}       # 14/42/91 + 91-day cycle


def test_no_enrollment_outside_weekday_window():
    assert ft.can_start("E", at(2026, 12, 14, 11))          # Mon 11:00
    assert not ft.can_start("E", at(2026, 12, 14, 9))       # before 10:00
    assert not ft.can_start("E", at(2026, 12, 14, 17))      # 17:00 and later
    assert not ft.can_start("E", at(2026, 12, 18, 11))      # Fri is not an E start day
    assert not ft.can_start("C", at(2026, 12, 19, 11))      # Saturday
    assert ft.next_start("E", at(2026, 12, 17, 18)) == dt.date(2026, 12, 21)   # Thu evening -> Mon


def test_drip_actions_use_approved_text_without_stop_line():
    acts = ft.drip_actions("E", "8165550101")
    sends = [a["details"]["message"] for a in acts if a["type"] == "send_sms"]
    assert sends == [ft.TEXTS["A"], ft.TEXTS["C"], ft.TEXTS["B"]]
    assert all("STOP" not in m.upper().split() for m in sends)
    delays = [a["details"] for a in acts if a["type"] == "delay"]
    assert delays == [{"amount": 1, "unit": "days"}, {"amount": 6, "unit": "days"}, {"amount": 8, "unit": "days"}]
    assert all(a["details"]["origin_number"] == "+18165550101" for a in acts if a["type"] == "send_sms")


def test_warm_and_cold_cycle_d_e_after_last_step():
    assert ft.all_texts("W")[4:8] == ["D", "E", "D", "E"]
    assert ft.all_days("W")[4:6] == [87, 129]
    assert ft.all_days("C")[3:5] == [182, 273]
    wd = ft.drip_actions("WD", "8165550101")
    assert wd[0]["details"] == {"amount": 0, "unit": "minutes"} and wd[1]["details"]["message"] == ft.TEXTS["D"]


# ---------------------------------------------------------------- decisions
def rec(status=None, tags=("Text OK", "SMS Thread 0101"), state="MO", primary="8165550111", pstatus="CORRECT", **own):
    return {"status": status, "tags": list(tags), "address": {"state": state},
            "owner": {"primary_phone": primary, "phones": [{"number": primary, "status": pstatus}], **own}}


MON = at(2026, 12, 14, 11)


def test_quiet_engaged_record_enrolls_on_e():
    d = ft.decide(rec(None), [], MON)
    assert (d["action"], d["track"], d["add_tag"]) == ("enroll", "E", "FU E 0101")


def test_warm_and_cold_pick_their_tracks():
    assert ft.decide(rec("Warm Lead"), [], MON)["track"] == "W"
    assert ft.decide(rec("Cold Lead"), [], MON)["track"] == "C"


def test_e_to_warm_starts_at_day_24_step_and_removes_e_drip():
    e_drip = {"name": "FU E - Line 0101", "status": "running", "history_uuid": "h1"}
    d = ft.decide(rec("Warm Lead", tags=("Text OK", "SMS Thread 0101", "FU E 0101")), [e_drip], MON)
    assert d["track"] == "WD" and d["action"] == "enroll" and d["remove"] == [e_drip]


def test_new_lead_and_later_exit_and_remove_followup_drip():
    drip = {"name": "FU W - Line 0101", "status": "running", "history_uuid": "h1"}
    for st in ("new_lead", "Hot Lead", "not_interested", "Dead Lead", "under_contract"):
        d = ft.decide(rec(st), [drip], MON)
        assert d["action"] == "remove" and d["remove"] == [drip], st


def test_protections_block_enrollment():
    assert ft.decide(rec(None, tags=("Text OK", "SMS Thread 0101", "HOLD Recovery 2026-12")), [], MON)["action"] == "none"
    assert ft.decide(rec(None, dnc=True), [], MON)["action"] == "none"
    assert ft.decide(rec(None, pstatus="WRONG"), [], MON)["action"] == "none"
    assert ft.decide(rec(None, state="FL"), [], MON)["why"].startswith("FL")
    assert ft.decide(rec(None, tags=("Text OK",)), [], MON)["why"] == "no single SMS Thread tag"


def test_finished_track_does_not_restart_and_p1_drip_waits():
    assert ft.decide(rec(None, tags=("Text OK", "SMS Thread 0101", "FU E 0101")), [], MON)["action"] == "none"
    p1 = {"name": "P1 Niche - Morning Texts (5 day) - Line A", "status": "running", "history_uuid": "h"}
    assert ft.decide(rec(None), [p1], MON)["action"] == "none"


def test_wait_until_allowed_start_day():
    d = ft.decide(rec(None), [], at(2026, 12, 18, 11))   # Friday
    assert d["action"] == "wait" and d["start"] == "2026-12-21"


def test_cap_counts_existing_load():
    load = ft.Counter({("0101", dt.date(2026, 12, 15)): ft.PER_LINE_DAY_CAP})
    assert not ft.fits_cap(load, "0101", [dt.date(2026, 12, 15)])
    assert ft.fits_cap(load, "0101", [dt.date(2026, 12, 16)])


# ---------------------------------------------------------------- guard keeps follow-ups on allowed statuses
def test_guard_keeps_followup_on_warm_but_not_on_new_lead():
    fu = {"name": "FU W - Line 0101"}
    assert G.keep_followup(fu, "Warm Lead") and G.keep_followup(fu, None)
    assert not G.keep_followup(fu, "new_lead")
    assert not G.keep_followup({"name": "P1 Niche - Morning Texts (5 day) - Line A"}, "Warm Lead")


# ---------------------------------------------------------------- wrong number in plain words
def test_plain_language_wrong_number():
    for t in ("Wrong number", "you have the wrong person", "I don't know who that is", "dont know who this is",
              "No one here by that name", "not my number"):
        assert R.is_wrong_number(t), t
    assert R.is_wrong_number("This is not Darrien", "Darrien")
    assert R.is_wrong_number("not darrien", "Darrien")
    for t in ("Not interested", "I'm not selling", "who is this?", "not right now"):
        assert not R.is_wrong_number(t, "Darrien"), t


def test_wrong_number_overrides_classifier_but_keeps_opt_out_and_c_and_d():
    out = R.apply_wrong_number({"category": "pushback", "reply": "x"}, "wrong number")
    assert out["category"] == "wrong_number" and out["phone_status"] == "WRONG"
    both = R.apply_opt_out(R.apply_wrong_number({"category": "stop"}, "wrong number stop texting me"),
                           "wrong number stop texting me")
    assert both["category"] == "wrong_number" and both["opt_out"] and both["phone_status"] == "DNC"
    cd = R.apply_cease_and_desist({"category": "pushback"}, "wrong number, cease and desist")
    assert R.apply_wrong_number(cd, "wrong number, cease and desist")["category"] == "stop"
    assert R.apply_wrong_number({"category": "not_owner"}, "wrong person")["category"] == "not_owner"


def test_manual_send_signature():
    assert R.is_manual_send({"event_type": "owner.sms.sent", "payload": {"sms": {"user": {"uuid": "u"}}}})
    assert not R.is_manual_send({"event_type": "owner.sms.sent", "payload": {"sms": {"user": None}}})
    assert not R.is_manual_send({"event_type": "owner.sms.received", "payload": {"sms": {"user": {"uuid": "u"}}}})


# ---------------------------------------------------------------- responder follow-up hook
class FakeDS:
    def __init__(self):
        self.calls = []

    def add_tags(self, u, t):
        self.calls.append(("add", tuple(t))); return True

    def remove_tags(self, u, t):
        self.calls.append(("remove", tuple(t))); return True

    def set_status(self, u, s):
        self.calls.append(("status", s)); return True


def test_followup_hook_is_off_without_the_switch(monkeypatch):
    monkeypatch.delenv("TEXT_OK_LIVE", raising=False)
    ds = FakeDS()
    assert R.followup_update(ds, "p", rec(None), {"category": "who_is_this"}, True, False, "8165550101") == ""
    assert ds.calls == []


def test_followup_hook_tags_positive_reply_and_sets_new_lead(monkeypatch):
    monkeypatch.setenv("TEXT_OK_LIVE", "true")
    ds = FakeDS()
    R.followup_update(ds, "p", rec(None, tags=("FU E 0101", "SMS Thread 0102")),
                      {"category": "interest", "property_status": "New Lead"}, True, False, "8165550101")
    assert ("add", ("Text OK", "SMS Thread 0101")) in ds.calls
    assert ("status", "new_lead") in ds.calls
    assert ("remove", ("FU E 0101", "SMS Thread 0102")) in ds.calls


def test_followup_hook_negative_or_non_primary_reply(monkeypatch):
    monkeypatch.setenv("TEXT_OK_LIVE", "true")
    ds = FakeDS()
    R.followup_update(ds, "p", rec(None), {"category": "owner_not_selling"}, True, False, "8165550101")
    assert ds.calls == [("remove", ("Text OK",))]
    ds = FakeDS()
    R.followup_update(ds, "p", rec(None, tags=()), {"category": "who_is_this"}, False, False, "8165550101")
    assert ds.calls == []   # reply from a non-primary number: no Text OK (the drip texts the primary)
