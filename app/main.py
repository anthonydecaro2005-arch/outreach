import os, sys, time, subprocess, re, json, base64, datetime, random
from pathlib import Path
from collections import deque, defaultdict
from zoneinfo import ZoneInfo

def get_next_hosting_domain():
    # Load from .env
    env_domains = os.getenv("HOSTING_DOMAINS", "").strip()
    domains = [d.strip() for d in env_domains.split(",") if d.strip()]
    if not domains:
        raise RuntimeError("No HOSTING_DOMAINS set in .env")

    # Path to tracker
    tracker_path = Path(__file__).parent / "domain_cycle.json"

    # Read current index
    if tracker_path.exists():
        with open(tracker_path) as f:
            state = json.load(f)
        i = state.get("index", 0)
    else:
        i = 0

    # Pick domain
    domain = domains[i % len(domains)]

    # Save incremented index
    with open(tracker_path, "w") as f:
        json.dump({"index": (i + 1) % len(domains)}, f)

    print(f"DEBUG: Selected host_domain={domain}", flush=True)  # Add debug logging
    return domain

def get_crm_switch():
    try:
        sa = json.loads(base64.b64decode(os.getenv("GOOGLE_SA_JSON_BASE64")))
        gc = gspread.service_account_from_dict(sa)
        crm_sheet_id = os.getenv("GOOGLE_SHEET_ID_CRM")
        sh = gc.open_by_key(crm_sheet_id)
        ws = sh.worksheet("Outreach")
        val = (ws.acell("B12").value or "").strip().upper()
        return val
    except Exception as e:
        print(f"CRM SWITCH ERROR: {e}", flush=True)
        return ""

import gspread
from slack_sdk.webhook import WebhookClient

# ===== Config (env) =====
POLL = int(os.getenv("POLL_INTERVAL_SEC", "45"))
SHEET_ID = os.getenv("GOOGLE_SHEET_ID", "").strip()
SA_B64 = os.getenv("GOOGLE_SA_JSON_BASE64", "").strip()
MASTER_SHEET_NAME = "Master"

MAX_ATTEMPTS = int(os.getenv("MAX_ATTEMPTS", "3"))
BACKOFF_MIN = int(os.getenv("BACKOFF_MINUTES", "30"))
STALE_MIN = int(os.getenv("STALE_MINUTES", "30"))

# Slack + QA (new policy)
SLACK_WEBHOOK = os.getenv("SLACK_WEBHOOK_URL","").strip()
SLACK_USER_ID = os.getenv("SLACK_USER_ID","").strip()
QA_RATE = float(os.getenv("QA_SAMPLE_RATE","0.10"))

# Daily digest (7am local)
DAILY_TZ = os.getenv("DAILY_SUMMARY_TZ","America/Toronto").strip()
DAILY_HOUR = int(os.getenv("DAILY_SUMMARY_HOUR","7"))
_last_daily_sent_date = None  # YYYY-MM-DD in DAILY_TZ

# Urgent thresholds
URGENT_BURST_COUNT = int(os.getenv("URGENT_BURST_COUNT","5"))
URGENT_BURST_WINDOW_MIN = int(os.getenv("URGENT_BURST_WINDOW_MIN","10"))
URGENT_RATE_THRESHOLD = float(os.getenv("URGENT_RATE_THRESHOLD","0.30"))
URGENT_RATE_WINDOW_MIN = int(os.getenv("URGENT_RATE_WINDOW_MIN","30"))
URGENT_RATE_MIN_JOBS = int(os.getenv("URGENT_RATE_MIN_JOBS","20"))
URGENT_SAME_ERROR_COUNT = int(os.getenv("URGENT_SAME_ERROR_COUNT","3"))
URGENT_SAME_ERROR_WINDOW_MIN = int(os.getenv("URGENT_SAME_ERROR_WINDOW_MIN","5"))
URGENT_STALE_RESETS_COUNT = int(os.getenv("URGENT_STALE_RESETS_COUNT","10"))
URGENT_STALE_RESETS_WINDOW_MIN = int(os.getenv("URGENT_STALE_RESETS_WINDOW_MIN","15"))

# Optional legacy auto-pause (off by default)
ENABLE_AUTO_PAUSE = os.getenv("ENABLE_AUTO_PAUSE","0") == "1"

# ===== Slack helpers =====
_webhook = WebhookClient(SLACK_WEBHOOK) if SLACK_WEBHOOK else None

def slack_silent(text: str):
    if not _webhook or not text: return
    try: _webhook.send(text=text)
    except Exception as e: print(f"SLACK_FAIL: {e}", flush=True)

def slack_mention(text: str):
    if not _webhook or not text: return
    who = f"<@{SLACK_USER_ID}>" if SLACK_USER_ID else ""
    try: _webhook.send(text=f"{who} {text}".strip())
    except Exception as e: print(f"SLACK_FAIL: {e}", flush=True)

# ===== Rolling windows for urgent detection =====
_events = deque()                 # (ts, ok_bool) for error-rate window
_err_rows = deque()               # (ts, rownum) unique failing rows (burst)
_err_reason_times = deque()       # (ts, reason) same-error spike
_stale_reset_times = deque()      # (ts)         stale resets spike
_seen_err_rows_window = set()     # cache of rownums in current burst window

def _now_utc() -> float: return time.time()

def _prune_deque(q, window_sec, key=lambda x:x[0]):
    cutoff = _now_utc() - window_sec
    while q and key(q[0]) < cutoff:
        q.popleft()

def record_success():
    _events.append((_now_utc(), True))
    _prune_deque(_events, URGENT_RATE_WINDOW_MIN*60)

def record_error(rownum: int, reason: str):
    t = _now_utc()
    # error-rate window
    _events.append((t, False))
    _prune_deque(_events, URGENT_RATE_WINDOW_MIN*60)
    # unique-row burst window
    window_sec = URGENT_BURST_WINDOW_MIN*60
    _prune_deque(_err_rows, window_sec, key=lambda x:x[0])
    global _seen_err_rows_window
    _seen_err_rows_window = {r for _, r in _err_rows}
    if rownum not in _seen_err_rows_window:
        _err_rows.append((t, rownum))
        _seen_err_rows_window.add(rownum)
    # same-error spike window
    _err_reason_times.append((t, (reason or "unknown")[:80]))
    _prune_deque(_err_reason_times, URGENT_SAME_ERROR_WINDOW_MIN*60)

def record_stale_resets(count: int):
    if count <= 0: return
    t = _now_utc()
    for _ in range(count):
        _stale_reset_times.append(t)
    _prune_deque(_stale_reset_times, URGENT_STALE_RESETS_WINDOW_MIN*60)

def check_urgent_and_notify():
    # 1) Burst: N new failing rows in window
    if len(_err_rows) >= URGENT_BURST_COUNT:
        slack_mention(f"🚨 Burst errors: {len(_err_rows)} new rows failed in last {URGENT_BURST_WINDOW_MIN} min.")
        _err_rows.clear(); _seen_err_rows_window.clear()

    # 2) High error rate in window (with min jobs)
    total = len(_events)
    if total >= URGENT_RATE_MIN_JOBS:
        errs = sum(1 for _, ok in _events if not ok)
        rate = errs / total
        if rate >= URGENT_RATE_THRESHOLD:
            slack_mention(f"🚨 High error rate: {rate:.0%} over last {URGENT_RATE_WINDOW_MIN} min ({errs}/{total}).")
            _events.clear()  # avoid immediate repeat

    # 3) Same error spike
    if _err_reason_times:
        counts = defaultdict(int)
        for _, r in _err_reason_times:
            counts[r] += 1
        top_reason, top_count = max(counts.items(), key=lambda kv: kv[1])
        if top_count >= URGENT_SAME_ERROR_COUNT:
            slack_mention(f"🚨 Spike: '{top_reason}' occurred {top_count}× in last {URGENT_SAME_ERROR_WINDOW_MIN} min.")
            _err_reason_times.clear()

    # 4) Stale resets spike
    if len(_stale_reset_times) >= URGENT_STALE_RESETS_COUNT:
        slack_mention(f"🚨 Stale resets: {len(_stale_reset_times)} in last {URGENT_STALE_RESETS_WINDOW_MIN} min.")
        _stale_reset_times.clear()

# ===== Sheet helpers (unchanged core logic) =====
def parse_iso(s):
    try:
        return datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None

def minutes_since(dt):
    return (datetime.datetime.utcnow() - dt.replace(tzinfo=None)).total_seconds() / 60.0

def now_iso():
    return datetime.datetime.utcnow().replace(microsecond=0).isoformat()+"Z"

def get_ws():
    if not SA_B64 or not SHEET_ID:
        print("FATAL: Missing GOOGLE_SA_JSON_BASE64 or GOOGLE_SHEET_ID", flush=True)
        time.sleep(POLL); sys.exit(1)
    sa = json.loads(base64.b64decode(SA_B64))
    gc = gspread.service_account_from_dict(sa)
    sh = gc.open_by_key(SHEET_ID)
    return sh.worksheet(MASTER_SHEET_NAME)

def header_map(values):
    hdr = [h.strip().lower() for h in values[0]]
    idx = {name:i for i,name in enumerate(hdr)}
    need = ["first_name","email","website_url","video_link","gif_link","status","error_reason","captured_mode","last_attempt_at","attempts","batch_id"]
    for n in need:
        if n not in idx:
            raise RuntimeError(f"Missing required header: {n}")
    return idx

def claim_row(ws):
    z1 = (ws.acell("Z1").value or "").strip().upper()
    z2 = (ws.acell("Z2").value or "").strip()
    z3 = (ws.acell("Z3").value or "").strip().upper()  # optional: FORCE

    crm_switch = get_crm_switch()
    if z1 != "RUN" or crm_switch != "RUN2":
        print(f"GATE CLOSED (Z1={z1!r}, B10={crm_switch!r}). BOTH must be active. Sleeping {POLL}s.", flush=True)
        return None, None, None

    if not z2:
        print("Z2 is blank — set a batch_id to run.", flush=True)
        return None, None, None

    vals = ws.get_all_values()
    if not vals or len(vals) < 2:
        print("No data rows.", flush=True)
        return None, None, None
    idx = header_map(vals)

    for r in range(1, len(vals)):  # 0=header
        row = vals[r]
        status = (row[idx["status"]] if idx["status"] < len(row) else "").strip().lower()
        batch_id = (row[idx["batch_id"]] if idx["batch_id"] < len(row) else "").strip()
        url = (row[idx["website_url"]] if idx["website_url"] < len(row) else "").strip()
        attempts_raw = (row[idx["attempts"]] if idx["attempts"] < len(row) else "").strip()
        last_raw = (row[idx["last_attempt_at"]] if idx["last_attempt_at"] < len(row) else "").strip()

        try:
            attempts_i = int(attempts_raw) if attempts_raw.isdigit() else 0
        except Exception:
            attempts_i = 0

        # Skip exhausted unless FORCE
        if attempts_i >= MAX_ATTEMPTS and z3 != "FORCE":
            continue

        # Backoff since last attempt
        if last_raw:
            dt = parse_iso(last_raw)
            if dt and minutes_since(dt) < BACKOFF_MIN:
                continue

        # Eligible
        if status in ("pending", "error") and url and (batch_id == z2 or batch_id == ""):
            # stamp batch if blank
            if not batch_id and z2:
                ws.update_cell(r+1, idx["batch_id"]+1, z2)
                batch_id = z2

            ws.update_cell(r+1, idx["status"]+1, "processing")
            ws.update_cell(r+1, idx["last_attempt_at"]+1, now_iso())
            ws.update_cell(r+1, idx["attempts"]+1, str(attempts_i+1))
            print(f"CLAIMED row {r+1} batch={batch_id} url={url} attempt={attempts_i+1}", flush=True)
            return r+1, idx, url

    print("No pending rows eligible for claim. Sleeping.", flush=True)
    return None, None, None

# ===== Job runner (unchanged parsing) =====
def run_job(url):
    print(f"RUN ./run_with_overlay.sh {url}", flush=True)
    try:
        p = subprocess.run(
            ["/bin/bash", "-lc", f"/app/run_with_overlay.sh '{url}'"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=1800
        )
    except subprocess.TimeoutExpired:
        return None, None, "timeout"

    out = p.stdout or ""
    print(out, flush=True)

    video = None
    gif = None

    m1 = re.search(r"(?:VIDEO_URL|video_url|videoLink|video link|video):\s*(https?://\S+)", out, re.I)
    if m1: video = m1.group(1)
    m2 = re.search(r"(?:GIF_URL|gif_url|gifLink|gif link|gif):\s*(https?://\S+)", out, re.I)
    if m2: gif = m2.group(1)

    if not video:
        for u in re.findall(r"https?://\S+", out):
            if "watch" in u or "videodelivery" in u or "cloudflare" in u:
                video = u; break
    if not gif and video:
        for u in re.findall(r"https?://\S+", out):
            if u.lower().endswith(".gif"):
                gif = u; break

    err = None if p.returncode == 0 else f"exit={p.returncode}"
    if not video:
        err = err or "no_video_url_found"
    return video, gif, err

def write_success(ws, rownum, idx, video, gif, host_domain=None):
    ws.update_cell(rownum, idx["video_link"]+1, video or "")
    if gif:
        ws.update_cell(rownum, idx["gif_link"]+1, gif)

    lander_ok = False
    # ===== Host Domain (V=22) + Lander Link (U=21) =====
    if video and host_domain:
        try:
            # Extract slug from filename (slug_YYYYMMDDHHMMSS_final.mp4)
            m = re.search(r"/([^/_]+)_\d{14}_final\.mp4", video)
            if m:
                slug = m.group(1)
            else:
                # fallback if pattern doesn’t match
                base = (video.split("/")[-1] or "").split("?")[0]
                slug = re.split(r"_|\.", base)[0]

            # strip leading 'www.'
            if slug.lower().startswith("www"):
                slug = slug[3:].lstrip(".-")

            # Replace invalid characters with a dash and collapse multiple dashes
            slug = re.sub(r"[^a-z0-9-]+", "-", slug.lower())  # Replace invalid chars with "-"
            slug = re.sub(r"-{2,}", "-", slug).strip("-")     # Collapse multiple dashes into one

            # Deploy the slug and get the live URL
            lander_url = deploy_slug(slug, f"/srv/render-outs/{slug}.mp4", host_domain)

            # Write to the sheet
            print(f"DEBUG: Writing to sheet: row={rownum}, host_domain={host_domain}, lander_url={lander_url}", flush=True)
            ws.update_cell(rownum, 22, host_domain)  # Column V
            ws.update_cell(rownum, 21, lander_url)   # Column U
            print(f"WRITEBACK row {rownum}: host={host_domain} lander={lander_url}", flush=True)
            lander_ok = True
        except Exception as e:
            lander_ok = False
            ws.update_cell(rownum, idx["status"]+1, "error")
            ws.update_cell(rownum, idx["error_reason"]+1, f"lander_failed:{e}")
            print(f"LANDER LINK ERROR: {e}", flush=True)

    if video and gif and lander_ok:
        ws.update_cell(rownum, idx["error_reason"]+1, "")
        ws.update_cell(rownum, idx["status"]+1, "ready")
        print(f"WRITEBACK row {rownum}: status=ready", flush=True)

        # record success
        record_success()
    else:
        record_error(rownum, "missing_gif_or_video")
        slack_silent(f"⚠️ row {rownum} error (missing_gif_or_video)")

def deploy_slug(slug: str, mp4_path: str, host_domain: str) -> str:
    deploy_script = "/usr/local/bin/deploy_one.sh"
    if not os.path.isfile(deploy_script):
        raise FileNotFoundError(f"Deploy script not found: {deploy_script}")
    
    print(f"DEBUG: Running deploy_one.sh with slug={slug}, mp4_path={mp4_path}, host_domain={host_domain}", flush=True)
    if not os.path.isfile(mp4_path):
        raise FileNotFoundError(f"MP4 file not found: {mp4_path}")
    
    try:
        proc = subprocess.run(
            [deploy_script, slug, mp4_path, host_domain],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=True
        )
        out = proc.stdout.strip()
        print(f"DEBUG: deploy_one.sh output:\n{out}", flush=True)
    except subprocess.CalledProcessError as e:
        out = e.stdout.strip()
        print(f"DEBUG: deploy_one.sh failed with error:\n{out}", flush=True)
        if e.returncode == 128:
            print(f"WARNING: git push failed with error 128, but proceeding to check live asset.", flush=True)
        else:
            raise RuntimeError(f"Deploy failed with error {e.returncode}.\n{out}")
    
    # Extract the URL from the script's output
    for line in out.splitlines():
        if line.startswith("https://"):
            return line.strip()
    
    # If the asset is live, return the URL even if git push failed
    live_url = f"https://{host_domain}/v/{slug}/"
    try:
        import urllib.request
        req = urllib.request.Request(f"{live_url}video.mp4", method="HEAD")
        with urllib.request.urlopen(req, timeout=15) as resp:
            ctype = (resp.getheader("Content-Type") or "").lower()
            if "video/mp4" in ctype:
                print(f"DEBUG: Asset is live at {live_url}", flush=True)
                return live_url
    except Exception as e:
        print(f"DEBUG: Live asset check failed: {e}", flush=True)
    
    raise RuntimeError(f"Deploy failed, no URL found.\n{out}")

def write_error(ws, rownum, idx, reason):
    ws.update_cell(rownum, idx["error_reason"]+1, (reason or "unknown")[:500])
    ws.update_cell(rownum, idx["status"]+1, "error")

    # record + silent post for ALL attempts
    record_error(rownum, reason or "unknown")
    try:
        attempts_val = ws.cell(rownum, idx["attempts"]+1).value or "0"
        attempts_i = int(attempts_val) if attempts_val.isdigit() else 0
    except Exception:
        attempts_i = -1
    icon = "🚨" if attempts_i >= MAX_ATTEMPTS else "⚠️"
    slack_silent(f"{icon} row {rownum} error (attempt {attempts_i}/{MAX_ATTEMPTS}): {reason}")

def reset_stale_processing(ws):
    try:
        vals = ws.get_all_values()
        if not vals or len(vals) < 2:
            return
        idx = header_map(vals)
        resets = 0
        for r in range(1, len(vals)):
            row = vals[r]
            status = (row[idx["status"]] if idx["status"] < len(row) else "").strip().lower()
            if status != "processing":
                continue
            last = (row[idx["last_attempt_at"]] if idx["last_attempt_at"] < len(row) else "").strip()
            dt = parse_iso(last) if last else None
            if not dt or minutes_since(dt) >= STALE_MIN:
                ws.update_cell(r+1, idx["status"]+1, "pending")
                ws.update_cell(r+1, idx["error_reason"]+1, "stale_processing" if dt else "stale_processing_no_timestamp")
                resets += 1
        if resets:
            print(f"STALE RESET: {resets} rows reset to pending.", flush=True)
            record_stale_resets(resets)
            slack_silent(f"♻️ Stale reset: {resets} rows set back to pending.")
    except Exception as e:
        print(f"STALE RESET ERROR: {e}", flush=True)

# ===== Poll cycle =====
def poll_once():
    try:
        ws = get_ws()
        reset_stale_processing(ws)
        rownum, idx, url = claim_row(ws)
        if not rownum:
            return
        video, gif, err = run_job(url)
        host_domain = get_next_hosting_domain()
        if err:
            write_error(ws, rownum, idx, err)
        else:
            write_success(ws, rownum, idx, video, gif, host_domain)
    except Exception as e:
        print(f"CRASH: {e}", flush=True)

def health():
    print("health=ok")

def maybe_send_daily_digest(ws):
    """Send 7am local daily digest (mentions you) for the last 24h."""
    global _last_daily_sent_date
    try:
        tz = ZoneInfo(DAILY_TZ)
    except Exception:
        tz = ZoneInfo("America/Toronto")

    now_local = datetime.datetime.now(tz)
    today_str = now_local.date().isoformat()
    if _last_daily_sent_date == today_str:
        return
    if now_local.hour != DAILY_HOUR:
        return

    # Build last-24h digest
    vals = ws.get_all_values()
    if not vals or len(vals) < 2:
        slack_mention("🗒️ Daily: no rows found.")
        _last_daily_sent_date = today_str
        return
    idx = header_map(vals)
    ok = err = finals = 0
    reasons = defaultdict(int)
    batches = defaultdict(lambda: [0,0])  # batch_id -> [ok, err]
    since_utc = (now_local - datetime.timedelta(hours=24)).astimezone(datetime.timezone.utc)

    for r in range(1, len(vals)):
        row = vals[r]
        status = (row[idx["status"]] if idx["status"] < len(row) else "").strip().lower()
        batch = (row[idx["batch_id"]] if idx["batch_id"] < len(row) else "").strip()
        reason = (row[idx["error_reason"]] if idx["error_reason"] < len(row) else "").strip()
        last_raw = (row[idx["last_attempt_at"]] if idx["last_attempt_at"] < len(row) else "").strip()
        try:
            ts = datetime.datetime.fromisoformat(last_raw.replace("Z","+00:00")) if last_raw else None
        except Exception:
            ts = None
        if ts and ts >= since_utc:
            if status == "ready":
                ok += 1; batches[batch][0] += 1
            elif status == "error":
                err += 1; batches[batch][1] += 1
                reasons[(reason or "unknown")] += 1

    # finals = errors with attempts >= MAX_ATTEMPTS in last 24h
    for r in range(1, len(vals)):
        row = vals[r]
        status = (row[idx["status"]] if idx["status"] < len(row) else "").strip().lower()
        attempts_raw = (row[idx["attempts"]] if idx["attempts"] < len(row) else "").strip()
        attempts_i = int(attempts_raw) if attempts_raw.isdigit() else 0
        last_raw = (row[idx["last_attempt_at"]] if idx["last_attempt_at"] < len(row) else "").strip()
        try:
            ts = datetime.datetime.fromisoformat(last_raw.replace("Z","+00:00")) if last_raw else None
        except Exception:
            ts = None
        if status == "error" and attempts_i >= MAX_ATTEMPTS and ts and ts >= since_utc:
            finals += 1

    total = ok + err
    rate = (err/total) if total else 0.0
    top = sorted(reasons.items(), key=lambda kv: kv[1], reverse=True)[:3]
    top_str = ", ".join([f"{k}({v})" for k,v in top]) if top else "—"
    batch_lines = []
    for b,(bo,be) in sorted(batches.items()):
        if bo or be:
            batch_lines.append(f"{b or '(none)'}: ✅{bo}/❌{be}")
    batch_str = " | ".join(batch_lines) if batch_lines else "—"

    slack_mention(
        f"🗒️ Daily (last 24h): total={total}, ✅={ok}, ❌={err}, finals={finals}, error_rate={rate:.0%}\n"
        f"Top errors: {top_str}\nBatches: {batch_str}"
    )
    _last_daily_sent_date = today_str

def main():
    print(f"BOOT: poller running. POLL_INTERVAL_SEC={POLL}", flush=True)
    while True:
        poll_once()

        # Urgent checks (mentions only on trip)
        check_urgent_and_notify()

        # Daily digest at configured local hour (mentions you)
        try:
            ws = get_ws()
            maybe_send_daily_digest(ws)
        except Exception as e:
            print(f"DAILY_DIGEST_FAIL: {e}", flush=True)

        # Optional legacy auto-pause
        if ENABLE_AUTO_PAUSE:
            total = len(_events)
            if total >= URGENT_RATE_MIN_JOBS:
                errs = sum(1 for _, ok in _events if not ok)
                rate = errs / total
                if rate >= URGENT_RATE_THRESHOLD:
                    try:
                        ws.update_acell("Z1", "PAUSE")
                        slack_mention(f"⏸ Auto-PAUSE: error rate {rate:.0%} over last {URGENT_RATE_WINDOW_MIN} min.")
                    except Exception as e:
                        print(f"PAUSE_SET_FAIL: {e}", flush=True)

        time.sleep(POLL)

if __name__ == "__main__":
    if "--health" in sys.argv:
        print("health=ok"); sys.exit(0)
    main()
