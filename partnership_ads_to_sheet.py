#!/usr/bin/env python3
"""
Pull Partnership Ads content tagging the brand from Meta, keep Reels inside a
date window, rank by engagement, and append NEW rows to a Google Sheet.

Why it's faster than the old version:
  1. Early stop. Each discovery page is dated as soon as it arrives, and paging
     stops once STOP_AFTER_OLD items in a row are older than DATE_FROM
     (the edge returns newest first). No more pulling the whole history.
  2. Graph Batch API: basic fields and views are fetched 50 per HTTP request
     instead of one request per Reel.
  3. Views are only fetched for media that survived the filters.

CONFIRM THE ACCOUNT: the script prints the IG @username at startup.
RotoQ and Tote & Carry have DIFFERENT IG user ids.

Uses your existing ad_config.py: ACCESS_TOKEN, META_API_VERSION, IG_USER_ID,
CREDENTIALS_FILE, TOKEN_FILE (same OAuth token.json as the whitelist script).
Writes to its OWN spreadsheet, separate from the whitelist one: created on the
first run, its id saved to partnership_sheet_id.txt and reused after that.
Optional in ad_config: PARTNERSHIP_SPREADSHEET_ID, PARTNERSHIP_SHEET_NAME.

GitHub Actions: every setting above can also come from an environment variable
of the same name (env wins over ad_config), so the workflow never needs
ad_config.py. Extra env-only knobs: LOOKBACK_DAYS (rolling window, e.g. 14),
DATE_FROM / DATE_TO (explicit window), UPDATE_EXISTING (true/false).
Requires: pip install requests google-api-python-client google-auth-oauthlib
"""

import csv
import os
import sys
import json
import time
from datetime import datetime, timedelta, timezone

import requests
from requests.adapters import HTTPAdapter

try:
    from urllib3.util.retry import Retry
except ImportError:
    from requests.packages.urllib3.util.retry import Retry

# ------------------- CONFIG (env vars first, then ad_config) -------------------
IN_CI = os.environ.get("GITHUB_ACTIONS") == "true"

try:
    import ad_config as _ad_config
except ImportError:
    _ad_config = None                 # normal on GitHub: everything comes from env


def _cfg(name, default=""):
    v = os.environ.get(name)
    if v is not None and v.strip() != "":
        return v.strip()
    if _ad_config is not None and hasattr(_ad_config, name):
        return getattr(_ad_config, name)
    return default


ACCESS_TOKEN = _cfg("ACCESS_TOKEN")
IG_USER_ID = _cfg("IG_USER_ID")
META_API_VERSION = _cfg("META_API_VERSION", "v21.0")
PARTNERSHIP_SPREADSHEET_ID = _cfg("PARTNERSHIP_SPREADSHEET_ID")   # "" = create one, then reuse
PARTNERSHIP_SHEET_NAME = _cfg("PARTNERSHIP_SHEET_NAME")   # "" = auto "Partnership_<ig username>"
CREDENTIALS_FILE = _cfg("CREDENTIALS_FILE", "credentials.json")
TOKEN_FILE = _cfg("TOKEN_FILE", "token.json")

_missing = [n for n, v in (("ACCESS_TOKEN", ACCESS_TOKEN), ("IG_USER_ID", IG_USER_ID)) if not v]
if _missing:
    sys.exit(f"Missing config: {', '.join(_missing)} (set in ad_config.py or as env vars).")

# Must match the scopes token.json was created with, or the refresh fails
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive.readonly",
]

GRAPH = f"https://graph.facebook.com/{META_API_VERSION}"

# ------------------------- SCRIPT-LOCAL SETTINGS -------------------------------
# --- DATE WINDOW (post date, inclusive, UTC) ---
DATE_FROM = "2026-08-25"      # "" = no lower bound (also disables early stop)
DATE_TO   = "2026-10-13"      # "" = no upper bound
ONLY_REELS = True

# --- SPEED ---
STOP_EARLY = True             # stop paging once we're past DATE_FROM
STOP_AFTER_OLD = 25           # consecutive too-old items before stopping
                              # (buffer in case the edge is slightly out of order)
DISCOVERY_LIMIT = 50
MEDIA_RELATIONSHIP = ["IS_TAGGED"]   # add "OWNED" to include the brand's own posts
RESUME_AFTER = ""             # paste the resume cursor here if the ~150 ceiling hits
MAX_DATA_ERR_RETRIES = 3

MEDIA_IDS = []                # optional: paste ids to skip discovery entirely

# --- PERMISSION ---
CHECK_PERMISSION = True       # adds can_run_partnership_ad column
ONLY_PERMISSIONED = False     # keep only rows where it's True

# --- METRICS / RANKING ---
FETCH_VIEWS = True
SORT_BY = "engagement"        # "engagement" | "views" | "weighted"
W_VIEW = 0.0

# --- GOOGLE SHEET ---
NEW_SPREADSHEET_TITLE = "Partnership Reels Tracker"   # name of the file it creates
SHEET_ID_FILE = "partnership_sheet_id.txt"            # remembers the created file
# Tab comes from PARTNERSHIP_SHEET_NAME in ad_config (created if missing)
UPDATE_EXISTING = False       # True = also refresh metrics on rows already in the sheet
ALSO_WRITE_CSV = False
OUTPUT_CSV = "partnership_content_engagement.csv"

# Env overrides (used by GitHub Actions). Explicit dates > LOOKBACK_DAYS > defaults above.
_lookback = _cfg("LOOKBACK_DAYS")
if _lookback:
    DATE_FROM = (datetime.now(timezone.utc) - timedelta(days=int(_lookback))).strftime("%Y-%m-%d")
    DATE_TO = ""
if os.environ.get("DATE_FROM", "").strip():
    DATE_FROM = os.environ["DATE_FROM"].strip()
if os.environ.get("DATE_TO", "").strip():
    DATE_TO = os.environ["DATE_TO"].strip()
if os.environ.get("UPDATE_EXISTING", "").strip():
    UPDATE_EXISTING = os.environ["UPDATE_EXISTING"].strip().lower() in ("1", "true", "yes")

# --- PACING / NETWORK ---
PAGE_PAUSE = 0.3
METRIC_PAUSE = 0.2
TIMEOUT = (15, 45)
NET_ATTEMPTS = 3
# -------------------------------------------------------------------------------

COLS = ["media_id", "creator", "content_type", "views", "likes", "comments",
        "engagement", "can_run_partnership_ad", "posted", "permalink", "pulled_at"]
# Columns refreshed when UPDATE_EXISTING = True (manual columns are never touched)
METRIC_COLS = ["views", "likes", "comments", "engagement",
               "can_run_partnership_ad", "pulled_at"]

BASIC_FIELDS = ("id,media_type,media_product_type,like_count,comments_count,"
                "permalink,timestamp,username")


# ================================ HTTP =========================================
def _make_session():
    s = requests.Session()
    retry = Retry(total=3, connect=3, read=2, backoff_factor=1.5,
                  status_forcelist=[429, 500, 502, 503, 504],
                  respect_retry_after_header=True, raise_on_status=False)
    try:
        retry.allowed_methods = frozenset(["GET", "POST"])
    except Exception:
        pass
    adapter = HTTPAdapter(max_retries=retry)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


SESSION = _make_session()


def _request(method, url, params):
    params = dict(params, access_token=ACCESS_TOKEN)
    last = None
    for i in range(NET_ATTEMPTS):
        try:
            if method == "GET":
                return SESSION.get(url, params=params, timeout=TIMEOUT).json()
            return SESSION.post(url, data=params, timeout=TIMEOUT).json()
        except (requests.exceptions.RequestException, ValueError) as e:
            last = e
            wait = 3 * (i + 1)
            print(f"  (network issue: {type(e).__name__}; retry in {wait}s)", file=sys.stderr)
            time.sleep(wait)
    return {"error": {"code": "network", "message": str(last)}}


def api_get(url, params):
    return _request("GET", url, params)


def api_post(url, params):
    return _request("POST", url, params)


def graph_batch(relative_urls):
    """Run GETs through the Graph Batch API, 50 per HTTP call.
    Returns one parsed body per url (None if that sub-request failed).
    Unlike ?ids=, one bad id doesn't sink the other 49."""
    out = []
    for i in range(0, len(relative_urls), 50):
        chunk = relative_urls[i:i + 50]
        batch = json.dumps([{"method": "GET", "relative_url": u} for u in chunk])
        r = api_post(GRAPH, {"batch": batch, "include_headers": "false"})
        if not isinstance(r, list):
            msg = r.get("error", {}).get("message") if isinstance(r, dict) else r
            print(f"  Batch call failed: {msg}", file=sys.stderr)
            out.extend([None] * len(chunk))
            continue
        for j in range(len(chunk)):
            resp = r[j] if j < len(r) else None
            if not resp or resp.get("code") != 200:
                out.append(None)
                continue
            try:
                out.append(json.loads(resp.get("body") or "null"))
            except ValueError:
                out.append(None)
        if i + 50 < len(relative_urls):
            time.sleep(METRIC_PAUSE)
    return out


def _is_cost_error(err):
    msg = (err.get("message") or "").lower()
    return ("reduce the amount of data" in msg) or (err.get("code") == 1) or ("unknown error" in msg)


# ============================== META DATA ======================================
def account_identity():
    r = api_get(f"{GRAPH}/{IG_USER_ID}", {"fields": "username"})
    return None if "error" in r else r.get("username")


def fetch_basic(media_ids):
    bodies = graph_batch([f"{mid}?fields={BASIC_FIELDS}" for mid in media_ids])
    return {mid: b for mid, b in zip(media_ids, bodies) if b}


def fetch_views(items):
    """items: list of (media_id, media_type). Returns {media_id: views}."""
    ids = [mid for mid, mt in items if (mt or "").upper() != "IMAGE"]
    bodies = graph_batch([f"{mid}/insights?metric=views" for mid in ids])
    out = {}
    for mid, b in zip(ids, bodies):
        for m in (b or {}).get("data", []):
            if m.get("name") == "views":
                vals = m.get("values") or []
                if vals:
                    out[mid] = vals[0].get("value")
    return out


def filter_reason(d):
    """None if the media passes, else why it was dropped."""
    if not d:
        return "fetch_failed"
    if ONLY_REELS and (d.get("media_product_type") or "").upper() != "REELS":
        return "not_reel"
    day = (d.get("timestamp") or "")[:10]        # ISO date sorts lexicographically
    if (DATE_FROM or DATE_TO) and not day:
        return "no_date"
    if DATE_FROM and day < DATE_FROM:
        return "date"
    if DATE_TO and day > DATE_TO:
        return "date"
    return None


def new_stats():
    return {"scanned": 0, "not_reel": 0, "date": 0, "no_date": 0, "fetch_failed": 0}


def classify(seed, d, kept, stats):
    reason = filter_reason(d)
    if reason:
        stats[reason] += 1
    else:
        kept.append(seed)


def discover_in_window():
    """Page through the edge, date each page as it arrives, stop once past DATE_FROM."""
    base = f"{GRAPH}/{IG_USER_ID}/branded_content_advertisable_medias"
    fields = "id,permalink,owner_id"
    if CHECK_PERMISSION:
        fields += ",has_permission_for_partnership_ad"   # lives on the edge object

    limit, after, err_retries = DISCOVERY_LIMIT, (RESUME_AFTER or None), 0
    kept, basic, stats = [], {}, new_stats()
    old_streak = 0

    while True:
        params = {"fields": fields,
                  "media_relationship": json.dumps(MEDIA_RELATIONSHIP),
                  "limit": limit}
        if after:
            params["after"] = after
        r = api_get(base, params)

        if "error" in r:
            e = r["error"]
            if e.get("code") == "network":
                print(f"  Network gave out. Keeping {len(kept)}.", file=sys.stderr)
                break
            if _is_cost_error(e) and limit > 1:
                limit = max(1, limit // 2)
                print(f"  (cost error; retrying with limit={limit})", file=sys.stderr)
                continue
            if _is_cost_error(e) and err_retries < MAX_DATA_ERR_RETRIES:
                err_retries += 1
                pause = 5 * err_retries
                print(f"  (hiccup; retry {err_retries}/{MAX_DATA_ERR_RETRIES} in {pause}s)",
                      file=sys.stderr)
                time.sleep(pause)
                continue
            if _is_cost_error(e):
                print(f"  Hit the ~150 depth ceiling after {stats['scanned']} scanned.",
                      file=sys.stderr)
                if after:
                    print(f"  >> Paste into RESUME_AFTER and rerun:\n  {after}", file=sys.stderr)
                break
            print(f"  Discovery error: {e.get('message')}. Keeping {len(kept)}.",
                  file=sys.stderr)
            break

        err_retries = 0
        page = r.get("data", [])
        page_basic = fetch_basic([it["id"] for it in page])
        basic.update(page_basic)

        for it in page:
            d = page_basic.get(it["id"], {})
            day = (d.get("timestamp") or "")[:10]
            if day and DATE_FROM and day < DATE_FROM:
                old_streak += 1
            elif day:
                old_streak = 0
            seed = {"id": it["id"], "permalink": it.get("permalink", ""),
                    "owner_id": it.get("owner_id", ""),
                    "can_run": it.get("has_permission_for_partnership_ad")}
            classify(seed, d, kept, stats)

        stats["scanned"] += len(page)
        print(f"  ...scanned {stats['scanned']}, kept {len(kept)}", file=sys.stderr)

        after = (r.get("paging", {}).get("cursors") or {}).get("after")
        if not after:
            break
        if STOP_EARLY and DATE_FROM and old_streak >= STOP_AFTER_OLD:
            print(f"  Past {DATE_FROM} ({old_streak} older items in a row). Stopping early.")
            break
        time.sleep(PAGE_PAUSE)

    return kept, basic, stats


# ================================ ROWS =========================================
def content_label(media_type, product_type):
    p, m = (product_type or "").upper(), (media_type or "").upper()
    if p == "REELS":
        return "Reel"
    if p == "STORY":
        return "Story"
    return {"CAROUSEL_ALBUM": "Carousel", "VIDEO": "Video", "IMAGE": "Image"}.get(m, p or m or "Unknown")


def fmt_ts(ts):
    try:
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S%z").strftime("%Y-%m-%d %H:%M")
    except (ValueError, TypeError):
        return ts or ""


def build_row(seed, d, views, pulled_at):
    likes = d.get("like_count") or 0
    comments = d.get("comments_count") or 0
    v = views.get(seed["id"])
    can_run = seed.get("can_run") if CHECK_PERMISSION else ""
    return {
        "media_id": str(seed["id"]),
        "creator": d.get("username") or seed.get("owner_id", ""),
        "content_type": content_label(d.get("media_type"), d.get("media_product_type")),
        "views": v if v is not None else "",
        "likes": likes,
        "comments": comments,
        "engagement": likes + comments,
        "can_run_partnership_ad": "" if can_run is None else can_run,
        "posted": fmt_ts(d.get("timestamp")),
        "permalink": d.get("permalink") or seed.get("permalink", ""),
        "pulled_at": pulled_at,
    }


def rank_key(row):
    if SORT_BY == "views":
        return row["views"] if isinstance(row["views"], int) else -1
    if SORT_BY == "weighted":
        v = row["views"] if isinstance(row["views"], int) else 0
        return v * W_VIEW + row["likes"] + row["comments"]
    return row["engagement"]


# =============================== OUTPUT ========================================
def get_google_creds():
    """Same OAuth flow as your whitelist setup: reuses token.json, refreshes it."""
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    creds = None
    if os.path.exists(TOKEN_FILE):
        creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except RefreshError as e:
                sys.exit(f"Google token refresh failed ({e}). Re-run the script locally to "
                         f"get a fresh token.json, then update the GOOGLE_TOKEN_JSON secret.")
        elif IN_CI:
            sys.exit("No usable Google token in CI. Add your token.json contents as the "
                     "GOOGLE_TOKEN_JSON secret (it needs a refresh_token).")
        else:
            from google_auth_oauthlib.flow import InstalledAppFlow
            flow = InstalledAppFlow.from_client_secrets_file(CREDENTIALS_FILE, SCOPES)
            creds = flow.run_local_server(port=0)
        with open(TOKEN_FILE, "w") as f:
            f.write(creds.to_json())
    return creds


def _col(n):
    """1 -> A, 27 -> AA"""
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def get_or_create_spreadsheet(ss, first_tab):
    """config/env id > saved id > create a brand-new spreadsheet (and save its id)."""
    if PARTNERSHIP_SPREADSHEET_ID:
        return PARTNERSHIP_SPREADSHEET_ID
    if os.path.exists(SHEET_ID_FILE):
        sid = open(SHEET_ID_FILE).read().strip()
        if sid:
            return sid
    if IN_CI:
        sys.exit("PARTNERSHIP_SPREADSHEET_ID isn't set. On GitHub the runner is wiped after "
                 "each run, so it would create a new spreadsheet every time. Add the id "
                 "(from partnership_sheet_id.txt or the sheet URL) as a repo variable.")
    created = ss.create(body={
        "properties": {"title": NEW_SPREADSHEET_TITLE},
        "sheets": [{"properties": {"title": first_tab}}],
    }, fields="spreadsheetId,spreadsheetUrl").execute()
    sid = created["spreadsheetId"]
    with open(SHEET_ID_FILE, "w") as f:
        f.write(sid)
    print(f"Created new spreadsheet '{NEW_SPREADSHEET_TITLE}':\n  {created['spreadsheetUrl']}")
    print(f"  (id saved to {SHEET_ID_FILE}; later runs reuse it)")
    return sid


def push_to_sheet(rows, tab):
    """Append rows whose media_id isn't in the tab yet. Returns (added, updated)."""
    from googleapiclient.discovery import build

    ss = build("sheets", "v4", credentials=get_google_creds(),
               cache_discovery=False).spreadsheets()
    q = "'" + tab.replace("'", "''") + "'"        # safe for names like Tote&Carry
    sid = get_or_create_spreadsheet(ss, tab)

    meta = ss.get(spreadsheetId=sid, fields="sheets.properties.title").execute()
    if tab not in [s["properties"]["title"] for s in meta.get("sheets", [])]:
        ss.batchUpdate(spreadsheetId=sid,
                       body={"requests": [{"addSheet": {"properties": {"title": tab}}}]}).execute()
        print(f"Created tab '{tab}'.")

    existing = ss.values().get(spreadsheetId=sid, range=q).execute().get("values", [])
    if not existing or not any(existing[0]):
        ss.values().update(spreadsheetId=sid, range=f"{q}!A1",
                           valueInputOption="RAW", body={"values": [COLS]}).execute()
        existing = [COLS]
    header = existing[0]
    if "media_id" not in header:
        raise SystemExit(f"Tab '{tab}' has no 'media_id' header in row 1.")

    # Map existing media_id -> sheet row number (header is row 1)
    id_col = header.index("media_id")
    row_of = {r[id_col]: n for n, r in enumerate(existing[1:], start=2)
              if len(r) > id_col and r[id_col]}

    # Write by header name, so reordered or extra manual columns stay aligned
    def as_list(row):
        return [row.get(h, "") for h in header]

    new = [as_list(r) for r in rows if r["media_id"] not in row_of]
    if new:
        # RAW keeps media_id as text (USER_ENTERED would round long ids)
        ss.values().append(spreadsheetId=sid, range=f"{q}!A1",
                           valueInputOption="RAW", insertDataOption="INSERT_ROWS",
                           body={"values": new}).execute()

    updated = 0
    if UPDATE_EXISTING:
        data = []
        for r in rows:
            n = row_of.get(r["media_id"])
            if not n:
                continue
            for c in METRIC_COLS:
                if c in header:
                    data.append({"range": f"{q}!{_col(header.index(c) + 1)}{n}",
                                 "values": [[r[c]]]})
            updated += 1
        if data:
            ss.values().batchUpdate(spreadsheetId=sid,
                                    body={"valueInputOption": "RAW", "data": data}).execute()

    return len(new), updated


def write_csv(rows):
    with open(OUTPUT_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLS)
        w.writeheader()
        w.writerows(rows)
    print(f"Also wrote {len(rows)} rows to {OUTPUT_CSV}.")


# ================================ MAIN =========================================
def main():
    t0 = time.time()
    who = account_identity()
    if not who:
        print(f"Could not resolve @username for id {IG_USER_ID}. Check the id/token "
              f"(is ACCESS_TOKEN for the same brand as IG_USER_ID?).", file=sys.stderr)
        sys.exit(1)
    tab = PARTNERSHIP_SHEET_NAME or f"Partnership_{who}"
    print(f"IG account: @{who}  (id {IG_USER_ID})  <- confirm this is the right brand")
    print(f"Writing to tab: '{tab}'\n")

    print(f"Window: {DATE_FROM or '-inf'} .. {DATE_TO or '+inf'}"
          f"{'  (Reels only)' if ONLY_REELS else ''}")

    if MEDIA_IDS:
        basic, kept, stats = fetch_basic(MEDIA_IDS), [], new_stats()
        for mid in MEDIA_IDS:
            classify({"id": mid, "permalink": "", "owner_id": "", "can_run": None},
                     basic.get(mid, {}), kept, stats)
        stats["scanned"] = len(MEDIA_IDS)
    else:
        kept, basic, stats = discover_in_window()

    print(f"Scanned {stats['scanned']}: kept {len(kept)}, dropped {stats['not_reel']} non-Reel, "
          f"{stats['date']} outside window, {stats['no_date']} missing date, "
          f"{stats['fetch_failed']} unreadable.")

    if ONLY_PERMISSIONED:
        kept = [s for s in kept if s.get("can_run") is True]
        print(f"{len(kept)} left after ONLY_PERMISSIONED.")
    if not kept:
        print("Nothing matched the filters.", file=sys.stderr)
        sys.exit(0)

    views = {}
    if FETCH_VIEWS:
        print(f"Fetching views for {len(kept)} media (batched)...")
        views = fetch_views([(s["id"], basic.get(s["id"], {}).get("media_type")) for s in kept])

    pulled_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    rows = [build_row(s, basic.get(s["id"], {}), views, pulled_at) for s in kept]
    rows.sort(key=rank_key, reverse=True)

    added, updated = push_to_sheet(rows, tab)
    msg = f"Tab '{tab}': added {added} new row(s)"
    if UPDATE_EXISTING:
        msg += f", refreshed {updated} existing"
    else:
        msg += f", skipped {len(rows) - added} already there"
    print(msg + ".")

    if ALSO_WRITE_CSV:
        write_csv(rows)
    print(f"Done in {time.time() - t0:.1f}s.")


if __name__ == "__main__":
    main()
