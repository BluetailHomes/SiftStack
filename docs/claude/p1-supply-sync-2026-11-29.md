# P1 supply: where things stand (sync note, 2026-11-29)

For any Claude chat working on getting more motivated Priority 1 records in front of Rahaf, in Jackson or in new counties. Read this first so you don't redo work or step on another chat's changes. It covers what one chat did, plus what the repo and memory show from the others. If your chat did something not listed here, add it under "Log".

## The problem in one paragraph

Rahaf is short on records to call, not on hours (2026-10-28 audit: ~85% of eligible Jackson numbers already worked). The Friday top-up for Monday 11-30 found only **24 of the 150-record target**: every Jackson rung is already in presets 01/02 and nearly everything with a phone has been batched. More Jackson supply helps a little. New counties are the real fix.

## Done (live in DataSift)

1. **Jackson auto-add preset fixed.** SiftMap preset 13672 (`Jackson - Priority 1 - Free & Clear + Vacant - 18.9 doors per deal`) had auto-add on but no list and no tag, so its new matches never reached the pool. It now adds to its list with the `Priority 1` tag. All 13 Jackson rung presets now feed correctly. Backup: `output/account_backups/siftmap_13672_before_list_tag_2026-11-29.json`.
2. **Mail Only rescue: 58 of 150 P1 records back in the pool, about $23 total.** All 58 now have a Dial First or Dial Second mobile and no `Mail Only` tag. They will be eligible from the **Fri 12-04 top-up** (Mon 12-07 batch), if they pass the top-up's other checks.
   - Pass 1: Trestle scoring, plus Tracerfy on 92 owners never traced → 34 records. A SmartSkip test on 20 records Tracerfy had already failed on → 6 records. Cost about $11.
   - Pass 2: SmartSkip on the other 68 records Tracerfy had already failed on → 28 matched, 98 numbers (30 Dial First, 5 Dial Second), 18 records. 14 subjects came back **deceased**. Cost about $11.70.
   - **Still tagged P1 + Mail Only: 92.** DataSift search showed 110 for a while after the untag because the index lagged; all 18 records were checked and are untagged.
   - Files: `output/account_backups/mail_only_*_2026-11-29.*` and `*_2026-11-29b.*`; summary `output/pm_texts/mail_only_rescue_result_2026-11-29.json`.
   - **Lesson:** SmartSkip finds mobiles Tracerfy misses; use it as the second pass. The weekly `p1_enrich` never revisits Mail Only records (`skip_reason` "already Mail Only"), so this backlog only shrinks through one-off runs. DataSift's owner PATCH rejects invalid area codes (for example 881) with a 400; drop the number and retry.
3. **MO wave 1 presets exist (built 2026-11-13):** 21 SiftMap auto-add presets, ids 16652–16672, for St. Louis County, St. Louis City and Greene, each with its own top-25 neighborhoods. About 460 unique records as of 11-29, roughly 9 in 10 with a phone, **none worked yet**.

## In progress (local, NOT on GitHub, so it does not run Friday)

Uncommitted edits in the working tree, made in another chat on 2026-11-29 ("Jackson P1 supply ran thin"):
- `src/weekly_topup.py`: adds the 7 **St. Louis County** rungs to `RUNGS` (full list titles now, `LIST_PREFIX` kept as a Jackson-only legacy name), plus a **duplex/multi-unit skip** (`multi_unit()`; DataSift can say `units: 1` on a duplex).
- `src/p1_enrich.py`: reads `RUNGS` as full titles, so enrich would cover St. Louis County too.
- `src/top_leads_score.py`: `nbhd_gated` flag, which gives neighborhood points to records from county presets that are already limited to the top-25 neighborhoods.
- `src/legacy_archive.py`: St. Louis County P1 lists are never archived (`KEEP_LIST_PREFIXES`).
- `CLAUDE.md`: pointer rows to this file and to `multi-county-best-lists-plan.md`.

Owner: the chat that wrote it (session bbaea296). Greene and St. Louis City are not in it yet; add each the same way (`_RUNGS` + `NBHD_GATED_PREFIXES`). Kaycie signs off before it goes to GitHub.

**Dry runs done 2026-11-29 (nothing written or paid):**
- Top-up for 12-07: **34 of 150**, all Jackson. St. Louis County gave 0. Its 95 phoned records had no Dial First or Dial Second phone yet. Running `weekly_topup.py apply --live` **without enrich first** would tag those 95 **Mail Only**, and the weekly enrich never revisits Mail Only records (see the rescue lesson above). The Friday workflow runs enrich first, so keep that order. Never run apply alone with St. Louis County in `RUNGS`.
- P1 enrich: 84 records need scoring (278 phones) and 15 need a trace, within the caps (400 / 60), about $6. 727 entity owners are skipped, as before.
- Building type: Jackson P1 with a phone has 1 duplex in 1,372 (6918 College). All 237 St. Louis County records with a phone are single-family.
- St. Louis County supply: 276 unique records across the 7 lists. The list counts add up to 698 because of overlap.
- These dry runs may have been taken before the Mail Only rescue finished. Rerun both on Fri 12-04 before the live run.

## Call 1 asks for Rahaf (running list)

Claude Doc: https://claude.ai/artifact/3jG8VKagH9nFRa5UYsSKo9. Copy it into her script and Drive folder, because artifact links may fail for her. Seller-facing wording is in Britney's voice. These are call questions, not filters. DataSift has no reliable field for a reverse mortgage, an IRS or water lien, or a deceased titleholder. Title and lien checks stay with ezREI after signing.

1. Whose name is on the deed? Anyone else on it? (3924 Jackson: title still in deceased parents' names)
2. Any loan, including a reverse mortgage or a home equity line? (11725 Troost: likely HECM)
3. Any liens or back bills: taxes, IRS, city water or sewer? (4123 Garfield: IRS lien plus KC water lien)
4. Single-family, or a second unit or second meter? (6918 College: duplex, off the buy box; flag to Kaycie)
5. Could you text a few photos of the inside? (ezREI won't start without photos)

Add an ask whenever a problem property teaches us one.

## The plan and open decisions

Full proposal: `docs/claude/multi-county-best-lists-plan.md` (proposal only). In short:
- **Wave A** (St. Louis County, St. Louis City, Greene) starts with the **Mon 12-07 batch** (Friday 12-04 top-up). Suggested split of about 150: St. Louis County 60, Greene 30, St. Louis City 30, Jackson 30.
- **Wave B** (Spartanburg SC, Jefferson KY; Eastern time) comes after a wave A read around 12-21.
- **Keep/cut rule:** keep a county if its lead rate is at least Jackson's, or it produces an offer within 6 weeks; otherwise pause its presets. Nothing gets deleted.

Decisions (updated 2026-11-29 evening, Kaycie + ChatGPT):
1. ~~Wave A on 12-07 with 60/30/30/30?~~ DECIDED: yes, as flexible targets. Before 12-04: add Greene + St. Louis City rungs, keep enrich-before-apply, no unregistered numbers.
2. ~~Local numbers?~~ DECIDED: Kaycie buys 314/417 etc.; until registered (A2P/10DLC) and set up as SMS Line tags, records text from the existing KC lines.
3. ~~ezREI JV in writing?~~ RESOLVED: Kaycie has the terms. All 50 states; submit signed contract, 24h go/no-go; JV = 50/50 with TC included. TC-only service = $1,000-$3,000 per deal (analyzer models $2,000).
4. ~~$150K ceiling?~~ DECIDED: keep $150K in new counties.
5. Wave B timing: still open (default: after the wave A read ~12-21).
6. ~~14 deceased records to obituary DP?~~ DECIDED: yes, existing heir-research workflow, verify before any outreach.

Dispo order (decided 2026-11-29): signed contract with protections -> own-buyer try using existing DataSift/Ty dispo skills (Day 0 prep, Days 1-2 buyers, Day 3 evaluate) -> if no buyer, ezREI JV by Day 3-4. Own buyer found -> ezREI as TC only. Not decided by county. Open, DEFERRED (2026-11-29 night): does ezREI accept a deal we already marketed, and what deadlines does the purchase contract give us? ezREI outreach waits until own-buyer prospecting and premarketing with Ty's dispo skills have been tried.

## Other supply options already raised (not chosen)

- Run the next slice of legacy records on the KC1–3 overflow lines, as on 11-23.
- 13 entity-owned Mail Only records: look up who's behind the LLC or trust by hand.
- The remaining ~78 person-owned Mail Only records: neither service found a usable mobile. Mail is probably the right channel.

## Rules every chat must keep

- **Never flip the LIVE gates** (`TOPUP_LIVE`, `P1_ENRICH_LIVE`, `PM_TEXTS_LIVE`, and so on) without Kaycie's say-so. Every new-county write needs her go.
- Do **not** use the `.env` `GH_TOKEN` for `gh`. `gh` isn't logged in here, so `TOPUP_LIVE`, workflow status and run history can't be checked from these chats; ask Kaycie or have her run `gh auth login`.
- Only Dial First or Dial Second **mobiles** go in a batch (the batch starts with a text). Texts go out weekdays 9 AM–7 PM Central, at most 20 per line per day.
- The top-up and enrich jobs only see lists in `RUNGS`. The "Hottest" presets and JACKSON P1 NICHE 00/05 select on the P1 tag with **no county filter**, so new-county records already show up there.
- Duplexes and multi-unit properties are off the buy box.

## Log (add a line when your chat changes something)

- 2026-11-29: preset 13672 fixed; Mail Only rescue, 2 passes, 58 records back, 92 remain, ~$23.
- 2026-11-29: St. Louis County rungs + duplex skip added locally to the top-up and enrich jobs (session bbaea296); dry runs done (34/150; STL 0 until enrich scores it); uncommitted.
- 2026-11-29: Call 1 asks Claude Doc started (https://claude.ai/artifact/3jG8VKagH9nFRa5UYsSKo9), 5 asks.
- 2026-11-29: `multi-county-best-lists-plan.md` written (proposal).
- 2026-11-29: plan doc + Claude Doc (https://claude.ai/artifact/CDFpnZLn9WYMa7NEpxiRnA) updated with the St. Louis County status and decision 6 (deceased records to obituary DP).
- 2026-11-29: decisions 1/3/4/6 closed (see above); analyzer splits TC-only vs JV economics (uncommitted, session b2617490); `smrtphone_state.json` + `ds_msgs*.json` added to .gitignore.
- 2026-11-29 (session b2617490): committed a129338 (.gitignore) + 2ea6c4a (analyzer), NOT pushed. Monday Offer Decisions doc: https://claude.ai/artifact/GqVZyP9rcLaKH4nyQfiie9. Dispo readiness (read-only): the free buyer-research path runs today for Jackson with flags; paid research steps need TN/Knox code edits in the siftstack plugin first; Lane B A2P status must be checked in the smrtPhone portal (no API). Offer automation Phase 0 sized at 3–4h, not built.
- 2026-11-29 (session b2617490): Monday doc restructured for async (rev 6): "How we work" rhythm, Rahaf split into Ready now / If this, then that / Needs Kaycie, morning Chat message template. Standard model saved to memory (async-operating-model-2026-11-29).
- 2026-11-29 night (session b2617490): Montgall + 8212 Send Kits and "Rahaf: Monday plan + tracker (11-30)" created in the Offers 11-30 Drive folder. Monday doc rev 7: ezREI outreach item removed, Tier 3 hold reasons added, history-check / confirmation-text rule, availability check before reissuing 3505 + 228, no purchase-agreement promises. Chat webhook deferred to Phase 0. No code, no commit, no push.
- 2026-11-29 late (session b2617490): Monday doc rev 12 + Rahaf's Drive doc updated: prices approved (3505 $99K max, 228 $53,500 + photos, availability check first), 3505 history corrected (only seller counter was $115K on 11/9; $99K was our own 11/11 LOI), Tier 3 decided (3771 Qualify by 12-02, rest Nurture with dated next actions, Redbud manual only), 3924 close-out by Rahaf, walkthrough not counted as an exit until the agreement is reviewed. Nothing sent externally, no commit.

## DONE 2026-11-29 evening (session dc30c329, Kaycie said go)
- `p1_enrich.py --live` run locally with the uncommitted St. Louis County rungs: ~$6.94 spent. Tracerfy queue 259521 (15 owners, 13 hits, 66 numbers); Trestle scored 332 numbers, 2 moved to DNC as litigator risk. 98 owners written; 90 now have a Dial First/Second mobile.
- `weekly_topup.py apply --live --force --target 125 --batch-date 2026-11-30`: 125 added (90 St. Louis County, 35 Jackson), 6 Mail Only. Batch 2026-11-30 is now 150 records. Presets 01/02 now include 6 St. Louis County rung lists.
- First validate failed: lines A/B/C were at 15 (LINE_CAP is 14 in validate/am-start; apply only checks the new records). Moved one new record each A->E, B->F, C->G (log: output/account_backups/line_rebalance_2026-11-30.json). Re-validated: 150 ready; A-G 14, H-K 13.
- St. Louis County records text from the KC lines until Kaycie's 314 numbers are bought, registered, and set up as lines.
- FOLLOW-UP: the Friday GitHub top-up and enrich run from the committed code, which has no St. Louis County rungs. Next week will be Jackson only unless the local edits are committed and pushed.
- FOLLOW-UP: apply's line check should count the records already in the batch (it caused the 15s above).

## DONE 2026-11-29 late night (session dc30c329, Kaycie decided)
- Text #3 on drips Line A–K now says "homeowners in Missouri" (was "in Kansas City"). The action uuids were kept, so running drips aren't affected. Backup: output/account_backups/drip_text3_before_2026-11-29.json.
- St. Louis lines built in DataSift: **SMS Line STL1–STL6** = (314) 696-0848, 940-8613, 940-8544, 897-2873, 940-8717, 818-1955. Each has a drip (a clone of Line A, with text #3 "homeowners in St. Louis") and a sequence (on Prospecting + line tag). The uuids are in output/account_backups/stl_lines_built_2026-11-29.json.
- Code on branch `stl-sms-lines-2026-11-29`, commit fbbfc17, **pushed, NOT merged**: the STL lines are added to pm_text_sender and sms_auto_responder, and weekly-topup.yml gets a `validate-only` mode. The PR still needs to be opened: gh isn't logged in here.
- 60 St. Louis County Batch 2026-11-30 records moved from A–K to STL1–6, 10 per line (log: output/account_backups/stl_retag_2026-11-30.json; all 60 verified with one line tag). The local validate marker is 150 ok: A/B 9, C–K 8, STL1–6 10.
- **BLOCKER for Monday 9:50:** GitHub's am-start marker covers only Friday's 25 records. To launch the 125 added Sunday, the PR has to be merged and then `gh workflow run weekly-topup.yml -f mode=validate-only` run on main.
- A2P/10DLC registration for the 314 numbers has not been checked, and no test text has been sent.
- Update: PR #8 merged (5f66f6a); validate-only run 46352658422 started on main. Kaycie confirmed 314 A2P/10DLC registration.
- Validate-only run 46352658422 green: GitHub marker topup_ready_2026-11-30.json = 150 ok (A/B 9, C-K 8, STL1-6 10). Monday 9:50 am-start reads it.

**2026-11-30 import reconciliation (siftstack-98, read-only):** `output/import_reconciliation_2026-11-30.md`. Wave A auto-add imported only ~21% of matching properties (St. Louis County 295 of 1,413; City 96 of 808; Greene 117 of 479). It looks like auto-add picks up new matches only and doesn't backfill. The company-owned skew is in the population (59%), not the import. There are 199 individually owned St. Louis County $80–100K properties not in DataSift (~$0–20 to import and score; not approved).

**2026-11-30 evening (siftstack-d7, local only, NOT committed): fixes for 1501c4e.** Kaycie: do not push 1501c4e as written. `src/weekly_topup.py` routes St. Louis County/City rungs to STL1–6 only (Jackson/Greene stay on A–K). The per-line cap counts the existing Batch tag and pending Drip Restart records. The cap comes from `pm_text_sender.line_capacity`. Lines at cap hold records for next week. Apply refuses a wrong-family line. There are 9 new tests; the full suite has 696 passing. Item 7: `output/item7_entity_validation_2026-11-30.md` (~24 recoverable; they need Trestle scoring + a skip_reason allow-list, neither approved). Proposed deploy: a PR by Wed 12-02, merged by Thu 12-03 for Fri 12-04, if Kaycie approves. Whether the cap is 20 or 30 per line per day is still her decision.

**2026-11-30 late (siftstack-d7, branch wave-a-rungs-2026-11-30, PR open, NOT merged).** Kaycie approved a provisional internal cap of 20 texts per line per day. It is a guardrail, not a carrier limit, and is set as `MAX_PER_LINE = 20` in `pm_text_sender`. It gives 9 new records per line per week.

New guard: any tag titled "HOLD …" blocks enrollment in `enroll_block`. That covers the top-up, am-start and extra numbers, so the STL pilot HOLD cohort can't start a campaign even if SiftMap auto-add gives it Priority 1 and a rung list.

Suite: 698 passing.

Write-up of the St. Louis County dry-run discrepancy: `output/stl_county_discrepancy_2026-11-30.md`.
- Rung counts are overlapping sums.
- Monday's 150 Batch records went into prospecting at 16:11 UTC, which explains the drop of exactly 150 in "assigned".
- The rise since then is 37 SiftMap auto-adds (18 eligible) skip-traced at about 05:00 UTC on 12-01.

The six STL 314 lines already sent 60 drip texts at about 10:00 CT on 11-30, before the 314 registration evidence was on file.

The merge waits for Kaycie's final deployment approval (target Thu 12-03).
