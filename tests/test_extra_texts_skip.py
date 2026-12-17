"""The extra-number step runs only while its switch is on; the rest of the 16:30 job is untouched."""
from pathlib import Path

import yaml

JOB = yaml.safe_load((Path(__file__).parent.parent / ".github/workflows/pm-text-sender.yml").read_text(encoding="utf-8"))["jobs"]["pm-texts"]
STEPS = {s.get("name", s.get("uses")): s for s in JOB["steps"]}


def step(prefix):
    return next(s for n, s in STEPS.items() if n.startswith(prefix))


def test_extra_step_needs_its_switch_and_keeps_every_earlier_condition():
    parts = {p.strip() for p in step("Extra-number")["if"].split("&&")}
    assert parts == {"always()", "steps.guard.outputs.skip != 'true'", "inputs.day == ''", "vars.EXTRA_TEXTS_LIVE == 'true'"}


def test_extra_step_still_sends_only_when_the_switch_says_true():
    s = step("Extra-number")
    assert s["env"]["LIVE"] == "${{ vars.EXTRA_TEXTS_LIVE }}" and 'if [ "$LIVE" = "true" ]; then ARGS="$ARGS --send"; fi' in s["run"]


def test_the_rest_of_the_job_does_not_depend_on_the_extra_switch():
    for n, s in STEPS.items():
        if not n.startswith("Extra-number"):
            assert "EXTRA_TEXTS_LIVE" not in str(s), n
    assert step("Afternoon voicemail")["if"] == "steps.guard.outputs.skip != 'true'" and step("actions/upload-artifact")["if"] == "always()"
