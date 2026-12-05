// SiftStack dispatcher: fires pm-text-sender.yml's jobs on time via workflow_dispatch.
// See wrangler.toml for why this exists and how to deploy.

// Each job is either a Central-time SLOT (hour/minute, weekdays, a few minutes of
// tolerance so a cron that fires a minute late still matches) or an INTERVAL (every N
// minutes inside a Central hour range, every day). `days` replaces the weekday rule with a
// list of Central weekdays; `onDate` (YYYY-MM-DD, Central) limits a job to that one day.
// `workflow` defaults to env.WORKFLOW_FILE; `inputs` replace the
// default {mode, gate:"true"} dispatch inputs.
const JOBS = [
  { mode: "am-start", hour: 9, minute: 50 },
  { mode: "pm-texts", hour: 16, minute: 30 },
  { mode: "audit", hour: 19, minute: 15 },
  // Friday-evening top-up of Rahaf's Jackson P1 queue for Monday (src/weekly_topup.py).
  { mode: "weekly-topup", hour: 18, minute: 0, days: ["Fri"], workflow: "weekly-topup.yml" },
  // Thanksgiving 2026, one time: after Wednesday's drip text, move every 5-day drip whose next
  // text is due Thu 11-26 to its line's one-text "last try" drip on Fri 11-27 9:50 CT
  // (src/holiday_drip_pause.py). Shares the 18:00 cron with weekly-topup. Delete after 11-25.
  { mode: "holiday-drip-pause", hour: 18, minute: 0, days: ["Wed"], onDate: "2026-11-25",
    workflow: "holiday-drip-pause.yml", inputs: { live: "true" } },
  // Inbound-text responder: poll every 5 minutes while sellers can be replying (the drip can
  // send until ~11 PM Central). 180-minute lookback so a missed poll never loses a reply.
  { mode: "sms-responder", everyMinutes: 5, fromHour: 7, toHour: 23, daily: true,
    workflow: "sms-auto-responder.yml", inputs: { since_minutes: "180" } },
];
// Central dates with no caller (Rahaf off): every weekday/slot job (am-start, pm-texts, audit,
// weekly-topup) is skipped; `daily` jobs (the draft-only SMS responder, which also runs the drip
// exit guard and line/call watches) still run so replies keep getting logged. Keep in sync with
// NO_TEXT_DAYS in src/pm_text_sender.py. DataSift's own drips are not affected by this list.
const SKIP_DATES = {
  "2026-11-26": "Thanksgiving",
};
const TOLERANCE_MIN = 5;
const INTERVAL_CRON = "*/5 * * * *";  // must match the interval entry in wrangler.toml
const WEEKDAYS = new Set(["Mon", "Tue", "Wed", "Thu", "Fri"]);

function centralNow(date = new Date()) {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: "America/Chicago", hour12: false,
    year: "numeric", month: "2-digit", day: "2-digit",
    weekday: "short", hour: "2-digit", minute: "2-digit",
  }).formatToParts(date);
  const get = (t) => parts.find((p) => p.type === t)?.value;
  return { date: `${get("year")}-${get("month")}-${get("day")}`, weekday: get("weekday"),
    hour: Number(get("hour")) % 24, minute: Number(get("minute")) };
}

// All jobs whose rule matches this Central minute (a slot job and an interval job can coincide).
function jobsForNow(now) {
  const mins = now.hour * 60 + now.minute;
  return JOBS.filter((j) => {
    if (j.onDate && j.onDate !== now.date) return false;
    if (SKIP_DATES[now.date] && !j.daily) return false;
    if (j.days) { if (!j.days.includes(now.weekday)) return false; }
    else if (!j.daily && !WEEKDAYS.has(now.weekday)) return false;
    if (j.everyMinutes) return now.hour >= j.fromHour && now.hour < j.toHour && now.minute % j.everyMinutes === 0;
    const slot = j.hour * 60 + j.minute;
    return mins >= slot && mins < slot + TOLERANCE_MIN;
  });
}

// Retry transient failures (network error, 429, 5xx) up to DISPATCH_ATTEMPTS times with
// backoff (added 2026-11-17). A 4xx such as 401/403/422 is permanent and alerts at once.
// A retry after a 5xx that GitHub actually accepted can start a job twice; that is safe:
// pm-text-sender.yml has its once-per-day guard (src/workflow_run_guard.py), weekly-topup
// refuses when Monday's Batch tag exists, and the responder/watches are idempotent.
const DISPATCH_ATTEMPTS = 3;
const RETRY_DELAYS_MS = [3000, 10000];
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function dispatchOnce(env, job) {
  const workflow = job.workflow || env.WORKFLOW_FILE;
  const url = `https://api.github.com/repos/${env.GITHUB_REPO}/actions/workflows/${workflow}/dispatches`;
  try {
    const res = await fetch(url, {
      method: "POST",
      headers: {
        "Authorization": `Bearer ${env.GITHUB_TOKEN}`,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "siftstack-dispatcher",
        "Content-Type": "application/json",
      },
      // gate=true tells the workflow to apply the same Central time window the
      // schedule path uses, so a queued/late dispatch can never text at dinner time.
      body: JSON.stringify({ ref: env.GITHUB_REF, inputs: job.inputs || { mode: job.mode, gate: "true" } }),
    });
    return { ok: res.status === 204, status: res.status, body: res.ok ? "" : await res.text() };
  } catch (e) {
    return { ok: false, status: 0, body: `network error: ${e && e.message ? e.message : e}` };
  }
}

const transient = (status) => status === 0 || status === 429 || status >= 500;

async function dispatch(env, job) {
  let r;
  for (let attempt = 1; attempt <= DISPATCH_ATTEMPTS; attempt++) {
    r = await dispatchOnce(env, job);
    r.attempts = attempt;
    if (r.ok || !transient(r.status) || attempt === DISPATCH_ATTEMPTS) return r;
    console.warn(`dispatch ${job.mode} attempt ${attempt} failed: HTTP ${r.status} ${r.body.slice(0, 200)}; retrying`);
    await sleep(RETRY_DELAYS_MS[attempt - 1]);
  }
  return r;
}

async function slack(env, text) {
  if (!env.SLACK_WEBHOOK_URL) return;
  try {
    await fetch(env.SLACK_WEBHOOK_URL, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text }) });
  } catch (_) { /* alerts are best-effort */ }
}

// Morning-routine watchdog (added 2026-12-05, approved by Kaycie). The cloud routines that
// build the board, Rahaf's Doc and the CEO brief POST /heartbeat/<name> as their last step.
// On the */5 cron, weekdays, once a routine's deadline (Mountain time) has passed with no
// heartbeat today, ONE alert goes to the private Executive Alerts Chat space. This is not a
// JOB: it never dispatches a workflow, and it runs in waitUntil inside try/catch so it cannot
// delay or break the SMS responder. Needs: KV binding HEARTBEATS, secrets HEARTBEAT_KEY and
// EXEC_ALERTS_WEBHOOK (never in the repo). Missing any of them -> the check does nothing.
const CHECKS = [
  { name: "board-0530", label: "5:30 board refresh", dueMt: "06:00", fallback: "Rahaf's Doc may show yesterday's board; check the board artifact before 9:00 CT." },
  { name: "doc-0615", label: "6:15 Rahaf Doc rebuild", dueMt: "06:40", fallback: "Run the 'Offer board -> Google Doc daily copy' routine by hand, or tell Rahaf to use the board." },
  { name: "brief-0630", label: "6:30 executive brief", dueMt: "07:00", fallback: "Open the decisions artifact directly; the 7:30 run rebuilds the brief." },
  { name: "doc-0720", label: "7:20 Rahaf Doc re-sync", dueMt: "07:40", fallback: "Don't send the 7:30 draft until Rahaf's Doc shows today's time." },
  { name: "priorities-0730", label: "7:30 Rahaf priorities draft", dueMt: "08:00", fallback: "Write Rahaf's priorities by hand from her Doc's action queue." },
];
const CHECK_WINDOW_MIN = 180;  // stop checking 3 h after the deadline

function mountainNow(date = new Date()) {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: "America/Denver", hour12: false,
    year: "numeric", month: "2-digit", day: "2-digit", weekday: "short", hour: "2-digit", minute: "2-digit",
  }).formatToParts(date);
  const get = (t) => parts.find((p) => p.type === t)?.value;
  return { date: `${get("year")}-${get("month")}-${get("day")}`, weekday: get("weekday"),
    hour: Number(get("hour")) % 24, minute: Number(get("minute")) };
}

async function chatAlert(env, text) {
  try {
    await fetch(env.EXEC_ALERTS_WEBHOOK, { method: "POST", headers: { "Content-Type": "application/json; charset=UTF-8" }, body: JSON.stringify({ text }) });
  } catch (_) { /* best-effort */ }
}

async function runChecks(env, when) {
  if (!env.HEARTBEATS || !env.EXEC_ALERTS_WEBHOOK) return;
  const mt = mountainNow(when);
  if (!WEEKDAYS.has(mt.weekday)) return;
  const mins = mt.hour * 60 + mt.minute;
  for (const c of CHECKS) {
    const [h, m] = c.dueMt.split(":").map(Number);
    const due = h * 60 + m;
    if (mins < due || mins >= due + CHECK_WINDOW_MIN) continue;
    if (await env.HEARTBEATS.get(`hb:${c.name}:${mt.date}`)) continue;
    const sentKey = `alert:${c.name}:${mt.date}`;
    if (await env.HEARTBEATS.get(sentKey)) continue;
    await env.HEARTBEATS.put(sentKey, new Date().toISOString(), { expirationTtl: 3 * 86400 });
    await chatAlert(env, `Bluetail alert: the ${c.label} did not report done by ${c.dueMt} MT (${mt.date}). Fallback: ${c.fallback}`);
  }
}

export default {
  async scheduled(event, env, ctx) {
    if (event.cron === INTERVAL_CRON) {
      ctx.waitUntil(runChecks(env, new Date(event.scheduledTime)).catch((e) => console.error(`checks failed: ${e && e.message ? e.message : e}`)));
    }
    const now = centralNow(new Date(event.scheduledTime));
    // The */5 interval cron also fires at each slot's minute (:50, :30, :15), so each cron
    // only starts its own kind of job; without this every slot job was dispatched twice
    // (two am-start runs 2 seconds apart on 2026-10-21).
    const fromInterval = event.cron === INTERVAL_CRON;
    const jobs = jobsForNow(now).filter((j) => Boolean(j.everyMinutes) === fromInterval);
    const stamp = `${now.weekday} ${String(now.hour).padStart(2, "0")}:${String(now.minute).padStart(2, "0")} Central`;
    if (!jobs.length) { console.log(`cron ${event.cron} at ${stamp}: no job due (other DST entry or outside hours), nothing to do`); return; }
    if (!env.GITHUB_TOKEN) {
      console.error("GITHUB_TOKEN secret is not set");
      ctx.waitUntil(slack(env, `:x: siftstack-dispatcher: GITHUB_TOKEN not set, could not start *${jobs.map((j) => j.mode).join(", ")}* at ${stamp}`));
      return;
    }
    for (const job of jobs) {
      const r = await dispatch(env, job);
      if (r.ok) { console.log(`dispatched ${job.mode} at ${stamp}${r.attempts > 1 ? ` (attempt ${r.attempts})` : ""}`); continue; }
      console.error(`dispatch ${job.mode} failed: HTTP ${r.status} ${r.body}`);
      ctx.waitUntil(slack(env, `:x: siftstack-dispatcher could not start *${job.mode}* at ${stamp}: GitHub returned HTTP ${r.status} ${r.body.slice(0, 200)} (after ${r.attempts} attempt(s)). Fallback: run it by hand (GitHub Actions -> the workflow -> Run workflow).`));
    }
  },

  // GET /            -> status (what Central time it is, which jobs are due this minute)
  // POST /run/<mode> -> manual dispatch, requires header X-Dispatch-Key matching the DISPATCH_KEY secret
  async fetch(request, env) {
    const url = new URL(request.url);
    const now = centralNow();
    // POST /heartbeat/<name> -> a morning routine reports done; header X-Heartbeat-Key must match
    // the HEARTBEAT_KEY secret (separate from DISPATCH_KEY: it can only record heartbeats).
    if (request.method === "POST" && url.pathname.startsWith("/heartbeat/")) {
      const name = url.pathname.slice(11);
      if (!env.HEARTBEAT_KEY || request.headers.get("X-Heartbeat-Key") !== env.HEARTBEAT_KEY) return new Response("forbidden", { status: 403 });
      if (!CHECKS.some((c) => c.name === name)) return new Response("unknown routine", { status: 400 });
      if (!env.HEARTBEATS) return new Response("no KV binding", { status: 503 });
      await env.HEARTBEATS.put(`hb:${name}:${mountainNow().date}`, new Date().toISOString(), { expirationTtl: 3 * 86400 });
      return new Response(`ok ${name}`);
    }
    if (request.method === "POST" && url.pathname.startsWith("/run/")) {
      const mode = url.pathname.slice(5);
      if (!env.DISPATCH_KEY || request.headers.get("X-Dispatch-Key") !== env.DISPATCH_KEY) return new Response("forbidden", { status: 403 });
      const job = JOBS.find((j) => j.mode === mode);
      if (!job) return new Response("unknown mode", { status: 400 });
      const r = await dispatch(env, job);
      return new Response(r.ok ? `dispatched ${mode}` : `failed HTTP ${r.status} ${r.body}`, { status: r.ok ? 200 : 502 });
    }
    const due = jobsForNow(now).map((j) => j.mode);
    return new Response(JSON.stringify({ central: now, due_now: due, skip_today: SKIP_DATES[now.date] || null, skip_dates: SKIP_DATES, jobs: JOBS, token_set: Boolean(env.GITHUB_TOKEN),
      alerts: { kv: Boolean(env.HEARTBEATS), webhook_set: Boolean(env.EXEC_ALERTS_WEBHOOK), heartbeat_key_set: Boolean(env.HEARTBEAT_KEY), checks: CHECKS.map((c) => `${c.name} due ${c.dueMt} MT`) } }, null, 2),
      { headers: { "Content-Type": "application/json" } });
  },
};
