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
- `GOOGLE_CHAT_ACQUISITIONS_WEBHOOK_URL` — outbound webhook for the Acquisitions Teammate Space. The ops monitors (balance/cost/key-expiry) post here only. **Never** reuse `GOOGLE_CHAT_WEBHOOK_URL` (the existing texting-response Space) — a Fly alert must not land in the texting Space.
- `CHAT_SHARED_SECRET` — gates `/chat` until Google JWT verification is wired (`CHAT_VERIFY=1`, `CHAT_PROJECT_NUMBER`). Inbound Chat auth is **keyless**: the Chat-signed JWT is verified against Google's public x509 certs (no service-account key is stored anywhere).
- `CHAT_PROJECT_NUMBER` — Google Cloud project number (JWT audience), set in `fly.toml` `[env]`
- `OPS_RUN_TOKEN` — gates `/run`
- `OPS_BRAIN_B64` — **preferred** brain delivery (CEO-1219-BRAINSECRET): 75's brain file, base64, staged as a Fly secret from the GitHub secret of the same name. `app.brain()` prefers it, decodes in memory, and writes no file. The brain is never committed (it lives under the gitignored/pre-commit-blocked `output/`). A bad/empty value makes `brain()` return empty and the server fail closed (sends nothing).
- `OPS_BRAIN_PATH` — fallback brain delivery: path to a brain file inside the image/volume, used only when `OPS_BRAIN_B64` is unset.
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

## Brain update runbook (CEO-1219-BRAINSECRET)
When 75 ships a new brain file, rotate the secret — never commit the brain, never
put it on a command line:
1. **Set the secret from the file (piped, never echoed):**
   `base64 -w0 output/revenue_75/<date>/chat_brain_75.md | gh secret set OPS_BRAIN_B64`
   (On macOS: `base64 -i <file> | tr -d '\n' | gh secret set OPS_BRAIN_B64`.)
2. **Redeploy:** trigger the **fly-deploy** workflow (`workflow_dispatch`). The
   stage step imports `OPS_BRAIN_B64` to Fly over stdin; the new brain loads in
   memory on the next machine start.
3. **Hash check:** `curl -s https://bluetail-ops.fly.dev/health` and confirm
   `brain_sha256` equals the first 12 hex of `sha256sum <the brain file>`. If it
   does not match, **stop** — the deploy did not pick up the new brain.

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
- **Secrets:** deleting the GitHub repo secrets (`FLY_API_TOKEN`,
  `OPENROUTER_API_KEY`, `GOOGLE_CHAT_ACQUISITIONS_WEBHOOK_URL`, `OPS_BRAIN_B64`;
  `REISIFT_API_KEY` is reused and stays) + `flyctl apps destroy` leaves no
  credential behind on Fly. No Chat service-account key exists to revoke (inbound
  auth is keyless).
