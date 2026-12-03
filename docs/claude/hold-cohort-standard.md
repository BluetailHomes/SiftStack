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
