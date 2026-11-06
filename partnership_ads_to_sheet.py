#!/usr/bin/env python3
"""
DAILY: keep the white-list table ("Instagram" tab) up to date.

Each run:
  1. NEW CONTENT. Pages the Partnership Ads edge (content tagging the brand),
     newest first, and adds a row for every Reel posted in the last
     LOOKBACK_DAYS that isn't in the table yet:
       N° = next number, post = "Post N" continuing that creator's count,
       Partnership Status from Meta's permission flag, likes/comments filled.
     Stops paging once it reaches content that's already in the table or too old.
  2. REFRESH. Likes/Comments on rows published in the last REFRESH_DAYS.
  3. FOLLOWERS. Follower count for every creator in the table (e.g. "252K").
  4. RENAMES. Keeps a "Creator IDs" tab (handle -> Instagram id + one media id).
     When a creator changed their @handle, the old one stops working; the script
     looks up the current handle from one of their posts, updates IG Handle on
     their rows and carries on.
  5. CLICKUP. Posts a summary in a ClickUp chat channel: what was added, renames,
     creators to check, and GOOD PERFORMERS. When there is a good performer the
     message is assigned to you, so ClickUp notifies you. If the run crashes,
     it posts the error instead.

Never touches: Views, Ads Launch Status, costs, ROAS, formulas, manual columns.

DRY_RUN = True: nothing is written, every planned change goes to the log CSV.

Config from ad_config.py or env vars (env wins, for GitHub Actions):
  ACCESS_TOKEN, IG_USER_ID, META_API_VERSION, CREDENTIALS_FILE, TOKEN_FILE,
  WHITELIST_SPREADSHEET_ID, WHITELIST_SHEET_TAB, DRY_RUN, LOOKBACK_DAYS, REFRESH_DAYS
Requires: pip install requests google-api-python-client google-auth-oauthlib
"""

import csv
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

# =========================== WHERE TO WRITE ====================================
SPREADSHEET_ID = "1N-vRGcJ7k8m6c5Nso_CMHbOsG6GUmiE-xwyTKT1lwVM"           # white-list spreadsheet (between /d/ and /edit)
SHEET_TAB = "Instagram"
# ===============================================================================

# ------------------------------- SETTINGS --------------------------------------
DRY_RUN = False                # first runs: True. GitHub sets DRY_RUN=false.

LOOKBACK_DAYS = 14            # add new Reels posted in the last N days
REFRESH_DAYS = 30             # refresh likes/comments on rows from the last N days
UPDATE_FOLLOWERS = True       # refresh every creator's follower count
NEVER_DECREASE = True         # don't lower Likes/Comments (API excludes ad likes)
ONLY_REELS = True
EXCLUDE_CREATORS = ["team_rotoq"]       # never added or updated (no @)

# Rename tracking
REGISTRY_TAB = "Creator IDs"  # created automatically; safe to look at, don't edit ids
AUTO_RENAME = True            # update IG Handle on all rows when a rename is found
RESOLVE_SCAN_MAX = 150        # how deep to search the edge for a renamed creator's post

# New-row values
STATUS_IF_PERMISSION = "Active"        # Partnership Status when Meta says ads allowed
STATUS_IF_NO_PERMISSION = "Not Requested"
NEW_ROW_LAUNCH_STATUS = ""    # Ads Launch Status for new rows. Leave "" unless you
                              # want the ad uploader to pick them up automatically.

# Paging / limits
STOP_AFTER_OLD = 25           # stop the edge after N items in a row that are known/too old
DISCOVERY_LIMIT = 50
BD_PAGE_SIZE = 50
CALL_PAUSE = 0.4
RATE_LIMIT_WAIT = 300
RATE_LIMIT_MAX_WAIT = 20 * 60 # stop waiting after this; next daily run catches up
SLOW_DOWN_AT = 85
LOG_CSV = "daily_sync_log.csv"

# ClickUp notification (token goes in ad_config.py or the CLICKUP_TOKEN secret)
CLICKUP_WORKSPACE_ID = "90121494701"     # app.clickup.com/<THIS NUMBER>/...
CLICKUP_CHANNEL_ID = "2kxuhr5d-672"       # channel URL .../chat/r/<THIS> or .../v/cn/<THIS>
CLICKUP_NOTIFY_USER_ID = "99802143"   # Djallel Zaaf (djallel@squadz360.com)
CLICKUP_NOTIFY_NAME = "Djallel Zaaf"
CLICKUP_SEND_TO = "both"            # "dm" = direct message to CLICKUP_NOTIFY_USER_ID, "channel" = CLICKUP_CHANNEL_ID
BRAND_LABEL = "RotoQ 360"
NOTIFY_WHEN_NOTHING_NEW = True    # False = only post when something was added/flagged
NOTIFY_IN_DRY_RUN = False         # dry runs print the message instead of posting

# Good performer: a video counts as one when it has at least GOOD_MIN_LIKES and
#   - its likes are >= GOOD_VS_MEDIAN x the creator's median likes in the table
#     (only for creators with at least GOOD_MIN_HISTORY rows), or
#   - (likes + comments) / followers >= GOOD_ENGAGEMENT_RATE
# Checked on new rows, and on refreshed rows the first time they cross the line.
GOOD_MIN_LIKES = 200
GOOD_VS_MEDIAN = 2.0
GOOD_MIN_HISTORY = 3
GOOD_ENGAGEMENT_RATE = 0.05

# Headers in row 1 (case-insensitive)
H_NUM, H_HANDLE, H_FOLLOWERS, H_NAME = "N°", "IG Handle", "Followers", "IG Link"
H_STATUS, H_POST, H_LINK, H_DATE = "Partnership Status", "post", "Content (Video) Link", "Date Published"
H_LIKES, H_COMMENTS, H_LAUNCH = "Likes", "Comments", "Ads Launch Status"
# -------------------------------------------------------------------------------

try:
    import ad_config as _ad_config
except ImportError:
    _ad_config = None


def _cfg(name, default=""):
    v = (os.environ.get(name) or "").strip()
    if v:
        return v
    if _ad_config is not None and hasattr(_ad_config, name):
        return getattr(_ad_config, name)
    return default


ACCESS_TOKEN = _cfg("ACCESS_TOKEN")
IG_USER_ID = _cfg("IG_USER_ID")
META_API_VERSION = _cfg("META_API_VERSION", "v21.0")
CREDENTIALS_FILE = _cfg("CREDENTIALS_FILE", "credentials.json")
TOKEN_FILE = _cfg("TOKEN_FILE", "token.json")
SPREADSHEET_ID = (os.environ.get("WHITELIST_SPREADSHEET_ID") or "").strip() or SPREADSHEET_ID
SHEET_TAB = (os.environ.get("WHITELIST_SHEET_TAB") or "").strip() or SHEET_TAB
if (os.environ.get("DRY_RUN") or "").strip():
    DRY_RUN = os.environ["DRY_RUN"].strip().lower() in ("1", "true", "yes")
LOOKBACK_DAYS = int(_cfg("LOOKBACK_DAYS", LOOKBACK_DAYS))
REFRESH_DAYS = int(_cfg("REFRESH_DAYS", REFRESH_DAYS))

CLICKUP_TOKEN = _cfg("CLICKUP_TOKEN")
CLICKUP_WORKSPACE_ID = _cfg("CLICKUP_WORKSPACE_ID", CLICKUP_WORKSPACE_ID)
CLICKUP_CHANNEL_ID = _cfg("CLICKUP_CHANNEL_ID", CLICKUP_CHANNEL_ID)
CLICKUP_NOTIFY_USER_ID = str(_cfg("CLICKUP_NOTIFY_USER_ID", CLICKUP_NOTIFY_USER_ID))
CLICKUP_SEND_TO = str(_cfg("CLICKUP_SEND_TO", CLICKUP_SEND_TO)).strip().lower()

IN_CI = os.environ.get("GITHUB_ACTIONS") == "true"
GRAPH = f"https://graph.facebook.com/{META_API_VERSION}"
SCOPES = ["https://www.googleapis.com/auth/spreadsheets",
          "https://www.googleapis.com/auth/drive.readonly"]


# ================================ HELPERS ======================================
def clean_handle(h):
    return re.sub(r"\s+", "", str(h or "")).lstrip("@").lower()


def shortcode(link):
    m = re.search(r"/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)", str(link or ""))
    return m.group(1) if m else None


def parse_date(v):
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return datetime(1899, 12, 30) + timedelta(days=float(v))
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y-%m-%d %H:%M:%S", "%d/%m/%Y"):
        try:
            return datetime.strptime(str(v).strip(), fmt)
        except ValueError:
            pass
    return None


def to_int(v):
    if v in (None, ""):
        return None
    try:
        return int(float(str(v).replace(",", "").strip()))
    except ValueError:
        return None


def fmt_followers(n):
    if n is None:
        return None
    if n >= 1_000_000:
        s = f"{math.floor(n / 100_000) / 10:.1f}M"
    elif n >= 100_000:
        return f"{n // 1000}K"
    elif n >= 1_000:
        s = f"{math.floor(n / 100) / 10:.1f}K"
    else:
        return str(n)
    return s.replace(".0M", "M").replace(".0K", "K")


def _col(n):
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _q(text):
    """Escape text for use inside a sheet formula string."""
    return str(text).replace('"', '""')


# ================================ META =========================================
class RateLimited(Exception):
    pass


def _usage_pct(resp):
    pct, regain = 0, 0
    try:
        app = json.loads(resp.headers.get("X-App-Usage") or "{}")
        pct = max([pct] + [v for v in app.values() if isinstance(v, (int, float))])
        buc = json.loads(resp.headers.get("X-Business-Use-Case-Usage") or "{}")
        for entries in buc.values():
            for e in entries:
                pct = max(pct, e.get("call_count", 0), e.get("total_time", 0),
                          e.get("total_cputime", 0))
                regain = max(regain, e.get("estimated_time_to_regain_access", 0))
    except (ValueError, AttributeError, TypeError):
        pass
    return pct, regain


def graph_call(method, url, params):
    params = dict(params, access_token=ACCESS_TOKEN)
    waited, net_fails = 0, 0
    while True:
        try:
            resp = (requests.get(url, params=params, timeout=(15, 60)) if method == "GET"
                    else requests.post(url, data=params, timeout=(15, 90)))
            r = resp.json()
        except (requests.exceptions.RequestException, ValueError) as e:
            net_fails += 1
            if net_fails >= 4:
                return {"error": {"code": "network", "message": str(e)}}
            time.sleep(10 * net_fails)
            continue
        pct, regain = _usage_pct(resp)
        err = r.get("error") if isinstance(r, dict) else None
        if err and err.get("code") in (4, 17, 32, 613):
            wait = max(RATE_LIMIT_WAIT, regain * 60)
            if waited + wait > RATE_LIMIT_MAX_WAIT:
                raise RateLimited(err.get("message"))
            print(f"    (hourly limit reached, waiting {wait // 60} min)", file=sys.stderr, flush=True)
            time.sleep(wait)
            waited += wait
            continue
        if pct >= SLOW_DOWN_AT:
            pause = 180 if pct >= 95 else 60
            print(f"    (hourly quota {pct}% used, pausing {pause}s)", file=sys.stderr, flush=True)
            time.sleep(pause)
        return r


def graph_batch(relative_urls):
    """GETs through the Batch API, 50 per call. One body (or None) per url."""
    out = []
    for i in range(0, len(relative_urls), 50):
        chunk = relative_urls[i:i + 50]
        r = graph_call("POST", GRAPH, {"batch": json.dumps(
            [{"method": "GET", "relative_url": u} for u in chunk]), "include_headers": "false"})
        if not isinstance(r, list):
            print(f"  Batch call failed: {r.get('error', {}).get('message')}", file=sys.stderr)
            out.extend([None] * len(chunk))
            continue
        for j in range(len(chunk)):
            resp = r[j] if j < len(r) else None
            try:
                out.append(json.loads(resp["body"]) if resp and resp.get("code") == 200 else None)
            except (ValueError, KeyError, TypeError):
                out.append(None)
    return out


BASIC_FIELDS = "id,media_product_type,like_count,comments_count,permalink,timestamp,username"


def edge_page(after, limit, fields):
    params = {"fields": fields, "media_relationship": json.dumps(["IS_TAGGED"]), "limit": limit}
    if after:
        params["after"] = after
    while True:
        r = graph_call("GET", f"{GRAPH}/{IG_USER_ID}/branded_content_advertisable_medias", params)
        e = r.get("error") or {}
        msg = (e.get("message") or "").lower()
        if e and ("reduce the amount of data" in msg or e.get("code") == 1) and params["limit"] > 1:
            params["limit"] = max(1, params["limit"] // 2)
            continue
        return r


EDGE_FIELDS = "id,permalink,owner_id,has_permission_for_partnership_ad"


def remember(edge_seen, page):
    for it in page:
        code = shortcode(it.get("permalink"))
        if code:
            edge_seen[code] = {"media_id": it["id"], "owner_id": it.get("owner_id")}


def find_new_content(known_codes, cutoff_day, edge_seen):
    """Edge pages, newest first. Only media NOT already in the table get their
    details fetched. Stops after STOP_AFTER_OLD known/too-old items in a row.
    Returns (new_items, cursor, scanned) so a rename search can keep going."""
    after, streak, scanned = None, 0, 0
    new, seen = [], set()
    exclude = {clean_handle(x) for x in EXCLUDE_CREATORS}
    while True:
        r = edge_page(after, DISCOVERY_LIMIT, EDGE_FIELDS)
        if "error" in r:
            print(f"  Partnership edge stopped: {r['error'].get('message')}", file=sys.stderr)
            return new, None, scanned
        page = r.get("data", [])
        if not page:
            return new, None, scanned
        scanned += len(page)
        remember(edge_seen, page)
        unknown = [it for it in page if shortcode(it.get("permalink")) not in known_codes]
        details = dict(zip([it["id"] for it in unknown],
                           graph_batch([f"{it['id']}?fields={BASIC_FIELDS}" for it in unknown])))
        for it in page:
            code = shortcode(it.get("permalink"))
            if code in known_codes:
                streak += 1
                continue
            d = details.get(it["id"]) or {}
            code = code or shortcode(d.get("permalink"))
            day = (d.get("timestamp") or "")[:10]
            if code in known_codes or (day and day < cutoff_day):
                streak += 1
                continue
            if not d or not code or code in seen:
                continue
            streak = 0
            creator = clean_handle(d.get("username"))
            if creator in exclude:
                continue
            if ONLY_REELS and (d.get("media_product_type") or "").upper() != "REELS":
                continue
            seen.add(code)
            new.append({"code": code, "day": day, "ts": d.get("timestamp") or "",
                        "creator": creator, "owner_id": it.get("owner_id"), "media_id": it["id"],
                        "likes": d.get("like_count"), "comments": d.get("comments_count"),
                        "permalink": d.get("permalink") or it.get("permalink") or "",
                        "can_run": it.get("has_permission_for_partnership_ad")})
        print(f"  ...edge scanned {scanned}, new {len(new)}", file=sys.stderr)
        after = (r.get("paging", {}).get("cursors") or {}).get("after")
        if not after or streak >= STOP_AFTER_OLD:
            return new, after, scanned
        time.sleep(CALL_PAUSE)


def search_edge(after, scanned, edge_seen, targets):
    """Keep paging the edge (cheap: no details) until one of each target creator's
    posts is found, or RESOLVE_SCAN_MAX items in total."""
    while after and scanned < RESOLVE_SCAN_MAX and not targets <= set(edge_seen):
        r = edge_page(after, DISCOVERY_LIMIT, "id,permalink,owner_id")
        if "error" in r:
            break
        page = r.get("data", [])
        if not page:
            break
        scanned += len(page)
        remember(edge_seen, page)
        after = (r.get("paging", {}).get("cursors") or {}).get("after")
        time.sleep(CALL_PAUSE)


def current_usernames(media_ids):
    """media id -> current @username of its owner (follows renames)."""
    ids = list(media_ids)
    bodies = graph_batch([f"{mid}?fields=username" for mid in ids])
    return {mid: clean_handle((b or {}).get("username")) for mid, b in zip(ids, bodies) if b}


def creator_info(username, wanted, since):
    """Business Discovery: followers, display name, and like/comment counts for
    `wanted` shortcodes, paging back to `since` (None = no posts needed)."""
    out = {"followers": None, "name": None, "found": {}, "err": None}
    after, pages = None, 0
    while True:
        if since is None:
            fields = f"business_discovery.username({username}){{followers_count,name}}"
        else:
            media = (f"media.after({after}).limit({BD_PAGE_SIZE})" if after
                     else f"media.limit({BD_PAGE_SIZE})")
            fields = (f"business_discovery.username({username}){{followers_count,name,"
                      f"{media}{{permalink,like_count,comments_count,timestamp}}}}")
        r = graph_call("GET", f"{GRAPH}/{IG_USER_ID}", {"fields": fields})
        if "error" in r:
            e = r["error"]
            out["err"] = f"{e.get('code')}/{e.get('error_subcode', '-')}: {e.get('message')}"
            return out
        bd = r.get("business_discovery", {})
        out["followers"] = bd.get("followers_count", out["followers"])
        out["name"] = bd.get("name") or out["name"]
        if since is None:
            return out
        m = bd.get("media", {})
        data = m.get("data", [])
        last_ts = None
        for it in data:
            code = shortcode(it.get("permalink"))
            if code in wanted:
                out["found"][code] = {"likes": it.get("like_count"),
                                      "comments": it.get("comments_count")}
            last_ts = it.get("timestamp") or last_ts
        pages += 1
        new_after = (m.get("paging", {}).get("cursors") or {}).get("after")
        if (not data or wanted <= set(out["found"]) or not new_after or new_after == after
                or pages >= 20 or (last_ts and last_ts[:10] < since)):
            return out
        after = new_after
        time.sleep(CALL_PAUSE)


# =============================== CLICKUP =======================================
_dm_channel_id = None


def _clickup_headers():
    return {"Authorization": CLICKUP_TOKEN, "Content-Type": "application/json"}


def clickup_dm_channel():
    """Channel id of the DM with CLICKUP_NOTIFY_USER_ID. ClickUp returns the
    existing DM if there is one. If the token belongs to that same user, this
    is the self-DM (no notifications: use a separate bot account's token)."""
    global _dm_channel_id
    if _dm_channel_id:
        return _dm_channel_id
    me = requests.get("https://api.clickup.com/api/v2/user",
                      headers=_clickup_headers(), timeout=30).json()
    token_owner = str((me.get("user") or {}).get("id", ""))
    users = [] if token_owner == CLICKUP_NOTIFY_USER_ID else [CLICKUP_NOTIFY_USER_ID]
    r = requests.post(f"https://api.clickup.com/api/v3/workspaces/{CLICKUP_WORKSPACE_ID}"
                      f"/chat/channels/direct_message",
                      json={"user_ids": users}, headers=_clickup_headers(), timeout=30)
    if r.status_code >= 300:
        raise RuntimeError(f"DM lookup failed: {r.status_code} {r.text[:300]}")
    j = r.json()
    _dm_channel_id = (j.get("data") if isinstance(j.get("data"), dict) else j).get("id")
    if not _dm_channel_id:
        raise RuntimeError(f"DM lookup returned no channel id: {str(j)[:300]}")
    return _dm_channel_id


def clickup_post(content, notify=False):
    """Post a markdown message to the DM, the channel, or both (CLICKUP_SEND_TO).
    When posting to the channel only, notify=True assigns the message to you."""
    to_dm = CLICKUP_SEND_TO in ("dm", "both") and CLICKUP_NOTIFY_USER_ID
    to_channel = CLICKUP_SEND_TO in ("channel", "both") and CLICKUP_CHANNEL_ID
    if not (CLICKUP_TOKEN and CLICKUP_WORKSPACE_ID and (to_dm or to_channel)):
        print("(ClickUp not configured: message not sent)", file=sys.stderr)
        return
    targets = ([("DM", None)] if to_dm else []) + ([("channel", CLICKUP_CHANNEL_ID)] if to_channel else [])
    for label, channel in targets:
        body = {"type": "message", "content": content, "content_format": "text/md"}
        if label == "channel" and notify and not to_dm and CLICKUP_NOTIFY_USER_ID:
            body["assignee"] = CLICKUP_NOTIFY_USER_ID
            body["followers"] = [CLICKUP_NOTIFY_USER_ID]
        try:
            channel = channel or clickup_dm_channel()
            url = (f"https://api.clickup.com/api/v3/workspaces/{CLICKUP_WORKSPACE_ID}"
                   f"/chat/channels/{channel}/messages")
            r = requests.post(url, json=body, timeout=30, headers=_clickup_headers())
            if r.status_code >= 300:
                print(f"ClickUp {label} message failed: {r.status_code} {r.text[:300]}", file=sys.stderr)
            else:
                print(f"ClickUp message sent ({label}).")
        except (requests.exceptions.RequestException, RuntimeError, ValueError) as e:
            print(f"ClickUp {label} message failed: {e}", file=sys.stderr)

def _median(nums):
    nums = sorted(n for n in nums if n is not None)
    if not nums:
        return None
    mid = len(nums) // 2
    return nums[mid] if len(nums) % 2 else (nums[mid - 1] + nums[mid]) / 2


def good_reason(likes, comments, followers, median, history):
    """Why a video counts as a good performer, or None."""
    likes, comments = likes or 0, comments or 0
    if likes < GOOD_MIN_LIKES:
        return None
    why = []
    if median and history >= GOOD_MIN_HISTORY and likes >= GOOD_VS_MEDIAN * median:
        why.append(f"{likes / median:.1f}x their usual likes")
    if followers and (likes + comments) / followers >= GOOD_ENGAGEMENT_RATE:
        why.append(f"{(likes + comments) / followers:.1%} engagement")
    return ", ".join(why) or None


# =============================== GOOGLE ========================================
def get_google_creds():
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
                sys.exit(f"Google token refresh failed ({e}). Re-run locally to get a new "
                         f"token.json (and update the GOOGLE_TOKEN_JSON secret).")
        elif IN_CI:
            sys.exit("No usable Google token in CI: set the GOOGLE_TOKEN_JSON secret.")
        else:
            from google_auth_oauthlib.flow import InstalledAppFlow
            creds = InstalledAppFlow.from_client_secrets_file(CREDENTIALS_FILE, SCOPES)\
                .run_local_server(port=0)
        with open(TOKEN_FILE, "w") as f:
            f.write(creds.to_json())
    return creds


REG_HEADER = ["handle", "ig_user_id", "sample_media_id", "previous_handles", "last_seen"]


def read_registry(ss, tab):
    q = "'" + tab.replace("'", "''") + "'"
    try:
        vals = ss.values().get(spreadsheetId=SPREADSHEET_ID, range=q).execute().get("values", [])
    except Exception:
        return {}                                   # tab doesn't exist yet
    reg = {}
    for row in vals[1:]:
        row = (row + [""] * 5)[:5]
        h = clean_handle(row[0])
        if h:
            reg[h] = dict(zip(REG_HEADER, row), handle=h)
    return reg


def write_registry(ss, tab, reg):
    q = "'" + tab.replace("'", "''") + "'"
    meta = ss.get(spreadsheetId=SPREADSHEET_ID, fields="sheets.properties.title").execute()
    if tab not in [x["properties"]["title"] for x in meta.get("sheets", [])]:
        ss.batchUpdate(spreadsheetId=SPREADSHEET_ID, body={"requests": [
            {"addSheet": {"properties": {"title": tab}}}]}).execute()
    rows = [REG_HEADER] + [[r.get(k, "") for k in REG_HEADER]
                           for _, r in sorted(reg.items())]
    ss.values().clear(spreadsheetId=SPREADSHEET_ID, range=q).execute()
    ss.values().update(spreadsheetId=SPREADSHEET_ID, range=f"{q}!A1",
                       valueInputOption="RAW", body={"values": rows}).execute()


# ================================ MAIN =========================================
def main():
    t0 = time.time()
    if not (ACCESS_TOKEN and IG_USER_ID and SPREADSHEET_ID):
        sys.exit("Set ACCESS_TOKEN + IG_USER_ID (ad_config) and SPREADSHEET_ID (top of script).")
    today = datetime.now(timezone.utc).replace(tzinfo=None)
    cutoff_day = (today - timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    refresh_since = (today - timedelta(days=REFRESH_DAYS)).strftime("%Y-%m-%d")

    from googleapiclient.discovery import build
    ss = build("sheets", "v4", credentials=get_google_creds(), cache_discovery=False).spreadsheets()
    q = "'" + SHEET_TAB.replace("'", "''") + "'"
    values = ss.values().get(spreadsheetId=SPREADSHEET_ID, range=q,
                             valueRenderOption="UNFORMATTED_VALUE").execute().get("values", [])
    if not values:
        sys.exit(f"Tab '{SHEET_TAB}' is empty or missing.")
    header_raw = values[0]
    header = [str(h).strip().lower() for h in header_raw]

    def col(name):
        n = name.strip().lower()
        if n not in header:
            sys.exit(f"Header '{name}' not found in row 1 of '{SHEET_TAB}'. Found: {header_raw}")
        return header.index(n)

    C = {k: col(v) for k, v in dict(num=H_NUM, handle=H_HANDLE, followers=H_FOLLOWERS,
                                    name=H_NAME, status=H_STATUS, post=H_POST, link=H_LINK,
                                    date=H_DATE, likes=H_LIKES, comments=H_COMMENTS,
                                    launch=H_LAUNCH).items()}

    def cell(row, key):
        i = C[key]
        return row[i] if i < len(row) else ""

    # --- read the table ---
    known_codes, creators, max_num = set(), {}, 0
    code_owner = {}                                 # shortcode -> table handle
    exclude = {clean_handle(x) for x in EXCLUDE_CREATORS}
    for n, row in enumerate(values[1:], start=2):
        max_num = max(max_num, to_int(cell(row, "num")) or 0)
        h, code = clean_handle(cell(row, "handle")), shortcode(cell(row, "link"))
        if code:
            known_codes.add(code)
        if not h or h in exclude:
            continue
        if code:
            code_owner[code] = h
        c = creators.setdefault(h, {"rows": [], "max_post": 0, "recent": {}})
        m = re.search(r"(\d+)", str(cell(row, "post")))
        if m:
            c["max_post"] = max(c["max_post"], int(m.group(1)))
        c["rows"].append((n, row))
        d = parse_date(cell(row, "date"))
        if code and d and d.strftime("%Y-%m-%d") >= refresh_since:
            c["recent"][code] = (n, row)

    print(f"{'DRY RUN, nothing will be written. ' if DRY_RUN else ''}Table: {len(values) - 1} rows, "
          f"{len(creators)} creators, last N° {max_num}.")
    print(f"New Reels since {cutoff_day} | refresh likes since {refresh_since}\n")

    updates, log = [], []
    stats = dict(new=0, likes=0, comments=0, followers=0, kept_higher=0, failed=0, renamed=0)

    def set_cell(n, key, old, new, h, code):
        updates.append({"range": f"{q}!{_col(C[key] + 1)}{n}", "values": [[new]]})
        log.append(["update", n, h, code, key, old, new])

    registry = read_registry(ss, REGISTRY_TAB)
    today_s = today.strftime("%Y-%m-%d")
    edge_seen = {}

    def register(h, owner_id=None, media_id=None):
        r = registry.setdefault(h, {"handle": h})
        if owner_id:
            r["ig_user_id"] = str(owner_id)
        if media_id:
            r["sample_media_id"] = str(media_id)
        r["last_seen"] = today_s

    try:
        # --- 1. new content ---
        print("Checking Partnership Ads for new Reels...")
        new_items, edge_after, edge_scanned = find_new_content(known_codes, cutoff_day, edge_seen)
        print(f"Found {len(new_items)} new Reel(s).\n")

        # --- 2 + 3. creators: followers, names, recent likes/comments ---
        todo = set(creators) if UPDATE_FOLLOWERS else {h for h, c in creators.items() if c["recent"]}
        todo |= {it["creator"] for it in new_items if it["creator"]}
        info = {}
        print(f"Updating {len(todo)} creator(s)...")
        for i, h in enumerate(sorted(todo), 1):
            c = creators.get(h, {"recent": {}})
            wanted = set(c["recent"])
            info[h] = creator_info(h, wanted, refresh_since if wanted else None)
            time.sleep(CALL_PAUSE)

        # --- 4. renames: handles that stopped working ---
        if not registry:                            # first run: fill the Creator IDs tab
            print("First run: building the Creator IDs tab from the Partnership Ads edge...")
            search_edge(edge_after, edge_scanned, edge_seen, set(code_owner))
        for code, e in edge_seen.items():           # learn ids from what the edge showed
            if code in code_owner:
                register(code_owner[code], e["owner_id"], e["media_id"])
        for it in new_items:
            register(it["creator"], it["owner_id"], it["media_id"])

        broken = [h for h, inf in info.items() if inf["err"] and "2207013" in inf["err"]]
        renamed = {}
        if broken:
            need = {h for h in broken if not registry.get(h, {}).get("sample_media_id")}
            if need:                                 # look deeper on the edge for their posts
                targets = {code for code, h in code_owner.items() if h in need}
                search_edge(edge_after, edge_scanned, edge_seen, targets)
                for code, e in edge_seen.items():
                    if code_owner.get(code) in need:
                        register(code_owner[code], e["owner_id"], e["media_id"])
            mids = {registry[h]["sample_media_id"]: h for h in broken
                    if registry.get(h, {}).get("sample_media_id")}
            for mid, now in current_usernames(mids).items():
                old = mids[mid]
                if now and now != old:
                    retry = creator_info(now, set(creators[old]["recent"]),
                                         refresh_since if creators[old]["recent"] else None)
                    if not retry["err"]:
                        info[old] = retry
                        renamed[old] = now
        for h, inf in info.items():
            if inf["err"]:
                stats["failed"] += 1
                last = creators.get(h, {}).get("rows", [])
                link = cell(last[-1][1], "link") if last else ""
                print(f"  @{h}: {inf['err']}  -> check manually: {link}", file=sys.stderr)
        for old, now in renamed.items():
            print(f"  RENAMED @{old} -> @{now}")
            r = registry.pop(old, {"handle": old})
            prev = [x for x in str(r.get("previous_handles", "")).split(",") if x]
            r.update(handle=now, previous_handles=",".join(prev + [old]), last_seen=today_s)
            registry[now] = r
    except RateLimited as e:
        sys.exit(f"\nMeta hourly limit still hit after {RATE_LIMIT_MAX_WAIT // 60} min ({e}). "
                 f"Nothing written; the next run will catch up.")

    # --- plan updates on existing rows ---
    good, needs_check = [], []
    medians = {h: (_median([to_int(cell(r, "likes")) for _, r in c["rows"]]), len(c["rows"]))
               for h, c in creators.items()}
    for h, inf in info.items():
        if inf["err"] and h not in renamed:
            last = creators.get(h, {}).get("rows", [])
            needs_check.append((h, cell(last[-1][1], "link") if last else ""))
    for h, c in creators.items():
        inf = info.get(h)
        if not inf:
            continue
        new_foll = fmt_followers(inf["followers"])
        if UPDATE_FOLLOWERS and new_foll:
            for n, row in c["rows"]:
                if str(cell(row, "followers")).strip() != new_foll:
                    set_cell(n, "followers", cell(row, "followers"), new_foll, h, "")
                    stats["followers"] += 1
        for code, (n, row) in c["recent"].items():
            m = inf["found"].get(code)
            if not m:
                continue
            old_l, old_c = to_int(cell(row, "likes")), to_int(cell(row, "comments"))
            new_l = max(x for x in (old_l, m.get("likes"), 0) if x is not None)
            new_c = max(x for x in (old_c, m.get("comments"), 0) if x is not None)
            med, hist = medians.get(h, (None, 0))
            why = good_reason(new_l, new_c, inf["followers"], med, hist)
            if why and not good_reason(old_l, old_c, inf["followers"], med, hist):
                good.append({"h": renamed.get(h, h), "post": cell(row, "post"), "likes": new_l,
                             "link": shortcode(cell(row, "link")), "why": why, "new": False})
            for key in ("likes", "comments"):
                new = m.get(key)
                if new is None:
                    continue
                old = to_int(cell(row, key))
                if old == new:
                    continue
                if NEVER_DECREASE and old is not None and new < old:
                    stats["kept_higher"] += 1
                    log.append(["kept_higher", n, h, code, key, old, new])
                    continue
                set_cell(n, key, cell(row, key), new, h, code)
                stats[key] += 1

    if AUTO_RENAME:
        for old, now in renamed.items():
            for n, row in creators[old]["rows"]:
                set_cell(n, "handle", cell(row, "handle"), f"@{now}", now, "")
                stats["renamed"] += 1
            creators[now] = creators.pop(old)      # new posts continue the same numbering

    # --- build new rows: oldest first, post numbers continue per creator ---
    new_rows, added = [], []
    for it in sorted(new_items, key=lambda x: x["ts"]):
        h = it["creator"]
        c = creators.setdefault(h, {"rows": [], "max_post": 0, "recent": {}})
        c["max_post"] += 1
        max_num += 1
        inf = info.get(h) or {}
        display = inf.get("name") or h
        link = f"instagram.com/reel/{it['code']}/"
        row = [""] * len(header_raw)
        vals = {
            "num": max_num,
            "handle": f"@{h}",
            "followers": fmt_followers(inf.get("followers")) or "",
            "name": f'=HYPERLINK("https://www.instagram.com/{h}/","{_q(display)}")',
            "status": STATUS_IF_PERMISSION if it["can_run"] is True else STATUS_IF_NO_PERMISSION,
            "post": f"Post {c['max_post']}",
            "link": f'=HYPERLINK("https://{link}","{link}")',
            "date": it["day"],
            "likes": it["likes"] if it["likes"] is not None else "",
            "comments": it["comments"] if it["comments"] is not None else "",
            "launch": NEW_ROW_LAUNCH_STATUS,
        }
        for k, v in vals.items():
            row[C[k]] = v
        new_rows.append(row)
        stats["new"] += 1
        med, hist = medians.get(h, (None, 0))
        why = good_reason(it["likes"], it["comments"], inf.get("followers"), med, hist)
        added.append({"h": h, "post": f"Post {c['max_post']}", "likes": it["likes"] or 0,
                      "link": it["code"], "why": why, "new": True, "can_run": it["can_run"]})
        if why:
            good.append(added[-1])
        log.append(["new_row", "", h, it["code"], "post", "", f"Post {c['max_post']}"])
        print(f"  + @{h} Post {c['max_post']}  {it['day']}  {link}")

    # --- write ---
    with open(LOG_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["action", "sheet_row", "creator", "shortcode", "field", "old", "new"])
        w.writerows(log)

    if not DRY_RUN:
        write_registry(ss, REGISTRY_TAB, registry)
        for i in range(0, len(updates), 1000):
            ss.values().batchUpdate(spreadsheetId=SPREADSHEET_ID, body={
                "valueInputOption": "RAW", "data": updates[i:i + 1000]}).execute()
        if new_rows:
            res = ss.values().append(spreadsheetId=SPREADSHEET_ID, range=f"{q}!A1",
                                     valueInputOption="USER_ENTERED",
                                     insertDataOption="INSERT_ROWS",
                                     body={"values": new_rows}).execute()
            # Date column as yyyy-mm-dd, like the rest of the table
            m = re.search(r"![A-Z]+(\d+):[A-Z]+(\d+)", res.get("updates", {}).get("updatedRange", ""))
            if m:
                meta = ss.get(spreadsheetId=SPREADSHEET_ID,
                              fields="sheets.properties(sheetId,title)").execute()
                sid = next(s["properties"]["sheetId"] for s in meta["sheets"]
                           if s["properties"]["title"] == SHEET_TAB)
                ss.batchUpdate(spreadsheetId=SPREADSHEET_ID, body={"requests": [{"repeatCell": {
                    "range": {"sheetId": sid, "startRowIndex": int(m.group(1)) - 1,
                              "endRowIndex": int(m.group(2)),
                              "startColumnIndex": C["date"], "endColumnIndex": C["date"] + 1},
                    "cell": {"userEnteredFormat": {"numberFormat": {"type": "DATE",
                                                                    "pattern": "yyyy-mm-dd"}}},
                    "fields": "userEnteredFormat.numberFormat"}}]}).execute()

    verb = "Planned" if DRY_RUN else "Done"
    print(f"\n{verb}: {stats['new']} new row(s), {stats['likes']} likes, {stats['comments']} "
          f"comments, {stats['followers']} follower cells, {stats['renamed']} handle cells "
          f"(renames) updated. Creator IDs known: "
          f"{sum(1 for r in registry.values() if r.get('ig_user_id'))}/{len(creators)}.")
    print(f"Kept higher sheet value: {stats['kept_higher']} | Creators not readable: "
          f"{stats['failed']} | Log: {LOG_CSV} | {time.time() - t0:.0f}s")
    if DRY_RUN:
        print("Check the log, then set DRY_RUN = False to write.")

    # --- ClickUp summary ---
    ig = lambda code: f"https://www.instagram.com/reel/{code}/"
    lines = [f"**{BRAND_LABEL} white-list sync** {today.strftime('%Y-%m-%d')}"
             f"{' (DRY RUN)' if DRY_RUN else ''}"]
    if good:
        mention = f"@{CLICKUP_NOTIFY_NAME} " if CLICKUP_NOTIFY_NAME and CLICKUP_SEND_TO != "dm" else ""
        lines += ["", f"🔥 **Good performer{'s' if len(good) > 1 else ''}** {mention}"]
        for g in good:
            lines.append(f"- @{g['h']} {g['post']}: {g['likes']:,} likes ({g['why']})"
                         f"{' NEW' if g['new'] else ''} [watch]({ig(g['link'])})")
    if added:
        lines += ["", f"✅ **{len(added)} new Reel{'s' if len(added) > 1 else ''} added**"]
        for a in added:
            perm = "" if a["can_run"] is True else " (no ad permission yet)"
            lines.append(f"- @{a['h']} {a['post']}: {a['likes']:,} likes [watch]({ig(a['link'])}){perm}")
    else:
        lines += ["", "No new Reels."]
    if renamed:
        lines += ["", "✏️ **Renamed:** " + ", ".join(f"@{o} → @{n}" for o, n in renamed.items())]
    if needs_check:
        lines += ["", "⚠️ **Couldn't read (check the handle):** "
                  + ", ".join(f"@{h} ([last post](https://{l}))" if l else f"@{h}"
                              for h, l in needs_check)]
    foll_creators = len({row[2] for row in log if row[0] == "update" and row[4] == "followers"})
    lines += ["", f"Refreshed {stats['likes']} likes, {stats['comments']} comments, "
                  f"follower counts for {foll_creators} creators."]
    message = "\n".join(lines)

    if not (added or good or renamed or needs_check or NOTIFY_WHEN_NOTHING_NEW):
        return
    if DRY_RUN and not NOTIFY_IN_DRY_RUN:
        print("\n--- ClickUp message (not sent in dry run) ---\n" + message)
    else:
        clickup_post(message, notify=bool(good))


if __name__ == "__main__":
    if "--clickup-check" in sys.argv:
        clickup_check()
        sys.exit(0)
    try:
        main()
    except SystemExit as e:
        if e.code not in (0, None) and not DRY_RUN:
            clickup_post(f"⚠️ **{BRAND_LABEL} white-list sync stopped:** {e.code}")
        raise
    except Exception as e:
        if not DRY_RUN:
            clickup_post(f"❌ **{BRAND_LABEL} white-list sync failed:** `{type(e).__name__}: {e}`",
                         notify=True)
        raise