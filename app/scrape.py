#!/usr/bin/env python3
# -*- coding: utf-8 -*-

# stdlib
import os, sys, json, time, math, hashlib, argparse, signal
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple, Set, Iterable
from urllib.parse import urlsplit, urlunsplit, parse_qsl
from zoneinfo import ZoneInfo
from random import random

# third-party (already used in repo)
import requests  # HTTP client
import psycopg2
import psycopg2.extras
import psycopg2.errors  # NEW

# ---- DB timeout classifier (handles both subclass and pgcode paths)
def _is_db_timeout(err: Exception) -> str | None:
    """
    Return 'statement_timeout' or 'lock_timeout' if err matches; else None.
    Handles psycopg2.errors.* and generic psycopg2.Error with pgcode.
    """
    # Direct class checks (psycopg2 >= 2.8)
    if isinstance(err, psycopg2.errors.QueryCanceled):
        return "statement_timeout"  # SQLSTATE 57014
    if isinstance(err, psycopg2.errors.LockNotAvailable):
        return "lock_timeout"       # SQLSTATE 55P03

    # Fallback: any psycopg2.Error with pgcode
    if isinstance(err, psycopg2.Error):
        code = getattr(err, "pgcode", None)
        if code == "57014":
            return "statement_timeout"
        if code == "55P03":
            return "lock_timeout"
    return None

# ===== Configuration / Env (read once) =====
TZ = ZoneInfo(os.getenv("TIMEZONE", "America/Toronto"))
SCRAPER_ENV = os.getenv("SCRAPER_ENV", "prod").lower()
DEBUG = False  # set by CLI
DRY_RUN = False  # set by CLI

# Provider defaults
OUTSCRAPER_API_KEY = os.getenv("OUTSCRAPER_API_KEY", "")
OUTSCRAPER_REGION = os.getenv("OUTSCRAPER_REGION", "us")
OUTSCRAPER_LANGUAGE = os.getenv("OUTSCRAPER_LANGUAGE", "en")
# Async polling knobs (for 202 -> results_location)
OUTSCRAPER_POLL_MAX_SECONDS = float(os.getenv("OUTSCRAPER_POLL_MAX_SECONDS", "90"))
OUTSCRAPER_POLL_STEP_MIN = float(os.getenv("OUTSCRAPER_POLL_STEP_MIN", "0.5"))
OUTSCRAPER_POLL_STEP_MAX = float(os.getenv("OUTSCRAPER_POLL_STEP_MAX", "5.0"))
# Rate limit (QPS)
PLACES_RATE_QPS = float(os.getenv("PLACES_RATE_QPS", "1"))

# Scrape policy
PLACES_REVIEW_MIN = int(os.getenv("PLACES_REVIEW_MIN", "3"))
TOXIC_DOMAINS = set(
    d.strip().lower() for d in os.getenv("TOXIC_DOMAINS", "").split(",") if d.strip()
)

# Grid policy
GRID_RADIUS_KM = float(os.getenv("GRID_RADIUS_KM", "10"))
GRID_OVERLAP = float(os.getenv("GRID_OVERLAP", "2"))

# Budget policy
MAX_SCRAPE_COST_USD = float(os.getenv("MAX_SCRAPE_COST_USD", "0"))
BUDGET_WINDOW_HOURS = int(os.getenv("BUDGET_WINDOW_HOURS", "24"))

# Optional cost model (vendor pricing knobs)
OUTSCRAPER_COST_PER_1K = float(os.getenv("OUTSCRAPER_COST_PER_1K", "0"))  # USD/1000
OUTSCRAPER_MIN_CHARGE = float(os.getenv("OUTSCRAPER_MIN_CHARGE", "0"))     # USD

DATABASE_URL = os.getenv("DATABASE_URL", "")
# --- Timeouts (env-tunable) ---
# --- Run/Tile watchdogs ---
RUN_TIMEOUT_SECS  = int(os.getenv("RUN_TIMEOUT_SECS", "0"))   # whole run; 0=off
TILE_TIMEOUT_SECS = int(os.getenv("TILE_TIMEOUT_SECS", "0"))  # per-tile; 0=off

DB_CONNECT_TIMEOUT_S = int(os.getenv("DB_CONNECT_TIMEOUT_S", "10"))   # seconds
DB_STATEMENT_TIMEOUT_S = int(os.getenv("DB_STATEMENT_TIMEOUT_S", "30"))
DB_LOCK_TIMEOUT_S = int(os.getenv("DB_LOCK_TIMEOUT_S", "5"))

HTTP_CONNECT_TIMEOUT_S = int(os.getenv("HTTP_CONNECT_TIMEOUT_S", "10"))
HTTP_READ_TIMEOUT_S    = int(os.getenv("HTTP_READ_TIMEOUT_S", "30"))

# --- Projection guard (rolling checks) ---
PROJECTION_EVERY_N = int(os.getenv("PROJECTION_EVERY_N", "10"))   # check cadence in tiles
PROJECTION_WINDOW_MIN = float(os.getenv("PROJECTION_WINDOW_MIN", "10"))  # recent window length
SUCCESS_DROP_FRACTION = float(os.getenv("SUCCESS_DROP_FRACTION", "0.20"))  # 20% default

# Canonical statuses (write only these)
STATUS_SCRAPED = "scraped"
STATUS_DEDUPE1 = "dedupe1"
STATUS_LANE = (STATUS_SCRAPED, STATUS_DEDUPE1, "enriched", "dedupe2", "verified", "injected_to_sheet")

_MAX_PROVIDER_ERRORS = 8

# ===== Small utils =====
def now_local() -> datetime:
    return datetime.now(TZ)

def fatal(msg: str, code: int) -> None:
    print(f"[FATAL] {msg}", file=sys.stderr, flush=True)
    sys.exit(code)

def sleep_rate_gate(last_call_ts: List[float]) -> None:
    """Fixed sleep so average QPS <= PLACES_RATE_QPS (no jitter)."""
    if PLACES_RATE_QPS <= 0:
        return
    min_interval = 1.0 / PLACES_RATE_QPS
    now = time.monotonic()
    elapsed = now - last_call_ts[0]
    if elapsed < min_interval:
        time.sleep(min_interval - elapsed)
    last_call_ts[0] = time.monotonic()

def sha1_hex(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()

def idna_hostname(host: str) -> str:
    try:
        return host.encode("idna").decode("ascii")
    except Exception:
        return host.lower()
def canonicalize_website(url: str) -> Tuple[str, str, str, str]:
    """
    Return (website_url_raw, website_url_canonical, domain, domain_key).
    Canonicalization rules:
      - lowercase scheme/host
      - strip params/fragments
      - strip leading 'www.'
      - drop explicit port
      - IDNA/punycode host
    """
    if not url:
        return "", "", "", ""
    raw = url.strip()
    try:
        parts = urlsplit(raw)
        scheme = (parts.scheme or "http").lower()
        host = (parts.hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        host = idna_hostname(host)
        # path normalized (no trailing slash collapse here)
        path = parts.path or ""
        # rebuild without params/query/fragment
        canonical = urlunsplit((scheme, host, path, "", ""))
        domain = host
        domain_key = sha1_hex(domain)
        return raw, canonical, domain, domain_key
    except Exception:
        return raw, "", "", ""

def is_toxic_domain(domain: str) -> bool:
    d = (domain or "").lower()
    if d.startswith("www."):
        d = d[4:]
    return d in TOXIC_DOMAINS

# ===== DB helpers =====
def db_connect() -> psycopg2.extensions.connection:
    if SCRAPER_ENV == "dev":
        # In dev, we don't connect/write; callers must guard.
        raise RuntimeError("DB access disabled in SCRAPER_ENV=dev")
    if not DATABASE_URL:
        fatal("DATABASE_URL not set", 5)
    try:
        # Fail fast if the TCP handshake stalls
        conn = psycopg2.connect(DATABASE_URL, connect_timeout=DB_CONNECT_TIMEOUT_S)
        conn.autocommit = False
        psycopg2.extras.register_default_json(conn)

        # Per-session server-side timeouts (persist across txns)
        cur = conn.cursor()
        # Use interval literals (e.g., '30s', '5s')
        cur.execute("SET statement_timeout = %s", (f"{DB_STATEMENT_TIMEOUT_S}s",))
        cur.execute("SET lock_timeout = %s", (f"{DB_LOCK_TIMEOUT_S}s",))
        conn.commit()
        return conn
    except Exception as e:
        fatal(f"DB connect failed: {e}", 5)

def table_exists(cur, fqname: str) -> bool:
    cur.execute("SELECT to_regclass(%s)", (fqname,))
    return cur.fetchone()[0] is not None

def ensure_schema(conn) -> None:
    cur = conn.cursor()
    # leads
    cur.execute("""
    CREATE TABLE IF NOT EXISTS public.leads (
        id BIGSERIAL PRIMARY KEY,
        scraped_at_local TIMESTAMPTZ,
        query TEXT,
        place_id TEXT UNIQUE,
        company_name TEXT,
        website_url_raw TEXT,
        website_url_canonical TEXT,
        website_url TEXT,
        phone_number TEXT,
        full_address TEXT,
        city TEXT,
        state TEXT,
        lat DOUBLE PRECISION,
        lng DOUBLE PRECISION,
        rating DOUBLE PRECISION,
        reviews INT,
        source TEXT,
        domain TEXT,
        domain_key TEXT UNIQUE,
        flags_json JSONB,
        data_status TEXT
            CHECK (data_status IS NULL OR data_status IN
                ('scraped','dedupe1','enriched','dedupe2','verified','injected_to_sheet',
                 'deduped','deduped2'))  -- allow legacy during migration
    );
    """)
    # lead_status_events
    cur.execute("""
    CREATE TABLE IF NOT EXISTS public.lead_status_events (
        id BIGSERIAL PRIMARY KEY,
        lead_id BIGINT REFERENCES public.leads(id) ON DELETE CASCADE,
        event TEXT NOT NULL,
        touch INT NULL,
        meta_json JSONB NULL,
        idempotency_key TEXT NOT NULL UNIQUE,
        ts TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    """)
    # scrape_cursor
    cur.execute("""
    CREATE TABLE IF NOT EXISTS public.scrape_cursor (
        state_code TEXT PRIMARY KEY,
        grid_index INT NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    """)
    # backfill columns on old tables
    cur.execute("SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name='lead_status_events'")
    cols = {r[0] for r in cur.fetchall()}
    if 'touch' not in cols:
        cur.execute("ALTER TABLE public.lead_status_events ADD COLUMN IF NOT EXISTS touch INT NULL")

    # helpful indexes (idempotent)
    cur.execute("CREATE INDEX IF NOT EXISTS ix_leads_status ON public.leads (data_status)")
    cur.execute("CREATE INDEX IF NOT EXISTS ix_leads_domain_key ON public.leads (domain_key)")
    cur.execute("CREATE INDEX IF NOT EXISTS ix_leads_place_id ON public.leads (place_id)")
    conn.commit()

def upsert_event(cur, lead_id: int, event: str, meta: Optional[Dict[str, Any]] = None) -> None:
    key = f"{lead_id}:{event}"
    cur.execute(
        """
        INSERT INTO public.lead_status_events (lead_id, event, touch, meta_json, idempotency_key)
        VALUES (%s, %s, NULL, %s, %s)
        ON CONFLICT (idempotency_key) DO NOTHING
        """,
        (lead_id, event, json.dumps(meta) if meta else None, key),
    )

def set_status(cur, lead_id: int, status: str) -> None:
    if status not in STATUS_LANE:
        raise ValueError(f"non-canonical status: {status}")
    cur.execute("UPDATE public.leads SET data_status=%s WHERE id=%s", (status, lead_id))

def insert_lead_tx(cur, row: Dict[str, Any]) -> Tuple[Optional[int], bool, Optional[str]]:
    """
    Conflict-safe upsert by place_id.
    Returns (lead_id, inserted, reason) where reason ∈ {'dup_place','dup_domain','updated', None}.
    - On existing place_id: UPDATE selected fields (no data_status changes).
    - On new row: INSERT with ON CONFLICT DO NOTHING.
    """
    # Always stamp a scrape time; only set data_status on fresh insert
    payload = dict(row)
    payload["scraped_at_local"] = now_local()

    pid = (row.get("place_id") or "").strip()

    # 1) If place_id exists, UPDATE (refresh selected fields), do NOT touch data_status
    if pid:
        cur.execute("SELECT id FROM public.leads WHERE place_id=%s ORDER BY id ASC LIMIT 1", (pid,))
        r = cur.fetchone()
        if r:
            lead_id = int(r[0])
            # Update only if newer / non-null; keep data_status as-is
            cur.execute(
                """
                UPDATE public.leads SET
                    scraped_at_local       = GREATEST(scraped_at_local, %(scraped_at_local)s),
                    query                  = COALESCE(%(query)s, query),
                    company_name           = COALESCE(%(company_name)s, company_name),
                    website_url_raw        = COALESCE(%(website_url_raw)s, website_url_raw),
                    website_url_canonical  = COALESCE(%(website_url_canonical)s, website_url_canonical),
                    website_url            = COALESCE(%(website_url)s, website_url),
                    phone_number           = COALESCE(%(phone_number)s, phone_number),
                    full_address           = COALESCE(%(full_address)s, full_address),
                    city                   = COALESCE(%(city)s, city),
                    state                  = COALESCE(%(state)s, state),
                    lat                    = COALESCE(%(lat)s, lat),
                    lng                    = COALESCE(%(lng)s, lng),
                    rating                 = COALESCE(%(rating)s, rating),
                    reviews                = COALESCE(%(reviews)s, reviews),
                    source                 = COALESCE(%(source)s, source),
                    domain                 = COALESCE(%(domain)s, domain),
                    domain_key             = COALESCE(%(domain_key)s, domain_key),
                    flags_json             = COALESCE(%(flags_json)s, flags_json)
                WHERE id=%(lead_id)s
                """,
                {**payload, "lead_id": lead_id},
            )
            upsert_event(cur, lead_id, "scraped_update", {"source": payload.get("source"), "query": payload.get("query")})
            return lead_id, False, "updated"

    # 2) Try INSERT for new place_id; only inserts set data_status
    payload_insert = dict(payload)
    payload_insert["data_status"] = STATUS_SCRAPED
    cur.execute(
        """
        INSERT INTO public.leads (
            scraped_at_local, query, place_id, company_name,
            website_url_raw, website_url_canonical, website_url,
            phone_number, full_address, city, state, lat, lng,
            rating, reviews, source, domain, domain_key, flags_json, data_status
        ) VALUES (
            %(scraped_at_local)s, %(query)s, %(place_id)s, %(company_name)s,
            %(website_url_raw)s, %(website_url_canonical)s, %(website_url)s,
            %(phone_number)s, %(full_address)s, %(city)s, %(state)s, %(lat)s, %(lng)s,
            %(rating)s, %(reviews)s, %(source)s, %(domain)s, %(domain_key)s, %(flags_json)s, %(data_status)s
        )
        ON CONFLICT DO NOTHING
        RETURNING id
        """,
        payload_insert,
    )
    rowid = cur.fetchone()
    if rowid:
        lead_id = int(rowid[0])
        # Stay consistent with your state machine: mark scraped on fresh insert
        set_status(cur, lead_id, STATUS_SCRAPED)
        upsert_event(cur, lead_id, "scraped", {"source": payload.get("source"), "query": payload.get("query")})
        return lead_id, True, None

    # 3) Not inserted => figure out which unique blocked us
    lead_id: Optional[int] = None
    dup_reason: Optional[str] = None
    if pid:
        cur.execute("SELECT id FROM public.leads WHERE place_id=%s ORDER BY id ASC LIMIT 1", (pid,))
        r = cur.fetchone()
        if r:
            lead_id = int(r[0])
            dup_reason = "dup_place"
    if lead_id is None:
        dkey = (row.get("domain_key") or "").strip()
        if dkey:
            cur.execute("SELECT id FROM public.leads WHERE domain_key=%s ORDER BY id ASC LIMIT 1", (dkey,))
            r = cur.fetchone()
            if r:
                lead_id = int(r[0])
                dup_reason = "dup_domain"
    return lead_id, False, dup_reason

def _promote_canonical_dedupe1(cur, domain_key: str) -> None:
    """
    Mark canonical (lowest id) for a domain_key via event only.
    Avoid data_status transitions (DB trigger rejects 'dedupe1').
    """
    if not domain_key:
        return
    cur.execute("SELECT id FROM public.leads WHERE domain_key=%s ORDER BY id ASC LIMIT 1", (domain_key,))
    row = cur.fetchone()
    if not row:
        return
    lead_id = int(row[0])
    # Event for audit; DO NOT set data_status here.
    upsert_event(cur, lead_id, "dedupe1", {"domain_key": domain_key, "note": "canonical mark (no status change)"})

# ===== Spend / Budget =====
def window_spend_usd(cur, hours: int) -> float:
    if MAX_SCRAPE_COST_USD <= 0 or hours <= 0:
        return 0.0
    if not table_exists(cur, "public.spend_ledger"):
        return 0.0
    cur.execute(
        """
        SELECT COALESCE(SUM(cost_usd),0.0)
        FROM public.spend_ledger
        WHERE script='scrape' AND ts >= (now() - (%s || ' hours')::interval)
        """,
        (hours,),
    )
    return float(cur.fetchone()[0] or 0.0)

def log_spend(cur, qty: int, cost_usd: float) -> None:
    try:
        if not table_exists(cur, "public.spend_ledger"):
            return
        cur.execute(
            "INSERT INTO public.spend_ledger (script, qty, cost_usd, ts) VALUES (%s,%s,%s,now())",
            ("scrape", int(qty), float(cost_usd)),
        )
    except Exception:
        pass
# ===== Provider wrapper / cost model =====
class ProviderAuthError(Exception):
    pass

class ProviderUnavailable(Exception):
    pass

_LAST_CALL_TS = [0.0]

def _compute_call_cost(count: int) -> float:
    """Cost per call using OUTSCRAPER_COST_PER_1K and MIN_CHARGE."""
    if OUTSCRAPER_COST_PER_1K <= 0:
        return 0.0
    cost = (max(0, int(count)) / 1000.0) * OUTSCRAPER_COST_PER_1K
    if OUTSCRAPER_MIN_CHARGE > 0:
        cost = max(cost, OUTSCRAPER_MIN_CHARGE)
    return round(cost, 6)

def _with_backoff_request(method: str,
                          url: str,
                          headers: Dict[str, str],
                          params: Dict[str, Any],
                          timeout: int = 25,
                          session: Optional[requests.Session] = None) -> requests.Response:
    """HTTP with backoff: 0.5s -> 1s -> 2s. Maps 401/403 to auth error, 429/5xx retried."""
    delays = [0.5, 1.0, 2.0]
    last_exc: Optional[Exception] = None
    client = session or requests
    for i, delay in enumerate(delays, start=1):
        sleep_rate_gate(_LAST_CALL_TS)
        try:
            resp = client.request(method=method, url=url, headers=headers, params=params, timeout=timeout)
            if resp.status_code in (401, 403):
                raise ProviderAuthError(f"provider auth/forbidden {resp.status_code}: {resp.text[:200]}")
            if resp.status_code in (429, 500, 502, 503, 504):
                last_exc = ProviderUnavailable(f"provider {resp.status_code}: {resp.text[:160]}")
                if DEBUG:
                    print(f"[provider][retry {i}/3] {last_exc}", flush=True)
            else:
                resp.raise_for_status()
                return resp
        except ProviderAuthError:
            raise
        except requests.RequestException as e:
            last_exc = e
            if DEBUG:
                print(f"[provider][retry {i}/3] network error: {e}", flush=True)
        time.sleep(delay * (0.8 + random() * 0.4)) # add jitter
    if isinstance(last_exc, ProviderAuthError):
        raise last_exc
    raise ProviderUnavailable(str(last_exc) if last_exc else "provider unavailable")

def _fake_payload_for_tile(state_code: str, grid_index: int, lat: float, lng: float) -> List[Dict[str, Any]]:
    """Deterministic tiny payload for dry-run/dev; no randomness."""
    seed = int(sha1_hex(f"{state_code}:{grid_index}")[:8], 16)
    # derive 2-3 records deterministically
    n = 2 + (seed % 2)
    out: List[Dict[str, Any]] = []
    for k in range(n):
        delta = ((seed >> (k * 3)) & 0xFF) / 10000.0
        name = f"Plumber {state_code}-{grid_index}-{k}"
        site = f"http://plumb{(seed % 97)+1}.example.com"
        out.append({
            "place_id": f"dry_{state_code}_{grid_index}_{k}",
            "name": name,
            "site": site,
            "phone": f"+1-555-{(seed % 9000)+1000}",
            "full_address": f"{(seed % 999)+1} Main St, City{(seed%50)}, {state_code}",
            "city": f"City{(seed%50)}",
            "state": state_code,
            "lat": round(lat + delta/10.0, 6),
            "lng": round(lng - delta/10.0, 6),
            "rating": float(3.5 + ((seed + k) % 15) / 10.0),
            "reviews": int( (seed % 200) + 5 ),
            "website": site,
            "source": "dryrun",
        })
    return out

def _extract_results(payload: Any) -> List[Dict[str, Any]]:
    """
    Outscraper v3 shapes (observed):
      - {"data":[ {...}, ... ]}
      - {"results":[ ... ]} or {"items":[ ... ]}
      - {"result":[ ... ]}                     # sometimes singular "result"
      - {"data":[{"data":[ {...}, ... ]}]}     # per-task wrapper
      - {"data":[[ {...}, ... ]]}              # list-of-lists
      - {"data":{"data":[ ... ]}}              # nested dict->list
      - {"result":{"items":[ ... ]}}           # nested dict->list
      - [ {...}, ... ] or [ [ {...}, ... ] ]   # raw lists
    Always return a FLAT list[dict].
    """
    def _flatten_list(lst: List[Any]) -> List[Dict[str, Any]]:
        flat: List[Dict[str, Any]] = []
        for el in lst:
            if isinstance(el, list):
                for x in el:
                    if isinstance(x, dict):
                        flat.append(x)
            elif isinstance(el, dict):
                flat.append(el)
        return flat

    if payload is None:
        return []

    # Raw list
    if isinstance(payload, list):
        return _flatten_list(payload)

    if not isinstance(payload, dict):
        return []

    # Try common keys (including singular "result")
    for key in ("data", "results", "items", "result"):
        v = payload.get(key)
        if isinstance(v, list):
            if not v:
                return []
            first = v[0]
            # per-task wrapper: {"data":[{"data":[...]}]}
            if isinstance(first, dict) and isinstance(first.get("data"), list):
                return _flatten_list(first["data"])
            # list-of-lists: {"data":[[...]]}
            if isinstance(first, list):
                return _flatten_list(v)
            # direct list of dicts
            return _flatten_list(v)

        # Nested dict holding the actual list: {"data":{"data":[...]}} or {"result":{"items":[...]}}
        if isinstance(v, dict):
            for subkey in ("data", "results", "items"):
                subv = v.get(subkey)
                if isinstance(subv, list):
                    return _flatten_list(subv)

    return []

def _outscraper_v3_post(queries: List[str], limit: int, session: Optional[requests.Session] = None) -> Any:
    """POST /maps/search-v3 (sync). Tries multiple base URLs like the original."""
    urls = [
        "https://api.app.outscraper.com/maps/search-v3",
        "https://api.cloud.outscraper.com/maps/search-v3",
        "https://api.outscraper.com/maps/search-v3",
    ]
    headers = {
        "X-API-KEY": OUTSCRAPER_API_KEY,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "scraper/1.0",
    }
    payload: Dict[str, Any] = {
        "query": queries,
        "limit": int(max(1, min(100, limit))),
        "async": False,
        "region": OUTSCRAPER_REGION,
        "language": OUTSCRAPER_LANGUAGE,
    }
    sess = session or requests.Session()
    last_err: Optional[str] = None
    for url in urls:
        # up to 3 jittered attempts per base URL
        delays = [0.5, 1.0, 2.0]
        for i, delay in enumerate(delays, start=1):
            try:
                sleep_rate_gate(_LAST_CALL_TS)
                resp = sess.post(
                    url,
                    headers=headers,
                    json=payload,
                    timeout=(HTTP_CONNECT_TIMEOUT_S, HTTP_READ_TIMEOUT_S),
                )
                if resp.status_code in (401, 403):
                    raise ProviderAuthError(f"provider auth/forbidden {resp.status_code}: {resp.text[:200]}")
                if resp.status_code in (429, 500, 502, 503, 504):
                    last_err = f"{resp.status_code} {resp.reason}"
                    if DEBUG:
                        print(f"[provider][retry {i}/3 on {url}] {last_err}", flush=True)
                    # jittered backoff (0.8–1.2x)
                    time.sleep(delay * (0.8 + random() * 0.4))
                    continue
                resp.raise_for_status()
                return resp.json()
            except ProviderAuthError:
                raise
            except requests.RequestException as e:
                last_err = f"net: {e}"
                if DEBUG:
                    print(f"[provider][retry {i}/3 on {url}] {last_err}", flush=True)
                time.sleep(delay * (0.8 + random() * 0.4))
                continue
    # exhausted all base URLs and attempts
    raise ProviderUnavailable(last_err or "provider unavailable")

def outscraper_search_plumber_near(state_code: str, grid_index: int, lat: float, lng: float, limit: int = 50) -> Tuple[str, List[Dict[str, Any]], Optional[str]]:
    """
    Returns (query_str, results, error_text).
    Uses Outscraper v3 sync POST like the original worker to avoid async 202 polling.
    """
    query = f"plumber {state_code} near {lat:.6f},{lng:.6f}"
    if SCRAPER_ENV == "dev" or DRY_RUN:
        results = _fake_payload_for_tile(state_code, grid_index, lat, lng)
        if DEBUG:
            print(f"[provider][dry] {query} -> {len(results)} results", flush=True)
        return query, results, None

    if not OUTSCRAPER_API_KEY:
        return query, [], "OUTSCRAPER_API_KEY not set"

    try:
        raw = _outscraper_v3_post([query], limit)
        results = _extract_results(raw)
        if DEBUG:
            print(f"[provider] parsed {len(results)} results", flush=True)
        if not isinstance(results, list):
            results = []
        return query, results, None
    except ProviderAuthError as e:
        print(f"[error] provider auth error: {e}", file=sys.stderr, flush=True)
        sys.exit(3)
    except ProviderUnavailable as e:
        if DEBUG:
            print(f"[provider][fail] {e}", flush=True)
        return query, [], str(e)
    except Exception as e:
        if DEBUG:
            print(f"[provider][unexpected] {e}", flush=True)
        return query, [], str(e)

def _maybe_projection_abort(
    metrics: List[Tuple[float, int, int, float]],
    tiles_remaining: int,
    conn_opt: Optional[psycopg2.extensions.connection],
    counters: Dict[str, int],
    baseline_holder: Dict[str, float],
) -> None:
    """
    metrics: list of (ts, accepted_rows, total_results, call_cost) per tile
    baseline_holder: dict used to store 'success_baseline' across calls
    """
    if PROJECTION_EVERY_N <= 0 or not metrics:
        return

    # Take last N tiles as the "recent window"
    recent = metrics[-PROJECTION_EVERY_N:]
    # Also ensure the time coverage is >= PROJECTION_WINDOW_MIN
    if (recent[-1][0] - recent[0][0]) < (PROJECTION_WINDOW_MIN * 60.0):
        return

    # Aggregate recent window
    tot_accepted = sum(a for _, a, _, _ in recent)
    tot_results  = sum(t for _, _, t, _ in recent)
    tot_cost     = sum(c for _, _, _, c in recent)
    avg_cost_per_tile = (tot_cost / len(recent)) if recent else 0.0

    # --- Cost projection guard ---
    # Estimate dollars to finish the CURRENT run’s remaining tiles using recent avg
    projected_cost_remaining = avg_cost_per_tile * float(max(0, tiles_remaining))

    if MAX_SCRAPE_COST_USD > 0:
        spent_window = 0.0
        if conn_opt is not None:
            try:
                cur = conn_opt.cursor()
                spent_window = window_spend_usd(cur, BUDGET_WINDOW_HOURS)
                cur.connection.rollback()
            except Exception:
                # best-effort read; fail-open
                try:
                    conn_opt.rollback()
                except Exception:
                    pass

        # More conservative than spec: consider (spent + projected) vs cap
        if (spent_window + projected_cost_remaining) > MAX_SCRAPE_COST_USD:
            # Print current counters before abort
            _print_summary(counters, tiles_processed=0, tiles_remaining=tiles_remaining, state_code="--", t0=time.time())
            fatal("projection breach: budget (spent + projected) exceeds MAX_SCRAPE_COST_USD", 2)

    # --- Success-rate guard ---
    # Define success% = accepted_rows / total_results (when total_results>0)
    if tot_results <= 0:
        return

    recent_success = float(tot_accepted) / float(max(1, tot_results))

    # Initialize baseline once we have our first full window
    if "success_baseline" not in baseline_holder:
        baseline_holder["success_baseline"] = recent_success
        return

    baseline = baseline_holder.get("success_baseline", recent_success)
    # Only trip if recent is down by more than configured fraction
    if recent_success < (1.0 - SUCCESS_DROP_FRACTION) * baseline:
        fatal("projection breach: success% dropped > configured threshold", 2)

# ===== Geo / Grid helpers =====
KM_PER_DEG_LAT = 110.574  # approx
KM_PER_DEG_LON_AT_EQUATOR = 111.320  # scaled by cos(lat)

def _deg_lon_per_km(lat_deg: float) -> float:
    # Avoid division by zero near poles
    c = math.cos(math.radians(max(-89.9, min(89.9, lat_deg))))
    return 1.0 / (KM_PER_DEG_LON_AT_EQUATOR * max(1e-6, c))

def _deg_lat_per_km() -> float:
    return 1.0 / KM_PER_DEG_LAT

def _load_state_geometry(state_code: str) -> Tuple[List[List[Tuple[float, float]]], Tuple[float, float, float, float]]:
    """
    Load polygon(s) for a state from assets/us_states.geojson.
    Returns (polygons, bbox) where:
      - polygons: list of rings (list of (lon,lat)); multipolygons flattened
      - bbox: (min_lon, min_lat, max_lon, max_lat)
    """
    path = os.path.join(os.path.dirname(__file__), "..", "assets", "us_states.geojson")
    path = os.path.abspath(path)
    try:
        with open(path, "r", encoding="utf-8") as f:
            gj = json.load(f)
    except Exception as e:
        fatal(f"failed to read geojson at {path}: {e}", 5)

    features = gj.get("features") or []
    target = None
    for ft in features:
        props = ft.get("properties") or {}
        if (props.get("STUSPS") or props.get("stusps")) == state_code:
            target = ft
            break
    if not target:
        fatal(f"state code not found in geojson: {state_code}", 5)

    geom = target.get("geometry") or {}
    gtype = geom.get("type")
    coords = geom.get("coordinates")
    if not coords:
        fatal(f"missing geometry coordinates for state {state_code}", 5)

    polygons: List[List[Tuple[float, float]]] = []
    if gtype == "Polygon":
        # coords: [ [ [lon,lat], ... ] , hole?, ... ]
        outer = coords[0]
        polygons.append([(float(x), float(y)) for x, y in outer])
    elif gtype == "MultiPolygon":
        for poly in coords:
            outer = poly[0]
            polygons.append([(float(x), float(y)) for x, y in outer])
    else:
        fatal(f"unsupported geometry type {gtype} for state {state_code}", 5)

    min_lon = min(min(p[0] for p in ring) for ring in polygons)
    max_lon = max(max(p[0] for p in ring) for ring in polygons)
    min_lat = min(min(p[1] for p in ring) for ring in polygons)
    max_lat = max(max(p[1] for p in ring) for ring in polygons)
    return polygons, (min_lon, min_lat, max_lon, max_lat)

def _point_in_ring(lon: float, lat: float, ring: List[Tuple[float, float]]) -> bool:
    """Ray casting algorithm; ring is [(lon,lat), ...]"""
    inside = False
    n = len(ring)
    for i in range(n):
        x1, y1 = ring[i]
        x2, y2 = ring[(i + 1) % n]
        # check if edge crosses horizontal ray to the right of point
        if ((y1 > lat) != (y2 > lat)):
            xinters = (x2 - x1) * (lat - y1) / (y2 - y1 + 1e-12) + x1
            if xinters >= lon:
                inside = not inside
    return inside

def _point_in_polygons(lon: float, lat: float, polygons: List[List[Tuple[float, float]]]) -> bool:
    for ring in polygons:
        if _point_in_ring(lon, lat, ring):
            return True
    return False

def _state_to_code(s: Optional[str]) -> Optional[str]:
    """Normalize provider state text to USPS 2-letter code."""
    if not s:
        return None
    s = s.strip().upper()
    # Common noisy forms
    if len(s) == 2 and s.isalpha():
        return s
    s = s.replace(".", "").replace(",", " ").strip()
    # Full names → codes
    NAME2CODE = {
        "ALABAMA":"AL","ALASKA":"AK","ARIZONA":"AZ","ARKANSAS":"AR","CALIFORNIA":"CA","COLORADO":"CO","CONNECTICUT":"CT","DELAWARE":"DE",
        "FLORIDA":"FL","GEORGIA":"GA","HAWAII":"HI","IDAHO":"ID","ILLINOIS":"IL","INDIANA":"IN","IOWA":"IA","KANSAS":"KS","KENTUCKY":"KY",
        "LOUISIANA":"LA","MAINE":"ME","MARYLAND":"MD","MASSACHUSETTS":"MA","MICHIGAN":"MI","MINNESOTA":"MN","MISSISSIPPI":"MS","MISSOURI":"MO",
        "MONTANA":"MT","NEBRASKA":"NE","NEVADA":"NV","NEW HAMPSHIRE":"NH","NEW JERSEY":"NJ","NEW MEXICO":"NM","NEW YORK":"NY","NORTH CAROLINA":"NC",
        "NORTH DAKOTA":"ND","OHIO":"OH","OKLAHOMA":"OK","OREGON":"OR","PENNSYLVANIA":"PA","RHODE ISLAND":"RI","SOUTH CAROLINA":"SC",
        "SOUTH DAKOTA":"SD","TENNESSEE":"TN","TEXAS":"TX","UTAH":"UT","VERMONT":"VT","VIRGINIA":"VA","WASHINGTON":"WA","WEST VIRGINIA":"WV",
        "WISCONSIN":"WI","WYOMING":"WY","DISTRICT OF COLUMBIA":"DC","WASHINGTON DC":"DC"
    }
    if s in NAME2CODE:
        return NAME2CODE[s]
    # Try extracting trailing 2-letter token (e.g., "Miami FL", "FL USA")
    parts = [p for p in s.split() if p.isalpha()]
    if parts:
        tail = parts[-1]
        if len(tail) == 2 and tail.isalpha():
            return tail.upper()
    return None

def _in_state_record(polygons: List[List[Tuple[float, float]]], row: Dict[str, Any]) -> bool:
    """
    True if the row coords land inside the target state's polygons.
    Fallback: if coords missing, require a non-empty state code.
    """
    lat = row.get("lat"); lng = row.get("lng")
    if isinstance(lat, (int, float)) and isinstance(lng, (int, float)):
        return _point_in_polygons(float(lng), float(lat), polygons)
    # No coords? Don’t reject on geo. Let other filters handle it.
    return True

def build_state_grid(state_code: str) -> List[Tuple[float, float]]:
    """
    Build row-major grid over state polygon:
      - lat desc (north->south), lon asc (west->east)
      - step_km = GRID_RADIUS_KM - GRID_OVERLAP (>= 0.1)
      - lon step scaled by cos(lat)
    Returns list of (lat, lon) centers inside polygon.
    """
    polygons, (min_lon, min_lat, max_lon, max_lat) = _load_state_geometry(state_code)
    step_km = max(0.1, GRID_RADIUS_KM - GRID_OVERLAP)
    dlat = _deg_lat_per_km() * step_km

    tiles: List[Tuple[float, float]] = []
    lat = max_lat
    while lat >= (min_lat - 1e-9):
        # per-row lon step
        dlon = _deg_lon_per_km(lat) * step_km
        if dlon <= 0 or not math.isfinite(dlon):
            dlon = 0.01  # fallback small step
        lon = min_lon
        while lon <= (max_lon + 1e-9):
            if _point_in_polygons(lon, lat, polygons):
                tiles.append((round(lat, 6), round(lon, 6)))
            lon += dlon
        lat -= dlat
    if DEBUG:
        print(f"[grid] state={state_code} tiles={len(tiles)} bbox=({min_lat:.4f},{min_lon:.4f})-({max_lat:.4f},{max_lon:.4f}) step_km={step_km}", flush=True)
    return tiles

def _smoke_build_grid(state_code: str) -> int:
    return len(build_state_grid(state_code))
# ===== Mapping / Filters / Inserts =====
def _get_first(d: Dict[str, Any], *keys: str, default: Any = None) -> Any:
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    return default

def map_record(query: str, rec: Dict[str, Any]) -> Dict[str, Any]:
    """Map provider record -> leads row dict (without id)."""
    place_id = str(_get_first(rec, "place_id", "placeId", "google_id", "googleId", "google_place_id", "id", default="") or "").strip()
    company = str(_get_first(rec, "name", "title", default="") or "").strip()
    phone = str(_get_first(rec, "phone", "phone_number", "formatted_phone_number", default="") or "").strip()
    full_address = str(_get_first(rec, "full_address", "address", "formatted_address", default="") or "").strip()
    city = str(_get_first(rec, "city", default="") or "").strip()
    state = str(_get_first(rec, "state", "region", "state_code", "short_state", "administrative_area_level_1", "province", default="") or "").strip()
    lat = _get_first(rec, "lat", "latitude", default=None)
    lng = _get_first(rec, "lng", "longitude", default=None)
    try:
        lat = float(lat) if lat is not None else None
        lng = float(lng) if lng is not None else None
    except Exception:
        lat = lat if isinstance(lat, (int, float)) else None
        lng = lng if isinstance(lng, (int, float)) else None
    # Treat impossible/sentinel coords as missing so geo gate uses text fallback
    if lat is not None and lng is not None:
        if (lat == 0.0 and lng == 0.0) or not (15.0 <= lat <= 50.0 and -130.0 <= lng <= -60.0):
            lat = None
            lng = None
    rating = _get_first(rec, "rating", "rating_value", default=None)
    try:
        rating = float(rating) if rating is not None else None
    except Exception:
        rating = None
    reviews = _get_first(rec, "reviews", "reviews_count", "user_ratings_total", default=None)
    try:
        reviews = int(reviews) if reviews is not None else None
    except Exception:
        reviews = None
    website = str(_get_first(rec, "site", "website", "website_url", "website_link", "url", "link", "domain", default="") or "").strip()
    raw, canonical, domain, domain_key = canonicalize_website(website)

    return {
        "scraped_at_local": now_local(),
        "query": query,
        "place_id": place_id,
        "company_name": company,
        "website_url_raw": raw,
        "website_url_canonical": canonical,
        "website_url": canonical,
        "phone_number": phone,
        "full_address": full_address,
        "city": city,
        "state": state,
        "lat": lat,
        "lng": lng,
        "rating": rating,
        "reviews": reviews,
        "source": "outscraper" if SCRAPER_ENV == "prod" and not DRY_RUN else "dryrun",
        "domain": domain,
        "domain_key": domain_key,
        "flags_json": None,
        "data_status": STATUS_SCRAPED,
    }

def filter_row(row: Dict[str, Any], seen_place: Set[str], seen_domain: Set[str]) -> Tuple[bool, Optional[str]]:
    """Return (accept, reject_reason). Reasons: no_website, low_reviews, toxic, dup_place, dup_domain."""
    if not row.get("website_url_canonical"):
        return False, "no_website"
    if row.get("reviews") is None or int(row["reviews"]) < PLACES_REVIEW_MIN:
        return False, "low_reviews"
    if is_toxic_domain(row.get("domain", "")):
        return False, "toxic"
    pid = (row.get("place_id") or "").strip()
    if pid:
        if pid in seen_place:
            return False, "dup_place"
    dk = (row.get("domain_key") or "").strip()
    if dk:
        if dk in seen_domain:
            return False, "dup_domain"
    # mark per-run dedupe
    if pid:
        seen_place.add(pid)
    if dk:
        seen_domain.add(dk)
    return True, None

def prepare_rows(query: str, results: List[Dict[str, Any]], state_code: Optional[str], seen_place: Set[str], seen_domain: Set[str], polygons: Optional[List[List[Tuple[float,float]]]] = None) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    # Track explicit reasons plus safety buckets for anything unexpected
    buckets: Dict[str, int] = {
        "no_website": 0,
        "low_reviews": 0,
        "toxic": 0,
        "dup_place": 0,
        "dup_domain": 0,
        "out_of_state": 0,    # geo-filtered out
        "malformed": 0,       # non-dict records etc.
        "unknown": 0,         # any reject reason we don't recognize
    }

    accepted: List[Dict[str, Any]] = []
    for rec in results:
        if not isinstance(rec, dict):
            buckets["malformed"] += 1
            continue

        row = map_record(query, rec)
        # Geo sanity: inside polygons OR textual state match (normalized)
        if polygons is not None and not _in_state_record(polygons, row):
            st_code = _state_to_code(row.get("state"))
            # also try to parse from full_address (e.g., "Miami, Florida" or "... FL 33101")
            if not st_code:
                st_code = _state_to_code(row.get("full_address"))
            if not state_code or (st_code is not None and st_code == state_code):
                pass  # accept textual match
            else:
                buckets["out_of_state"] = buckets.get("out_of_state", 0) + 1  # provider drift / cross-state
                if DEBUG:
                    print(f"[geo] reject: st_raw={row.get('state')!r} addr={row.get('full_address')!r} lat={row.get('lat')} lng={row.get('lng')}", flush=True)
                continue

        try:
            ok, reason = filter_row(row, seen_place, seen_domain)
        except Exception:
            buckets["malformed"] += 1
            continue

        if ok:
            accepted.append(row)
        else:
            if reason in buckets:
                buckets[reason] += 1
            else:
                buckets["unknown"] += 1

    return accepted, buckets

def _select_existing_lead(cur, place_id: str, domain_key: str) -> Optional[int]:
    if place_id:
        cur.execute("SELECT id FROM public.leads WHERE place_id=%s ORDER BY id ASC LIMIT 1", (place_id,))
        r = cur.fetchone()
        if r:
            return int(r[0])
    if domain_key:
        cur.execute("SELECT id FROM public.leads WHERE domain_key=%s ORDER BY id ASC LIMIT 1", (domain_key,))
        r = cur.fetchone()
        if r:
            return int(r[0])
    return None

def _post_insert_dedupe(cur, anchor_lead_id: int, place_id: Optional[str], domain_key: Optional[str]) -> Optional[int]:
    """Record dedupe event(s) when duplicates exist. No status transitions."""
    # by place_id
    if place_id:
        cur.execute("SELECT id FROM public.leads WHERE place_id=%s ORDER BY id ASC", (place_id,))
        ids = [int(r[0]) for r in cur.fetchall()]
        if len(ids) > 1:
            canon = ids[0]
            upsert_event(cur, canon, "dedupe1", {"place_id": place_id, "note": "canonical mark (no status change)"})
            return canon
    # by domain_key
    if domain_key:
        cur.execute("SELECT id FROM public.leads WHERE domain_key=%s ORDER BY id ASC", (domain_key,))
        ids = [int(r[0]) for r in cur.fetchall()]
        if len(ids) > 1:
            canon = ids[0]
            upsert_event(cur, canon, "dedupe1", {"domain_key": domain_key, "note": "canonical mark (no status change)"})
            return canon
    return None

# ===== Budget guard / Cursor helpers / Tile processing =====
def _ensure_budget_or_exit(conn) -> None:
    if MAX_SCRAPE_COST_USD <= 0:
        return
    cur = conn.cursor()
    spent = window_spend_usd(cur, BUDGET_WINDOW_HOURS)
    if spent >= MAX_SCRAPE_COST_USD:
        conn.rollback()
        fatal(f"budget exhausted: spent=${spent:.2f} >= cap=${MAX_SCRAPE_COST_USD:.2f} in last {BUDGET_WINDOW_HOURS}h", 2)
    conn.rollback()  # read-only

def _midrun_budget_hit(conn) -> bool:
    if MAX_SCRAPE_COST_USD <= 0:
        return False
    cur = conn.cursor()
    spent = window_spend_usd(cur, BUDGET_WINDOW_HOURS)
    conn.rollback()
    return spent >= MAX_SCRAPE_COST_USD

def _load_cursor(cur, state_code: str) -> int:
    try:
        cur.execute(
            "SELECT grid_index FROM public.scrape_cursor WHERE state_code=%s",
            (state_code,),
        )
        r = cur.fetchone()
        return int(r[0]) if r and r[0] is not None else 0
    except Exception as e:
        # Clear aborted txn if we hit a timeout, then fail-open (start at 0)
        try:
            cur.connection.rollback()
        except Exception:
            pass
        kind = _is_db_timeout(e)
        if kind:
            if DEBUG:
                print(f"[cursor] {kind} reading cursor {state_code}: {e}", flush=True)
            return 0
        # Not a timeout? keep it loud.
        raise

def _load_cursor_safe(conn, state_code: str, default_index: int = 0) -> int:
    """
    Read scrape_cursor.grid_index for state_code. On statement/lock timeout:
    - rollback the aborted txn
    - debug-log the timeout
    - return default_index (fail-open)
    Any other DB error: re-raise.
    """
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT grid_index FROM public.scrape_cursor WHERE state_code=%s",
            (state_code,),
        )
        row = cur.fetchone()
        return int(row[0]) if row and row[0] is not None else int(default_index)
    except Exception as e:
        # clear aborted tx so session remains usable
        try:
            conn.rollback()
        except Exception:
            pass
        kind = _is_db_timeout(e)
        if kind:
            if DEBUG:
                print(f"[cursor] {kind} reading cursor {state_code}: {e}", flush=True)
            return int(default_index)
        raise


def _save_cursor(conn, state_code: str, grid_index: int) -> None:
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO public.scrape_cursor (state_code, grid_index, updated_at)
            VALUES (%s,%s, now())
            ON CONFLICT (state_code) DO UPDATE SET grid_index=EXCLUDED.grid_index, updated_at=now()
            """,
            (state_code, int(grid_index)),
        )
        conn.commit()
    except Exception as e:
        kind = _is_db_timeout(e)
        conn.rollback()
        if kind == "statement_timeout":
            if DEBUG:
                print(f"[cursor] statement_timeout saving cursor {state_code}→{grid_index}", flush=True)
            return
        if kind == "lock_timeout":
            if DEBUG:
                print(f"[cursor] lock_timeout saving cursor {state_code}→{grid_index}", flush=True)
            return
        # Non-timeout DB error: re-raise to preserve visibility
        raise

def _process_tile(conn_opt: Optional[psycopg2.extensions.connection],
                  state_code: str,
                  grid_index: int,
                  lat: float,
                  lon: float,
                  seen_place: Set[str],
                  seen_domain: Set[str],
                  counters: Dict[str, int],
                  per_call_limit: int = 50,
                  state_polygons_cache: Dict[str, List[List[Tuple[float,float]]]] = {},
                  metrics_sink: Optional[List[Tuple[float, int, int, float]]] = None) -> None:

    def _emit_metric():
        if metrics_sink is None:
            return
        ts_now = time.time()
        total_results = len(results) if isinstance(results, list) else 0
        accepted_ct = len(accepted_rows) if isinstance(accepted_rows, list) else 0
        metrics_sink.append((ts_now, accepted_ct, total_results, float(call_cost or 0.0)))

    """
    Process one tile: provider call -> map/filter -> insert (if prod & not dry-run).
    Updates counters in-place. Logs spend and enforces mid-run budget.
    """
    # Load & cache state polygons once per state_code for record-level in-state filtering
    if state_code not in state_polygons_cache:
        polys, _ = _load_state_geometry(state_code)
        state_polygons_cache[state_code] = polys
    polygons = state_polygons_cache[state_code]

    query, results, err = outscraper_search_plumber_near(state_code, grid_index, lat, lon, limit=per_call_limit)
    if err:
        counters["provider_fail"] = counters.get("provider_fail", 0) + 1
        return

    # Prepare rows and buckets with dead-tile early-exit
    # Dead-tile policy: abort after 5 consecutive filtered rejects among FILTER_KEYS.
    FILTER_KEYS = {"no_website", "low_reviews", "toxic", "out_of_state"}
    consecutive_filtered_rejects = 0

    buckets: Dict[str, int] = {
        "no_website": 0,
        "low_reviews": 0,
        "toxic": 0,
        "dup_place": 0,
        "dup_domain": 0,
        "out_of_state": 0,
        "malformed": 0,
        "unknown": 0,
    }

    accepted_rows: List[Dict[str, Any]] = []
    for rec in results:
        # Strict type gate
        if not isinstance(rec, dict):
            buckets["malformed"] += 1
            # Non-FILTER_KEYS reject resets the streak
            consecutive_filtered_rejects = 0
            continue

        row = map_record(query, rec)

        # Geo filter (in-state), with textual fallback
        if polygons is not None and not _in_state_record(polygons, row):
            st_code = _state_to_code(row.get("state"))
            if not st_code:
                st_code = _state_to_code(row.get("full_address"))
            if not state_code or (st_code is not None and st_code == state_code):
                pass  # textual match is acceptable
            else:
                buckets["out_of_state"] = buckets.get("out_of_state", 0) + 1
                # FILTER_KEYS reject contributes to the streak
                consecutive_filtered_rejects += 1
                if DEBUG:
                    print(
                        f"[geo] reject: st_raw={row.get('state')!r} addr={row.get('full_address')!r} lat={row.get('lat')} lng={row.get('lng')}",
                        flush=True,
                    )
                if consecutive_filtered_rejects >= 5:
                    if DEBUG:
                        print("[tile][dead] aborted after 5 filtered rejects in a row", flush=True)
                    break
                continue

        try:
            ok, reason = filter_row(row, seen_place, seen_domain)
        except Exception:
            buckets["malformed"] += 1
            # Non-FILTER_KEYS reject resets the streak
            consecutive_filtered_rejects = 0
            continue

        if ok:
            accepted_rows.append(row)
            # Any acceptance resets the streak
            consecutive_filtered_rejects = 0
        else:
            # Tally known/unknown buckets
            if reason in buckets:
                buckets[reason] += 1
            else:
                buckets["unknown"] += 1

            # FILTER_KEYS contribute to streak; others reset it
            if reason in FILTER_KEYS:
                consecutive_filtered_rejects += 1
            else:
                consecutive_filtered_rejects = 0

            if consecutive_filtered_rejects >= 5:
                if DEBUG:
                    print("[tile][dead] aborted after 5 filtered rejects in a row", flush=True)
                break
    for k, v in buckets.items():
        counters[k] = counters.get(k, 0) + int(v)
    counters["rejected_total"] = counters.get("rejected_total", 0) + sum(buckets.values())

    # Log spend + inserts in ONE transaction; make tile resilient to DB hiccups
    call_cost = _compute_call_cost(len(results))
    inserted_here = 0
    db_dup_rejects = 0
    updated_here = 0
    survivor_ids: List[int] = []

    if conn_opt is None or DRY_RUN or SCRAPER_ENV == "dev":
        counters["accepted"] = counters.get("accepted", 0) + len(accepted_rows)
        try:
            _emit_metric()
        finally:
            return

    try:
        cur = conn_opt.cursor()

        # Log spend in the same txn as inserts (no early commit)
        if call_cost > 0:
            log_spend(cur, qty=len(results), cost_usd=call_cost)

        # Inserts / updates
        for row in accepted_rows:
            lead_id, inserted, dup_reason = insert_lead_tx(cur, row)
            if inserted:
                inserted_here += 1
                survivor_ids.append(lead_id)
            elif dup_reason == "dup_place":
                counters["dup_place"] = counters.get("dup_place", 0) + 1
                db_dup_rejects += 1
            elif dup_reason == "dup_domain":
                counters["dup_domain"] = counters.get("dup_domain", 0) + 1
                db_dup_rejects += 1
            elif dup_reason == "updated":
                counters["updated"] = counters.get("updated", 0) + 1
                updated_here += 1
                survivor_ids.append(lead_id)

        # Promote survivors (inserted or updated) to data_status=dedupe1, then emit event
        if survivor_ids:
            cur.execute(
                "UPDATE leads SET data_status='dedupe1' WHERE id = ANY(%s)",
                (survivor_ids,)
            )
            for lid in survivor_ids:
                upsert_event(cur, lid, "dedupe1", {"stage": "scrape", "note": "survivor"})

        conn_opt.commit()
        # record metric after successful commit (prod path)
        _emit_metric()
    except Exception as e:
        kind = _is_db_timeout(e)
        conn_opt.rollback()
        if kind == "statement_timeout":
            counters["db_statement_timeout"] = counters.get("db_statement_timeout", 0) + 1
            if DEBUG:
                print(f"[db][tile {grid_index}] statement_timeout → rolled back: {e} (pgcode={getattr(e,'pgcode',None)})", flush=True)
            return
        if kind == "lock_timeout":
            counters["db_lock_timeout"] = counters.get("db_lock_timeout", 0) + 1
            if DEBUG:
                print(f"[db][tile {grid_index}] lock_timeout → rolled back: {e} (pgcode={getattr(e,'pgcode',None)})", flush=True)
            return
        counters["provider_fail"] = counters.get("provider_fail", 0) + 1
        if DEBUG:
            print(f"[db][tile {grid_index}] rolled back due to error: {e} (type={type(e).__name__}, pgcode={getattr(e,'pgcode',None)})", flush=True)
        return

    counters["accepted"] = counters.get("accepted", 0) + inserted_here
    added_rejects = db_dup_rejects + updated_here
    if added_rejects:
        counters["rejected_total"] = counters.get("rejected_total", 0) + added_rejects

    # Budget cap after successful commit (avoids paid-but-uncommitted mismatches)
    if _midrun_budget_hit(conn_opt):
        counters["cap"] = 1
        # Print summary before abort
        _print_summary(counters, tiles_processed=0, tiles_remaining=0, state_code=state_code, t0=time.time())
        fatal("budget cap hit mid-run", 2)

def _fake_payload_for_query(query: str) -> List[Dict[str, Any]]:
    """Deterministic tiny payload for dry-run/dev freeform queries."""
    seed = int(sha1_hex(query)[:8], 16)
    n = 2 + (seed % 2)
    out: List[Dict[str, Any]] = []
    for k in range(n):
        name = f"PlumberQ-{(seed % 997)+k}"
        site = f"http://qplumb{(seed % 89)+k}.example.com"
        out.append({
            "place_id": f"dryq_{(seed % 999999)}_{k}",
            "name": name,
            "site": site,
            "phone": f"+1-555-{(seed % 9000)+1000}",
            "full_address": f"{(seed % 999)+1} Market St",
            "city": f"QCity{(seed%40)}",
            "state": "NA",
            "lat": 0.0,
            "lng": 0.0,
            "rating": float(3.8),
            "reviews": int((seed % 180) + 10),
            "website": site,
            "source": "dryrun",
        })
    return out

def outscraper_search_freeform(query: str, limit: int = 50) -> Tuple[str, List[Dict[str, Any]], Optional[str]]:
    """
    Freeform provider search for dev/testing (-query). Uses v3 sync POST.
    """
    if SCRAPER_ENV == "dev" or DRY_RUN:
        results = _fake_payload_for_query(query)
        if DEBUG:
            print(f"[provider][dry] {query} -> {len(results)} results", flush=True)
        return query, results, None

    if not OUTSCRAPER_API_KEY:
        return query, [], "OUTSCRAPER_API_KEY not set"

    try:
        raw = _outscraper_v3_post([query], limit)
        results = _extract_results(raw)
        if DEBUG:
            print(f"[provider] parsed {len(results)} results", flush=True)
        if not isinstance(results, list):
            results = []
        return query, results, None
    except ProviderAuthError as e:
        print(f"[error] provider auth error: {e}", file=sys.stderr, flush=True)
        sys.exit(3)
    except ProviderUnavailable as e:
        if DEBUG:
            print(f"[provider][fail] {e}", flush=True)
        return query, [], str(e)
    except Exception as e:
        if DEBUG:
            print(f"[provider][unexpected] {e}", flush=True)
        return query, [], str(e)

def _process_query(conn_opt, query: str, seen_place: Set[str], seen_domain: Set[str], counters: Dict[str,int], per_call_limit: int = 50):
    q, results, err = outscraper_search_freeform(query, per_call_limit)
    if err:
        counters["provider_fail"] = counters.get("provider_fail", 0) + 1
        return

    accepted_rows, buckets = prepare_rows(query, results, None, seen_place, seen_domain, None)

    # Merge per-reason buckets + total rejects
    for k, v in buckets.items():
        counters[k] = counters.get(k, 0) + int(v)
    counters["rejected_total"] = counters.get("rejected_total", 0) + sum(buckets.values())

    inserted_here = 0
    db_dup_rejects = 0
    if conn_opt and not DRY_RUN and SCRAPER_ENV == "prod":
        try:
            cur = conn_opt.cursor()
            survivor_ids: List[int] = []
            for row in accepted_rows:
                lead_id, inserted, dup_reason = insert_lead_tx(cur, row)
                if inserted:
                    inserted_here += 1
                    survivor_ids.append(lead_id)
                elif dup_reason == "dup_domain":
                    counters["dup_domain"] = counters.get("dup_domain", 0) + 1
                    db_dup_rejects += 1
                elif dup_reason == "updated":
                    counters["updated"] = counters.get("updated", 0) + 1
                    db_dup_rejects += 1
                    survivor_ids.append(lead_id)

            # Mark all survivors (inserted or updated) as dedupe1 and emit event
            for lid in survivor_ids:
                #set_status(cur, lid, STATUS_DEDUPE1)
                upsert_event(cur, lid, "dedupe1", {"stage": "scrape", "note": "survivor"})

            conn_opt.commit()

        except Exception as e:
            # Classify DB timeouts → rollback → count → continue (no fatal)
            kind = _is_db_timeout(e)
            try:
                conn_opt.rollback()
            except Exception:
                pass
            if kind == "statement_timeout":
                counters["db_statement_timeout"] = counters.get("db_statement_timeout", 0) + 1
                if DEBUG:
                    print(f"[db][query] statement_timeout → rolled back: {e} (pgcode={getattr(e,'pgcode',None)})", flush=True)
                return
            if kind == "lock_timeout":
                counters["db_lock_timeout"] = counters.get("db_lock_timeout", 0) + 1
                if DEBUG:
                    print(f"[db][query] lock_timeout → rolled back: {e} (pgcode={getattr(e,'pgcode',None)})", flush=True)
                return
            # Not a timeout? re-raise so real bugs still surface.
            raise

        except Exception as e:
            # Classify timeouts → rollback → count → continue (no fatal)
            kind = _is_db_timeout(e)
            try:
                conn_opt.rollback()
            except Exception:
                pass
            if kind == "statement_timeout":
                counters["db_statement_timeout"] = counters.get("db_statement_timeout", 0) + 1
                if DEBUG:
                    print(f"[db][query] statement_timeout → rolled back: {e} (pgcode={getattr(e,'pgcode',None)})", flush=True)
                return
            if kind == "lock_timeout":
                counters["db_lock_timeout"] = counters.get("db_lock_timeout", 0) + 1
                if DEBUG:
                    print(f"[db][query] lock_timeout → rolled back: {e} (pgcode={getattr(e,'pgcode',None)})", flush=True)
                return
            # Not a timeout? re-raise so you still see real bugs.
            raise
    else:
        # dev/dry-run: count as accepted without writing
        inserted_here = len(accepted_rows)

    counters["accepted"] = counters.get("accepted", 0) + inserted_here
    if db_dup_rejects:
        counters["rejected_total"] = counters.get("rejected_total", 0) + db_dup_rejects

# ===== CLI / Main =====
_STOP = False
def _sigint(_sig, _frm):
    global _STOP
    _STOP = True

@contextmanager
def deadline(seconds: int):
    """
    Raise TimeoutError if the block exceeds `seconds` (wall-clock).
    Uses SIGALRM; works on Linux. No-ops when seconds<=0.
    """
    if not seconds or seconds <= 0:
        yield
        return
    def _raise(_signum, _frame):
        raise TimeoutError("tile deadline exceeded")
    old = signal.signal(signal.SIGALRM, _raise)
    try:
        # ITIMER_REAL counts wall time across sleeps/IO
        signal.setitimer(signal.ITIMER_REAL, float(seconds))
        yield
    finally:
        # cancel alarm and restore old handler
        signal.setitimer(signal.ITIMER_REAL, 0.0)
        signal.signal(signal.SIGALRM, old)

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="state-sweeping, resume-safe plumber scraper")
    g = p.add_mutually_exclusive_group(required=True)

    # Accept both short (-query) and long (--query) forms for ergonomics
    g.add_argument("-state", "--state", dest="state", help="US state code (e.g., TX)")
    g.add_argument("-query", "--query", dest="query", help="Dev/testing freeform query (e.g., 'plumber Austin TX')")

    p.add_argument("-limit", "--limit", type=int, default=100,
                   help="Cap tiles processed this run (grid mode only)")
    p.add_argument("-per-call", "--per-call", type=int, default=50,
                   help="Provider results per tile (default 50)")

    # Resume: default True in prod (unless dry-run), False in dev
    p.add_argument("-resume", "--resume", action="store_true", default=None,
                   help="Resume from scrape_cursor (default True in prod)")
    p.add_argument("-no-resume", "--no-resume", action="store_true",
                   help="Disable resume")

    p.add_argument("-debug", "--debug", action="store_true", help="Verbose debug logs")
    p.add_argument("-dry-run", "--dry-run", action="store_true",
                   help="Do all logic but no external calls or DB writes")
    return p.parse_args()

def _print_summary(
    counters: Dict[str, int],
    tiles_processed: int,
    tiles_remaining: int,
    state_code: str,
    t0: float,
) -> None:
    import time

    a = counters.get("accepted", 0)
    rtot = counters.get("rejected_total", 0)

    # Roll-up: duplicates = updated + dup_domain + dup_place
    dupes = (
        counters.get("updated", 0)
        + counters.get("dup_domain", 0)
        + counters.get("dup_place", 0)
    )

    # Build the bracket contents in the exact order you asked
    ordered_items = [
        ("total_duplicates", dupes),
        ("updated", counters.get("updated", 0)),
        ("dup_domain", counters.get("dup_domain", 0)),
        ("dup_place", counters.get("dup_place", 0)),
        ("no_website", counters.get("no_website", 0)),
        ("toxic", counters.get("toxic", 0)),
        ("low_reviews", counters.get("low_reviews", 0)),
        ("cap", counters.get("cap", 0)),
        ("provider_fail", counters.get("provider_fail", 0)),
        ("db_statement_timeout", counters.get("db_statement_timeout", 0)),
        ("db_lock_timeout", counters.get("db_lock_timeout", 0)),
    ]

    # Include any other counters you might add in future so nothing is lost
    shown_keys = {k for k, _ in ordered_items}
    for k in sorted(counters.keys()):
        if k in shown_keys:
            continue
        # Skip top-level fields that aren't bracket metrics
        if k in {"accepted", "rejected_total"}:
            continue
        ordered_items.append((k, counters.get(k, 0)))

    bracket = " ".join(f"{k}={v}" for k, v in ordered_items)

    print(
        f"accepted={a} rejected_total={rtot} "
        f"[{bracket}] "
        f"tiles_processed={tiles_processed} tiles_remaining={tiles_remaining} "
        f"state={state_code} duration={int(time.time()-t0)}s"
    )

def main() -> None:
    global DEBUG, DRY_RUN
    args = parse_args()
    DEBUG = bool(args.debug)
    # In dev, force dry behavior even without --dry-run
    DRY_RUN = bool(args.dry_run or (SCRAPER_ENV == "dev"))

    # Signals
    signal.signal(signal.SIGINT, _sigint)
    signal.signal(signal.SIGTERM, _sigint)

    t0 = time.time()
    counters: Dict[str, int] = {}
    seen_place: Set[str] = set()
    seen_domain: Set[str] = set()

    # rolling metrics for projection guard
    tile_metrics: List[Tuple[float, int, int, float]] = []
    success_baseline_holder: Dict[str, float] = {}  # stores 'success_baseline'

    # DB connection (prod only)
    conn_opt: Optional[psycopg2.extensions.connection] = None
    if not DRY_RUN and SCRAPER_ENV != "dev":
        conn_opt = db_connect()
        # Run startup in autocommit so a timeout can't leave the session aborted
        _prev_ac = conn_opt.autocommit
        try:
            conn_opt.autocommit = True
            try:
                ensure_schema(conn_opt)
                _ensure_budget_or_exit(conn_opt)
            except Exception as e:
                kind = _is_db_timeout(e)
                if kind:
                    if DEBUG:
                        print(f"[db][startup] {kind} during ensure/budget: {e}", flush=True)
                    # In autocommit mode there is no open txn to abort; continue
                else:
                    raise
        finally:
            conn_opt.autocommit = _prev_ac

    # Freeform query mode (dev/testing)
    if args.query:
        per_limit = int(args.limit or 50)
        _process_query(conn_opt, args.query.strip(), seen_place, seen_domain, counters, per_call_limit=per_limit)
        _print_summary(counters, tiles_processed=0, tiles_remaining=0, state_code="--", t0=t0)
        sys.exit(0)

    # Grid/state mode
    state_code = (args.state or "").strip().upper()
    if len(state_code) != 2:
        fatal("state code must be 2 letters (e.g., TX)", 4)

    tiles = build_state_grid(state_code)
    if not tiles:
        fatal(f"no tiles produced for state={state_code}", 6)

    # Resume semantics
    if args.no_resume:
        resume = False
    elif args.resume is None:
        # default True in prod, False in dev
        resume = (SCRAPER_ENV == "prod" and not DRY_RUN)
    else:
        resume = True

    start_index = 0
    if resume and conn_opt is not None:
        cur = conn_opt.cursor()
        start_index = _load_cursor(cur, state_code)
        if DEBUG:
            print(f"[cursor] loaded index={start_index}", flush=True)

    # Auto-reset if cursor beyond end (grid changed)
    if start_index >= len(tiles):
        start_index = 0
        if DEBUG:
            print("[cursor] auto-reset to 0 due to grid length change", flush=True)

    # Limit caps tiles processed per run
    run_limit = max(1, int(args.limit))
    end_index = min(len(tiles), start_index + run_limit)

    processed = 0
    consec_provider_errors = 0
    for idx in range(start_index, end_index):
        # --- PRE-TILE projection/success guard (no spend if it triggers) ---
        if PROJECTION_EVERY_N > 0 and (processed % PROJECTION_EVERY_N == 0):
            # tiles remaining within this run’s -limit window, not the whole grid
            tiles_remaining = max(0, end_index - idx)
            _maybe_projection_abort(
                metrics=tile_metrics,
                tiles_remaining=tiles_remaining,
                conn_opt=conn_opt,
                counters=counters,
                baseline_holder=success_baseline_holder,
            )

        # --- PRE-TILE projection/success guard (prevents paying for the next call) ---
        if PROJECTION_EVERY_N > 0 and (processed % PROJECTION_EVERY_N == 0):
            tiles_remaining = max(0, end_index - idx)
            _maybe_projection_abort(
                metrics=tile_metrics,
                tiles_remaining=tiles_remaining,
                conn_opt=conn_opt,
                counters=counters,
                baseline_holder=success_baseline_holder,
            )

        if _STOP:
            if DEBUG:
                print("[signal] stop requested", flush=True)
            break
        lat, lon = tiles[idx]
        # save current error count to detect per-tile deltas
        prev_pf = counters.get("provider_fail", 0)
        try:
            with deadline(TILE_TIMEOUT_SECS):
                _process_tile(
                    conn_opt=conn_opt,
                    state_code=state_code,
                    grid_index=idx,
                    lat=lat,
                    lon=lon,
                    seen_place=seen_place,
                    seen_domain=seen_domain,
                    counters=counters,
                    per_call_limit=int(args.per_call or 50),
                    metrics_sink=tile_metrics,
                )
        except TimeoutError:
            counters["provider_fail"] = counters.get("provider_fail", 0) + 1
            if DEBUG:
                print(f"[tile {idx}] timed out at {TILE_TIMEOUT_SECS}s", flush=True)
        processed += 1

        # Post-tile projection check (harmless redundancy)
        if PROJECTION_EVERY_N > 0 and (processed % PROJECTION_EVERY_N == 0):
            tiles_remaining = max(0, end_index - (idx + 1))
            _maybe_projection_abort(
                metrics=tile_metrics,
                tiles_remaining=tiles_remaining,
                conn_opt=conn_opt,
                counters=counters,
                baseline_holder=success_baseline_holder,
            )

        # circuit-breaker: consecutive provider errors across tiles
        if counters.get("provider_fail", 0) > prev_pf:
            consec_provider_errors += 1
        else:
            consec_provider_errors = 0
        if consec_provider_errors >= _MAX_PROVIDER_ERRORS:
            fatal("circuit-breaker: provider failing consecutively", 2)
        # Persist cursor after each processed tile
        if conn_opt is not None and not (DRY_RUN or SCRAPER_ENV == "dev"):
            _save_cursor(conn_opt, state_code, idx + 1)
        # NEW - Global watchdog (hard wall)
        if RUN_TIMEOUT_SECS and (time.time() - t0) > RUN_TIMEOUT_SECS:
            counters["run_timeout"] = 1
            if DEBUG:
                print(f"[run] timeout at {int(time.time()-t0)}s > {RUN_TIMEOUT_SECS}s", flush=True)
            break


    tiles_remaining = max(0, len(tiles) - (start_index + processed))
    _print_summary(counters, tiles_processed=processed, tiles_remaining=tiles_remaining, state_code=state_code, t0=t0)
    exit_code = 2 if counters.get("run_timeout") else 0
    sys.exit(exit_code) 

if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except KeyboardInterrupt:
        print("[FATAL] interrupted", file=sys.stderr, flush=True)
        sys.exit(8)
    except Exception as e:
        print(f"[FATAL] unexpected error: {e}", file=sys.stderr, flush=True)
        sys.exit(10)
