#!/usr/bin/env python3
"""
Scraper (INITIAL): Outscraper Places v3 → DB (later), switches via CRM Google Sheet

Clarifications locked:
- This module DOES NOT write leads to any Google Sheet. Output goes to DB (later step).
- Switches (start/inject/cap) come from CRM Google Sheet (active now) on tab 'Outreach2'.
- A later verified stage will write a subset of fields to 'Outreach_Video_Jobs' (NOT here).
- Follow the spec exactly: TZ override, Slack hooks, cost model, token/circuit-breaker scaffolding,
  toxic domains env/sheet union, domain_key (sha1), hard review minimum, website mandatory, etc.

Control Surface (Google Sheet: Callhero CRM → tab Outreach2):
  - DB Write Switch:        A3 == "RUN1" → write accepted rows to DB; else scrape-only (dry)
  - Video Jobs Write:       B3 == "RUN2" → request write to Outreach_Video_Jobs (gated; not in this module)
  - Scrapes / Day (cap):    H3 = integer max accepted rows "today" (TZ window; still enforced even if dry)

Environment (required):
  - OUTSCRAPER_API_KEY
  - GOOGLE_SHEET_ID_CRM
  - GOOGLE_SERVICE_ACCOUNT_JSON

Environment (optional / clarified):
  - TIMEZONE                          (default "America/Toronto")
  - PLACES_REVIEW_MIN                 (int, default 0)
  - TOXIC_DOMAINS                     (comma list)
  - TOXIC_DOMAINS_SHEET_RANGE         (e.g., "Domains!A2:A" → union with env)
  - SCRAPER_ENV                       ("dev" | "prod"; default "dev")
  - OUTSCRAPER_REGION                 (e.g., "ca")
  - OUTSCRAPER_LANGUAGE               (e.g., "en")
  - OUTSCRAPER_DROP_DUPLICATES        ("true" | "false")
  - OUTSCRAPER_COST_PER_CALL_USD      (float, default 0)
  - OUTSCRAPER_COST_PER_RESULT_USD    (float, default 0)
  - MAX_SCRAPE_COST_USD               (float; if set, enforce cap and exit when exceeded)
  - SLACK_INFO_WEBHOOK_URL
  - SLACK_WARN_WEBHOOK_URL
  - SLACK_CRITICAL_WEBHOOK_URL
  - TILE_BATCH_SIZE                   (int, default 5)  # future tiling mode
"""

from __future__ import annotations

import os
import sys
import json
import base64, tempfile
import time
import argparse
import hashlib
from typing import Any, Dict, List, Optional, Tuple, Set
from urllib.parse import urlparse
from datetime import datetime, timedelta

import requests

# Google Sheets client (for switches & optional toxic-domains range)
try:
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError
except Exception as e:  # pragma: no cover
    print("[FATAL] Missing Google API client libraries.\n"
          "Install: pip install google-api-python-client google-auth", file=sys.stderr)
    raise

# Timezone (override allowed)
try:
    from zoneinfo import ZoneInfo  # Py3.9+
except Exception:
    from pytz import timezone as ZoneInfo  # pragma: no cover

# -----------------------------------------------------------------------------
# Global Config / Constants (scaffold for later sections)
# -----------------------------------------------------------------------------

TZ = ZoneInfo(os.getenv("TIMEZONE", "America/Toronto"))

SHEET_SWITCH_TAB = "Outreach2"     # operational switches
# Future: output tab is NOT used here (no Sheet writes in this module)

# Token bucket / host rotation (spec; hook up during provider wrapper implementation)
QPS_APP, QPS_CLOUD, QPS_COM = 2, 2, 1
HOSTS = ["api.app.outscraper.com", "api.cloud.outscraper.com", "api.outscraper.com"]

# Circuit-breaker thresholds (trip on consecutive 5xx/429)
CONSEC_FAIL_TRIP = 3
COOLDOWN_SEC = 120

# Tiling (spec only; generator/poller wired later)
GRID_RADIUS_KM = 5.0
GRID_OVERLAP_KM = 1.5
TILE_LIMIT = 50
TILE_BATCH_SIZE = int(os.getenv("TILE_BATCH_SIZE", "5") or "5")
EXPECTED_LEADS_PER_TILE = 3
MAX_TILES_PER_DAY = None  # compute when tiles enabled

# -----------------------------------------------------------------------------
# Helpers
# -----------------------------------------------------------------------------

def is_prod() -> bool:
    return os.getenv("SCRAPER_ENV", "dev") == "prod"

def getenv_required(name: str) -> str:
    val = os.getenv(name)
    if not val:
        print(f"[FATAL] Missing required env: {name}", file=sys.stderr)
        sys.exit(2)
    return val

def get_sheets_service():
    scopes = ["https://www.googleapis.com/auth/spreadsheets.readonly"]

    cred_path = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
    sa_b64 = os.getenv("GOOGLE_SA_JSON_BASE64")

    if not cred_path and sa_b64:
        # Decode base64 → temp file
        decoded = base64.b64decode(sa_b64)
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".json")
        tmp.write(decoded)
        tmp.flush()
        cred_path = tmp.name
        os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"] = cred_path

    if not cred_path:
        print("[FATAL] Missing GOOGLE_SERVICE_ACCOUNT_JSON or GOOGLE_SA_JSON_BASE64", file=sys.stderr)
        sys.exit(2)

    creds = service_account.Credentials.from_service_account_file(cred_path, scopes=scopes)
    return build("sheets", "v4", credentials=creds)

def slack(level: str, msg: str) -> None:
    key = {
        "INFO": "SLACK_INFO_WEBHOOK_URL",
        "WARN": "SLACK_WARN_WEBHOOK_URL",
        "CRITICAL": "SLACK_CRITICAL_WEBHOOK_URL",
    }.get(level.upper(), "SLACK_INFO_WEBHOOK_URL")
    url = os.getenv(key)
    if not url:
        return
    try:
        requests.post(url, json={"text": msg}, timeout=10)
    except Exception:
        pass  # never crash on notifications

def now_local_iso() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")

def today_local_bounds() -> Tuple[datetime, datetime, str]:
    now = datetime.now(TZ)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1) - timedelta(seconds=1)
    date_prefix = start.strftime("%Y-%m-%d")
    return start, end, date_prefix

def normalize_domain(url: str) -> Optional[str]:
    if not url:
        return None
    try:
        u = urlparse(url if "://" in url else f"http://{url}")
        host = (u.netloc or u.path).lower()
        if host.startswith("www."):
            host = host[4:]
        host = host.split(":")[0]
        if "." not in host:
            return None
        return host
    except Exception:
        return None
# -----------------------------------------------------------------------------
# Google Sheets ops (switches + optional toxic domains range)
# -----------------------------------------------------------------------------

def read_switches_and_cap(svc, sheet_id: str) -> Tuple[bool, bool, int]:
    """Read A3 (RUN1), B3 (RUN2), H3 (cap) from Outreach2."""
    rng = f"{SHEET_SWITCH_TAB}!A3:H3"
    try:
        resp = svc.spreadsheets().values().get(spreadsheetId=sheet_id, range=rng).execute()
    except HttpError as he:
        print(f"[FATAL] Failed reading switches: {he}", file=sys.stderr)
        slack("CRITICAL", f"[EXIT] kill-switch: cannot read {rng}")
        sys.exit(2)
    values = resp.get("values", [])
    if not values or not values[0]:
        print(f"[FATAL] Switch row missing in {rng}", file=sys.stderr)
        slack("CRITICAL", f"[EXIT] kill-switch: switch row missing {rng}")
        sys.exit(2)

    row = values[0]
    a3 = (row[0].strip() if len(row) >= 1 else "")
    b3 = (row[1].strip() if len(row) >= 2 else "")
    h3 = (row[7].strip() if len(row) >= 8 else "0")

    start_ok = (a3.upper() == "RUN1")
    inject_ok = (b3.upper() == "RUN2")
    try:
        cap = int(h3)
        if cap < 0:
            cap = 0
    except Exception:
        cap = 0

    # NOTE: No early exit. A3 now means "write to DB"; scraping proceeds regardless.

    return start_ok, inject_ok, cap


def read_toxic_domains_from_sheet(svc, sheet_id: str, range_str: Optional[str]) -> Set[str]:
    """Optional sheet-provided toxic domains list, one per row in 1st column."""
    if not range_str:
        return set()
    try:
        resp = svc.spreadsheets().values().get(spreadsheetId=sheet_id, range=range_str).execute()
        return {row[0].strip().lower() for row in resp.get("values", []) if row and row[0].strip()}
    except Exception as e:
        print(f"[WARN] Failed to read toxic domains from {range_str}: {e}")
        return set()

# -----------------------------------------------------------------------------
# Provider: Outscraper Places v3
# -----------------------------------------------------------------------------

def outscraper_places_v3(queries: List[str], limit: int, api_key: str, use_async: bool = False) -> Any:
    """
    POST /maps/search-v3
      body: {"query":[...], "limit":N, "async":false, [region, language, dropDuplicates]}
    - Supports multiple queries per request (tiling/batching ready).
    """
    url_tpls = [
        "https://api.app.outscraper.com/maps/search-v3",
        "https://api.cloud.outscraper.com/maps/search-v3",
        "https://api.outscraper.com/maps/search-v3",
    ]
    headers = {"X-API-KEY": api_key, "Content-Type": "application/json"}

    payload: Dict[str, Any] = {
        "query": queries,
        "limit": int(limit),
        "async": bool(use_async),
    }
    region = os.getenv("OUTSCRAPER_REGION")
    language = os.getenv("OUTSCRAPER_LANGUAGE")
    drop_dupes = os.getenv("OUTSCRAPER_DROP_DUPLICATES")
    if region:
        payload["region"] = region
    if language:
        payload["language"] = language
    if drop_dupes is not None:
        payload["dropDuplicates"] = drop_dupes.lower() == "true"

    consec_fail = 0
    last_err = None
    for url in url_tpls:
        try:
            r = requests.post(url, headers=headers, json=payload, timeout=60)
            if r.status_code in (429,) or (500 <= r.status_code < 600):
                consec_fail += 1
                last_err = f"{r.status_code} {r.reason}"
                slack("WARN", f"[WARN] provider error {r.status_code} {r.reason} | consecutive={consec_fail}")
                if consec_fail >= CONSEC_FAIL_TRIP:
                    print(f"[EXIT] circuit-breaker tripped after {consec_fail} errors; cooldown {COOLDOWN_SEC}s")
                    time.sleep(COOLDOWN_SEC)
                    return None
                time.sleep(1.5)  # simple backoff before trying next host
                continue
            r.raise_for_status()
            return r.json()
        except requests.RequestException as e:
            consec_fail += 1
            last_err = str(e)
            slack("WARN", f"[WARN] provider exception {e.__class__.__name__} | consecutive={consec_fail}")
            if consec_fail >= CONSEC_FAIL_TRIP:
                print(f"[EXIT] circuit-breaker tripped after {consec_fail} exceptions; cooldown {COOLDOWN_SEC}s")
                time.sleep(COOLDOWN_SEC)
                return None
            time.sleep(1.5)
            continue

    print(f"[FATAL] Provider failed across hosts. Last error: {last_err}", file=sys.stderr)
    slack("CRITICAL", f"[FATAL] provider failed across hosts: {last_err}")
    sys.exit(2)


def flatten_results(raw: Any) -> List[Dict[str, Any]]:
    """Normalize possible shapes to a list of dicts."""
    if raw is None:
        return []
    if isinstance(raw, list):
        if raw and isinstance(raw[0], dict):
            return raw
        if raw and isinstance(raw[0], list):
            return raw[0]
        return []
    if isinstance(raw, dict):
        for key in ("data", "results", "items", "result"):
            v = raw.get(key)
            if isinstance(v, list):
                if v and isinstance(v[0], list):
                    return v[0]
                return v
        if "query" in raw and isinstance(raw["query"], list):
            return raw["query"]
    return []
def map_record(r: Dict[str, Any]) -> Dict[str, Any]:
    """Extract a normalized subset from Outscraper/Places payload."""
    name = r.get("name") or r.get("title") or r.get("company") or r.get("business_name")
    place_id = r.get("place_id") or r.get("google_id") or r.get("cid")
    website = r.get("website") or r.get("site") or r.get("website_url")
    phone = r.get("phone") or r.get("phone_number") or r.get("formatted_phone_number")
    full_address = r.get("formatted_address") or r.get("full_address") or r.get("address")
    rating = r.get("rating") or r.get("stars")

    reviews = (
        r.get("user_ratings_total")
        or r.get("reviews")
        or r.get("reviews_count")
    )

    lat = None
    lng = None
    if isinstance(r.get("gps_coordinates"), dict):
        lat = r["gps_coordinates"].get("latitude")
        lng = r["gps_coordinates"].get("longitude")
    elif isinstance(r.get("location"), dict):
        lat = r["location"].get("lat")
        lng = r["location"].get("lng")
    else:
        lat = r.get("lat")
        lng = r.get("lng")

    city = r.get("city")
    state = r.get("state")
    if not (city and state):
        comps = r.get("address_components") or {}
        if isinstance(comps, dict):
            city = city or comps.get("city")
            state = state or comps.get("state")

    return {
        "company_name": name,
        "place_id": place_id,
        "website_url": website,
        "phone_number": phone,
        "full_address": full_address,
        "city": city,
        "state": state,
        "lat": lat,
        "lng": lng,
        "rating": rating,
        "reviews": reviews,
    }


def estimate_cost(num_calls: int, num_results: int) -> Tuple[float, float, float]:
    """Return (per_call, per_result, estimated_total) based on env cost knobs."""
    per_call = float(os.getenv("OUTSCRAPER_COST_PER_CALL_USD", "0") or 0.0)
    per_result = float(os.getenv("OUTSCRAPER_COST_PER_RESULT_USD", "0") or 0.0)
    est = per_call * max(0, num_calls) + per_result * max(0, num_results)
    return per_call, per_result, est


def guess_vertical_from_query(q: str) -> str:
    """First token of query (alpha only), lowercased."""
    tok = (q or "").split(" ", 1)[0].lower()
    return "".join(ch for ch in tok if ch.isalpha()) or "generic"


# -----------------------------------------------------------------------------
# Main
# -----------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Initial scraper: Outscraper Places v3 → DB (switches via CRM Sheet)"
    )
    # Allow multiple --query flags; if none, exit
    parser.add_argument(
        "--query", action="append", required=True,
        help="Query string; can be repeated, e.g. --query 'plumber toronto'"
    )
    parser.add_argument(
        "--limit", type=int, default=TILE_LIMIT,
        help=f"Max results per query (default {TILE_LIMIT})"
    )
    parser.add_argument(
        "--async", dest="use_async", action="store_true",
        help="Use provider async mode (policy: only when batching many queries)"
    )
    parser.add_argument(
        "--automation", action="store_true",
        help="Automation mode (cron): A3 must be RUN1 to start scraping/writing unless --force-db"
    )
    mx = parser.add_mutually_exclusive_group()
    mx.add_argument(
        "--force-dry", action="store_true",
        help="Bypass A3/B3; always scrape + preview, never write to DB or Outreach_Video_Jobs"
    )
    mx.add_argument(
        "--force-db", action="store_true",
        help="Override A3; scrape and write to DB even if A3 != RUN1"
    )

    # ✅ Parse BEFORE using args anywhere
    args = parser.parse_args()

    api_key = getenv_required("OUTSCRAPER_API_KEY")
    sheet_id = getenv_required("GOOGLE_SHEET_ID_CRM")
    svc = get_sheets_service()


    # -------------------------------------------------------------------------
    # Switches & cap from CRM Sheet
    # -------------------------------------------------------------------------
    start_ok, inject_ok, daily_cap = read_switches_and_cap(svc, sheet_id)

    # Flags
    forcedry = bool(args.force_dry)
    forcedb  = bool(args.force_db)
    automation = bool(args.automation)

    # AUTOMATION semantics:
    # - If automation and A3 is OFF and not --force-db => DO NOT SCRAPE (hard exit)
    if automation and (not start_ok) and (not forcedb):
        msg = f"[EXIT] automation: A3 != RUN1 → not scraping (tz={TZ})"
        print(msg)
        slack("INFO", msg)
        sys.exit(0)

    # Write toggles
    # - DB writes: A3==RUN1 OR --force-db, unless --force-dry
    write_db = ((start_ok or forcedb) and not forcedry)
    # - Outreach_Video_Jobs writes: only when automation AND B3==RUN2 AND not --force-dry
    write_video_jobs = (automation and inject_ok and not forcedry)

    # -------------------------------------------------------------------------
    # Toxic domains from env + optional sheet range
    # -------------------------------------------------------------------------
    env_toxics = {d.strip().lower() for d in os.getenv("TOXIC_DOMAINS", "").split(",") if d.strip()}
    tox_range = os.getenv("TOXIC_DOMAINS_SHEET_RANGE")
    sheet_toxics = read_toxic_domains_from_sheet(svc, sheet_id, tox_range)
    toxic_domains = env_toxics.union(sheet_toxics)

    # -------------------------------------------------------------------------
    # Provider call
    # -------------------------------------------------------------------------
    raw = outscraper_places_v3(args.query, args.limit, api_key, use_async=bool(args.use_async))
    records = flatten_results(raw)
    print(f"[INFO] Provider returned {len(records)} raw records from {len(args.query)} query set(s)")

    # -------------------------------------------------------------------------
    # Cost model enforcement
    # -------------------------------------------------------------------------
    _, _, est_cost = estimate_cost(num_calls=1, num_results=len(records))
    max_cost = os.getenv("MAX_SCRAPE_COST_USD")
    if max_cost is not None and est_cost > float(max_cost):
        msg = f"[EXIT] cost-cap hit: est_cost={est_cost:.2f} > MAX_SCRAPE_COST_USD={float(max_cost):.2f}"
        print(msg)
        slack("CRITICAL", msg)
        sys.exit(0)

    # -------------------------------------------------------------------------
    # Helper: call AFTER building `accepted`
    # -------------------------------------------------------------------------
    def dry_run_or_exit_if_no_writes(accepted_rows: List[Dict[str, Any]]) -> None:
        # If any write path is active, proceed; else preview and exit (manual/dev runs)
        if write_db or write_video_jobs:
            return
        preview = {
            "count": len(accepted_rows),
            "cap": daily_cap,
            "columns": [
                "scraped_at_local","query","place_id","company_name","website_url","phone_number",
                "full_address","city","state","lat","lng","rating","reviews","source","domain",
                "domain_key","flags_json"
            ],
            "row0": accepted_rows[0] if accepted_rows else None,
            "forcedry": forcedry,
            "forcedb": forcedb,
            "automation": automation,
            "sheet_a3_run1": start_ok,
            "sheet_b3_run2": inject_ok,
        }
        reason = "--force-dry" if forcedry else "no writes enabled (A3/B3)"
        print(f"[DRY] Writes disabled ({reason}). Scrape preview:")
        print(json.dumps(preview, indent=2, default=str))
        slack("INFO", f"[DRY] accepted={len(accepted_rows)} cap={daily_cap} query='{args.query[0]}' reason={reason}")
        sys.exit(0)


    # Filtering config
    min_reviews = int(os.getenv("PLACES_REVIEW_MIN", "0") or 0)
    tz_str = str(TZ)
    run_mode = os.getenv("SCRAPER_ENV", "dev")

    # Dedupe scaffolding (sheet-level uniqueness is deferred; this module does not read past output)
    seen_pids: Set[str] = set()
    seen_domains: Set[str] = set()

    # Decide vertical/source tag per first query for now (multi-query will tag per-query downstream)
    primary_vertical = guess_vertical_from_query(args.query[0])
    source_tag_base = f"outscraper:places_v3:{primary_vertical}"
    # Filter / dedupe / accept up to daily cap (per-run cap for now; DB-backed daily rollup later)
    accepted: List[Dict[str, Any]] = []
    rejected_ct = 0

    for r in records:
        m = map_record(r)

        # Require website (phone alone not sufficient)
        dom = normalize_domain(m.get("website_url") or "")
        if not dom:
            rejected_ct += 1
            continue

        # Toxic domain filter
        if dom in toxic_domains:
            rejected_ct += 1
            continue

        # Reviews minimum (hard reject)
        try:
            rev = int(m.get("reviews") or 0)
        except Exception:
            rev = 0
        if rev < min_reviews:
            rejected_ct += 1
            continue

        pid = (m.get("place_id") or "").strip()

        # Dedupe precedence: place_id dominates; domain used if no place_id or as secondary guard
        if pid:
            if pid in seen_pids:
                rejected_ct += 1
                continue
        if dom in seen_domains:
            rejected_ct += 1
            continue

        # Mark as seen
        if pid:
            seen_pids.add(pid)
        seen_domains.add(dom)

        # Domain key (sha1 of normalized domain)
        domain_key = hashlib.sha1(dom.encode("utf-8")).hexdigest()

        # Source tag
        m_source = f"outscraper:places_v3:{primary_vertical}"

        # Flags/metadata (for preview/logs; not persisted yet)
        flags = {
            "reasons_filtered": [],
            "thresholds_hit": {"reviews_min": min_reviews, "cap_enforced": False},
            "domain_key": domain_key,
            "tz": tz_str,
            "run_mode": run_mode,
        }

        accepted.append({
            "scraped_at_local": now_local_iso(),
            "query": None,  # will fill per query mapping when multi-query becomes row-aware
            "place_id": pid,
            "company_name": m.get("company_name") or "",
            "website_url": m.get("website_url") or "",
            "phone_number": m.get("phone_number") or "",
            "full_address": m.get("full_address") or "",
            "city": m.get("city") or "",
            "state": m.get("state") or "",
            "lat": m.get("lat"),
            "lng": m.get("lng"),
            "rating": m.get("rating"),
            "reviews": m.get("reviews"),
            "source": m_source,
            "domain": dom,
            "domain_key": domain_key,   # not part of sheet schema; included for DB write
            "flags_json": flags,        # preview/log only until DB schema finalizes
        })

        # Enforce cap from H3 at runtime (per-run). DB-backed daily accumulation comes later.
        if len(accepted) >= max(0, daily_cap):
            accepted[-1]["flags_json"]["thresholds_hit"]["cap_enforced"] = True
            break

    print(f"[INFO] Accepted {len(accepted)} | Rejected {rejected_ct} | Cap(H3)={daily_cap}")

    # Fill query value for the single/multi query context (current provider response does not echo per-row)
    # Simple heuristic: assign the first query; when tiling/batching is enabled, map per-subrequest.
    for row in accepted:
        if row.get("query") is None:
            row["query"] = args.query[0]

    dry_run_or_exit_if_no_writes(accepted)

    # If we get here, DB writes are enabled. Next section will handle persistence (tables: scrape_cursor, state_queue, leads).
    # NOTE: This initial module does not write to any Google Sheet.
    # -------------------------------------------------------------------------
    # DB Persistence (enabled by Outreach2!B3 == RUN2)
    # -------------------------------------------------------------------------

    if not write_db:
        print("[DRY] Skipping DB writes (A3 != RUN1 or --force-dry).")
    else:
        # Connection config: prefer DATABASE_URL, else PG* envs
        db_url = os.getenv("DATABASE_URL")
        if not db_url:
            pg_host = getenv_required("PGHOST")
            pg_user = getenv_required("PGUSER")
            pg_pass = getenv_required("PGPASSWORD")
            pg_db   = getenv_required("PGDATABASE")
            pg_port = os.getenv("PGPORT", "5432")
            db_url = f"postgresql://{pg_user}:{pg_pass}@{pg_host}:{pg_port}/{pg_db}"

        # Defer import to here so dry-runs don’t require psycopg2
        try:
            import psycopg2
            import psycopg2.extras
        except Exception as e:
            print("[FATAL] Missing psycopg2. Install: pip install psycopg2-binary", file=sys.stderr)
            slack("CRITICAL", "[FATAL] psycopg2 not installed")
            sys.exit(2)

        def db_connect(url: str):
            return psycopg2.connect(url, connect_timeout=10)

        def ensure_leads_table(conn) -> None:
            """
            Ensure 'leads' table matches the scraper schema.
            - Adds any missing columns with correct types (idempotent).
            - Creates required unique indexes (idempotent).
            """
            with conn, conn.cursor() as cur:
                cur.execute("""
                CREATE TABLE IF NOT EXISTS leads (
                    id BIGSERIAL PRIMARY KEY
                );
                -- Columns (add if missing)
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS scraped_at_local TIMESTAMPTZ NOT NULL DEFAULT NOW();
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS query TEXT;
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS place_id TEXT;
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS company_name TEXT;
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS website_url TEXT;
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS phone_number TEXT;
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS full_address TEXT;
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS city TEXT;
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS state TEXT;
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS lat DOUBLE PRECISION;
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS lng DOUBLE PRECISION;
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS rating DOUBLE PRECISION;
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS reviews INTEGER;
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS source TEXT;
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS domain TEXT;
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS domain_key TEXT;
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS flags_json JSONB;
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
                -- === Status lanes ===
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS data_status TEXT
                CHECK (data_status IN ('scraped','deduped','enriched','deduped2','verified','injected_to_sheet'))
                DEFAULT 'scraped';
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS outreach_status TEXT
                CHECK (outreach_status IN ('not_injected','ready','injected_to_sender','sent','video_watched','dead','instant_meeting_book','reply','reply_meeting_booked'))
                DEFAULT 'not_injected';
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS touch_number INTEGER NOT NULL DEFAULT 0;
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS provider_queue_status TEXT
                CHECK (provider_queue_status IN ('not_queued','scheduled','sent'))
                DEFAULT 'not_queued';
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS status_updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
                ALTER TABLE leads ADD COLUMN IF NOT EXISTS client_status TEXT
                CHECK (client_status IN ('prospect','active_client','inactive_client'))
                DEFAULT 'prospect';
                """)
                # Unique indexes (idempotent)
                cur.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS ux_leads_place_id
                    ON leads (place_id) WHERE place_id IS NOT NULL;
                CREATE UNIQUE INDEX IF NOT EXISTS ux_leads_domain_key
                    ON leads (domain_key) WHERE domain_key IS NOT NULL;
                """)

                # Events table (append-only) + index + trigger
                cur.execute("""
                CREATE TABLE IF NOT EXISTS lead_status_events (
                  id BIGSERIAL PRIMARY KEY,
                  lead_id BIGINT NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
                  event TEXT NOT NULL CHECK (event IN (
                    'scraped','deduped','enriched','deduped2','verified','injected_to_sheet',
                    'not_injected','ready','injected_to_sender','sent',
                    'video_watched','dead','instant_meeting_book','reply','reply_meeting_booked',
                    'provider_scheduled','provider_sent',
                    'provider_bounced','provider_failed','provider_open','provider_click','provider_reply'
                  )),
                  touch_number INTEGER,
                  meta JSONB,
                  idempotency_key TEXT,
                  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                  UNIQUE (idempotency_key)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS ux_events_provider_sent_once
                  ON lead_status_events (lead_id, event, touch_number)
                  WHERE event IN ('provider_scheduled','provider_sent');

                CREATE OR REPLACE FUNCTION bump_status_updated_at()
                RETURNS TRIGGER LANGUAGE plpgsql AS $$
                BEGIN
                  NEW.status_updated_at := NOW();
                  RETURN NEW;
                END $$;

                DROP TRIGGER IF EXISTS leads_bump_status ON leads;
                CREATE TRIGGER leads_bump_status
                BEFORE UPDATE OF data_status, outreach_status, provider_queue_status, touch_number, client_status
                ON leads FOR EACH ROW EXECUTE FUNCTION bump_status_updated_at();
                """)


        def insert_leads(conn, rows: List[Dict[str, Any]]) -> int:
            if not rows:
                return 0
            cols = [
                "scraped_at_local","query","place_id","company_name","website_url","phone_number",
                "full_address","city","state","lat","lng","rating","reviews","source","domain",
                "domain_key","flags_json"
            ]
            tmpl = "(" + ",".join([f"%({c})s" for c in cols]) + ")"
            sql = f"""
            INSERT INTO leads ({",".join(cols)})
            VALUES %s
            ON CONFLICT (place_id) WHERE place_id IS NOT NULL DO NOTHING;
            """
            sql2 = f"""
            INSERT INTO leads ({",".join(cols)})
            VALUES %s
            ON CONFLICT (domain_key) WHERE domain_key IS NOT NULL DO NOTHING;
            """
            rows_pid = [r for r in rows if (r.get("place_id") or "").strip()]
            rows_dom = [r for r in rows if not (r.get("place_id") or "").strip()]

            # Wrap JSON so psycopg2 can adapt dicts into JSONB
            def wrap_flags(lst):
                out = []
                for r in lst:
                    rr = r.copy()
                    rr["flags_json"] = psycopg2.extras.Json(rr.get("flags_json"))
                    out.append(rr)
                return out

            rows_pid = wrap_flags(rows_pid)
            rows_dom = wrap_flags(rows_dom)

            inserted = 0
            with conn:
                with conn.cursor() as cur:
                    if rows_pid:
                        psycopg2.extras.execute_values(cur, sql, rows_pid, template=tmpl, page_size=500)
                        inserted += cur.rowcount if cur.rowcount is not None else 0
                with conn.cursor() as cur:
                    if rows_dom:
                        psycopg2.extras.execute_values(cur, sql2, rows_dom, template=tmpl, page_size=500)
                        inserted += cur.rowcount if cur.rowcount is not None else 0
            return inserted

        # Connect, ensure table, insert
        try:
            conn = db_connect(db_url)
        except Exception as e:
            print(f"[FATAL] DB connect error: {e}", file=sys.stderr)
            slack("CRITICAL", f"[FATAL] DB connect error: {e}")
            sys.exit(2)

        try:
            ensure_leads_table(conn)
            n = insert_leads(conn, accepted)
        except Exception as e:
            print(f"[FATAL] DB write error: {e}", file=sys.stderr)
            slack("CRITICAL", f"[FATAL] DB write error: {e}")
            sys.exit(2)
        finally:
            try:
                conn.close()
            except Exception:
                pass

        msg_ok = f"[OK] inserted {n} leads | queries={len(args.query)} | accepted={len(accepted)} | cap={daily_cap}"
        print(msg_ok)
        slack("INFO", msg_ok)

    if write_video_jobs:
        # Schema for Outreach_Video_Jobs is intentionally unspecified at this stage.
        # We only acknowledge the request and skip the write.
        note = "[SKIP] B3==RUN2: Outreach_Video_Jobs write requested, but schema not defined in scraper stage."
        print(note)
        slack("INFO", note)

if __name__ == "__main__":
    # prompt: root@video-outreach-vps:~/outreach#
    #   . .venv/bin/activate
    #   python scrape.py --query "plumber toronto" --limit 50
    main()
