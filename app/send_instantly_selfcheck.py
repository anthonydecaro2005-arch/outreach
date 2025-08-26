# app/send_instantly_selfcheck.py
import os, json, base64, sys, requests, gspread
from pathlib import Path

# --- ENV (from .env) ---
BASE_URL = os.getenv("INSTANTLY_BASE_URL", "https://api.instantly.ai/api/v2").rstrip("/")
API_KEY  = os.getenv("INSTANTLY_API_KEY", "").strip()
SHEET_ID = os.getenv("GOOGLE_SHEET_ID", "").strip()
SA_B64   = os.getenv("GOOGLE_SA_JSON_BASE64", "").strip()
OUTBOX_WS = os.getenv("OUTBOX_SHEET_NAME", "Outbox").strip()

CACHE_PATH = Path("/data/instantly_campaign_cache.json")  # persistent cache (disk)  :contentReference[oaicite:0]{index=0}

def fatal(msg, code=1):
    print(f"FATAL: {msg}")
    sys.exit(code)

# --- Pre-reqs (SOP) ---
missing = []
if not API_KEY:  missing.append("INSTANTLY_API_KEY")
if not BASE_URL: missing.append("INSTANTLY_BASE_URL")
if not SHEET_ID: missing.append("GOOGLE_SHEET_ID")
if not SA_B64:   missing.append("GOOGLE_SA_JSON_BASE64")
if missing:
    fatal("missing env vars: " + ", ".join(missing))

# --- Google Sheet connection (authoritative queue) ---
try:
    sa = json.loads(base64.b64decode(SA_B64))
    gc = gspread.service_account_from_dict(sa)
    sh = gc.open_by_key(SHEET_ID)
except Exception as e:
    fatal(f"Google auth/open failed: {e}", 2)

try:
    ws = sh.worksheet(OUTBOX_WS)
except gspread.exceptions.WorksheetNotFound:
    fatal(f"worksheet '{OUTBOX_WS}' not found. Create a tab named exactly '{OUTBOX_WS}'.", 2)

# Required headers for Outbox with global Z1/Z2 controls (columns only)
required_headers = {
    "first_name","email","website_url","video_link","gif_link",
    "status","error_reason","attempts","batch_id",
    "instantly_lead_id","instantly_campaign_id","last_attempt_at","lease_until"
}
# captured_mode is optional; we won't fail if it's missing

headers = [h.strip().lower() for h in ws.row_values(1)]
missing_cols = [c for c in sorted(required_headers) if c not in headers]
if missing_cols:
    fatal("missing required columns: " + ", ".join(missing_cols), 2)

print(f"OK: Google Sheet '{OUTBOX_WS}' reachable and header schema present.")

# --- Global control cells (adapted for your workflow) ---
try:
    z1_cell = (ws.acell("Z1").value or "").strip()
    z2_cell = (ws.acell("Z2").value or "").strip()
except Exception as e:
    fatal(f"failed to read Z1/Z2: {e}", 2)

if not z1_cell:
    fatal("Z1 (global run switch) is blank. Put RUN2 when you want processing.", 2)
if not z2_cell:
    fatal("Z2 (global category/campaign) is blank. Set it to your Instantly campaign name.", 2)

z1_norm = z1_cell.strip().upper()
print(f"OK: Z1='{z1_cell}' (global run switch), Z2='{z2_cell}' (global category)")

if z1_norm != "RUN2":
    print("WARN: Z1 is not 'RUN2' — sender will idle until you set Z1=RUN2. :contentReference[oaicite:1]{index=1}")

# --- Instantly API ping (Phase 0: campaign list) ---
try:
    r = requests.get(f"{BASE_URL}/campaigns", headers={"Authorization": f"Bearer {API_KEY}"}, timeout=20)
    if r.status_code == 401:
        fatal("Instantly auth failed (401). Check INSTANTLY_API_KEY.", 3)
    if r.status_code >= 400:
        fatal(f"Instantly API error {r.status_code}: {r.text[:200]}", 3)
    print("OK: Instantly API reachable.")
except Exception as e:
    fatal(f"Instantly API request failed: {e}", 3)

# --- Campaign cache (z2 -> campaign_id), persisted on disk (SOP) ---
try:
    if CACHE_PATH.exists():
        # validate JSON
        json.loads(CACHE_PATH.read_text() or "{}")
        print(f"OK: Campaign cache present at {CACHE_PATH}")
    else:
        CACHE_PATH.write_text("{}")
        print(f"OK: Campaign cache created at {CACHE_PATH}")
except Exception as e:
    fatal(f"cannot read/write campaign cache: {e}", 4)

print("SELF-CHECK OK")
