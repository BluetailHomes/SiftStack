# ops_server — Bluetail Fly.io ops server

Runs the AI layer of the holiday ops model (CEO-1218-HOLIDAYOPS / SATSETUP) off
the laptop: a Google Chat acquisitions teammate (two-way, 69 build + 75 brain)
and the scheduled Q:/A: DataSift-note processor, with OpenRouter model routing,
structured logging, run-locks, and spend guards.

**This whole directory is additive.** It imports nothing from `src/`, changes no
existing workflow, and flips no `*_LIVE` variable. Nothing here runs against a
seller record until the Saturday demo (gated by `RUN_AGAINST_SELLERS`, default
dry) and the first test is on an internal record.

## Modules
| File | Role |
|---|---|
| `app.py` | Flask app: `/health`, `/chat` (Chat webhook, two-way), `/run` (internal job trigger) |
| `sift_client.py` | Minimal DataSift client (read + the single `add_note` write), adaptive 429 pacing |
| `openrouter_client.py` | OpenRouter completion with task→model routing, no-training provider policy, soft spend cap |
| `qa_processor.py` | Q:/A: note spec: finds pending `Q:` notes, drafts one `A: (AI draft)` each, dedup by note id |
| `qa_jobs.py` | `qa_scan_job` — scheduled scan over `QA_SCAN_UUIDS`, dry unless `RUN_AGAINST_SELLERS=1` |
| `job_runner.py` | Run-lock + slot marker (no duplicate runs), structured job logs |
| `logging_config.py` | JSON logs to stdout for Fly log drains; no secret ever logged |

## Runtime env / secrets (set on Fly, staged by the deploy workflow from GitHub secrets)
- `REISIFT_API_KEY` — DataSift (reused existing repo secret)
- `OPENROUTER_API_KEY` — OpenRouter (HARD cap lives on the OpenRouter account)
- `OPENROUTER_SOFT_CAP_USD` — in-process soft guard (default 90)
- `GOOGLE_CHAT_SA_JSON_B64` — base64 of the Chat service-account JSON (single line so it imports cleanly; app base64-decodes)
- `CHAT_SHARED_SECRET` — gates `/chat` until Google JWT verification is wired (`CHAT_VERIFY=1`, `CHAT_PROJECT_NUMBER`)
- `OPS_RUN_TOKEN` — gates `/run`
- `OPS_BRAIN_PATH` — path to 75's brain file inside the image (brain is gitignored; baked/mounted at deploy, never committed)
- `QA_SCAN_UUIDS` — comma-separated record ids for the Q:/A: pilot (internal records first)
- `RUN_AGAINST_SELLERS` — unset/`0` = dry (default). Set to `1` only after the Saturday demo.

## Deploy
1. Kaycie stores the GitHub Actions repo secrets in her setup session (she holds
   the tokens; 69 never receives them).
2. Trigger the **fly-deploy** workflow (`workflow_dispatch`). Use `stage_only: true`
   first to stage secrets without deploying, then run again to deploy.
   - `flyctl apps create bluetail-ops` (idempotent) → URL `https://bluetail-ops.fly.dev`
   - staged secrets via stdin (never printed)
   - `flyctl deploy --remote-only`
3. Point the Google Chat app webhook at `https://bluetail-ops.fly.dev/chat`.

## Undo / rollback
- **Stop serving immediately:** `flyctl apps suspend bluetail-ops` (resume with
  `flyctl apps resume bluetail-ops`). Suspending halts all machines; no DataSift
  calls can originate from Fly while suspended.
- **Roll back a bad deploy:** `flyctl releases list -a bluetail-ops` then
  `flyctl deploy --image <previous-release-image> -a bluetail-ops`.
- **Remove everything:** `flyctl apps destroy bluetail-ops` (deletes the app,
  machines and volume). Nothing in this repo depends on the app existing.
- **Revert the code:** this directory and `.github/workflows/fly-deploy.yml` are
  the only additions; `git revert <merge-commit>` removes them with no effect on
  any existing job (scrapers, pm-texts, weekly-topup, am-start are untouched).
- **Secrets:** deleting the five GitHub repo secrets + `flyctl apps destroy`
  leaves no credential behind on Fly.
