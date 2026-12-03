# HOLD cohort standard (Kaycie, 2026-12-02)

HOLD is temporary operational inventory management. DNC is a contact restriction. They are different
tools: a HOLD record is still contactable in principle; it is parked until someone deliberately releases it.

## What a HOLD tag is

Any DataSift tag whose title starts with `HOLD ` (any case). Current: `HOLD Recovery 2026-12`,
`HOLD STL Pilot ...`. A new cohort needs no code change. These tags are **not** HOLD cohorts:
`P1 Hold – Post-Sequence` (own rule), `Holiday ...`.

Code: `pm_text_sender.is_hold_tag()` / `hold_cohort()`; `enroll_block()` returns the HOLD reason.

## While held

| Blocked | Still happens |
|---|---|
| Automated prospecting texts (am-start, extra-texts) | Incoming messages received + classified (sms-auto-responder, draft mode) |
| 4:30 voicemail follow-up texts (pm-texts: model `blocked`) | Interested sellers escalated |
| Manual call queues / power dialer (DataSift presets, smrtPhone queues — see below) | Research and underwriting |
| New drip enrollment + drip restarts (`enroll_block`, drip_swap) | History, notes, source, Batch tags, phone data preserved |
| Weekly top-up selection (search `must_not` + `skip_reason`) | |

Code paths enforced (merge of `hold-exclusion-2026-12-02`): pm-texts, extra-texts, am-start, weekly top-up,
drip_swap. Not enforced by code: DataSift-native sequences/drips (trigger on status → prospecting + SMS
Line tag) and calling presets/queues — these need DataSift-side exclusions (Technology & Automation).

### Native drips (checked 2026-12-02)

All 21 active run-drip sequences trigger on `property.status.updated` with conditions
[from_to status, has_all tags]. No live sequence uses a "does not have tag" condition, so nothing in
DataSift stops a held record from being enrolled if its status moves to prospecting while it carries an
SMS Line tag. Day 1 goes out ~20 s after enrollment.

**Rule (Kaycie 2026-12-02): never move a HOLD record into a status that triggers enrollment**
(prospecting with an SMS Line tag, or any status a run-drip sequence listens for).

A `drip_exit_guard` HOLD backstop (removes running drips from HOLD records, Days 2–5 only) is built and
tested locally but NOT deployed: Kaycie asked to keep it local until its performance and safety are
reviewed. A guard is a secondary backstop only; options for a positive, explicitly approved
eligibility condition on native enrollment go to Kaycie before any sequence is changed.

### HOLD categories (Kaycie 2026-12-02; tag names not migrated)

| Category | Example tag | Blocks | Keeps |
|---|---|---|---|
| A. Inventory HOLD | `HOLD Recovery 2026-12`, `HOLD STL Pilot 2026-11` | prospecting calls, automated texts, drips, mail | research, cleanup (within approved budgets) |
| B. Active Deal — No Prospecting | `HOLD Greenway Active Deal` | generic cold prospecting, automated drips | callbacks, seller conversations, negotiation, offers, transaction tasks |
| C. Contact Review HOLD | (to be created, `HOLD Contact Review ...`) | all outreach pending review | research |
| D. Suppression | registry / phone DNC / owner flags | per number or owner, enforced separately | — |

Do not rename existing tags or migrate tags broadly without a reviewed implementation plan.

### Calling and mail presets

Add `must.must_not.any_tags` with the category A + C tag uuids to prospecting, cold-calling and mail
presets; add category B only to generic cold-prospecting presets. Keep B records in Callback Scheduled,
Overdue Tasks, Rahaf - Active Sellers and other seller follow-up queues. Leave research, cleanup and QC
presets unchanged (a research queue does not authorize paid enrichment or outreach). After each change,
re-run the preset query and confirm only held records drop out
(`output/cadence_audit_2026-12-02/preset_hold_whatif.py`), then check the smrtPhone queues.

## Release (deliberate, documented, eligibility-checked)

1. Written approval from Kaycie naming the cohort or records.
2. Re-check each record live: status, suppression list (`src/suppression.py`), owner dnc/opt_out, phone
   statuses, replies since hold, open tasks, B/I/J line hold and line caps.
3. Dry run of the release (who would get what, on which line, when). Kaycie reviews.
4. Remove the HOLD tag only on records that pass; log a ledger (uuid, check results, time, approver).
5. Do not remove Batch/history tags. Do not release records because they were dialed by accident.

## Rollback of the code change

The patch only adds exclusions, so rolling it back re-enables automated outreach to HOLD records — do so
only with Kaycie's approval.

- `git revert <merge commit>` on `main`, push; the next workflow runs pick it up (each job checks out `main`).
- Faster stop without a revert: set the job's `*_LIVE` repo variable to `false` (Kaycie's call).
- Verify: next run's head SHA (`gh run list --workflow pm-text-sender.yml --json headSha`).

Owners: Technology & Automation enforces; Acquisitions & Revenue sets capacity/priorities; Market & Growth
owns eligible inventory and recovery recommendations; d7 keeps the decision register.
