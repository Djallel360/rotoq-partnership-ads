#!/usr/bin/env python3
"""
RUN-ONCE: refresh Likes, Comments (and creator Followers) in the white-list
table ("Instagram" tab) for every row that has a content link.

How it works
  1. Reads the tab and groups rows by creator (IG Handle, cleaned up:
     "@Bentley.bbq ", "bentley.bbq" and "@bentley.bbq" are the same creator).
  2. For each creator, calls Business Discovery on the brand's IG account. It
     returns the creator's follower count and their posts with like_count and
     comments_count, paged until every post in the sheet is found or the
     creator's posts get older than the oldest one we need.
  3. Matches posts to rows by shortcode (the code in /reel/XXXX or /p/XXXX),
     so /p/ vs /reel/ links and trailing slashes don't matter.
  4. Writes only the cells that changed. Views, N°, post, costs, formulas
     and every other column are never touched.

DRY_RUN = True first: nothing is written, every planned change goes to
whitelist_update_log.csv. Check it, then set DRY_RUN = False and run again.

Uses the same ad_config.py / env vars / token.json as partnership_ads_to_sheet.py.
Requires: pip install requests google-api-python-client google-auth-oauthlib
"""

import csv
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timedelta

import requests

# =========================== WHERE TO WRITE ====================================
SPREADSHEET_ID = "1N-vRGcJ7k8m6c5Nso_CMHbOsG6GUmiE-xwyTKT1lwVM"           # id of the white-list spreadsheet (between /d/ and /edit)
SHEET_TAB = "Instagram"       # tab holding the table
# ===============================================================================

# ------------------------------- SETTINGS --------------------------------------
DRY_RUN = False                # True = log planned changes only, write nothing

UPDATE_LIKES = True
UPDATE_COMMENTS = True
UPDATE_FOLLOWERS = True       # writes the creator's count on all their rows, e.g. "252K"

# Business Discovery like_count EXCLUDES likes on ads made from the post, so
# for launched posts it can be lower than what's in the sheet. True = never
# lower a Likes/Comments value (logged as "kept_higher" instead).
NEVER_DECREASE = True

# Only refresh rows published on/after this date ("" = every row). Old posts
# barely change, and skipping them saves most of the paging (bentley goes back to 2023).
ROWS_SINCE = ""               # e.g. "2025-10-01"

PAGE_SIZE = 50                # posts per Business Discovery page
MAX_PAGES_PER_CREATOR = 100   # safety cap (5,000 posts)
DATE_BUFFER_DAYS = 30         # keep paging this far past the oldest date in the sheet
CALL_PAUSE = 0.5
LOG_CSV = "whitelist_update_log.csv"

# Rate limits: Meta allows ~200 calls/hour for an app with one user, and the
# partnership script's batch calls count toward that too.
RATE_LIMIT_WAIT = 300         # seconds between retries after a rate-limit error
RATE_LIMIT_MAX_WAIT = 75 * 60 # give up after this long; progress is kept
SLOW_DOWN_AT = 85             # % of app quota used: start pausing between calls

# Progress file: finished creators are saved here, so a rerun (after a rate
# limit, or switching DRY_RUN off) doesn't call Meta for them again.
# Delete the file to pull fresh numbers.
PROGRESS_FILE = "run_once_progress.json"

# Header names in row 1 (matched case-insensitively, spaces trimmed)
COL_HANDLE = "IG Handle"
COL_FOLLOWERS = "Followers"
COL_LINK = "Content (Video) Link"
COL_DATE = "Date Published"
COL_LIKES = "Likes"
COL_COMMENTS = "Comments"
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
    """Sheet dates arrive as serial numbers (UNFORMATTED_VALUE) or text like 9/16/2026."""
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
    """Instagram-style, matching the sheet: 950, 3.6K, 82.8K, 252K, 1.1M (rounded down)."""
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


# ================================ META =========================================
class RateLimited(Exception):
    pass


def _usage_pct(resp):
    """Highest % used from Meta's X-App-Usage / X-Business-Use-Case-Usage headers."""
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


def graph_get(url, params):
    params = dict(params, access_token=ACCESS_TOKEN)
    waited, net_fails = 0, 0
    while True:
        try:
            resp = requests.get(url, params=params, timeout=(15, 60))
            r = resp.json()
        except (requests.exceptions.RequestException, ValueError) as e:
            net_fails += 1
            if net_fails >= 4:
                return {"error": {"code": "network", "message": str(e)}}
            time.sleep(10 * net_fails)
            continue

        pct, regain = _usage_pct(resp)
        err = r.get("error")
        if err and err.get("code") in (4, 17, 32, 613):
            # Meta sometimes says how long to wait (minutes); otherwise RATE_LIMIT_WAIT
            wait = max(RATE_LIMIT_WAIT, regain * 60)
            if waited + wait > RATE_LIMIT_MAX_WAIT:
                raise RateLimited(err.get("message"))
            print(f"\n    (hourly limit reached, waiting {wait // 60} min; gives up after "
                  f"{(RATE_LIMIT_MAX_WAIT - waited) // 60} more min with no progress)",
                  file=sys.stderr, flush=True)
            time.sleep(wait)
            waited += wait
            continue

        if pct >= SLOW_DOWN_AT:
            pause = 180 if pct >= 95 else 60
            print(f"\n    (hourly quota {pct}% used, pausing {pause}s)", file=sys.stderr, flush=True)
            time.sleep(pause)
        return r


def discover_creator(username, wanted, oldest, state, save):
    """Pages through a creator's posts. `state` holds progress (cursor, found, ...)
    and is saved after EVERY page, so a stop mid-creator loses nothing."""
    state.setdefault("found", {})
    state.setdefault("scanned", 0)
    state.setdefault("pages", 0)
    stop_before = (oldest - timedelta(days=DATE_BUFFER_DAYS)) if oldest else None
    after = state.get("cursor")
    seen_cursors = {after} if after else set()

    while state["pages"] < MAX_PAGES_PER_CREATOR:
        media = (f"media.after({after}).limit({PAGE_SIZE})" if after
                 else f"media.limit({PAGE_SIZE})")
        fields = (f"business_discovery.username({username})"
                  f"{{followers_count,{media}{{permalink,like_count,comments_count,timestamp}}}}")
        r = graph_get(f"{GRAPH}/{IG_USER_ID}", {"fields": fields})
        if "error" in r:
            e = r["error"]
            state["err"] = f"{e.get('code')}/{e.get('error_subcode', '-')}: {e.get('message')}"
            break

        bd = r.get("business_discovery", {})
        state["followers"] = bd.get("followers_count", state.get("followers"))
        m = bd.get("media", {})
        data = m.get("data", [])
        if not data:
            break                                     # past the creator's last post
        state["pages"] += 1
        state["scanned"] += len(data)
        last_ts = None
        for it in data:
            code = shortcode(it.get("permalink"))
            if code in wanted:
                state["found"][code] = {"likes": it.get("like_count"),
                                        "comments": it.get("comments_count")}
            last_ts = it.get("timestamp") or last_ts
        if last_ts:
            state["oldest_seen"] = last_ts[:10]

        after = (m.get("paging", {}).get("cursors") or {}).get("after")
        state["cursor"] = after
        save()
        if len(wanted) > 20:                          # live progress for big creators
            print(f"\n    page {state['pages']}: back to {state.get('oldest_seen', '?')}, "
                  f"matched {len(state['found'])}/{len(wanted)}", end="", flush=True)

        if wanted <= set(state["found"]):
            break                                     # every sheet post found
        if stop_before and last_ts:
            try:
                if datetime.strptime(last_ts[:10], "%Y-%m-%d") < stop_before:
                    break                             # past the oldest post we need
            except ValueError:
                pass
        if not after or after in seen_cursors:
            break
        seen_cursors.add(after)
        time.sleep(CALL_PAUSE)

    state["done"] = True
    save()
    return state


# =============================== GOOGLE ========================================
def get_google_creds():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    creds = None
    if os.path.exists(TOKEN_FILE):
        creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            from google_auth_oauthlib.flow import InstalledAppFlow
            creds = InstalledAppFlow.from_client_secrets_file(CREDENTIALS_FILE, SCOPES)\
                .run_local_server(port=0)
        with open(TOKEN_FILE, "w") as f:
            f.write(creds.to_json())
    return creds


# ================================ MAIN =========================================
def main():
    t0 = time.time()
    if not (ACCESS_TOKEN and IG_USER_ID and SPREADSHEET_ID):
        sys.exit("Set ACCESS_TOKEN + IG_USER_ID (ad_config) and SPREADSHEET_ID (top of script).")

    from googleapiclient.discovery import build
    ss = build("sheets", "v4", credentials=get_google_creds(), cache_discovery=False).spreadsheets()
    q = "'" + SHEET_TAB.replace("'", "''") + "'"
    values = ss.values().get(spreadsheetId=SPREADSHEET_ID, range=q,
                             valueRenderOption="UNFORMATTED_VALUE").execute().get("values", [])
    if not values:
        sys.exit(f"Tab '{SHEET_TAB}' is empty or missing.")

    header = [str(h).strip().lower() for h in values[0]]

    def col(name, required=True):
        n = name.strip().lower()
        if n in header:
            return header.index(n)
        if required:
            sys.exit(f"Header '{name}' not found in row 1 of '{SHEET_TAB}'. Found: {values[0]}")
        return None

    c_handle, c_link, c_date = col(COL_HANDLE), col(COL_LINK), col(COL_DATE, False)
    c_likes, c_comments = col(COL_LIKES), col(COL_COMMENTS)
    c_foll = col(COL_FOLLOWERS) if UPDATE_FOLLOWERS else None

    def cell(row, i):
        return row[i] if i is not None and i < len(row) else ""

    # Group rows by creator
    creators = {}                      # handle -> {"rows": [...], "codes": set, "oldest": dt}
    skipped_rows, skipped_old = 0, 0
    since = parse_date(ROWS_SINCE) if ROWS_SINCE else None
    for n, row in enumerate(values[1:], start=2):
        h, code = clean_handle(cell(row, c_handle)), shortcode(cell(row, c_link))
        if not h or not code:
            skipped_rows += 1
            continue
        d = parse_date(cell(row, c_date))
        if since and d and d < since:
            skipped_old += 1
            continue
        c = creators.setdefault(h, {"rows": [], "codes": set(), "oldest": None})
        c["rows"].append((n, code, row))
        c["codes"].add(code)
        if d and (c["oldest"] is None or d < c["oldest"]):
            c["oldest"] = d

    total_rows = sum(len(c["rows"]) for c in creators.values())
    print(f"{'DRY RUN, nothing will be written. ' if DRY_RUN else ''}"
          f"{total_rows} rows across {len(creators)} creators "
          f"({skipped_rows} rows without handle/link skipped"
          f"{f', {skipped_old} rows before {ROWS_SINCE} left alone' if since else ''}).\n")

    updates, log = [], []
    stats = dict(likes=0, comments=0, followers=0, kept_higher=0, unmatched=0, failed_creators=0)

    def plan(n, ci, old, new, field, handle, code):
        updates.append({"range": f"{q}!{_col(ci + 1)}{n}", "values": [[new]]})
        log.append([n, handle, code, field, old, new, "update"])

    progress = {}
    if os.path.exists(PROGRESS_FILE):
        with open(PROGRESS_FILE, encoding="utf-8") as f:
            progress = json.load(f)
        print(f"Reusing saved results for {len(progress)} creator(s) from {PROGRESS_FILE} "
              f"(delete it to pull fresh numbers).\n")

    for i, (h, c) in enumerate(sorted(creators.items(), key=lambda x: -len(x[1]["rows"])), 1):
        print(f"[{i}/{len(creators)}] @{h}: {len(c['rows'])} rows...", end=" ", flush=True)
        state = progress.get(h) or {}
        if state.get("codes") and not set(state["codes"]) >= c["codes"]:
            state = {}                                # sheet gained posts: rescan
        state["codes"] = sorted(c["codes"])
        progress[h] = state

        def save():
            with open(PROGRESS_FILE, "w", encoding="utf-8") as f:
                json.dump(progress, f)

        if state.get("done"):
            print("(saved)", end=" ")
        else:
            if state.get("pages"):
                print(f"(resuming at page {state['pages'] + 1})", end=" ", flush=True)
            try:
                discover_creator(h, c["codes"], c["oldest"], state, save)
            except RateLimited as e:
                print("STOPPED")
                sys.exit(f"\nStill rate-limited after {RATE_LIMIT_MAX_WAIT // 60} min with no "
                         f"progress ({e}).\nEverything so far is saved in {PROGRESS_FILE}, down "
                         f"to the last page of @{h}. Rerun later and it continues from there.")
            if len(c["codes"]) > 20:
                print("\n    ->", end=" ")
        followers, found, err = state.get("followers"), state.get("found", {}), state.get("err")
        scanned, oldest_seen = state.get("scanned", 0), state.get("oldest_seen")
        if err and err.split("/")[0] in ("10", "200", "190"):
            progress.pop(h, None)                     # token problem: don't keep this result
            save()
        if err and not found and err.split("/")[0] in ("10", "200", "190"):
            print(f"FAILED ({err})")
            sys.exit("\nToken/app problem, not a creator problem: every creator would fail the "
                     "same way. Fix the token's permissions (see notes) and run again.")
        if err and not found:
            stats["failed_creators"] += 1
            stats["unmatched"] += len(c["rows"])
            print(f"FAILED ({err})")
            for n, code, _ in c["rows"]:
                log.append([n, h, code, "", "", "", f"creator_failed: {err}"])
            continue
        print(f"matched {len(found)}/{len(c['codes'])} "
              f"(scanned {scanned} posts back to {oldest_seen or '?'})"
              f"{f', followers {fmt_followers(followers)}' if followers is not None else ''}"
              f"{f' (stopped early: {err})' if err else ''}")

        new_foll = fmt_followers(followers)
        for n, code, row in c["rows"]:
            if UPDATE_FOLLOWERS and new_foll and str(cell(row, c_foll)).strip() != new_foll:
                plan(n, c_foll, cell(row, c_foll), new_foll, "Followers", h, code)
                stats["followers"] += 1

            m = found.get(code)
            if not m:
                stats["unmatched"] += 1
                log.append([n, h, code, "", "", "", "post_not_found"])
                continue
            for field, ci, key, on in (("Likes", c_likes, "likes", UPDATE_LIKES),
                                       ("Comments", c_comments, "comments", UPDATE_COMMENTS)):
                new = m.get(key)
                if not on or new is None:          # None = creator hides like counts
                    continue
                old = to_int(cell(row, ci))
                if old == new:
                    continue
                if NEVER_DECREASE and old is not None and new < old:
                    stats["kept_higher"] += 1
                    log.append([n, h, code, field, old, new, "kept_higher"])
                    continue
                plan(n, ci, cell(row, ci), new, field, h, code)
                stats[key] += 1
        time.sleep(CALL_PAUSE)

    with open(LOG_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["sheet_row", "creator", "shortcode", "field", "old", "new", "status"])
        w.writerows(log)

    if updates and not DRY_RUN:
        for i in range(0, len(updates), 1000):
            ss.values().batchUpdate(spreadsheetId=SPREADSHEET_ID, body={
                "valueInputOption": "RAW", "data": updates[i:i + 1000]}).execute()

    verb = "Planned" if DRY_RUN else "Wrote"
    print(f"\n{verb} {len(updates)} cell changes: {stats['likes']} likes, "
          f"{stats['comments']} comments, {stats['followers']} followers.")
    print(f"Kept higher sheet value: {stats['kept_higher']} | Posts not found: "
          f"{stats['unmatched']} | Creators failed: {stats['failed_creators']}")
    print(f"Details: {LOG_CSV}  ({time.time() - t0:.0f}s)")
    if DRY_RUN:
        print("Check the log, then set DRY_RUN = False and run again to write.")


if __name__ == "__main__":
    main()