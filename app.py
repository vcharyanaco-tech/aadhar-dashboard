"""Aadhaar Transaction Monitor - Haryana Circle.

Admin: uploads master + transaction sheets, creates/resets/disables user logins.
Users: log in and view the dashboard only.
Run:  streamlit run app.py
"""
import base64
import hashlib
import hmac
import mimetypes
import os
import re
import secrets
import sqlite3
from io import BytesIO
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
import streamlit as st

import kv_sync

# plotly and openpyxl are imported on first use, not at module scope.
#
# The login page pays for every module-level import on a cold start, and Render's
# free tier runs on a throttled shared CPU where that cost is several times
# higher than on a workstation. Measured locally: streamlit 811 ms, pandas
# 485 ms, openpyxl 166 ms, plotly 87 ms. plotly is only needed for the dashboard
# charts and openpyxl only for the Excel exports, so neither is required to draw
# a login form, and paying for both on every cold start was roughly a fifth of
# the page's load time. pandas stays at module scope: parsers needs it, and
# read_sql_query is on the main path.


def _plotly():
    global _px
    if _px is None:
        import plotly.express as px
        _px = px
    return _px


def _excel_helpers():
    global _excel
    if _excel is None:
        from openpyxl.styles import Font
        from openpyxl.utils import get_column_letter
        _excel = (Font, get_column_letter)
    return _excel


_px = None
_excel = None
import parsers
from parsers import (
    date_from_filename,
    describe_excluded,
    norm_key,
    parse_first_usable as read_file,
    parse_label_date,
    parse_master,
    parse_operator_master,
    parse_tx,
    split_working_days,
    target_table,
)

DATA_DIR = Path(os.environ.get("APP_DATA_DIR", "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB = DATA_DIR / "aadhaar.db"
PBKDF2_ROUNDS = 200_000
MAX_FAILS, LOCK_MINUTES = 5, 5
# The shared initial password for bulk-created division logins. It lives in the
# environment, not in source: a credential committed to a public repository is
# published even if the file is later edited, and this one is handed to every
# division at once. Set AADHAR_DEFAULT_TEMP_PASSWORD on the host to keep using
# the Circle's standard password; when it is unset a random password is
# generated per batch instead of falling back to a shared default.
DEFAULT_TEMP_PASSWORD = os.environ.get("AADHAR_DEFAULT_TEMP_PASSWORD") or ""
# Idle logout in minutes. 0 disables it. Long enough not to interrupt a user
# mid-report, short enough that an unattended station is not still signed in.
SESSION_TIMEOUT_MINUTES = int(float(os.environ.get("SESSION_TIMEOUT_MINUTES") or 30))
APP_NAME = "HARYANA CIRCLE AADHAR MONITORING DASHBOARD"
# Put the India Post logo in the same folder as app.py, named logo.webp (or
# .png/.jpg). WebP is preferred and logo.webp is the one shipped: logo.png is
# 600x389 and the largest thing this app ever sends, but it is only ever
# displayed at about 170px, so it was roughly 3x oversized. At 400px wide the
# same image is 28 KB instead of 88 KB, and since the login page inlines it the
# saving lands on every single render. logo.png is kept unmodified as the source
# the webp was generated from.
LOGO = next((p for n in ("logo.webp", "logo.png", "logo.jpg", "logo.jpeg")
             if (p := Path(__file__).parent / n).exists()), None)


@st.cache_data(max_entries=1, show_spinner=False)
def _encode_logo(path_str, stamp):
    """Encode the logo once. `stamp` is part of the cache key, so replacing
    logo.png invalidates it without needing a manual cache clear."""
    mime = mimetypes.guess_type(path_str)[0] or "image/png"
    encoded = base64.b64encode(Path(path_str).read_bytes()).decode()
    return f"data:{mime};base64,{encoded}"


def logo_data_uri():
    """The logo as a data URI, encoded once per process rather than per render.

    It is ~88 KB on disk, which is ~118 KB once base64-encoded, and the login page
    inlines it. Streamlit re-runs the whole script on every interaction, so
    without this the same 118 KB was re-encoded on every single render.
    """
    if LOGO is None:
        return None
    stat = LOGO.stat()
    return _encode_logo(str(LOGO), f"{stat.st_mtime_ns}-{stat.st_size}")

st.set_page_config(page_title=APP_NAME, layout="wide")


# ---------------------------------------------------------------- database
_READ_ONLY_PREFIXES = ("SELECT", "PRAGMA", "WITH", "EXPLAIN")


def _is_write(sql):
    """True unless the statement is plainly a read.

    `run()` used to commit unconditionally, so every SELECT took a write lock
    and appended a WAL frame. There are dozens of reads per page render, so on a
    throttled free-plan instance that was a meaningful cost for no benefit.
    """
    return not sql.lstrip().upper().startswith(_READ_ONLY_PREFIXES)


def run(sql, args=(), one=False, many=False):
    con = sqlite3.connect(DB)
    try:
        con.row_factory = sqlite3.Row
        cur = con.execute(sql, args)
        out = cur.fetchone() if one else cur.fetchall() if many else None
        if _is_write(sql):
            con.commit()
        return out
    finally:
        con.close()


def connect():
    """A connection for the parsers module, which takes `con` rather than the path.

    Row access by name is kept on because callers rely on sqlite3.Row.
    """
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    return con


def read_sql(sql, params=()):
    con = sqlite3.connect(DB)
    try:
        return pd.read_sql_query(sql, con, params=params)
    finally:
        con.close()


def table_exists(name):
    return run("SELECT 1 FROM sqlite_master WHERE name=?", (name,), one=True) is not None


@st.cache_resource(show_spinner=False)
def _init_db_cached(db_path):
    """Create the schema once per process, not once per Streamlit rerun.

    The DDL is cheap on a workstation but every interaction used to pay for it
    on the throttled free instance. `db_path` is part of the cache key so tests
    (and a restored database) do not reuse the schema check from another file.
    """
    run("""CREATE TABLE IF NOT EXISTS users(
        username TEXT PRIMARY KEY, salt TEXT, pw_hash TEXT, role TEXT,
        active INTEGER DEFAULT 1, fails INTEGER DEFAULT 0, locked_until TEXT, created_at TEXT,
        must_change INTEGER DEFAULT 0)""")
    run("""CREATE TABLE IF NOT EXISTS uploads(
        id INTEGER PRIMARY KEY AUTOINCREMENT, label TEXT, uploaded_by TEXT, uploaded_at TEXT)""")
    run("""CREATE TABLE IF NOT EXISTS camps(
        id INTEGER PRIMARY KEY AUTOINCREMENT, camp_date TEXT, division TEXT, sub_division TEXT,
        location TEXT, transactions INTEGER, remarks TEXT, created_by TEXT, created_at TEXT)""")
    run("""CREATE TABLE IF NOT EXISTS division_targets(
        division TEXT PRIMARY KEY, daily_target INTEGER NOT NULL,
        updated_by TEXT, updated_at TEXT)""")
    run("""CREATE TABLE IF NOT EXISTS audit(
        id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, username TEXT, action TEXT, detail TEXT)""")
    # One row per machine whose station ID changed. The old ID stays in `master`
    # (so history keeps its division); this table says from which date it stops
    # counting and the new ID starts. Full copies of both master rows are kept so a
    # later master upload can put them back.
    run("""CREATE TABLE IF NOT EXISTS station_changes(
        id INTEGER PRIMARY KEY AUTOINCREMENT, old_key TEXT, old_station TEXT,
        new_key TEXT, new_station TEXT, office_id TEXT, division TEXT, sub_division TEXT,
        address TEXT, district TEXT, effective_date TEXT, changed_by TEXT, changed_at TEXT)""")
    # One row per Division / Sub Division transfer of a station. master always holds
    # the CURRENT placement; this table keeps where the station was before, and from
    # which date, so reports for earlier dates can still show the old Division.
    run("""CREATE TABLE IF NOT EXISTS station_transfers(
        id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT, station TEXT, office_id TEXT,
        old_division TEXT, old_sub_division TEXT, new_division TEXT, new_sub_division TEXT,
        effective_date TEXT, changed_by TEXT, changed_at TEXT)""")
    # MBU camps: the camp list comes from an admin-uploaded monthly sheet; only
    # transactions and remarks are ever edited. dedupe_key keeps a re-uploaded
    # sheet from creating the same camp twice (or overwriting its entries).
    run("""CREATE TABLE IF NOT EXISTS mbu_camp_batches(
        id INTEGER PRIMARY KEY AUTOINCREMENT, filename TEXT, uploaded_by TEXT, uploaded_at TEXT,
        rows_in_file INTEGER, rows_added INTEGER DEFAULT 0)""")
    run("""CREATE TABLE IF NOT EXISTS mbu_camps(
        id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id INTEGER, camp_date TEXT, division TEXT,
        district TEXT, location TEXT, transactions INTEGER, remarks TEXT, dedupe_key TEXT UNIQUE,
        created_by TEXT, created_at TEXT, updated_by TEXT, updated_at TEXT)""")
    con = connect()
    try:
        parsers.ensure_cols(con, "users", {"must_change": "INTEGER DEFAULT 0", "division": "TEXT"})
        parsers.ensure_cols(con, "station_transfers", {"old_address": "TEXT", "new_address": "TEXT"})
        parsers.ensure_cols(con, "camps", {"station_id": "TEXT"})  # Station ID of the camp machine (admin circle report)
        parsers.ensure_cols(con, "mbu_camps", {"district": "TEXT", "camp_end_date": "TEXT",
                                              "station_id": "TEXT",
                                              "sid_required": "INTEGER DEFAULT 0"})  # added after the first MBU release
        # The report queries filter on tx.upload_id and join on tx.key; without
        # these every page load is a full scan of a table that grows daily.
        parsers.ensure_indexes(con)
        parsers.ensure_audit_index_on(con)
        con.commit()
    finally:
        con.close()
    seed_division_targets()


def init_db():
    """Wrapper kept as the public entry point used by the app and tests."""
    _init_db_cached(str(DB))


def seed_division_targets():
    """Copy the built-in targets into the table the first time it is empty.

    Deliberately only on an empty table. Once an admin edits a target it is
    theirs, and a later change to the constants in parsers.py must not silently
    overwrite it - that would make a target look like it had been changed by
    someone who did not change it.
    """
    if run("SELECT 1 FROM division_targets LIMIT 1", one=True):
        return
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    for division, target in parsers.DIVISION_DAILY_TARGETS.items():
        run("INSERT OR IGNORE INTO division_targets(division, daily_target, updated_by, updated_at)"
            " VALUES (?,?,?,?)", (division, target, "built-in", now))


def daily_targets():
    """Division -> daily target, from the database with the built-ins as a fallback.

    Falls back to the constants so a division present in the master sheet but
    absent from the table still gets measured rather than silently dropped from
    the target comparison.
    """
    table = {}
    for r in run("SELECT division, daily_target FROM division_targets", many=True):
        table[r["division"]] = r["daily_target"]
    merged = dict(parsers.DIVISION_DAILY_TARGETS)
    merged.update(table)
    return merged


@st.cache_data(ttl=60, max_entries=1, show_spinner=False)
def _target_lookup_cached():
    """Cached so the lookup is not rebuilt from a table read on every render."""
    return target_lookup()


def target_lookup():
    """Name-insensitive division -> daily target, for the target table."""
    return {parsers.norm(k): v for k, v in daily_targets().items()}


def audit(action, detail=""):
    """Record an action in the audit log. Best-effort: never block the action."""
    try:
        user = st.session_state.get("user", {}).get("username", "system")
        run("INSERT INTO audit(at, username, action, detail) VALUES (?,?,?,?)",
            (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), user, action, str(detail)[:500]))
    except Exception:
        pass


# ---------------------------------------------------------------- auth
def hash_pw(password, salt=None):
    salt = salt or secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), PBKDF2_ROUNDS).hex()
    return salt, h


def check_new_credentials(username, pw1, pw2, need_username=True):
    if need_username:
        if not re.fullmatch(r"[a-z0-9_.-]{3,30}", username):
            return "Username must be 3-30 characters: lowercase letters, digits, dot, dash or underscore."
        if run("SELECT 1 FROM users WHERE username=?", (username,), one=True):
            return "This username already exists."
    if len(pw1) < 8:
        return "Password must be at least 8 characters."
    if pw1 != pw2:
        return "Passwords do not match."
    return None


def add_user(username, password, role="user", must_change=0, division=None):
    salt, h = hash_pw(password)
    run("INSERT INTO users(username, salt, pw_hash, role, created_at, must_change, division)"
        " VALUES (?,?,?,?,?,?,?)",
        (username, salt, h, role, datetime.now().strftime("%Y-%m-%d %H:%M"), must_change, division))
    audit("user.create", f"{username} as {role}" + (f" ({division})" if division else ""))
    kv_sync.request_backup()


def set_password(username, password, must_change=0):
    salt, h = hash_pw(password)
    run("UPDATE users SET salt=?, pw_hash=?, fails=0, locked_until=NULL, must_change=? WHERE username=?",
        (salt, h, must_change, username))
    # Never the password itself: the audit log is backed up off-site.
    audit("user.password_change", username)
    kv_sync.request_backup()


def slugify_username(name):
    s = re.sub(r"[^a-z0-9]+", "_", str(name).strip().lower()).strip("_")
    while len(s) < 3:
        s += "x"
    return s[:30]


def generate_temp_password():
    """A readable random password for a batch of new logins.

    12 characters from a pool that avoids visually ambiguous glyphs, so it can
    be read aloud or copied off a screen. Satisfies the 8-character minimum.
    """
    pool = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"
    return "".join(secrets.choice(pool) for _ in range(12))


def bulk_create_division_users(default_password=None):
    """Create one login per Division found in the master sheet.

    Username = the division's name (slugified). `default_password` defaults to
    the configured shared password; when none is configured a single random
    password is generated for the whole batch instead of a hardcoded fallback,
    so the logins never share a credential that is published in the repository.
    Returns (created, skipped) where each entry is (division, username).
    """
    if not table_exists("master"):
        return [], [], ""
    password = default_password or DEFAULT_TEMP_PASSWORD or generate_temp_password()
    divs = read_sql("SELECT DISTINCT division FROM master WHERE division!='' ORDER BY division")
    existing = {r["username"] for r in run("SELECT username FROM users", many=True)}
    created, skipped = [], []
    for division in divs["division"]:
        uname = slugify_username(division)
        if uname in existing:
            # Logins created before division-linking have no division. Attach it
            # now if the field is still empty, so they are not left locked out of
            # camp entry. Never overwrite a division an admin set by hand.
            run("UPDATE users SET division=? WHERE username=? AND role='user'"
                " AND (division IS NULL OR division='')",
                (division, uname))
            skipped.append((division, uname))
            continue
        add_user(uname, password, "user", must_change=1, division=division)
        existing.add(uname)
        created.append((division, uname))
    if created:
        audit("user.bulk_create", f"{len(created)} division login(s): "
                                  + ", ".join(u for _, u in created))
    return created, skipped, password


def authenticate(username, password):
    username = username.strip().lower()
    u = run("SELECT * FROM users WHERE username=?", (username,), one=True)
    generic = "Invalid username or password."
    if not u:
        hash_pw(password)  # keep timing similar
        return None, generic
    if u["locked_until"] and datetime.fromisoformat(u["locked_until"]) > datetime.now():
        mins = int((datetime.fromisoformat(u["locked_until"]) - datetime.now()).total_seconds() // 60) + 1
        return None, f"Too many failed attempts. Try again in {mins} minute(s)."
    _, h = hash_pw(password, u["salt"])
    if hmac.compare_digest(h, u["pw_hash"]) and u["active"]:
        run("UPDATE users SET fails=0, locked_until=NULL WHERE username=?", (username,))
        return {"username": u["username"], "role": u["role"], "must_change": u["must_change"]}, None
    fails = u["fails"] + 1
    lock = (datetime.now() + timedelta(minutes=LOCK_MINUTES)).isoformat() if fails >= MAX_FAILS else None
    run("UPDATE users SET fails=?, locked_until=? WHERE username=?", (0 if lock else fails, lock, username))
    return None, generic


def is_admin():
    return st.session_state.get("user", {}).get("role") == "admin"


def user_division():
    """The Division linked to the logged-in user, read fresh from the database.

    Read fresh rather than from the session copy so that an admin changing a
    user's division takes effect on their very next request, without needing a
    re-login. Returns None for admins and for users with no division set.
    """
    me = st.session_state.get("user", {})
    row = run("SELECT division FROM users WHERE username=?", (me.get("username", ""),), one=True)
    d = (row["division"] or "").strip() if row else ""
    return d or None


def flash(msg):
    st.session_state["flash"] = msg
    st.rerun()


def _password_dialog_body(username, password, note):
    st.write(note)
    if username:
        st.write(f"Login: **{username}**")
    st.code(password, language=None)
    st.caption("Shown only now. It is not stored in readable form and will not appear again. "
               "The user must set a new password on first login.")
    if st.button("Close", key="pw_dialog_close"):
        st.rerun()


def show_password_popup(title, username, password, note):
    """Show a password once, in a pop-up. Falls back to an inline box on old Streamlit."""
    dialog = getattr(st, "dialog", None) or getattr(st, "experimental_dialog", None)
    if dialog is None:
        st.warning(f"{title}: {note} Login: {username or '-'}  Password: {password}")
        return
    dialog(title)(_password_dialog_body)(username, password, note)


# ---------------------------------------------------------------- file parsing
# The pure parsing work lives in parsers.py so it can be tested without
# Streamlit. Only the UI that chooses which uploads to report on stays here.
def sort_uploads_by_date_desc(uploads):
    """Sort uploads newest-first by their label's calendar date; uploads whose label isn't
    a recognisable date are kept at the end, newest id first."""
    upload_date = {r["id"]: parse_label_date(r["label"]) for r in uploads}
    return (sorted((r for r in uploads if upload_date[r["id"]]),
                   key=lambda r: (upload_date[r["id"]], r["id"]), reverse=True)
           + sorted((r for r in uploads if not upload_date[r["id"]]),
                   key=lambda r: r["id"], reverse=True))


def select_period_ids(uploads, key_prefix):
    """UI to choose one or more uploads, either by a from/to date range or by picking
    specific uploads by name. Returns a list of upload ids, or None if nothing is selected yet."""
    upload_date = {r["id"]: parse_label_date(r["label"]) for r in uploads}
    dated_ids = [r["id"] for r in uploads if upload_date[r["id"]]]

    mode = st.radio("Select period by", ["Date range", "Specific upload(s)"],
                    horizontal=True, disabled=not dated_ids, key=f"{key_prefix}_mode",
                    help=None if dated_ids else "No upload labels look like dates yet, "
                                                 "so pick uploads by name instead.")

    if mode == "Date range" and dated_ids:
        all_dates = [upload_date[i] for i in dated_ids]
        lo, hi = min(all_dates), max(all_dates)
        # Default view = current month, from its 1st up to the latest upload.
        # Earlier months stay selectable (min_value=lo). If nothing has been
        # uploaded yet for the current month, fall back to the month of the
        # latest upload so the default range is never empty or out of bounds.
        default_start = max(lo, date.today().replace(day=1))
        if default_start > hi:
            default_start = max(lo, hi.replace(day=1))
        rng = st.date_input("Date range (from - to)", value=(default_start, hi), min_value=lo, max_value=hi,
                            format="DD-MM-YYYY", key=f"{key_prefix}_range")
        if isinstance(rng, tuple) and len(rng) < 2:
            st.info("Select the end date to complete the range.")
            return None
        start, end = rng
        ids = [i for i in dated_ids if start <= upload_date[i] <= end]
        if not ids:
            st.info("No uploads fall in this date range.")
            return None
        st.caption(f"{len(ids)} day(s) included: "
                   f"{', '.join(sorted(upload_date[i].strftime('%d-%m-%Y') for i in ids))}")
        return ids

    opts = {f"{r['label']} (#{r['id']})": r["id"] for r in sort_uploads_by_date_desc(uploads)}
    sel = st.multiselect("Days / uploads to include", list(opts), default=[next(iter(opts))],
                         key=f"{key_prefix}_sel")
    if not sel:
        st.info("Select at least one upload.")
        return None
    return [opts[s] for s in sel]


def _refuse_orphan_replace(summary):
    """Veto hook for save_master: raise if replacing the master would orphan data.

    The master is how every stored transaction row is mapped to a division, so a
    replacement that drops station keys does not just add rows -- it makes
    existing history invisible in the dashboard and the report, without appearing
    in the "not in master" list either. Blocking here turns silent data loss into
    a message the admin has to acknowledge.
    """
    raise ValueError(
        f"This master sheet would leave {summary['orphaned_keys']} station(s) already "
        f"recorded in the transaction history with no master entry. Their data would stop "
        f"appearing in the dashboard and reports. Sample: {', '.join(summary['sample'])}. "
        f"Upload the complete master, or clear the existing transaction uploads first.")


def plan_master_transfers(m, effective):
    """Division / Sub Division changes between the saved master and the uploaded one.

    Returns one dict per station whose Division or Sub Division differs, to be recorded
    as a station transfer effective from `effective`, so reports for dates before it
    keep the old Division. Stations that are new in the sheet have no history and are
    not listed. Raises ValueError if a station already has a later transfer.
    """
    need = {"key", "division", "sub_division"}
    if effective is None or not table_exists("master") or not need.issubset(m.columns):
        return []
    cur = read_sql("SELECT * FROM master")
    if cur.empty or not need.issubset(cur.columns):
        return []

    def txt(v):
        return "" if v is None or pd.isna(v) else str(v).strip()

    cur = cur.assign(key=cur["key"].astype(str)).drop_duplicates("key", keep="last").set_index("key")
    last = {str(r.key): r.last for r in read_sql(
        "SELECT key, MAX(effective_date) AS last FROM station_transfers GROUP BY key").itertuples()}
    eff = effective.strftime("%Y-%m-%d")
    pending, blocked = [], []
    for _, r in m.iterrows():
        k = str(r["key"])
        if k not in cur.index:
            continue
        o = cur.loc[k]
        nd, ns = txt(r["division"]), txt(r["sub_division"])
        if not nd:
            continue
        if (parsers.norm(txt(o["division"])) == parsers.norm(nd)
                and parsers.norm(txt(o["sub_division"])) == parsers.norm(ns)):
            continue
        if last.get(k) and eff < last[k]:
            blocked.append(f"{txt(r.get('station'))} (transfer already effective {last[k]})")
            continue
        pending.append({"key": k, "station": txt(r.get("station")) or txt(o.get("station")),
                        "office_id": txt(r.get("office_id")) or txt(o.get("office_id")),
                        "old_division": txt(o["division"]), "old_sub_division": txt(o["sub_division"]),
                        "new_division": nd, "new_sub_division": ns, "effective_date": eff})
    if blocked:
        raise ValueError(f"{len(blocked)} station(s) already have a later Division transfer than "
                         f"{effective.strftime('%d-%m-%Y')}, so nothing was saved. Use a later "
                         f"effective date or undo that transfer first: " + "; ".join(blocked[:10]))
    return pending


def replace_master(m, confirm_orphans=False, effective_date=None):
    """Replace the master table, refusing by default if it would orphan history.

    Returns a summary dict. Set `confirm_orphans` to proceed despite the warning.
    With `effective_date`, every station whose Division / Sub Division differs from the
    saved master is recorded as a transfer from that date (see plan_master_transfers).
    """
    pending = plan_master_transfers(m, effective_date)
    m, carried = carry_over_station_changes(m)
    if carried:
        audit("master.carry_over", f"{carried} station ID(s) from Station ID changes re-added to the new master")
    m, moved = reapply_station_transfers(m, pending)
    if moved:
        audit("master.transfer_reapplied",
              f"{moved} transferred station(s) kept in their new Division / Sub Division")
    con = connect()
    try:
        summary = parsers.save_master(con, m, on_replace=None if confirm_orphans else _refuse_orphan_replace)
        now = datetime.now().strftime("%Y-%m-%d %H:%M")
        by = st.session_state.get("user", {}).get("username", "system")
        for p in pending:
            con.execute(
                "INSERT INTO station_transfers(key, station, office_id, old_division, old_sub_division,"
                " new_division, new_sub_division, effective_date, changed_by, changed_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (p["key"], p["station"], p["office_id"], p["old_division"], p["old_sub_division"],
                 p["new_division"], p["new_sub_division"], p["effective_date"], by, now))
        con.commit()
    finally:
        con.close()
    summary["transfers"] = len(pending)
    if pending:
        audit("master.transfers", f"{len(pending)} station(s) changed Division / Sub Division, effective "
              f"{effective_date.strftime('%d-%m-%Y')}: "
              + "; ".join(f"{p['station']} {p['old_division']}/{p['old_sub_division']} -> "
                          f"{p['new_division']}/{p['new_sub_division']}" for p in pending[:5]))
    clear_report_cache()
    audit("master.replace", f"{summary['incoming']} stations in, "
                            f"{summary['orphaned']} previously-seen key(s) orphaned"
                            + (", OVERRIDDEN" if confirm_orphans else ""))
    kv_sync.request_backup()
    return summary


def clear_report_cache():
    """Drop the cached report aggregates.

    Only master, tx and operator_master affect them, so the users/camps tables
    deliberately do not clear this. The TTL is a safety net, not the mechanism:
    an admin uploading a sheet should see it immediately, not after five minutes.
    """
    for name in ("build_period", "machine_address_map", "station_operator_map",
                 "_last7_division_totals_cached"):
        try:
            globals()[name].clear()
        except Exception:
            pass


def keep_old_operators(m):
    """Add back operators that are in the saved Operator master but not in the new sheet.

    A new Operator master sheet used to replace the table completely, so an operator
    missing from it lost his name in every report. Now the new sheet only adds or
    updates operators; an operator already saved stays unless the new sheet has him
    (then the new sheet's row wins). Returns (merged_master, rows_kept).
    """
    if not table_exists("operator_master"):
        return m, 0
    old = read_sql("SELECT * FROM operator_master")
    if old.empty:
        return m, 0
    idcol = next((c for c in ("operator", "operator_id", "Operator ID", "key")
                  if c in m.columns and c in old.columns), None)
    if idcol is None:
        common = [c for c in m.columns if c in old.columns]
        if not common:
            raise ValueError("Could not match the new Operator master with the saved one, "
                             "so nothing was changed.")
        idcol = common[0]

    def norm(s):
        return s.astype(str).str.strip().str.upper()

    gone = old[~norm(old[idcol]).isin(set(norm(m[idcol])))]
    if gone.empty:
        return m, 0
    extra = gone.reindex(columns=m.columns)
    for c in extra.columns:
        if extra[c].dtype == object:
            extra[c] = extra[c].fillna("")
    return pd.concat([m, extra], ignore_index=True), len(extra)


def save_operator_master(m):
    m, kept = keep_old_operators(m)
    con = connect()
    try:
        n = parsers.save_operator_master(con, m)
        con.commit()
    finally:
        con.close()
    clear_report_cache()
    audit("operator_master.merge", f"{n} operators in total; {kept} earlier operator(s) "
                                   "not in the new sheet were kept")
    kv_sync.request_backup()
    return n, kept


def operator_names():
    """operator_name indexed by normalised key, deterministically tie-broken."""
    con = connect()
    try:
        return parsers.operator_names(con)
    finally:
        con.close()


def save_tx(t, label, by):
    """Append one day's transactions. Rejects a frame that breaks the column contract."""
    con = connect()
    try:
        upload_id = parsers.save_tx(con, t, label, by)
        con.commit()
    finally:
        con.close()
    clear_report_cache()
    audit("tx.upload", f"{label}: {len(t)} rows")
    kv_sync.request_backup()
    return upload_id


# ---------------------------------------------------------------- station ID changes
def apply_station_changes(agg, missing, period_dates, changes):
    """Adjust the period aggregates for machines whose station ID changed.

    An old ID stays in master forever, so its history keeps its division. What
    changes is whether it is *counted*: from the effective date onward the old ID
    is no longer a station, and before the effective date the new ID is not yet
    one. A retired/not-yet-live ID is dropped from "no data" and "zero
    transactions" only; if it did record transactions in the period it still
    counts as working. A period that straddles the effective date counts both IDs.
    Periods containing an upload whose label is not a date are left unadjusted.
    """
    if changes is None or len(changes) == 0:
        return agg, missing
    agg = agg.copy()
    missing = missing.copy()

    # Backstop: an old ID missing from master still maps to its old division.
    info = changes.drop_duplicates("old_key", keep="last").set_index("old_key")
    stray = (agg["division"] == "Not in master") & agg["key"].isin(info.index)
    if stray.any():
        for col in ("division", "sub_division", "office_id"):
            if col in agg.columns:
                agg.loc[stray, col] = agg.loc[stray, "key"].map(info[col])

    if not period_dates or any(d is None for d in period_dates):
        return agg, missing
    start, end = min(period_dates), max(period_dates)
    eff = pd.to_datetime(changes["effective_date"], errors="coerce").dt.date
    old_gone = set(changes.loc[eff.notna() & (eff <= start), "old_key"])
    new_pending = {k for k in changes.loc[eff.notna() & (eff > end), "new_key"]
                   if isinstance(k, str) and k.strip()}
    inactive = old_gone | new_pending
    if inactive:
        missing = missing[~missing["key"].isin(inactive)]
        agg = agg[~(agg["key"].isin(inactive) & (agg["total"] <= 0))]
    return agg.reset_index(drop=True), missing.reset_index(drop=True)


def build_period_adj(ids):
    """build_period plus the station-ID-change adjustments (never cached, cheap)."""
    agg, missing, m, ops = build_period(ids)
    try:
        changes = read_sql("SELECT * FROM station_changes")
        transfers = read_sql("SELECT * FROM station_transfers ORDER BY effective_date, id")
        if changes.empty and transfers.empty:
            return agg, missing, m, ops
        marks = ",".join("?" * len(ids))
        labels = run(f"SELECT label FROM uploads WHERE id IN ({marks})", tuple(ids), many=True)
        dates = [parse_label_date(r["label"]) for r in labels]
        agg, missing = apply_station_changes(agg, missing, dates, changes)
        agg, missing = apply_station_transfers(agg, missing, dates, transfers)
    except Exception as e:
        st.warning(f"Station ID changes could not be applied to this report: {e}")
    return agg, missing, m, ops


def carry_over_station_changes(m):
    """Put retired and replacement stations back into a freshly uploaded master.

    A master sheet normally lists only current IDs. Without this, uploading it
    would drop the old IDs (their history would show "Not in master") and the new
    IDs entered through the Station ID change form. Returns (master, rows_added).
    """
    try:
        ch = read_sql("SELECT * FROM station_changes ORDER BY id")
        need = {"key", "station", "office_id", "division", "sub_division"}
        if ch.empty or not need.issubset(m.columns):
            return m, 0
        have = set(m["key"].astype(str))
        rows = []
        for _, r in ch.iterrows():
            for k, name in ((r["old_key"], r["old_station"]), (r["new_key"], r["new_station"])):
                if k is None or not str(k).strip() or str(k) in have:
                    continue
                have.add(str(k))
                rows.append({"key": k, "station": name, "office_id": r["office_id"],
                             "division": r["division"], "sub_division": r["sub_division"],
                             "address": r["address"], "district": r["district"]})
        if not rows:
            return m, 0
        extra = pd.DataFrame(rows).reindex(columns=m.columns)
        for c in extra.columns:
            if extra[c].dtype == object:
                extra[c] = extra[c].fillna("")
        return pd.concat([m, extra], ignore_index=True), len(rows)
    except Exception:
        return m, 0


def register_station_change(old_key, effective, by):
    """Retire `old_key` from `effective`. No new station ID is added. Returns (ok, message).

    The old ID stays in master so history keeps its division; from the effective
    date onward it is no longer counted as a station. Reports for dates before the
    effective date are unaffected. The row keeps new_key / new_station blank (older
    rows made with a replacement ID still carry theirs and keep working).
    """
    con = connect()
    try:
        old = con.execute("SELECT * FROM master WHERE key=?", (old_key,)).fetchone()
        if old is None:
            return False, "The selected station is no longer in the master."
        old = dict(old)
        con.execute(
            "INSERT INTO station_changes(old_key, old_station, new_key, new_station, office_id, division,"
            " sub_division, address, district, effective_date, changed_by, changed_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (old_key, old.get("station"), "", "", old.get("office_id"), old.get("division"),
             old.get("sub_division"), old.get("address"), old.get("district"),
             effective.strftime("%Y-%m-%d"), by, datetime.now().strftime("%Y-%m-%d %H:%M")))
        con.commit()
    finally:
        con.close()
    clear_report_cache()
    audit("station.retire", f"{old.get('station')} ({old.get('division')}/"
                            f"{old.get('sub_division')}) retired effective {effective.strftime('%d-%m-%Y')}")
    kv_sync.request_backup()
    return True, (f"Station ID {old.get('station')} retired, effective "
                  f"{effective.strftime('%d-%m-%Y')}.")


def undo_station_change(change_id):
    """Reverse a change made by mistake. Refused once the new ID has transaction data."""
    row = run("SELECT * FROM station_changes WHERE id=?", (change_id,), one=True)
    if row is None:
        return False, "That change no longer exists."
    new_key = (row["new_key"] or "").strip()
    if new_key:  # older change that also added a replacement ID
        try:
            used = run("SELECT 1 FROM tx WHERE key=? LIMIT 1", (new_key,), one=True)
        except Exception:
            return False, "Could not check whether the new ID already has data, so nothing was changed."
        if used:
            return False, ("The new station ID already has transaction data, so this change cannot be "
                           "undone. Add another Station ID change instead.")
        run("DELETE FROM master WHERE key=?", (new_key,))
    run("DELETE FROM station_changes WHERE id=?", (change_id,))
    clear_report_cache()
    audit("station.change_undo", f"{row['old_station']} -> {row['new_station'] or '(retired only)'}")
    kv_sync.request_backup()
    return True, "Station ID change undone."


def apply_station_transfers(agg, missing, period_dates, transfers):
    """Show a transferred station under the Division / Sub Division it had on the report dates.

    master holds the current placement. If the whole period ends before a transfer's
    effective date, the station is moved back to its old Division / Sub Division. A
    period that contains or follows the effective date is reported under the new
    placement as a whole. Periods with an upload whose label is not a date are left
    unadjusted.
    """
    if transfers is None or len(transfers) == 0:
        return agg, missing
    if not period_dates or any(d is None for d in period_dates):
        return agg, missing
    end = max(period_dates)
    tr = transfers.copy()
    tr["_eff"] = pd.to_datetime(tr["effective_date"], errors="coerce").dt.date
    tr = tr[tr["_eff"].notna()].sort_values(["_eff", "id"])
    future = tr[tr["_eff"] > end]
    if future.empty:
        return agg, missing
    # The earliest transfer still in the future says where the station was before it.
    first = future.drop_duplicates("key", keep="first").set_index("key")
    agg, missing = agg.copy(), missing.copy()
    for df in (agg, missing):
        if df.empty:
            continue
        hit = df["key"].isin(first.index) & (df["division"] != "Not in master")
        if hit.any():
            df.loc[hit, "division"] = df.loc[hit, "key"].map(first["old_division"])
            df.loc[hit, "sub_division"] = df.loc[hit, "key"].map(first["old_sub_division"])
    return agg, missing


def reapply_station_transfers(m, extra=None):
    """Keep transferred stations in their new Division / Sub Division after a master upload.

    `extra` = transfers detected in this very upload (not saved yet); they count as the
    newest transfer of their station, so the uploaded Division is kept, not undone.
    """
    try:
        tr = read_sql("SELECT * FROM station_transfers ORDER BY id")
        if extra:
            tr = pd.concat([tr, pd.DataFrame(extra)], ignore_index=True)
        if tr.empty or not {"key", "division", "sub_division"}.issubset(m.columns):
            return m, 0
        latest = tr.drop_duplicates("key", keep="last").set_index("key")
        m = m.copy()
        moved = 0
        for i in m.index[m["key"].astype(str).isin(latest.index)]:
            r = latest.loc[str(m.at[i, "key"])]
            if (m.at[i, "division"], m.at[i, "sub_division"]) != (r["new_division"], r["new_sub_division"]):
                m.at[i, "division"], m.at[i, "sub_division"] = r["new_division"], r["new_sub_division"]
                moved += 1
            # Keep the address entered at transfer time, but only while the uploaded
            # sheet still carries the old (or no) address; a newer address in the
            # sheet is not overwritten.
            new_addr = r.get("new_address") if hasattr(r, "get") else None
            if "address" in m.columns and isinstance(new_addr, str) and new_addr.strip():
                cur = str(m.at[i, "address"] if pd.notna(m.at[i, "address"]) else "").strip()
                old_addr = str(r.get("old_address")).strip() if pd.notna(r.get("old_address")) else ""
                if cur in ("", old_addr) and cur != new_addr.strip():
                    m.at[i, "address"] = new_addr.strip()
        return m, moved
    except Exception:
        return m, 0


def register_station_transfer(key, new_div, new_sub, effective, by, new_address=None):
    """Move one station to another Division / Sub Division. Returns (ok, message).

    `new_address` optionally updates the machine address (master.address) from the
    same effective date. Blank means "leave the address as it is". The old address
    is kept on the transfer row so reports for earlier dates still show it.
    """
    if not new_div or not new_sub:
        return False, "Select the new Division and Sub Division."
    eff = effective.strftime("%Y-%m-%d")
    con = connect()
    try:
        old = con.execute("SELECT * FROM master WHERE key=?", (key,)).fetchone()
        if old is None:
            return False, "The selected station is no longer in the master."
        old = dict(old)
        has_addr = "address" in old
        cur_addr = str(old.get("address") or "").strip()
        new_address = (new_address or "").strip()
        addr_changed = has_addr and bool(new_address) and new_address != cur_addr
        if con.execute("SELECT 1 FROM master WHERE division=? AND sub_division=? LIMIT 1",
                       (new_div, new_sub)).fetchone() is None:
            return False, "This Sub Division does not exist under the selected Division in the master."
        same_place = (old["division"], old["sub_division"]) == (new_div, new_sub)
        if same_place and not addr_changed:
            return False, "The station is already in this Division and Sub Division."
        last = con.execute("SELECT MAX(effective_date) FROM station_transfers WHERE key=?", (key,)).fetchone()[0]
        if last and eff < last:
            return False, (f"This station already has a transfer effective {last[8:10]}-{last[5:7]}-{last[:4]}. "
                           "The new effective date must be on or after it.")
        con.execute("UPDATE master SET division=?, sub_division=? WHERE key=?", (new_div, new_sub, key))
        if addr_changed:
            con.execute("UPDATE master SET address=? WHERE key=?", (new_address, key))
        con.execute(
            "INSERT INTO station_transfers(key, station, office_id, old_division, old_sub_division,"
            " new_division, new_sub_division, effective_date, changed_by, changed_at,"
            " old_address, new_address) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (key, old["station"], old["office_id"], old["division"], old["sub_division"], new_div, new_sub,
             eff, by, datetime.now().strftime("%Y-%m-%d %H:%M"),
             cur_addr if addr_changed else None, new_address if addr_changed else None))
        con.commit()
    finally:
        con.close()
    clear_report_cache()
    audit("station.transfer", f"{old['station']} ({old['office_id']}): {old['division']}/{old['sub_division']}"
                              f" -> {new_div}/{new_sub} effective {effective.strftime('%d-%m-%Y')}"
                              + (f"; machine address -> {new_address}" if addr_changed else ""))
    kv_sync.request_backup()
    return True, (f"Station {old['station']} moved to {new_div} / {new_sub}, effective "
                  f"{effective.strftime('%d-%m-%Y')}."
                  + (" Machine address updated." if addr_changed else ""))


def undo_station_transfer(transfer_id):
    """Reverse a transfer made by mistake. Only the latest transfer of a station can be undone."""
    row = run("SELECT * FROM station_transfers WHERE id=?", (transfer_id,), one=True)
    if row is None:
        return False, "That transfer no longer exists."
    if run("SELECT 1 FROM station_transfers WHERE key=? AND id>?", (row["key"], transfer_id), one=True):
        return False, "This station was transferred again later. Undo the latest transfer first."
    run("UPDATE master SET division=?, sub_division=? WHERE key=?",
        (row["old_division"], row["old_sub_division"], row["key"]))
    if row["new_address"] is not None:  # this transfer also changed the address
        run("UPDATE master SET address=? WHERE key=?", (row["old_address"] or "", row["key"]))
    run("DELETE FROM station_transfers WHERE id=?", (transfer_id,))
    clear_report_cache()
    audit("station.transfer_undo", f"{row['station']}: back to {row['old_division']}/{row['old_sub_division']}")
    kv_sync.request_backup()
    return True, "Station transfer undone."


def _period_dates(ids):
    marks = ",".join("?" * len(ids))
    labels = run(f"SELECT label FROM uploads WHERE id IN ({marks})", tuple(ids), many=True)
    return [parse_label_date(r["label"]) for r in labels]


def adjust_ops_for_transfers(ops, ids):
    """Operator rows under the Division / Sub Division the stations had on the report dates.

    `ops` (from build_period) carries the CURRENT master placement. If the whole period
    ends before a station's transfer date, an operator row whose label is that station's
    new placement is moved back to its old one (the station where the operator did the
    most transactions decides). Rows that become identical are merged. Periods with a
    non-date upload label are left as they are.
    """
    try:
        if ops is None or ops.empty:
            return ops
        tr = read_sql("SELECT * FROM station_transfers ORDER BY effective_date, id")
        dates = _period_dates(ids)
        if tr.empty or not dates or any(d is None for d in dates):
            return ops
        tr["_eff"] = pd.to_datetime(tr["effective_date"], errors="coerce").dt.date
        future = tr[tr["_eff"].notna() & (tr["_eff"] > max(dates))]
        if future.empty:
            return ops
        first = future.drop_duplicates("key", keep="first").set_index("key")
        cols = {r["name"].lower(): r["name"] for r in run("PRAGMA table_info(tx)", many=True)}
        op_col = next((cols[c] for c in ("operator", "operator_id", "session_operator_id") if c in cols), None)
        if not op_col or "enr" not in cols or "upd" not in cols:
            return ops
        marks = ",".join("?" * len(ids))
        kmarks = ",".join("?" * len(first))
        ot = read_sql(
            f'SELECT key, TRIM("{op_col}") AS op, SUM(COALESCE("{cols["enr"]}",0) + COALESCE("{cols["upd"]}",0))'
            f' AS total FROM tx WHERE upload_id IN ({marks}) AND key IN ({kmarks})'
            f' AND "{op_col}" IS NOT NULL AND TRIM("{op_col}") <> \'\' GROUP BY key, TRIM("{op_col}")',
            tuple(ids) + tuple(first.index))
        if ot.empty:
            return ops
        mm = read_sql("SELECT key, division, sub_division FROM master").drop_duplicates("key").set_index("key")
        ot["op"] = ot["op"].astype(str).str.strip().str.upper()
        ot["div_now"] = ot["key"].map(mm["division"])
        ot["sub_now"] = ot["key"].map(mm["sub_division"])
        ot["old_div"] = ot["key"].map(first["old_division"])
        ot["old_sub"] = ot["key"].map(first["old_sub_division"])
        o = ops.copy()
        o["_op"] = o["operator"].astype(str).str.strip().str.upper()
        hit = (o.reset_index(names="_i")[["_i", "_op", "division", "sub_division"]]
               .merge(ot, left_on=["_op", "division", "sub_division"],
                      right_on=["op", "div_now", "sub_now"])
               .sort_values("total", ascending=False).drop_duplicates("_i"))
        if hit.empty:
            return ops
        o.loc[hit["_i"].values, "division"] = hit["old_div"].values
        o.loc[hit["_i"].values, "sub_division"] = hit["old_sub"].values
        o = o.drop(columns="_op")
        if o.duplicated(["operator", "division", "sub_division"]).any():
            agg = {c: "sum" for c in ("stations", "enr", "mbu", "demo", "nonmbu", "upd", "total") if c in o.columns}
            if "days_worked" in o.columns:
                agg["days_worked"] = "max"
            agg.update({c: "first" for c in o.columns
                        if c not in agg and c not in ("operator", "division", "sub_division")})
            o = o.groupby(["operator", "division", "sub_division"], as_index=False, sort=False).agg(agg)
            o = o[[c for c in ops.columns if c in o.columns]]
        return o.reset_index(drop=True)
    except Exception as e:
        st.warning(f"Station transfers could not be applied to the operator report: {e}")
        return ops


def placement_asof(df, key_col, date_col):
    """Division / Sub Division of each row's station on that row's own date.

    The master has today's placement; a row dated before a station's transfer date gets
    the placement the station had then. Rows with a non-date label stay as they are.
    """
    try:
        tr = read_sql("SELECT key, old_division, old_sub_division, effective_date FROM station_transfers"
                      " ORDER BY effective_date, id")
        if tr.empty or df.empty:
            return df
        by_key = {}
        for r in tr.itertuples():
            eff = pd.to_datetime(r.effective_date, errors="coerce")
            if pd.notna(eff):
                by_key.setdefault(str(r.key), []).append((eff.date(), r.old_division, r.old_sub_division))
        if not by_key:
            return df
        df = df.copy()
        divs, subs = df["division"].tolist(), df["sub_division"].tolist()
        for i, (k, lab) in enumerate(zip(df[key_col].astype(str), df[date_col])):
            lst = by_key.get(k)
            d = parse_label_date(lab)
            if not lst or d is None:
                continue
            for eff, od, os_ in lst:
                if eff > d:
                    divs[i], subs[i] = od, os_ or ""
                    break
        df["division"], df["sub_division"] = divs, subs
        return df
    except Exception:
        return df


def _norm_col(series):
    return series.fillna("").astype(str).map(parsers.norm)


def camp_moves():
    """Sub Divisions that moved as a whole, from the recorded transfers.

    A move counts only when no station is left in the old Division / Sub Division in the
    master, so one office moving alone does not relabel the camps of its old Sub Division.
    Returns [(effective_date, old_div, old_sub, new_div, new_sub)] oldest first.
    """
    try:
        tr = read_sql("SELECT old_division, old_sub_division, new_division, new_sub_division,"
                      " effective_date FROM station_transfers")
        if tr.empty or not table_exists("master"):
            return []
        mm = read_sql("SELECT division, sub_division FROM master")
        present = {(parsers.norm(d), parsers.norm(x))
                   for d, x in zip(mm["division"].fillna(""), mm["sub_division"].fillna(""))}
        moves = []
        for r in tr.fillna("").drop_duplicates().itertuples():
            eff = pd.to_datetime(r.effective_date, errors="coerce")
            old = (parsers.norm(r.old_division), parsers.norm(r.old_sub_division))
            if pd.isna(eff) or old == (parsers.norm(r.new_division), parsers.norm(r.new_sub_division)) \
                    or old in present:
                continue
            moves.append((eff, r.old_division, r.old_sub_division, r.new_division, r.new_sub_division))
        return sorted(moves, key=lambda x: x[0])
    except Exception:
        return []


def relabel_camps(df, dates):
    """Show camps under the Division / Sub Division in force on the camp date.

    A camp dated before a moved Sub Division's transfer date is shown under its old
    Division (even if it was entered under the new name later), a camp on or after that
    date under the new one (even if entered under the old name). `dates` is a Series
    aligned with df. MBU camps are not touched: their Division comes from the sheet.
    """
    moves = camp_moves()
    if not moves or df.empty:
        return df
    df = df.copy()
    d = pd.to_datetime(dates, errors="coerce")
    for eff, od, os_, nd, ns in moves:
        dv, sd = _norm_col(df["division"]), _norm_col(df["sub_division"])
        to_old = (dv == parsers.norm(nd)) & (sd == parsers.norm(ns)) & (d < eff)
        to_new = (dv == parsers.norm(od)) & (sd == parsers.norm(os_)) & (d >= eff)
        df.loc[to_old, "division"], df.loc[to_old, "sub_division"] = od, os_
        df.loc[to_new, "division"], df.loc[to_new, "sub_division"] = nd, ns
    return df


def station_transfer_form():
    st.caption("Use this to move a station from one Division to another, or to a different Sub Division. "
               "Choose the new Division first - the Sub Division list then shows only that Division's "
               "Sub Divisions. You can also update the machine address here. Reports for dates before the "
               "effective date keep showing the station under its old Division and old address. "
               "Every transfer is recorded in the activity log.")
    master = read_sql("SELECT * FROM master ORDER BY division, sub_division, station")
    if "address" not in master.columns:
        master["address"] = ""
    master["address"] = master["address"].fillna("").astype(str).str.strip()
    retired = set(read_sql("SELECT old_key FROM station_changes")["old_key"])
    master = master[~master["key"].isin(retired) & (master["division"] != "")]
    divisions = get_divisions()
    if master.empty or not divisions:
        st.info("No stations available in the master.")
        return

    c1, c2 = st.columns(2)
    from_div = c1.selectbox("From Division", sorted(master["division"].unique()), key="stt_from_div")
    pool = master[master["division"] == from_div]
    opts = {f"{r.station} | {r.office_id} | {r.sub_division or 'Not mapped'}": r.key
            for r in pool.itertuples()}
    pick = c2.selectbox("Station ID (| Office ID | Sub Division)", list(opts), key=f"stt_station_{from_div}")

    c3, c4 = st.columns(2)
    default_idx = next((i for i, d in enumerate(divisions) if d != from_div), 0)
    to_div = c3.selectbox("To Division", divisions, index=default_idx, key=f"stt_to_div_{from_div}")
    subs = get_subdivisions(to_div)
    to_sub = c4.selectbox("To Sub Division", subs if subs else ["(none found in master)"],
                          key=f"stt_to_sub_{from_div}_{to_div}")
    cur_addr = pool.loc[pool["key"] == opts[pick], "address"].iloc[0]
    new_addr = st.text_input("Machine address (update if the machine moves to a new address; "
                             "leave as it is to keep the current one)", value=cur_addr,
                             key=f"stt_addr_{opts[pick]}")
    eff = st.date_input("Effective date (first day the station counts in the new Division)",
                        value=datetime.now().date(), format="DD-MM-YYYY", key="stt_eff")
    if st.button("Transfer station", key="stt_go"):
        if not subs:
            st.warning("No Sub Division was found in the master for this Division.")
        else:
            ok, msg = register_station_transfer(opts[pick], to_div, to_sub, eff,
                                                st.session_state["user"]["username"],
                                                new_address=new_addr)
            if ok:
                flash(msg)
            else:
                st.error(msg)

    tr = read_sql("SELECT id, station, office_id, old_division, old_sub_division, new_division,"
                  " new_sub_division, effective_date, old_address, new_address, changed_by, changed_at"
                  " FROM station_transfers"
                  " ORDER BY id DESC")
    if tr.empty:
        return
    show = tr.assign(effective_date=pd.to_datetime(tr["effective_date"], errors="coerce")
                     .dt.strftime("%d-%m-%Y")).rename(columns={
        "id": "ID", "station": "Station", "office_id": "Office ID", "old_division": "From Division",
        "old_sub_division": "From Sub Division", "new_division": "To Division",
        "new_sub_division": "To Sub Division", "effective_date": "Effective from",
        "old_address": "Old Machine Address", "new_address": "New Machine Address",
        "changed_by": "Changed by", "changed_at": "Changed at"})
    st.dataframe(show, hide_index=True, use_container_width=True)
    latest_ids = set(read_sql("SELECT MAX(id) AS id FROM station_transfers GROUP BY key")["id"])
    undoable = {f"#{r.id}: {r.station} ({r.old_division}/{r.old_sub_division} -> "
                f"{r.new_division}/{r.new_sub_division})": r.id for r in tr.itertuples() if r.id in latest_ids}
    with st.expander("Undo a station transfer"):
        label = st.selectbox("Transfer to undo", list(undoable), key="stt_undo_pick")
        if st.button("Undo this transfer", key="stt_undo_btn"):
            ok, msg = undo_station_transfer(undoable[label])
            if ok:
                flash(msg)
            else:
                st.error(msg)


def station_change_section():
    st.subheader("Station ID change / transfer")
    if not table_exists("master"):
        st.info("Upload the master sheet first.")
        return
    mode = st.radio("Action", ["Retire Station ID (with date)",
                               "Transfer station to another Division / Sub Division"],
                    horizontal=True, key="sc_mode")
    if mode.startswith("Retire"):
        station_id_change_form()
    else:
        station_transfer_form()


def station_id_change_form():
    st.markdown("**Retire Station ID**")
    st.caption("Use this when a station ID is no longer in use. The ID stays in the master so old "
               "reports keep working, but it is not counted from the effective date onward. Reports for "
               "dates before the effective date are not affected. No new ID is added. Every change is "
               "recorded in the activity log.")
    if not table_exists("master"):
        st.info("Upload the master sheet first.")
        return
    master = read_sql("SELECT key, station, office_id, division, sub_division FROM master"
                      " ORDER BY division, station")
    done = set(read_sql("SELECT old_key FROM station_changes")["old_key"])
    opts = {f"{r.station} | {r.office_id} | {r.division}": r.key
            for r in master.itertuples() if r.key not in done}
    if opts:
        with st.form("station_change_form", clear_on_submit=True):
            pick = st.selectbox("Station ID to retire", list(opts))
            eff = st.date_input("Effective date (first day the ID is no longer counted)",
                                value=datetime.now().date(), format="DD-MM-YYYY")
            if st.form_submit_button("Retire station ID"):
                ok, msg = register_station_change(opts[pick], eff,
                                                  st.session_state["user"]["username"])
                if ok:
                    flash(msg)
                else:
                    st.error(msg)
    ch = read_sql("SELECT id, old_station, division, sub_division, effective_date,"
                  " changed_by, changed_at FROM station_changes ORDER BY id DESC")
    if ch.empty:
        return
    show = ch.assign(effective_date=pd.to_datetime(ch["effective_date"], errors="coerce")
                     .dt.strftime("%d-%m-%Y")).rename(columns={
        "id": "ID", "old_station": "Retired station ID",
        "division": "Division", "sub_division": "Sub Division", "effective_date": "Effective from",
        "changed_by": "Changed by", "changed_at": "Changed at"})
    st.dataframe(show, hide_index=True, use_container_width=True)
    with st.expander("Undo a station ID retirement"):
        labels = {f"#{r.id}: {r.old_station} retired": r.id for r in ch.itertuples()}
        pick_u = st.selectbox("Change to undo", list(labels), key="sc_undo_pick")
        if st.button("Undo this change", key="sc_undo_btn"):
            ok, msg = undo_station_change(labels[pick_u])
            if ok:
                flash(msg)
            else:
                st.error(msg)


# ---------------------------------------------------------------- camps
def get_divisions():
    if not table_exists("master"):
        return []
    d = read_sql("SELECT DISTINCT division FROM master WHERE division!='' ORDER BY division")
    return list(d["division"])


def get_subdivisions(division):
    if not table_exists("master"):
        return []
    d = read_sql("SELECT DISTINCT sub_division FROM master WHERE division=? AND sub_division!='' ORDER BY sub_division",
                 (division,))
    return list(d["sub_division"])


def save_camp(camp_date, division, sub_division, location, transactions, remarks, by, station_id=""):
    run("""INSERT INTO camps(camp_date, division, sub_division, location, transactions, remarks, created_by,
        created_at, station_id) VALUES (?,?,?,?,?,?,?,?,?)""",
        (camp_date, division, sub_division, location, transactions, remarks, by,
         datetime.now().strftime("%Y-%m-%d %H:%M"), _clean_station_id(station_id) or None))
    audit("camp.create", f"{camp_date} {division}/{sub_division} {location} ({transactions}) sid={station_id}")
    kv_sync.request_backup()


# ---------------------------------------------------------------- screens
def setup_screen():
    st.title("First-time setup")
    st.write("Create the administrator account. Only the admin can upload data and create logins for other users.")
    with st.form("setup"):
        u = st.text_input("Admin username").strip().lower()
        p1 = st.text_input("Password", type="password")
        p2 = st.text_input("Confirm password", type="password")
        if st.form_submit_button("Create admin"):
            err = check_new_credentials(u, p1, p2)
            if err:
                st.error(err)
            else:
                add_user(u, p1, "admin")
                flash("Admin created. Please log in.")


LOGIN_CSS = """<style>
[data-testid="stHeader"],[data-testid="stToolbar"],footer{display:none}
.stApp{background:#F4EFE9}
[data-testid="stMainBlockContainer"],.block-container{max-width:460px!important;margin:6vh auto 24px;padding:0 0 34px!important;background:#fff;border-radius:20px;box-shadow:0 24px 60px rgba(74,16,23,.18);overflow:hidden}
.hp-band{background:linear-gradient(120deg,#7A1F2B,#4A1017);padding:34px 36px 46px;text-align:center;position:relative;margin-bottom:8px}
.hp-band:after{content:"";position:absolute;left:0;right:0;bottom:-1px;height:36px;background:#fff;border-radius:50% 50% 0 0/100% 100% 0 0}
.hp-plate{display:inline-block;background:#fff;border-radius:12px;padding:10px 16px;margin:0 auto 16px;box-shadow:0 8px 18px rgba(0,0,0,.22)}
.hp-plate img{display:block;width:150px;height:auto}
.hp-title{color:#fff;font-size:18px;font-family:Cambria,Georgia,serif;line-height:1.35}
[data-testid="stForm"]{border:none;padding:8px 36px 0}
[data-testid="stWidgetLabel"] p{font-size:11px;font-weight:700;color:#4A1017;text-transform:uppercase;letter-spacing:.6px}
.stTextInput input{border:2px solid #EADEDF;border-radius:9px;background:#FCF8F8;color:#222;padding:13px 14px}
.stTextInput input:focus{border-color:#962538;background:#fff}
[data-testid="stFormSubmitButton"] button{width:100%;background:#C97B1E;color:#fff;border:none;border-radius:9px;padding:14px;font-weight:700;box-shadow:0 6px 16px rgba(201,123,30,.3)}
[data-testid="stFormSubmitButton"] button:hover{background:#B26C19;color:#fff}
.hp-pills{display:flex;gap:8px;padding:22px 36px 0}
.hp-pill{flex:1;background:#FBF6F0;border:1px solid #F2E4D8;border-radius:10px;padding:12px 8px;text-align:center;color:#7A1F2B;font-size:9.5px;font-weight:700;text-transform:uppercase;letter-spacing:.3px}
.hp-note{padding:16px 36px 0;text-align:center;font-size:11.5px;color:#8A6B6E;line-height:1.7}
</style>"""


# Streamlit's client dims the previous DOM to 33% opacity for 1.5 seconds on
# every rerun (the `stale` state), then swaps in a skeleton while the next
# fragment renders. On the shared free instance that reads as a slow fade plus
# an ugly loading flash even when the server render is only a few hundred ms.
# Keep old content at full opacity, hide the transient chrome, and remove the
# remaining CSS transitions. The status widget's Stop control stays available;
# only its animated running icon is hidden. Explicit st.spinner feedback for
# long backup operations also stays visible. This changes no server-side work.
NO_ANIMATION_CSS = """<style>
[data-stale="true"]{opacity:1!important;transition:none!important}
[data-testid="stStatusWidgetRunningIcon"]{display:none!important}
[data-testid="stSkeleton"]{display:none!important}
html{scroll-behavior:auto!important}
*,*::before,*::after{transition:none!important}
</style>"""


def login_screen():
    st.markdown(LOGIN_CSS, unsafe_allow_html=True)
    plate = ""
    uri = logo_data_uri()
    if uri:
        plate = f'<div class="hp-plate"><img src="{uri}" alt="India Post"></div><br>'
    st.markdown(f'<div class="hp-band">{plate}<div class="hp-title">Aadhaar MIS Dashboard<br>'
                'Department of Posts, India<br>Haryana Circle</div></div>', unsafe_allow_html=True)
    with st.form("login"):
        u = st.text_input("Username")
        p = st.text_input("Password", type="password")
        if st.form_submit_button("Login"):
            user, err = authenticate(u, p)
            if user:
                st.session_state["user"] = user
                st.session_state["last_seen"] = datetime.now()
                st.rerun()
            st.error(err)
    st.markdown('<div class="hp-pills"><div class="hp-pill">Live Dashboard</div>'
                '<div class="hp-pill">Division Reports</div><div class="hp-pill">Excel / CSV</div></div>'
                '<div class="hp-note">Username and password are provided by the Circle Office</div>',
                unsafe_allow_html=True)


def force_change_password_screen():
    st.title("Set a new password")
    st.info("This is your first login, or the admin has reset your password. Please set a new "
            "password before continuing.")
    with st.form("force_chpw"):
        n1 = st.text_input("New password", type="password")
        n2 = st.text_input("Confirm new password", type="password")
        if st.form_submit_button("Set password"):
            err = check_new_credentials("", n1, n2, need_username=False)
            if err:
                st.error(err)
            else:
                set_password(st.session_state["user"]["username"], n1)
                st.session_state["user"]["must_change"] = 0
                flash("Password set. You can now use the dashboard.")
    if st.button("Log out"):
        st.session_state.clear()
        st.rerun()


def sidebar(page_names):
    me = st.session_state["user"]
    if LOGO:
        st.sidebar.image(str(LOGO), width=170)
    st.sidebar.write(f"Logged in as **{me['username']}** ({me['role']})")
    st.sidebar.divider()
    page = st.sidebar.radio("Navigate", page_names, key="nav_page", label_visibility="collapsed")
    st.sidebar.divider()
    if st.sidebar.button("Log out"):
        st.session_state.clear()
        st.rerun()
    with st.sidebar.expander("Change my password"):
        with st.form("chpw", clear_on_submit=True):
            old = st.text_input("Current password", type="password")
            n1 = st.text_input("New password", type="password")
            n2 = st.text_input("Confirm new password", type="password")
            if st.form_submit_button("Change password"):
                u = run("SELECT * FROM users WHERE username=?", (me["username"],), one=True)
                if not hmac.compare_digest(hash_pw(old, u["salt"])[1], u["pw_hash"]):
                    st.error("Current password is wrong.")
                elif (err := check_new_credentials("", n1, n2, need_username=False)):
                    st.error(err)
                else:
                    set_password(me["username"], n1)
                    st.success("Password changed.")
    return page


@st.cache_data(ttl=300, max_entries=16, show_spinner=False)
def _last7_division_totals_cached(upload_key, dv="All", ds="All"):
    """The 7-day chart is the expensive part of a dashboard filter rerun.

    It walks seven daily aggregates (and their station-transfer adjustments)
    even when only Division/Sub Division changed. Cache it by the selected
    uploads and filters, and clear it with the other report caches on writes.
    """
    dated = {}
    for uid, label in upload_key:
        d = parse_label_date(label)
        if d is not None:
            dated.setdefault(d, []).append(uid)
    if not dated:
        return pd.DataFrame(columns=["Day", "Division", "Transactions"]), []
    end = max(dated)
    days = [end - timedelta(days=i) for i in range(6, -1, -1)]
    labels = [d.strftime("%d-%b (%a)") for d in days]
    rows = []
    for d, lab in zip(days, labels):
        ids_d = dated.get(d)
        if not ids_d:
            continue
        a, _, _, _ = build_period_adj(tuple(ids_d))
        if dv != "All":
            a = a[a["division"] == dv]
        if ds != "All":
            a = a[a["sub_division"] == ds]
        for division, total in a.groupby("division")["total"].sum().items():
            rows.append({"Day": lab, "Division": division, "Transactions": int(total)})
    return pd.DataFrame(rows, columns=["Day", "Division", "Transactions"]), labels


def last7_division_totals(uploads, dv="All", ds="All"):
    """Total transactions per day per Division for the 7 calendar days ending at
    the latest uploaded date. The cached worker above does the per-day
    build_period_adj calls; this wrapper turns the sqlite rows into a stable
    cache key.

    Returns (rows_df, day_labels). A day with no upload (e.g. a Sunday) has no
    rows but stays in day_labels so the gap is visible on the chart.
    """
    upload_key = tuple((r["id"], r["label"]) for r in uploads)
    return _last7_division_totals_cached(upload_key, dv, ds)


def last7_chart(uploads, dv="All", ds="All"):
    st.subheader("Last 7 days - total transactions (Division-wise)")
    data, labels = last7_division_totals(uploads, dv, ds)
    if data.empty:
        st.info("No dated uploads available for the last 7 days.")
        return
    st.caption(f"7 days ending {labels[-1].split(' ')[0]} (latest uploaded date). Each colour is a Division; "
               "the number on top is the day's total. A day with no upload (e.g. Sunday) is left empty. "
               "Follows the Division / Sub Division filters above.")
    fig = _plotly().bar(data, x="Day", y="Transactions", color="Division", barmode="stack",
                        category_orders={"Day": labels},
                        title="Last 7 days - total transactions by Division")
    totals = data.groupby("Day")["Transactions"].sum().reindex(labels).dropna()
    fig.add_scatter(x=list(totals.index), y=list(totals.values), mode="text",
                    text=[f"{int(t):,}" for t in totals.values], textposition="top center",
                    showlegend=False, hoverinfo="skip")
    fig.update_layout(xaxis_title="", legend_title_text="Division")
    st.plotly_chart(fig, use_container_width=True)

    pivot = (data.pivot_table(index="Division", columns="Day", values="Transactions", aggfunc="sum", fill_value=0)
             .reindex(columns=[l for l in labels if l in set(data["Day"])]))
    pivot["Total"] = pivot.sum(axis=1)
    pivot = pivot.sort_values("Total", ascending=False)
    pivot.loc["Grand Total"] = pivot.sum()
    pivot = pivot.reset_index()
    with st.expander("Day-wise table"):
        st.dataframe(pivot, hide_index=True, use_container_width=True)
        st.download_button("Download last 7 days CSV", pivot.to_csv(index=False).encode("utf-8-sig"),
                           "last7_days_division_transactions.csv", "text/csv", key="dl_last7")


@st.fragment
def dashboard():
    uploads = run("SELECT * FROM uploads ORDER BY id DESC", many=True)
    if not table_exists("master") or not uploads:
        st.info("Data has not been uploaded yet. Please contact the admin.")
        return

    ids = select_period_ids(uploads, key_prefix="dash")
    if not ids:
        return

    agg, missing, m, ops = build_period_adj(ids)
    agg = agg.assign(machine_address=agg["key"].map(machine_address_map(tuple(ids))).fillna(""))
    # Operator name(s) per station ID. Falls back to the operator ID when the
    # operator master has no name for it.
    _name_by_op = {str(o).strip().upper(): n for o, n in zip(ops["operator"], ops["operator_name"]) if n}
    _ops_by_key = station_operator_map(tuple(ids))
    agg = agg.assign(operator_name=agg["key"].map(
        lambda k: ", ".join(_name_by_op.get(o.upper(), o) for o in _ops_by_key.get(k, []))))

    f1, f2, f3 = st.columns([1, 1, 2])
    dv = f1.selectbox("Division", ["All"] + sorted(set(agg["division"]) | set(m["division"])))
    pool = agg if dv == "All" else agg[agg["division"] == dv]
    ds = f2.selectbox("Sub Division", ["All"] + sorted(d for d in pool["sub_division"].unique() if d),
                      key="dash_sub_division")
    q = f3.text_input("Search station, office ID or machine address").strip().lower()

    v = pool if ds == "All" else pool[pool["sub_division"] == ds]
    if q:
        blob = (v["station"] + " " + v["office_id"] + " " + v["machine_address"]).str.lower()
        v = v[blob.str.contains(q, regex=False)]
    miss = missing if dv == "All" else missing[missing["division"] == dv]

    k = st.columns(5)
    k[0].metric("Total transactions", f"{int(v['total'].sum()):,}")
    k[1].metric("New enrolments", f"{int(v['enr'].sum()):,}")
    k[2].metric("Updates", f"{int(v['upd'].sum()):,}")
    k[3].metric("Zero-transaction stations", f"{int((v['total'] == 0).sum()):,}")
    k[4].metric("Master stations with no data", f"{len(miss):,}")

    show = v.rename(columns={"station": "Station", "office_id": "Office ID", "division": "Division",
                             "sub_division": "Sub Division", "district": "District",
                             "machine_address": "Machine Address", "operator_name": "Operator Name",
                             "enr": "New enrolment", "mbu": "MBU", "demo": "Demographic updates",
                             "nonmbu": "Non-MBU", "upd": "Updates", "total": "Total"})
    cols = ["Station", "Office ID", "Operator Name", "Division", "Sub Division", "District", "Machine Address",
            "New enrolment", "MBU", "Demographic updates", "Non-MBU", "Updates", "Total"]
    show = show[cols].sort_values("Total", ascending=False)

    # The target is Daily Target x the number of *working* days selected, not
    # the number of uploads. Divisional offices are closed on Sundays, so
    # counting a Sunday as a full day of opportunity understates achievement -
    # by 12 points for Hisar across 18-24 September 2026. Sunday transactions
    # that did happen (RMS and delivery branches) still count as achievement.
    label_by_id = {r["id"]: r["label"] for r in uploads}
    period_days, excluded, unknown_dates = split_working_days(
        [parse_label_date(label_by_id.get(i)) for i in ids])
    achievement = show.groupby("Division")["Total"].sum().reset_index()
    tgt, no_target = target_table(achievement, period_days, _target_lookup_cached())
    if len(tgt) and period_days > 0:
        if period_days <= 0:
            # Every selected day is a non-working day. A target of zero would
            # make the percentage meaningless, so say so rather than divide.
            st.subheader("Target vs Achievement")
            st.warning(
                "Every day in the selected period is a non-working day, so there is no "
                "target to measure against. Transactions from those days are still "
                "shown in the station details below. "
                + describe_excluded(excluded))
        else:
            st.subheader("Target vs Achievement")
            st.caption(
                f"Target = Daily Target x {period_days} working day(s) selected above "
                f"({len(ids)} upload(s) in total). "
                "Achievement = actual transactions in the same period, for the divisions "
                "currently in view."
                + ((" " + describe_excluded(excluded)) if excluded else "")
                + (f" {unknown_dates} upload label(s) could not be read as a date and "
                   "were counted as working days." if unknown_dates else ""))
            fig_t = _plotly().bar(tgt.melt("Division", value_vars=["Target", "Achievement"],
                                    var_name="Type", value_name="Count"),
                           x="Division", y="Count", color="Type", barmode="group", text="Count",
                           color_discrete_map={"Target": "#B0B0B0", "Achievement": "#7A1F2B"},
                           title="Target vs Achievement (transactions)")
            fig_t.update_traces(texttemplate="%{text:,.0f}", textposition="outside")
            st.plotly_chart(fig_t, use_container_width=True)

            tshow = tgt[["Division", "Target", "Achievement", "Shortfall / Surplus", "% Achieved"]] \
                .sort_values("Division")
            st.dataframe(tshow, hide_index=True, use_container_width=True)
            st.download_button("Download Target vs Achievement CSV",
                               tshow.to_csv(index=False).encode("utf-8-sig"),
                               "target_vs_achievement.csv", "text/csv", key="dl_target_vs_ach")
        if no_target:
            st.caption("No target configured for: " + ", ".join(no_target))
    else:
        st.info("No division in the current view has a configured daily target.")

    st.divider()
    last7_chart(uploads, dv, ds)

    if len(miss):
        with st.expander(f"{len(miss)} master stations have no transaction data"):
            st.dataframe(miss[["station", "office_id", "division"]].rename(
                columns={"station": "Station", "office_id": "Office ID", "division": "Division"}),
                hide_index=True, use_container_width=True)
    st.subheader("Station-wise details")
    st.dataframe(show, hide_index=True, use_container_width=True)
    st.download_button("Download CSV", show.to_csv(index=False).encode("utf-8-sig"),
                       "haryana_aadhaar_transactions.csv", "text/csv")


@st.fragment
def operator_analysis_tab():
    uploads = run("SELECT * FROM uploads ORDER BY id DESC", many=True)
    if not table_exists("master") or not uploads:
        st.info("Data has not been uploaded yet. Please contact the admin.")
        return

    ids = select_period_ids(uploads, key_prefix="opan")
    if not ids:
        return

    _, _, _, ops = build_period(ids)
    ops = adjust_ops_for_transfers(ops, ids)
    if ops.empty:
        st.info("No operator data found for the selected period. Make sure the daily upload file has "
                "a Session Operator ID (or Operator ID) column.")
        return

    f1, f2 = st.columns([1, 2])
    dv = f1.selectbox("Division", ["All"] + sorted(ops["division"].unique()), key="opan_div")
    pool = ops if dv == "All" else ops[ops["division"] == dv]
    q = f2.text_input("Search operator ID or name", key="opan_q").strip().lower()
    if q:
        blob = pool["operator"].str.lower() + " " + pool["operator_name"].str.lower()
        pool = pool[blob.str.contains(q, regex=False)]
    if not table_exists("operator_master"):
        st.caption("Operator names are not available yet - the admin can upload an Operator master "
                   "from the Upload data tab.")
    else:
        n_unnamed = int((ops["operator_name"] == "").sum())
        if n_unnamed:
            st.caption(f"{n_unnamed} operator(s) in this period are not in the Operator master "
                       "(their name is shown blank).")

    n_ops = pool["operator"].nunique()
    k = st.columns(5)
    k[0].metric("Operators", f"{n_ops:,}")
    k[1].metric("Total transactions", f"{int(pool['total'].sum()):,}")
    k[2].metric("New enrolments", f"{int(pool['enr'].sum()):,}")
    k[3].metric("Updates", f"{int(pool['upd'].sum()):,}")
    k[4].metric("Avg. transactions / operator", f"{(pool['total'].sum() / max(n_ops, 1)):,.1f}")

    show = pool.rename(columns={"operator": "Operator ID", "operator_name": "Operator Name",
                                "division": "Division", "sub_division": "Sub Division",
                                "stations": "Stations Worked", "days_worked": "Days Worked",
                                "enr": "New Enrolment", "mbu": "MBU", "demo": "Demographic Updates",
                                "nonmbu": "Non-MBU", "upd": "Updates", "total": "Total"})
    cols = ["Operator ID", "Operator Name", "Division", "Sub Division", "Stations Worked", "Days Worked",
            "New Enrolment",
            "MBU", "Demographic Updates", "Non-MBU", "Updates", "Total"]
    show = show[cols].sort_values("Total", ascending=False)

    # Top 2 and bottom 2 operators of every division. A division with 4 or fewer
    # operators shows fewer bars: the top 2 are taken first, so nobody is drawn twice.
    parts = []
    for div_name, g in show.groupby("Division"):
        g = g.sort_values("Total", ascending=False)
        parts.append(g.head(2).assign(Rank="Top 2"))
        parts.append(g.iloc[2:].tail(2).assign(Rank="Bottom 2"))
    tb = pd.concat(parts, ignore_index=True) if parts else show.iloc[0:0].assign(Rank="")
    if not tb.empty:
        tb["Operator"] = tb.apply(
            lambda r: f"{r['Operator Name']} ({r['Operator ID']})" if r["Operator Name"] else r["Operator ID"], axis=1)
        n_div = tb["Division"].nunique()
        wrap = min(n_div, 4)
        fig = _plotly().bar(
            tb, x="Operator", y="Total", color="Rank", text="Total", facet_col="Division",
            facet_col_wrap=wrap, facet_col_spacing=0.04, facet_row_spacing=0.18,
            color_discrete_map={"Top 2": "#2e7d32", "Bottom 2": "#c62828"},
            category_orders={"Rank": ["Top 2", "Bottom 2"], "Operator": tb["Operator"].tolist(),
                             "Division": sorted(tb["Division"].unique())},
            title="Top 2 and bottom 2 operators of each division (by total transactions)",
            height=340 * ((n_div + wrap - 1) // wrap) + 80)
        fig.update_traces(texttemplate="%{text:,.0f}", textposition="outside", cliponaxis=False)
        fig.update_xaxes(matches=None, showticklabels=True, tickangle=-40, title_text="")
        fig.for_each_annotation(lambda a: a.update(text=a.text.split("=")[-1]))
        st.plotly_chart(fig, use_container_width=True)
        st.caption("Green = 2 highest, red = 2 lowest operators in that division for the selected period(s). "
                   "Divisions with 4 or fewer operators show fewer bars.")

    st.subheader("Operator-wise details")
    st.dataframe(show, hide_index=True, use_container_width=True)
    d1, d2 = st.columns(2)
    d1.download_button("Download CSV", show.to_csv(index=False).encode("utf-8-sig"),
                       "operator_analysis.csv", "text/csv", key="opan_dl_csv")
    with d2:
        excel_download(show, "Operator Analysis", "operator_analysis.xlsx", "Download Excel",
                       bold_last_row=False)

    low_txn_operator_reports(ids, ops, dv)


def low_txn_operator_rows(upload_rows):
    """Per upload (day), per operator and station: total transactions, with address.

    Reads tx directly because build_period only keeps one row per operator.
    The operator and total columns are found by name, since their stored names
    depend on parsers.save_tx. Returns (DataFrame, error_message_or_None).
    """
    cols = {r["name"].lower(): r["name"] for r in run("PRAGMA table_info(tx)", many=True)}
    op_col = next((cols[c] for c in ("operator", "operator_id", "session_operator_id") if c in cols), None)
    # tx has no total column: Total = New Enrolment + Updates (enr + upd).
    if not op_col or "enr" not in cols or "upd" not in cols:
        return pd.DataFrame(), ("Operator, enr or upd column not found in the stored transaction "
                                f"data (columns: {', '.join(cols.values())}).")
    tot_expr = f'SUM(COALESCE("{cols["enr"]}",0) + COALESCE("{cols["upd"]}",0))'
    addr_sql = f', MAX("{cols["address"]}") AS address' if "address" in cols else ", '' AS address"
    frames = []
    for r in upload_rows:
        sql = (f'SELECT key, TRIM("{op_col}") AS operator, {tot_expr} AS total{addr_sql} '
               f'FROM tx WHERE upload_id=? AND "{op_col}" IS NOT NULL AND TRIM("{op_col}") <> \'\' '
               f'GROUP BY key, TRIM("{op_col}")')
        d = read_sql(sql, (r["id"],))
        d["Date"] = r["label"]
        frames.append(d)
    if not frames:
        return pd.DataFrame(), None
    out = pd.concat(frames, ignore_index=True)
    out["total"] = pd.to_numeric(out["total"], errors="coerce").fillna(0).astype(int)
    return out, None


def low_txn_operator_reports(ids, ops, dv):
    st.divider()
    st.subheader("Date-wise low transaction reports")
    st.caption("Per day, operator and station ID with the machine address. Report 1: fewer than 10 "
               "transactions. Report 2: 10 to 20 transactions (both included).")
    marks = ",".join("?" * len(ids))
    ups = sort_uploads_by_date_desc(run(f"SELECT * FROM uploads WHERE id IN ({marks})", tuple(ids), many=True))
    rows, err = low_txn_operator_rows(ups)
    if err:
        st.warning(err)
        return
    if rows.empty:
        st.info("No operator-wise rows in the selected period.")
        return
    m = read_sql("SELECT key, station, division, sub_division FROM master")
    names = dict(zip(ops["operator"], ops["operator_name"]))
    df = rows.merge(m, on="key", how="left")
    # Machine address from the master (daily-sheet address only if master has none).
    df["address"] = df["key"].map(machine_address_map(tuple(ids))).fillna("")
    df["division"] = df["division"].fillna("Not in master")
    df["sub_division"] = df["sub_division"].fillna("")
    df["station"] = df["station"].fillna(df["key"])
    df["Operator Name"] = df["operator"].map(names).fillna("")
    df = placement_asof(df, "key", "Date")  # each day under the Division the station had that day
    if dv != "All":
        df = df[df["division"] == dv]
    df = df.rename(columns={"operator": "Operator ID", "station": "Station ID", "address": "Machine Address",
                            "division": "Division", "sub_division": "Sub Division", "total": "Transactions"})
    cols = ["Date", "Operator ID", "Operator Name", "Station ID", "Machine Address", "Division",
            "Sub Division", "Transactions"]
    order = {r["label"]: i for i, r in enumerate(ups)}
    df["_o"] = df["Date"].map(order)
    df = df.sort_values(["_o", "Division", "Transactions"])[cols]
    t1, t2 = st.tabs(["Less than 10", "10 to 20"])
    for tab, sub, name, key in ((t1, df[df["Transactions"] < 10], "less_than_10", "lt10"),
                                (t2, df[(df["Transactions"] >= 10) & (df["Transactions"] <= 20)],
                                 "10_to_20", "b1020")):
        with tab:
            st.caption(f"{len(sub):,} operator-station row(s) across {sub['Date'].nunique()} day(s).")
            st.dataframe(sub, hide_index=True, use_container_width=True)
            c1, c2 = st.columns(2)
            c1.download_button("Download CSV", sub.to_csv(index=False).encode("utf-8-sig"),
                               f"operators_txn_{name}.csv", "text/csv", key=f"opan_{key}_csv")
            with c2:
                excel_download(sub, name[:31], f"operators_txn_{name}.xlsx", "Download Excel",
                               bold_last_row=False)


def upload_tab():
    if not is_admin():  # server-side guard
        st.error("Only the admin can upload data.")
        return
    st.subheader("Master sheet")
    st.caption("Master headers: station_number, Office Id, Sub Division Name, Divison (or Division). "
               "machine_address and Machine District are optional. A new upload replaces the existing master.")
    # Set when a parsed master is rejected for orphaning history; the operator
    # then re-submits with the acknowledgement checkbox.
    force_master = st.session_state.get("force_master_replace", False)
    with st.form("master_form", clear_on_submit=True):
        f = st.file_uploader("Master file", type=["xlsx", "xls", "csv"], key="master_uploader")
        if f is not None:
            st.caption(f"Selected file: **{f.name}** ({f.size / 1024:.1f} KB) - ready to save.")
        use_eff = st.checkbox("Division / Sub Division changes in this sheet take effect from a date "
                              "(reports for earlier dates keep the old Division)", value=True,
                              key="master_use_eff")
        eff_master = st.date_input("Effective date of the changes", value=datetime.now().date(),
                                   format="DD-MM-YYYY", key="master_eff")
        st.caption("Every station whose Division or Sub Division differs from the saved master is "
                   "recorded as a transfer from this date and appears in the transfer list below "
                   "(where it can be undone). Untick the box only to correct a wrong name, which then "
                   "applies to all dates.")
        if st.session_state.get("master_orphan_warning"):
            st.warning(st.session_state["master_orphan_warning"])
            force_master = st.checkbox(
                "I understand: replace the master anyway and orphan the listed history",
                key="force_master_replace",
                value=False)
        if st.form_submit_button("Save master"):
            if not f:
                st.warning("No file detected. Please choose the file again, wait until its name "
                           "appears above (this confirms it finished uploading), then click "
                           "'Save master' again.")
            else:
                try:
                    mm = read_file(f, parse_master)
                    res = replace_master(mm, confirm_orphans=force_master,
                                         effective_date=eff_master if use_eff else None)
                    st.session_state.pop("master_orphan_warning", None)
                    n_tr = res.get("transfers", 0)
                    flash(f"Master saved: {len(mm)} stations."
                          + (f" {n_tr} station(s) changed Division / Sub Division, effective "
                             f"{eff_master.strftime('%d-%m-%Y')}." if n_tr else ""))
                except ValueError as e:
                    # Distinguish "this file is unparseable" from "this file would
                    # destroy history"; only the latter can be acknowledged.
                    msg = str(e)
                    if "no master entry" in msg:
                        st.session_state["master_orphan_warning"] = msg
                        st.rerun()
                    st.error(msg)
                except Exception as e:
                    st.error(str(e))

    station_change_section()

    st.subheader("Operator master")
    st.caption("Headers: Operator ID, Operator Name (other columns are ignored). The Operator ID must match the "
               "Session Operator ID in the daily transaction sheet. A new upload is merged into the "
               "existing operator master: operators in the sheet are added or updated, and operators "
               "that are not in the sheet are kept, so their names stay in the reports.")
    if table_exists("operator_master"):
        n_om = run("SELECT COUNT(*) AS n FROM operator_master", one=True)["n"]
        st.caption(f"Currently saved: **{n_om}** operators.")
    with st.form("opmaster_form", clear_on_submit=True):
        fo = st.file_uploader("Operator master file", type=["xlsx", "xls", "csv"], key="opmaster_uploader")
        if fo is not None:
            st.caption(f"Selected file: **{fo.name}** ({fo.size / 1024:.1f} KB) - ready to save.")
        if st.form_submit_button("Save operator master"):
            if not fo:
                st.warning("No file detected. Please choose the file again, wait until its name "
                           "appears above (this confirms it finished uploading), then click "
                           "'Save operator master' again.")
            else:
                try:
                    om = read_file(fo, parse_operator_master)
                    total, kept = save_operator_master(om)
                    flash(f"Operator master saved: {len(om)} operators in the sheet, "
                          f"{kept} earlier operator(s) not in the sheet were kept. "
                          f"Total now: {total}.")
                except Exception as e:
                    st.error(str(e))

    st.subheader("Transaction sheet")
    st.caption("Daily sheet headers: station_number, machine_address, machine_district, Count_U_plus_N_plus_Z, "
               "Count_N, DEMO_UPDATE, NON_MBU, IS_MBU. Other columns are ignored. Upload one sheet per day, "
               "with the date as the label.")
    st.caption("Tip: if the file name itself contains the date (e.g. '22.09.2026.xlsx' or '22-09-2026.xlsx'), "
               "that date is picked up automatically and used as the label below - no need to type it. "
               "If no date is found in the file name, the label you type is used instead.")
    # The form is reset only after a SUCCESSFUL save, by bumping this counter
    # (it is part of the widget keys). clear_on_submit=True also wiped the chosen
    # file after a FAILED save (duplicate label, wrong headers), so the very next
    # click on "Save transactions" found no file and said "No file detected".
    tx_n = st.session_state.get("tx_form_n", 0)
    with st.form("tx_form"):
        f = st.file_uploader("Transaction file", type=["xlsx", "xls", "csv"], key=f"tx_uploader_{tx_n}")
        if f is not None:
            st.caption(f"Selected file: **{f.name}** ({f.size / 1024:.1f} KB) - ready to save.")
        label = st.text_input("Date / period label (used only if the file name has no date)",
                              value=datetime.now().strftime("%d-%m-%Y"), key=f"tx_label_{tx_n}")
        if st.form_submit_button("Save transactions"):
            if not f and not label.strip():
                st.warning("Enter a period label and choose a file.")
            elif not f:
                st.warning("No file detected. Please choose the file again, wait until its name "
                           "appears above (this confirms it finished uploading), then click "
                           "'Save transactions' again.")
            elif not label.strip():
                st.warning("Enter a period label.")
            else:
                auto_date = date_from_filename(f.name)
                final_label = auto_date or label.strip()
                if run("SELECT 1 FROM uploads WHERE label=?", (final_label,), one=True):
                    st.error(f"An upload with this label already exists ('{final_label}'). Delete it below "
                             "or rename the file / change the label.")
                else:
                    try:
                        tt = read_file(f, parse_tx)
                        save_tx(tt, final_label, st.session_state["user"]["username"])
                        st.session_state["tx_form_n"] = tx_n + 1  # fresh, empty form after success
                        note = " (date detected from file name)" if auto_date else ""
                        flash(f"Transactions saved for '{final_label}'{note}: {len(tt)} rows.")
                    except Exception as e:
                        st.error(str(e))

    ups = sort_uploads_by_date_desc(run("SELECT * FROM uploads ORDER BY id DESC", many=True))
    if ups:
        st.subheader("Existing uploads")
        st.dataframe(pd.DataFrame([dict(r) for r in ups]).rename(columns={
            "id": "ID", "label": "Period", "uploaded_by": "Uploaded by", "uploaded_at": "Uploaded at"}),
            hide_index=True, use_container_width=True)
        pick_id = st.selectbox("Delete an upload", [r["id"] for r in ups],
                               format_func=lambda i: next(r["label"] for r in ups if r["id"] == i))
        label = next((r["label"] for r in ups if r["id"] == pick_id), str(pick_id))
        n_rows = run("SELECT COUNT(*) n FROM tx WHERE upload_id=?", (pick_id,), one=True)["n"]
        st.warning(f"Deleting '{label}' will permanently remove {n_rows:,} transaction row(s) for that "
                   "day from every report. This cannot be undone (except by re-uploading the sheet).")
        sure_up = st.checkbox(f"I confirm: delete the upload '{label}' and all its transaction rows",
                              key=f"del_upload_ok_{pick_id}")
        if st.button("Delete selected upload", disabled=not sure_up):
            # One connection and one commit, so a failure cannot leave the
            # transactions deleted but the upload row behind (or the reverse).
            con = connect()
            try:
                con.execute("DELETE FROM tx WHERE upload_id=?", (pick_id,))
                con.execute("DELETE FROM uploads WHERE id=?", (pick_id,))
                con.commit()
            finally:
                con.close()
            audit("tx.delete", f"upload '{label}' (#{pick_id}) and {n_rows} transaction row(s)")
            clear_report_cache()
            kv_sync.request_backup()
            flash("Upload deleted.")


def users_tab():
    if not is_admin():  # server-side guard
        st.error("Only the admin can manage users.")
        return
    me = st.session_state["user"]["username"]

    st.subheader("Bulk create Division logins")
    if DEFAULT_TEMP_PASSWORD:
        st.caption("Creates one login per Division found in the master sheet. The username is generated "
                   "from the division's name, all of them get the configured default password, and "
                   "the user must set a new password on first login.")
    else:
        st.caption("Creates one login per Division found in the master sheet. The username is generated "
                   "from the division's name. No shared default password is configured, so a random "
                   "password is generated for the batch and shown once below. Every user must set a "
                   "new password on first login.")
    if not table_exists("master"):
        st.info("Please upload the master sheet from the Upload data tab first.")
    elif st.button("Create logins for all Divisions"):
        created, skipped, password = bulk_create_division_users()
        if created:
            st.success(f"{len(created)} login(s) created. Every user must set a new password on "
                       "first login.")
            st.dataframe(pd.DataFrame(created, columns=["Division", "Username"]),
                         hide_index=True, use_container_width=True)
            if not DEFAULT_TEMP_PASSWORD:
                # A random batch password exists nowhere else, so the admin has to
                # be shown it once or the new logins could never be used.
                show_password_popup("Temporary password for this batch", "", password,
                                    f"Give this to the {len(created)} new division login(s).")
        if skipped:
            st.info(f"{len(skipped)} division(s) already had a login, so they were skipped.")
            st.dataframe(pd.DataFrame(skipped, columns=["Division", "Username"]),
                         hide_index=True, use_container_width=True)
        if not created and not skipped:
            st.info("No Division found in the master sheet.")

    st.divider()
    st.subheader("Daily targets")
    st.caption("Competent Authority approved daily transaction target per division. "
               "These decide the Target column on the dashboard. Editing one takes "
               "effect immediately; it is recorded in the activity log below.")
    known = daily_targets()
    if table_exists("master"):
        for d in get_divisions():
            known.setdefault(d, parsers.DIVISION_DAILY_TARGETS.get(d))
    with st.form("targets_form"):
        st.caption(f"Configured: {len(parsers.DIVISION_DAILY_TARGETS)} built-in. "
                   "Leave blank for a division with no approved target.")
        cols = st.columns(4)
        new_targets = {}
        for i, division in enumerate(sorted(known)):
            with cols[i % 4]:
                current = known.get(division)
                new_targets[division] = st.number_input(
                    division, min_value=0, value=int(current) if current else 0,
                    step=10, key=f"tgt_{division}", format="%d")
        if st.form_submit_button("Save targets"):
            changed = []
            for division, value in new_targets.items():
                value = int(value)
                before = known.get(division)
                if before != value:
                    run("INSERT INTO division_targets(division, daily_target, updated_by, updated_at)"
                        " VALUES (?,?,?,?) ON CONFLICT(division) DO UPDATE SET"
                        " daily_target=excluded.daily_target, updated_by=excluded.updated_by,"
                        " updated_at=excluded.updated_at",
                        (division, value, st.session_state["user"]["username"],
                         datetime.now().strftime("%Y-%m-%d %H:%M")))
                    changed.append(f"{division}: {before if before is not None else 'none'} -> {value}")
            if changed:
                audit("targets.update", "; ".join(changed))
                kv_sync.request_backup()
                flash(f"Saved {len(changed)} target change(s).")
            else:
                st.info("No changes.")

    st.divider()
    st.subheader("Activity log")
    st.caption("Every upload, deletion, user change and rollback, with who did it. "
               "Kept permanently and backed up with the rest of the database.")
    limit = st.number_input("Show latest", min_value=20, max_value=1000, value=100, step=20,
                            key="audit_limit")
    logs = read_sql("SELECT at, username, action, detail FROM audit ORDER BY id DESC LIMIT ?",
                    (int(limit),))
    if logs.empty:
        st.info("Nothing recorded yet. Actions taken from now on will appear here.")
    else:
        show_log = logs.rename(columns={"at": "When", "username": "Who",
                                        "action": "Action", "detail": "Detail"})
        st.dataframe(show_log, hide_index=True, use_container_width=True)
        st.download_button("Download activity log CSV",
                           show_log.to_csv(index=False).encode("utf-8-sig"),
                           "aadhar_activity_log.csv", "text/csv", key="audit_dl")

    st.divider()
    st.subheader("Create user login")
    with st.form("new_user", clear_on_submit=True):
        u = st.text_input("Username").strip().lower()
        p = st.text_input("Temporary password", type="password")
        dv_new = st.selectbox("Division (for camp entry rights)", ["(none)"] + get_divisions())
        if st.form_submit_button("Create user"):
            err = check_new_credentials(u, p, p)
            if err:
                st.error(err)
            else:
                add_user(u, p, "user", must_change=1,
                         division=None if dv_new == "(none)" else dv_new)
                flash(f"User '{u}' created. Share the username and password with them - "
                     "they will need to set a new password on first login.")

    users = read_sql("SELECT username, role, division, active, created_at FROM users"
                     " ORDER BY role, username")
    st.dataframe(users.assign(active=users["active"].map({1: "Yes", 0: "No"}),
                              division=users["division"].fillna("")).rename(columns={
        "username": "Username", "role": "Role", "division": "Division", "active": "Active",
        "created_at": "Created"}),
        hide_index=True, use_container_width=True)

    others = [x for x in users["username"] if x != me]
    if not others:
        return
    target = st.selectbox("Select a user", others)
    rc1, rc2 = st.columns(2)
    with rc1:
        with st.form("reset_pw", clear_on_submit=True):
            n = st.text_input("New password for selected user", type="password")
            if st.form_submit_button("Reset password"):
                err = check_new_credentials("", n, n, need_username=False)
                if err:
                    st.error(err)
                else:
                    set_password(target, n, must_change=1)
                    st.success(f"Password reset for {target}. They will need to set a new password on first login.")
    with rc2:
        st.write("")
        st.write("")
        # Only offered when a shared default is actually configured; otherwise
        # there is nothing to reset to, and offering it would lock the user out.
        if DEFAULT_TEMP_PASSWORD:
            if st.button("Reset to default password"):
                set_password(target, DEFAULT_TEMP_PASSWORD, must_change=1)
                show_password_popup("Password reset", target, DEFAULT_TEMP_PASSWORD,
                                    f"Password for {target} has been reset to the default.")
    row = users[users["username"] == target].iloc[0]
    divs = get_divisions()
    cur_div = row["division"] if isinstance(row["division"], str) else ""
    opts_div = ["(none)"] + divs
    d1, d2 = st.columns([2, 1])
    new_div = d1.selectbox("Division of selected user (camp entry rights)", opts_div,
                           index=opts_div.index(cur_div) if cur_div in opts_div else 0,
                           key="assign_div")
    d2.write("")
    d2.write("")
    if d2.button("Save division"):
        run("UPDATE users SET division=? WHERE username=?",
            (None if new_div == "(none)" else new_div, target))
        audit("user.set_division", f"{target} -> {new_div}")
        kv_sync.request_backup()
        flash(f"Division updated for {target}.")
    a, b = st.columns(2)
    if a.button("Disable login" if row["active"] else "Enable login"):
        run("UPDATE users SET active=? WHERE username=?", (0 if row["active"] else 1, target))
        audit("user.disable" if row["active"] else "user.enable", target)
        kv_sync.request_backup()
        flash("User updated.")
    with b:
        sure = st.checkbox("Confirm delete")
        if st.button("Delete user", disabled=not sure):
            run("DELETE FROM users WHERE username=?", (target,))
            audit("user.delete", target)
            kv_sync.request_backup()
            flash(f"User '{target}' deleted.")


# Columns the report builders need. Selecting them explicitly rather than `*`
# keeps a schema change from silently widening every report query, and lets the
# covering index on (key, upload_id) do the work.
_STATION_TX_COLS = ["key", "station", "district", "address", "t_div", "t_sub", "upload_id",
                    "enr", "mbu", "demo", "nonmbu", "upd"]
_MASTER_COLS = ["key", "station", "office_id", "division", "sub_division", "address", "district"]


OPERATOR_EMPTY_COLS = ["operator", "operator_name", "division", "sub_division", "stations",
                       "days_worked", "enr", "mbu", "demo", "nonmbu", "upd", "total"]


@st.cache_data(ttl=300, max_entries=8, show_spinner=False)
def build_period(ids):
    """Cached wrapper around parsers.aggregate_period.

    The aggregation itself lives in parsers.py so it can be tested without a
    Streamlit runtime. This only adds the cache, which is keyed on the selected
    upload ids; `clear_report_cache()` runs on the writes that change master or
    transaction data, and the TTL is a backstop rather than the mechanism.
    """
    con = connect()
    try:
        return parsers.aggregate_period(con, tuple(ids))
    finally:
        con.close()


@st.cache_data(ttl=300, max_entries=8, show_spinner=False)
def machine_address_map(ids):
    """key -> machine address, taken from the MASTER sheet.

    The master is the single source of truth for a station's machine address, so
    every report (Dashboard, Report, Operator Analysis) shows the same value. The
    address seen in the daily sheets of the selected uploads is used ONLY for a
    key that has no address in the master (blank, or the station is not in the
    master at all), so such rows are not left empty.
    """
    daily = {}
    try:
        marks = ",".join("?" * len(ids))
        df = read_sql(f"SELECT DISTINCT key, address FROM tx WHERE upload_id IN ({marks})"
                      " AND address IS NOT NULL AND TRIM(address) <> ''", tuple(ids))
        if not df.empty:
            df["address"] = df["address"].astype(str).str.strip()
            daily = df.groupby("key")["address"].agg(lambda s: " | ".join(sorted(set(s)))).to_dict()
    except Exception:
        daily = {}
    master = {}
    try:
        mm = read_sql("SELECT key, address FROM master")
        for k, a in zip(mm["key"], mm["address"]):
            if pd.notna(a) and str(a).strip():
                master[k] = str(a).strip()
    except Exception:
        master = {}
    daily.update(master)  # master wins wherever it has an address
    # A transfer that updated the address only applies from its effective date. If the
    # whole selected period ends before it, show the address the machine had then
    # (same rule apply_station_transfers uses for Division / Sub Division).
    try:
        tr = read_sql("SELECT key, old_address, effective_date, id FROM station_transfers"
                      " WHERE new_address IS NOT NULL AND TRIM(new_address) <> ''"
                      " ORDER BY effective_date, id")
        if not tr.empty:
            marks = ",".join("?" * len(ids))
            labels = run(f"SELECT label FROM uploads WHERE id IN ({marks})", tuple(ids), many=True)
            dates = [parse_label_date(r["label"]) for r in labels]
            if dates and all(d is not None for d in dates):
                end = max(dates)
                tr["_eff"] = pd.to_datetime(tr["effective_date"], errors="coerce").dt.date
                future = tr[tr["_eff"].notna() & (tr["_eff"] > end)].drop_duplicates("key", keep="first")
                for k, a in zip(future["key"], future["old_address"]):
                    if isinstance(a, str) and a.strip():
                        daily[k] = a.strip()
    except Exception:
        pass
    return daily


@st.cache_data(ttl=300, max_entries=8, show_spinner=False)
def station_operator_map(ids):
    """key -> list of operator IDs who worked that station in the selected uploads.

    The operator column in `tx` is looked up by name because it depends on how
    parsers.save_tx stored it. Returns {} if no such column exists.
    """
    try:
        cols = {r["name"] for r in run("PRAGMA table_info(tx)", many=True)}
        col = next((c for c in ("operator", "operator_id", "session_operator_id") if c in cols), None)
        if not col:
            return {}
        marks = ",".join("?" * len(ids))
        df = read_sql(f"SELECT DISTINCT key, {col} AS op FROM tx WHERE upload_id IN ({marks})"
                      f" AND {col} IS NOT NULL AND TRIM({col}) <> ''", tuple(ids))
        if df.empty:
            return {}
        df["op"] = df["op"].astype(str).str.strip()
        return df.groupby("key")["op"].agg(lambda x: sorted(set(x))).to_dict()
    except Exception:
        return {}


REPORT_COLS = ["Division Name", "Sub Division Name", "Total Transactions", "New Enrollments", "MBU",
               "Demographic Updates", "Non-MBU Biometric Updates"]

STATION_COLS = ["Total Station IDs", "Working Stations", "Not Working Stations"]


def station_status_counts(agg, missing, by):
    """Station-ID counts per group (`by` is a list of column names).

    Total Station IDs = stations that reported in the period + master stations
    with no data at all. Working = stations with at least one transaction in the
    period. Not Working = everything else (zero-transaction stations and master
    stations that never appeared in the uploaded files).
    """
    a = agg.assign(_w=(agg["total"] > 0).astype(int))
    a = a.groupby(by).agg(_seen=("key", "size"), _work=("_w", "sum"))
    m = missing.copy()
    if "sub_division" in by:
        m["sub_division"] = m["sub_division"].fillna("Not mapped").replace("", "Not mapped")
    if m.empty:
        c = a.assign(_miss=0)
    else:
        c = a.join(m.groupby(by).size().rename("_miss"), how="outer")
    c = c.fillna(0).astype(int).reset_index()
    c["Total Station IDs"] = c["_seen"] + c["_miss"]
    c["Working Stations"] = c["_work"]
    c["Not Working Stations"] = c["Total Station IDs"] - c["Working Stations"]
    return c[by + STATION_COLS]


@st.fragment
def report_tab():
    uploads = run("SELECT * FROM uploads ORDER BY id DESC", many=True)
    if not table_exists("master") or not uploads:
        st.info("Data has not been uploaded yet. Please contact the admin.")
        return

    ids = select_period_ids(uploads, key_prefix="rep")
    if not ids:
        return

    # One call gives both the station and operator aggregates from a single
    # read of master and tx.
    agg_full, missing, _, _ = build_period_adj(ids)
    not_in_master = agg_full[agg_full["division"] == "Not in master"]
    st.caption(f"Stations in daily data: {len(agg_full)} | not found in master: "
               f"{len(not_in_master)} | master stations with no data: {len(missing)}")

    if len(not_in_master) or len(missing):
        e1, e2 = st.columns(2)
        with e1:
            if len(not_in_master):
                with st.expander(f"{len(not_in_master)} station(s) in daily data - not found in master"):
                    st.caption("These stations reported transactions but their Station/Office ID does not "
                               "match anything in the master sheet. Add them to the master sheet (or fix "
                               "the ID in the daily file) so they get correctly mapped to a Division.")
                    nim = not_in_master[["key", "station", "t_div", "t_sub", "address", "total"]].rename(columns={
                        "key": "Station Key", "station": "Station", "t_div": "Division (as in daily file)",
                        "t_sub": "Sub Division (as in daily file)", "address": "Address", "total": "Total"})
                    st.dataframe(nim.sort_values("Total", ascending=False), hide_index=True,
                                use_container_width=True)
                    st.download_button("Download CSV", nim.to_csv(index=False).encode("utf-8-sig"),
                                       "stations_not_in_master.csv", "text/csv", key="dl_not_in_master")
        with e2:
            if len(missing):
                with st.expander(f"{len(missing)} master station(s) with no data in this period"):
                    st.caption("These stations are listed in the master sheet but did not report any "
                               "transactions for the selected period(s) - check if they uploaded / "
                               "were operational.")
                    ms = missing[["key", "station", "office_id", "division", "sub_division"]].rename(columns={
                        "key": "Station Key", "station": "Station", "office_id": "Office ID",
                        "division": "Division", "sub_division": "Sub Division"})
                    st.dataframe(ms.sort_values(["Division", "Station"]), hide_index=True,
                                use_container_width=True)
                    st.download_button("Download CSV", ms.to_csv(index=False).encode("utf-8-sig"),
                                       "master_stations_no_data.csv", "text/csv", key="dl_missing_master")
        st.divider()

    dv = st.selectbox("Division", ["All"] + sorted(agg_full["division"].unique()), key="rep_div")
    agg = agg_full if dv == "All" else agg_full[agg_full["division"] == dv]

    miss_sel = missing if dv == "All" else missing[missing["division"] == dv]
    by2 = ["division", "sub_division"]
    tx_cols = ["total", "enr", "mbu", "demo", "nonmbu"]
    rep = (station_status_counts(agg, miss_sel, by2)
           .merge(agg.groupby(by2, as_index=False)[tx_cols].sum(), on=by2, how="left")
           .fillna(0).sort_values(by2))
    rep_cols = REPORT_COLS[:2] + STATION_COLS + REPORT_COLS[2:]
    rep.columns = rep_cols
    num_cols_rep = rep_cols[2:]
    rep[num_cols_rep] = rep[num_cols_rep].round().astype(int)
    grand = pd.DataFrame([["Grand Total", ""] + [int(rep[c].sum()) for c in num_cols_rep]], columns=rep_cols)
    out = pd.concat([rep, grand], ignore_index=True)

    if (agg["sub_division"] == "Not mapped").any():
        st.warning("Some stations have no Sub Division. Add a 'Sub Division Name' column to the master sheet "
                   "and upload the master again.")
    st.caption("Total Transactions (Count_U_plus_N_plus_Z) = New Enrollments + MBU + Demographic Updates + "
               "Non-MBU Biometric Updates. When several days are selected, their figures are added together.")
    st.caption("Working Stations = station IDs with at least one transaction in the selected period(s). "
               "Not Working Stations = station IDs with no transactions (including master stations that "
               "never appeared in the uploaded data). Total Station IDs = Working + Not Working.")
    st.dataframe(out, hide_index=True, use_container_width=True)

    buf = BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as w:
        out.to_excel(w, index=False, sheet_name="Report")
        ws = w.sheets["Report"]
        for i, c in enumerate(out.columns, 1):
            ws.column_dimensions[_excel_helpers()[1](i)].width = max(len(c), int(out[c].astype(str).str.len().max())) + 3
        for cell in ws[1] + ws[ws.max_row]:
            cell.font = _excel_helpers()[0](bold=True)
    a, b = st.columns(2)
    a.download_button("Download Excel", buf.getvalue(), "haryana_circle_report.xlsx",
                      "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    b.download_button("Download CSV", out.to_csv(index=False).encode("utf-8-sig"), "haryana_circle_report.csv",
                      "text/csv")

    st.divider()
    st.subheader("Division-wise Consolidated Report")
    st.caption("All divisions, summed to a single row each - independent of the Division filter above. "
               "Station counts show how many station IDs each division has, how many are working "
               "(at least one transaction in the selected period) and how many are not.")
    cons = (station_status_counts(agg_full, missing, ["division"])
            .merge(agg_full.groupby("division", as_index=False)[tx_cols].sum(), on="division", how="left")
            .fillna(0).sort_values("division"))
    cons.columns = ["Division Name"] + STATION_COLS + ["Total Transactions", "New Enrollments", "MBU",
                                                       "Demographic Updates", "Non-MBU Biometric Updates"]
    cons[cons.columns[1:]] = cons[cons.columns[1:]].round().astype(int)
    grand2 = pd.DataFrame([["Grand Total"] + [int(cons[c].sum()) for c in cons.columns[1:]]], columns=cons.columns)
    out2 = pd.concat([cons, grand2], ignore_index=True)
    st.dataframe(out2, hide_index=True, use_container_width=True)

    buf2 = BytesIO()
    with pd.ExcelWriter(buf2, engine="openpyxl") as w:
        out2.to_excel(w, index=False, sheet_name="Division Consolidated")
        ws2 = w.sheets["Division Consolidated"]
        for i, c in enumerate(out2.columns, 1):
            ws2.column_dimensions[_excel_helpers()[1](i)].width = max(len(c), int(out2[c].astype(str).str.len().max())) + 3
        for cell in ws2[1] + ws2[ws2.max_row]:
            cell.font = _excel_helpers()[0](bold=True)
    c1, c2 = st.columns(2)
    c1.download_button("Download Division-wise Excel", buf2.getvalue(), "haryana_circle_division_consolidated.xlsx",
                       "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    c2.download_button("Download Division-wise CSV", out2.to_csv(index=False).encode("utf-8-sig"),
                       "haryana_circle_division_consolidated.csv", "text/csv")

    st.divider()
    st.subheader("Not Working Stations - Division-wise List")
    st.caption("Station IDs with no transactions in the selected period(s). 'No data in period' means the "
               "station is in the master sheet but never appeared in the uploaded files; 'No transactions in "
               "period' means it appeared but with zero transactions. Independent of the Division filter above.")
    nw_cols = ["key", "division", "sub_division", "station", "office_id"]
    nw = pd.concat([
        agg_full[agg_full["total"] <= 0][nw_cols].assign(Status="No transactions in period"),
        missing[nw_cols].assign(Status="No data in period"),
    ], ignore_index=True)
    nw["sub_division"] = nw["sub_division"].fillna("Not mapped").replace("", "Not mapped")
    # Machine address comes from the master (see machine_address_map).
    mach = machine_address_map(tuple(ids))
    nw["Machine Address"] = nw["key"].map(lambda k: mach.get(k, ""))
    nw = nw.drop(columns="key")
    nw = nw.rename(columns={"division": "Division", "sub_division": "Sub Division",
                            "station": "Station", "office_id": "Office ID"})
    nw = nw.sort_values(["Division", "Sub Division", "Station"])
    if nw.empty:
        st.success("All station IDs have reported transactions in the selected period.")
    else:
        totals = station_status_counts(agg_full, missing, ["division"]).set_index("division")["Total Station IDs"]
        for div_name, g in nw.groupby("Division"):
            total_ids = int(totals.get(div_name, len(g)))
            with st.expander(f"{div_name} - {len(g)} not working out of {total_ids} station IDs"):
                st.dataframe(g[["Sub Division", "Station", "Office ID", "Machine Address", "Status"]],
                             hide_index=True, use_container_width=True)
        st.download_button("Download Not Working Stations CSV", nw.to_csv(index=False).encode("utf-8-sig"),
                           "haryana_circle_not_working_stations.csv", "text/csv", key="dl_not_working")

    low_txn_station_reports(agg, miss_sel, ids)

    # Admin-only: Centres vs Camps bifurcation in the circle-wise weekly report format.
    if is_admin():
        st.divider()
        circle_weekly_report_admin(agg_full, ids)


def low_txn_station_reports(agg, missing, ids):
    """Station IDs whose transactions over the selected period are below 10 / between 10 and 20.

    The period is whatever the Report tab selected: one day gives that day's
    figures, several days give each station's total across those days (agg is
    already summed per station over `ids`, with station changes and transfers
    applied). Bands match Operator Analysis: fewer than 10, and 10 to 20 inclusive.
    """
    st.divider()
    st.subheader("Low transaction Station IDs")
    n_days = len(ids)
    st.caption("Station IDs with fewer than 10 transactions, and with 10 to 20 transactions (both included). "
               + ("Figures are for the single selected day. " if n_days == 1 else
                  f"Figures are each station's total over the {n_days} selected days. ")
               + "Follows the Division filter above.")
    inc0 = st.checkbox("Also include station IDs with 0 transactions / no data in the period",
                       value=False, key="rep_low_inc0")

    cols = ["key", "station", "office_id", "division", "sub_division", "total"]
    df = agg[cols].copy()
    if inc0 and len(missing):
        miss = missing[["key", "station", "office_id", "division", "sub_division"]].assign(total=0)
        df = pd.concat([df, miss], ignore_index=True)
    df["total"] = pd.to_numeric(df["total"], errors="coerce").fillna(0).astype(int)
    if not inc0:
        df = df[df["total"] > 0]
    df["sub_division"] = df["sub_division"].fillna("Not mapped").replace("", "Not mapped")
    mach = machine_address_map(tuple(ids))
    df["Machine Address"] = df["key"].map(lambda k: mach.get(k, ""))
    df = df.rename(columns={"station": "Station ID", "office_id": "Office ID", "division": "Division",
                            "sub_division": "Sub Division", "total": "Transactions"})
    show_cols = ["Division", "Sub Division", "Station ID", "Office ID", "Machine Address", "Transactions"]
    df = df.sort_values(["Division", "Sub Division", "Transactions", "Station ID"])[show_cols]

    t1, t2 = st.tabs(["Less than 10", "10 to 20"])
    for tab, sub, name, key in ((t1, df[df["Transactions"] < 10], "less_than_10", "lt10"),
                                (t2, df[(df["Transactions"] >= 10) & (df["Transactions"] <= 20)],
                                 "10_to_20", "b1020")):
        with tab:
            st.caption(f"{len(sub):,} station ID(s).")
            if sub.empty:
                st.info("No station IDs in this band for the selected period.")
                continue
            st.dataframe(sub, hide_index=True, use_container_width=True)
            c1, c2 = st.columns(2)
            c1.download_button("Download CSV", sub.to_csv(index=False).encode("utf-8-sig"),
                               f"stations_txn_{name}.csv", "text/csv", key=f"rep_{key}_csv")
            with c2:
                excel_download(sub, name[:31], f"stations_txn_{name}.xlsx", "Download Excel",
                               bold_last_row=False)


# ---------------------------------------------------------------- admin: circle weekly report
# BEGIN circle_split
CIRCLE_COMPONENTS = ["enr", "upd", "demo"]  # Enrolment, Updation (MBU + Non-MBU biometric), Demographic


def _station_match_keys(sid):
    """Normalised spellings of a typed Station ID that may equal a station key / name / office id."""
    s = _clean_station_id(sid)
    if not s:
        return set()
    out = {parsers.norm(s)}
    try:
        out.add(norm_key(s))
    except Exception:
        pass
    return {x for x in out if x}


def compute_circle_split(agg_full, camps, dated, day_agg):
    """Split the period's transactions into Centres and Camps, per Division.

    agg_full : the Report page's station aggregate for the whole selected period (the 'main total').
    camps    : list of dicts (source, id, start, end, division, location, station_id, conducted).
    dated    : {date: [upload ids]} of the selected period.
    day_agg  : callable(date) -> station aggregate of that single day.

    Camp transactions = what the camp's Station ID recorded in the DAILY data on the camp date(s).
    Each (station, date) is counted once. Centres = main total - camps, so Centres + Camps always
    equals the main total, Division by Division.
    Returns (report, check, detail) DataFrames.
    """
    a = agg_full.copy()
    for c in ("enr", "mbu", "demo", "nonmbu", "total"):
        a[c] = pd.to_numeric(a[c], errors="coerce").fillna(0)
    # Updation = everything that is neither Enrolment nor Demographic, so the three columns always add up
    # to the Report's Total (even if a station has a category outside MBU / Non-MBU).
    a["upd"] = a["total"] - a["enr"] - a["demo"]
    key_div = a.groupby("key")["division"].first().to_dict()
    overall = a.groupby("division")[CIRCLE_COMPONENTS].sum()
    canon = {parsers.norm(d): d for d in overall.index}

    lo, hi = (min(dated), max(dated)) if dated else (None, None)
    day_cache, used = {}, set()
    camp_tx, camp_cnt, detail = {}, {}, []

    def prepared(d):
        if d not in day_cache:
            x = day_agg(d).copy()
            for c in ("enr", "mbu", "demo", "nonmbu", "total"):
                x[c] = pd.to_numeric(x[c], errors="coerce").fillna(0)
            x["_k"] = x["key"].astype(str).map(parsers.norm)
            x["_s"] = x["station"].fillna("").astype(str).map(parsers.norm) if "station" in x else ""
            x["_o"] = x["office_id"].fillna("").astype(str).map(parsers.norm) if "office_id" in x else ""
            day_cache[d] = x
        return day_cache[d]

    for c in camps:
        if lo is None or not (c["start"] <= hi and c["end"] >= lo):
            continue  # camp outside the selected period
        row = {"Source": c["source"], "Division (camp entry)": c["division"], "Camp Location": c["location"],
               "Camp Date": _camp_date_text(c["start"].isoformat(), c["end"].isoformat() if c["end"] != c["start"] else None),
               "Station ID": c["station_id"], "Matched Station": "", "Enrolment": 0, "Updation": 0,
               "Demographic": 0, "Total": 0}
        div = canon.get(parsers.norm(c["division"]), c["division"])
        if not c["conducted"]:
            row["Status"] = "Not counted (no entry yet / 0 transactions)"
            detail.append(row)
            continue
        status, e = None, [0, 0, 0]
        if not c["station_id"]:
            status = "No Station ID - transactions not available"
        else:
            keys = _station_match_keys(c["station_id"])
            days = [d for d in sorted(dated) if c["start"] <= d <= c["end"]]
            seen_match, dup, names = False, False, []
            for d in days:
                x = prepared(d)
                hit = x[x["_k"].isin(keys) | x["_s"].isin(keys) | x["_o"].isin(keys)]
                for _, h in hit.iterrows():
                    seen_match = True
                    uk = (str(h["key"]), d)
                    if uk in used:
                        dup = True
                        continue
                    used.add(uk)
                    names.append(str(h.get("station") or h["key"]))
                    e[0] += h["enr"]; e[1] += h["total"] - h["enr"] - h["demo"]; e[2] += h["demo"]
                    div = canon.get(parsers.norm(key_div.get(h["key"], h.get("division", div))), key_div.get(h["key"], div))
            if not days:
                status = "No daily upload on the camp date(s)"
            elif not seen_match:
                status = "Station ID not found in daily data on camp date(s)"
            elif sum(e) == 0 and dup:
                status = "Already counted in another camp (same station and date)"
            else:
                status = "Matched" + (" (some days already counted elsewhere)" if dup else "")
            row["Matched Station"] = ", ".join(sorted(set(names)))
        e = [int(round(v)) for v in e]
        row.update({"Enrolment": e[0], "Updation": e[1], "Demographic": e[2], "Total": sum(e), "Status": status})
        t = camp_tx.setdefault(div, [0, 0, 0])
        for i in range(3):
            t[i] += e[i]
        camp_cnt[div] = camp_cnt.get(div, 0) + 1
        row["Division (counted under)"] = div
        detail.append(row)

    divs = sorted(set(overall.index) | set(camp_tx) | set(camp_cnt))
    ov = overall.reindex(divs).fillna(0).round().astype(int)
    ck = pd.DataFrame([camp_tx.get(d, [0, 0, 0]) for d in divs], index=divs, columns=CIRCLE_COMPONENTS).astype(int)
    ce = ov - ck
    report = pd.DataFrame({
        "Division": divs,
        "C_enr": ce["enr"].values, "C_upd": ce["upd"].values, "C_demo": ce["demo"].values,
        "Camps": [camp_cnt.get(d, 0) for d in divs],
        "K_enr": ck["enr"].values, "K_upd": ck["upd"].values, "K_demo": ck["demo"].values})
    check = pd.DataFrame({
        "Division": divs, "Main Total": ov.sum(axis=1).values,
        "Centres Total": ce.sum(axis=1).values, "Camps Total": ck.sum(axis=1).values})
    check["Difference"] = check["Main Total"] - check["Centres Total"] - check["Camps Total"]
    detail = pd.DataFrame(detail)
    return report, check, detail
# END circle_split


def _circle_report_frames(report):
    """Display frame (with Total columns and a Grand Total row) from compute_circle_split's report."""
    d = report.copy()
    d["C_tot"] = d["C_enr"] + d["C_upd"] + d["C_demo"]
    d["K_tot"] = d["K_enr"] + d["K_upd"] + d["K_demo"]
    d = d[["Division", "C_enr", "C_upd", "C_demo", "C_tot", "Camps", "K_enr", "K_upd", "K_demo", "K_tot"]]
    grand = pd.DataFrame([["Grand Total"] + [int(d[c].sum()) for c in d.columns[1:]]], columns=d.columns)
    d = pd.concat([d, grand], ignore_index=True)
    d.columns = ["Division", "Centres - Total Enrolment Transactions", "Centres - Total Updation Transactions",
                 "Centres - Total Demographic Update Transactions", "Centres - Total",
                 "No. of Camps Conducted", "Camps - Total Enrolment Transactions",
                 "Camps - Total Updation Transactions", "Camps - Total Demographic Update Transactions",
                 "Camps - Total"]
    return d


def circle_report_excel(report, check, detail, period_text):
    """Workbook in the layout of 'Circle-wise Weekly Aadhaar Transaction and Camp Details'.

    Total columns, the Grand Total row and the reconciliation sheet are live formulas.
    """
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter as L

    wb = Workbook()
    ws = wb.active
    ws.title = "Circle Report"
    f = lambda **k: Font(name="Times New Roman", size=k.pop("size", 12), **k)
    thin = Side(style="thin")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    red = PatternFill("solid", fgColor="BF0000")
    ctr = Alignment(horizontal="center", vertical="center", wrap_text=True)

    ws["A1"] = f"Division-wise Weekly Aadhaar Transaction and Camp Details - Haryana Circle ({period_text})"
    ws.merge_cells("A1:J1")
    ws["A1"].font, ws["A1"].alignment = f(size=15, bold=True), ctr
    ws["A2"] = "Name of Division"
    ws.merge_cells("A2:A3")
    ws["B2"] = "Total Transactions from centres"
    ws.merge_cells("B2:E2")
    ws["F2"] = " No of camps conducted per week"
    ws.merge_cells("F2:F3")
    ws["G2"] = "Total Transactions from camps "
    ws.merge_cells("G2:J2")
    sub = ["Total Enrolment Transactions", "Total Updation Transactions",
           "Total Demographic Update transactions", "Total "]
    for i, t in enumerate(sub):
        ws.cell(3, 2 + i, t)
        ws.cell(3, 7 + i, t)
    for r in (2, 3):
        for c in range(1, 11):
            x = ws.cell(r, c)
            x.font, x.fill, x.alignment, x.border = f(bold=True, color="FFFFFF"), red, ctr, box
    ws.row_dimensions[3].height = 48

    first = 4
    for i, r in enumerate(report.itertuples(index=False)):
        n = first + i
        vals = [r.Division, r.C_enr, r.C_upd, r.C_demo, f"=SUM(B{n}:D{n})", r.Camps,
                r.K_enr, r.K_upd, r.K_demo, f"=SUM(G{n}:I{n})"]
        for c, v in enumerate(vals, 1):
            ws.cell(n, c, v)
    last = first + len(report) - 1
    g = last + 1
    ws.cell(g, 1, "Grand Total")
    for c in range(2, 11):
        ws.cell(g, c, f"=SUM({L(c)}{first}:{L(c)}{last})")
    for n in range(first, g + 1):
        for c in range(1, 11):
            x = ws.cell(n, c)
            bold = n == g or c in (1, 5, 10)
            x.font, x.border = f(bold=bold), box
            x.alignment = Alignment(horizontal="left" if c == 1 else "center", vertical="center")
            if c > 1:
                x.number_format = "#,##0"
    ws.column_dimensions["A"].width = 24
    for c in range(2, 11):
        ws.column_dimensions[L(c)].width = 19
    ws.freeze_panes = "B4"
    ws.cell(g + 2, 1, "Updation = all updates other than demographic; Demographic = demographic updates; Total = sum "
                      "of the three. Camp figures come from the daily data of the Station ID filled for each camp; "
                      "Centres = all other transactions.").font = f(italic=True, size=10)

    rc = wb.create_sheet("Reconciliation")
    heads = ["Division", "Main Total (daily data)", "Centres Total", "Camps Total", "Difference (should be 0)"]
    for c, t in enumerate(heads, 1):
        x = rc.cell(1, c, t)
        x.font, x.fill, x.alignment, x.border = f(bold=True, color="FFFFFF"), red, ctr, box
    for i, r in enumerate(check.itertuples(index=False)):
        n = 2 + i
        src_row = first + i
        rc.cell(n, 1, r[0])
        rc.cell(n, 2, int(r[1])).font = f(color="0000FF")  # input: total taken from the Report page data
        rc.cell(n, 3, f"='Circle Report'!E{src_row}")
        rc.cell(n, 4, f"='Circle Report'!J{src_row}")
        rc.cell(n, 5, f"=B{n}-C{n}-D{n}")
    rl = 1 + len(check)
    t = rl + 1
    rc.cell(t, 1, "Grand Total")
    for c in range(2, 6):
        rc.cell(t, c, f"=SUM({L(c)}2:{L(c)}{rl})")
    for n in range(2, t + 1):
        for c in range(1, 6):
            x = rc.cell(n, c)
            x.border = box
            if not (c == 2 and n < t):
                x.font = f(bold=n == t)
            if c > 1:
                x.number_format = "#,##0"
    rc.column_dimensions["A"].width = 24
    for c in range(2, 6):
        rc.column_dimensions[L(c)].width = 24

    dt = wb.create_sheet("Camp Details")
    cols = list(detail.columns) if len(detail) else ["Source", "Camp Location", "Camp Date", "Station ID", "Status"]
    for c, name in enumerate(cols, 1):
        x = dt.cell(1, c, name)
        x.font, x.fill, x.alignment, x.border = f(bold=True, color="FFFFFF"), red, ctr, box
        dt.column_dimensions[L(c)].width = max(14, min(45, len(name) + 6))
    for i, r in enumerate(detail.itertuples(index=False) if len(detail) else [], 2):
        for c, v in enumerate(r, 1):
            x = dt.cell(i, c, v)
            x.font, x.border = f(), box
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def circle_weekly_report_admin(agg_full, ids):
    """ADMIN ONLY. Division-wise report in the 'Circle-wise Weekly Aadhaar Transaction and Camp Details'
    layout, with Centres and Camps shown separately; together they add up to the Report page's total."""
    if not is_admin():  # defence in depth: never render for anyone else
        return
    st.subheader("Weekly Aadhaar Transaction and Camp Details (Admin only)")
    st.caption("Same layout as the circle-wise weekly sheet, one row per Division. 'Camps' = what the Station ID "
               "filled in each camp (Camps and MBU Camps) recorded in the daily transaction data on the camp "
               "date(s); 'Centres' = every other transaction. Centres + Camps = the total of the Report above.")
    marks = ",".join("?" * len(ids))
    dated, undated = {}, 0
    for r in run(f"SELECT id, label FROM uploads WHERE id IN ({marks})", tuple(ids), many=True):
        d = parse_label_date(r["label"])
        if d is None:
            undated += 1
        else:
            dated.setdefault(d, []).append(r["id"])
    if undated:
        st.warning(f"{undated} selected upload(s) have a label that is not a date, so camp dates cannot be matched "
                   "to them. Their transactions are counted under Centres. Select uploads labelled with dates.")

    camps = []
    if table_exists("camps"):
        for r in read_sql("SELECT id, camp_date, division, location, station_id FROM camps").itertuples():
            d = pd.to_datetime(r.camp_date, format="%d-%m-%Y", errors="coerce")
            if pd.notna(d):
                camps.append({"source": "Camp", "id": r.id, "start": d.date(), "end": d.date(),
                              "division": r.division or "", "location": r.location or "",
                              "station_id": _clean_station_id(r.station_id), "conducted": True})
    if table_exists("mbu_camps"):
        for r in read_sql("SELECT id, camp_date, camp_end_date, division, location, station_id, transactions"
                          " FROM mbu_camps").itertuples():
            s = pd.to_datetime(r.camp_date, format="%Y-%m-%d", errors="coerce")
            if pd.isna(s):
                continue
            e = pd.to_datetime(r.camp_end_date, format="%Y-%m-%d", errors="coerce") if r.camp_end_date else pd.NaT
            txn = pd.to_numeric(r.transactions, errors="coerce")
            camps.append({"source": "MBU Camp", "id": r.id, "start": s.date(), "end": (e if pd.notna(e) else s).date(),
                          "division": r.division or "", "location": r.location or "",
                          "station_id": _clean_station_id(r.station_id),
                          "conducted": bool(pd.notna(txn) and txn > 0)})

    def day_agg(d):
        return build_period_adj(tuple(dated[d]))[0]

    report, check, detail = compute_circle_split(agg_full, camps, dated, day_agg)
    out = _circle_report_frames(report)
    st.dataframe(out, hide_index=True, use_container_width=True)

    grand_main = int(pd.to_numeric(agg_full["total"], errors="coerce").fillna(0).sum())
    grand_split = int(out.iloc[-1]["Centres - Total"] + out.iloc[-1]["Camps - Total"])
    if grand_main == grand_split and (check["Difference"] == 0).all():
        st.success(f"Check OK: Centres + Camps = {grand_split:,} = total transactions of the Report above.")
    else:
        st.error(f"Check failed: Centres + Camps = {grand_split:,} but the Report total is {grand_main:,}. "
                 "See the Difference column below.")
    with st.expander("Reconciliation - Main total vs Centres + Camps (Division-wise)"):
        gt = pd.DataFrame([["Grand Total"] + [int(check[c].sum()) for c in check.columns[1:]]], columns=check.columns)
        st.dataframe(pd.concat([check, gt], ignore_index=True), hide_index=True, use_container_width=True)

    if len(detail):
        bad = detail[~detail["Status"].str.startswith("Matched")]
        label = f"Camp-wise details ({len(detail)} camp(s) in period"
        label += f", {len(bad)} need attention)" if len(bad) else ")"
        with st.expander(label, expanded=bool(len(bad))):
            st.caption("Camps whose Station ID is missing or not found in the daily data show 0 transactions. "
                       "Correct the Station ID in the Camps tab and this report updates.")
            st.dataframe(detail, hide_index=True, use_container_width=True)
    else:
        st.info("No camps fall in the selected period.")

    dates = sorted(dated)
    period_text = (dates[0].strftime("%d-%m-%Y") + (" to " + dates[-1].strftime("%d-%m-%Y")
                   if len(dates) > 1 else "")) if dates else "selected uploads"
    a, b = st.columns(2)
    a.download_button("Download Weekly Report Excel", circle_report_excel(report, check, detail, period_text),
                      "haryana_weekly_transaction_and_camp_report.xlsx",
                      "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", key="dl_circle_xlsx")
    b.download_button("Download Weekly Report CSV", out.to_csv(index=False).encode("utf-8-sig"),
                      "haryana_weekly_transaction_and_camp_report.csv", "text/csv", key="dl_circle_csv")


def camp_entry_form():
    st.subheader("Add camp entry")
    all_divisions = get_divisions()
    if not all_divisions:
        st.info("The master sheet has not been uploaded yet. The admin must upload the master sheet "
                "before camp entries can be added.")
        return

    if is_admin():
        divisions = all_divisions
    else:
        # Non-admins may only file camps for the division their login is linked
        # to. Narrowing the list is convenience only; the save path re-checks.
        my_div = user_division()
        if not my_div:
            st.warning("Your login is not linked to any Division, so you cannot add camp entries. "
                       "Please contact the admin.")
            return
        divisions = [d for d in all_divisions if parsers.norm(d) == parsers.norm(my_div)]
        if not divisions:
            st.warning(f"Your Division ('{my_div}') was not found in the master sheet. "
                       "Please contact the admin.")
            return

    c1, c2, c3 = st.columns(3)
    dv = c1.selectbox("Division", divisions, key="camp_dv",
                      disabled=len(divisions) == 1 and not is_admin())
    subs = get_subdivisions(dv)
    sd = c2.selectbox("Sub Division", subs if subs else ["(none found in master)"], key="camp_sd")
    dt = c3.date_input("Camp date", value=datetime.now().date(), format="DD-MM-YYYY", key="camp_dt")
    c4, c5, c6 = st.columns([2, 1, 1])
    loc = c4.text_input("Camp location", key="camp_loc")
    sid = c5.text_input("Station ID", key="camp_sid", max_chars=40,
                        help="Station ID of the machine used at the camp. Its transactions are taken from the "
                             "daily transaction data for the camp date.")
    txn = c6.number_input("Number of transactions", min_value=0, step=1, key="camp_txn")
    remarks = st.text_input("Remarks (optional)", key="camp_remarks")
    if st.button("Save camp entry"):
        # Server-side guard: the selectbox is not the authority. A non-admin may
        # only save for the Division linked to their own login, whatever the
        # widget state or a crafted request says.
        if not is_admin() and parsers.norm(dv) != parsers.norm(user_division() or ""):
            st.error("You can only add camp entries for your own Division.")
        elif not loc.strip():
            st.warning("Please enter the camp location.")
        elif not _clean_station_id(sid):
            st.warning("Please enter the Station ID used at the camp (mandatory).")
        elif not subs or sd not in subs:
            st.warning("No valid Sub Division was found in the master sheet for this division.")
        else:
            save_camp(dt.strftime("%d-%m-%Y"), dv, sd, loc.strip(), int(txn), remarks.strip(),
                      st.session_state["user"]["username"], station_id=sid)
            flash(f"Camp entry saved: {loc.strip()} ({dt.strftime('%d-%m-%Y')}).")


def excel_download(df, sheet_name, filename, label, bold_last_row=True):
    """Build a formatted .xlsx (auto column width, bold header + optional bold last row)
    and render a Streamlit download button for it."""
    buf = BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as w:
        df.to_excel(w, index=False, sheet_name=sheet_name)
        ws = w.sheets[sheet_name]
        for i, c in enumerate(df.columns, 1):
            # An empty table (a filter that matches nothing) has no longest value: max() is NaN.
            longest = df[c].astype(str).str.len().max()
            longest = 0 if pd.isna(longest) else int(longest)
            ws.column_dimensions[_excel_helpers()[1](i)].width = max(len(c), longest) + 3
        rows = ws[1] + ws[ws.max_row] if bold_last_row else ws[1]
        for cell in rows:
            cell.font = _excel_helpers()[0](bold=True)
    st.download_button(label, buf.getvalue(), filename,
                       "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@st.cache_data(ttl=30, max_entries=1, show_spinner=False)
def _backup_status_cached():
    return kv_sync.get_status()


def _age_text(seconds):
    if seconds is None:
        return "unknown"
    if seconds < 60:
        return f"{seconds} second(s) ago"
    if seconds < 3600:
        return f"{seconds // 60} minute(s) ago"
    if seconds < 86400:
        return f"{seconds // 3600} hour(s) ago"
    return f"{seconds // 86400} day(s) ago"


def _since_text(iso_ts):
    return f" since {iso_ts}" if iso_ts else ""


def _rollback_controls(gens):
    """Restore the live database from an earlier stored generation.

    This overwrites the database the app is currently serving, so it is behind a
    typed confirmation rather than a single click. The current file is kept as
    `aadhaar.db.pre-rollback` before anything is replaced, so a rollback taken in
    error is itself recoverable.
    """
    st.divider()
    st.markdown("**Roll back to an earlier snapshot**")
    st.caption("Replaces the database this instance is serving with an older stored "
               "snapshot. Everything uploaded since that snapshot will be gone from "
               "this instance. The current file is kept as `aadhaar.db.pre-rollback`, "
               "and the upload that caused the problem is usually re-uploadable.")
    older = [g for g in gens if not g.get("isLatest")]
    if not older:
        st.info("There is only one snapshot, so there is nothing to roll back to.")
        return
    options = {f"{g['generation']}  ({_age_text(g['ageSeconds'])})": g["generation"] for g in older}
    choice = st.selectbox("Snapshot to restore", list(options), key="bk_rollback_pick")
    typed = st.text_input("Type RESTORE to enable the button", key="bk_rollback_confirm")
    if st.button("Restore this snapshot", key="bk_rollback_now",
                 disabled=typed.strip().upper() != "RESTORE"):
        gen = options[choice]
        with st.spinner(f"Restoring {gen}..."):
            result = kv_sync.restore_generation(gen)
        if result.get("restored"):
            audit("backup.rollback", f"generation {gen} ({result['bytes']:,} bytes)")
            clear_report_cache()
            _init_db_cached.clear()  # a restored snapshot may predate the current schema
            st.success(f"Restored {result['bytes']:,} bytes from generation {gen}.")
            st.rerun()
        else:
            st.error(f"Rollback failed: {result.get('reason')}")


@st.fragment
def backup_tab():
    """Admin view of whether the off-site backup is actually working.

    This exists because the old bridge failed silently: every restore and every
    push returned 404, the only trace was one line in the boot log, and the app
    looked perfectly healthy while holding no backups at all.
    """
    if not is_admin():  # server-side guard
        st.error("Only the admin can view backup status.")
        return

    c1, c2 = st.columns([3, 1])
    if c2.button("Refresh", key="bk_refresh", use_container_width=True):
        _backup_status_cached.clear()

    s = _backup_status_cached()
    if not s["enabled"]:
        st.info("The backup bridge is not configured on this host, so `aadhaar.db` is only "
                "as durable as the disk it sits on. This is expected in local development. "
                "On Render the database lives on an ephemeral filesystem and is destroyed on "
                "every deploy, so AADHAR_SYNC_URL and AADHAR_SYNC_TOKEN must both be set.")
        return

    healthy = s["healthy"]
    if healthy is True:
        st.success("Backups are working.")
    else:
        st.error("Backups are NOT working. The database on this host is not backed up anywhere.")

    if not s["reachable"]:
        st.error(f"The bridge could not be reached: {s['bridge_error']}")

    m = st.columns(4)
    m[0].metric("Newest snapshot", _age_text(s["newest_snapshot_age_seconds"]))
    m[1].metric("Last push from this instance", _age_text(s["last_backup_age_seconds"]))
    m[2].metric("Snapshot size", f"{s['db_bytes'] / 1024 / 1024:.2f} MB" if s["db_bytes"] else "unknown")
    m[3].metric("Consecutive failures", s["consecutive_failures"])

    b = s.get("bridge") or {}
    if b:
        st.caption(f"Bridge: `{s['url']}` | snapshot age {_age_text(b.get('ageSeconds'))} | "
                   f"pushes today {b.get('pushesToday')}/{b.get('dailyPushBudget')} "
                   f"({b.get('pushesLeft')} left) | {b.get('trackedGenerations')} generation(s) kept, "
                   f"oldest trimmed past {b.get('retain')}")
    checkpoint = s.get("checkpoint_minutes") or 0
    checkpoint_text = (f" A fresh checkpoint is uploaded at least every {checkpoint} minute(s) "
                       "even when nothing changed." if checkpoint else "")
    st.caption(f"Automatic push every {s['interval_minutes']} minute(s), and never sooner than "
               f"{s['min_interval_minutes']} minute(s) after the last one. Writes that land inside that "
               f"window are pushed by the final push on shutdown.{checkpoint_text}")

    if s["last_error"]:
        st.error(f"Last error: {s['last_error']}")
    if s["skipped_budget"]:
        st.warning("The bridge's daily push budget is exhausted, so pushes are paused until it resets. "
                   "Restores still work. Raise DAILY_PUSH_BUDGET on the Worker, or lower "
                   "AADHAR_SYNC_INTERVAL_MS so fewer pushes are needed.")
    if s["skipped_size"]:
        st.warning(f"The database is larger than AADHAR_SYNC_MAX_BYTES ({s['max_bytes']} bytes), so it is "
                   "not being uploaded. Attach a persistent disk and stop using the bridge.")
    if s["skipped_min_interval"]:
        st.info("The most recent push was held back by the minimum interval, not lost. It goes out on the "
                "next scheduled push or on shutdown.")
    if s.get("skipped_unchanged"):
        st.caption(f"{s['skipped_unchanged']} check(s) skipped the upload because the database was unchanged. "
                   f"Last local check: {_age_text(s.get('last_checked_age_seconds'))}.")
    if s["pending_changes"]:
        st.info(f"Changes are waiting to be pushed{_since_text(s['pending_since'])}.")
    if s["restored"] and s["restored_from"]:
        st.caption(f"This instance booted by restoring generation {s['restored_from']} from the bridge.")

    a, b2 = st.columns(2)
    if a.button("Back up now", type="primary", use_container_width=True, key="bk_backup_now"):
        with st.spinner("Pushing a snapshot to the bridge..."):
            result = kv_sync.backup_data(force=True, reason="admin")
        _backup_status_cached.clear()
        if result.get("skipped") == "unchanged":
            st.info("The local database is unchanged, so the bridge already holds this "
                    "snapshot. Nothing was uploaded.")
        elif result.get("backed_up"):
            st.success(f"Pushed {result['bytes']:,} bytes as generation {result.get('generation')}.")
        else:
            st.error(f"Backup failed: {result.get('error') or result.get('reason')}")

    with b2.expander("Kept snapshots", expanded=False):
        gens = kv_sync.generations()
        if gens and "error" in gens[0]:
            st.error(gens[0]["error"])
        elif gens:
            st.dataframe(pd.DataFrame([{
                "Generation": g["generation"],
                "Pushed": g["at"],
                "Age": _age_text(g["ageSeconds"]),
                "Latest": "yes" if g["isLatest"] else "",
            } for g in gens]), hide_index=True, use_container_width=True)
            _rollback_controls(gens)
        else:
            st.info("The bridge holds no snapshots yet.")

    st.caption("The same figures are available from a shell: `python kv_sync.py status` "
               "(or `generations`).")


# ---------------------------------------------------------------- MBU camps
# A monthly plan sheet (Division, Camp Location, Camp Date) is uploaded by the admin.
# Those three columns are fixed: nobody can edit them afterwards. The sheet may also carry a
# "Station ID" column, left blank: it is NOT read from the sheet. Division users (and the
# admin) fill "Station ID", "Number of Transactions" and "Remarks" per camp, and Station ID
# is mandatory - an entry is not saved without it.
#
# Designed for a sheet that arrives roughly every month:
#   * each upload is a batch; new camps are ADDED, existing ones are never overwritten,
#     so re-uploading a sheet (or a corrected one) cannot wipe entries already made;
#   * a camp is identified by (date, division, location), enforced by a UNIQUE key;
#   * the screen is filtered by month (latest month first) so old months stay out of the way;
#   * the admin can delete a wrong row or a whole batch.
def _nk(s):
    return re.sub(r"[^a-z0-9]+", "", str(s).lower())


_MBU_HEADERS = {
    "division": ("division", "divison", "divisionname", "divisonname"),
    "district": ("district", "districtname", "distt", "dist"),
    "location": ("location", "camplocation", "camplocationname", "campplace", "venue", "place"),
    "date": ("date", "campdate", "dateofcamp"),
}
_MBU_TXN, _MBU_REM, _MBU_SID = "Number of Transactions", "Remarks", "Station ID"
# The only remarks allowed when a camp reports 0 transactions.
_ZERO_REASONS = ["Denied By School Authorities", "Shortage of User", "User on leave"]


def _mbu_remark_problem(txn, remark):
    """Why (transactions, remark) is not allowed, or None. 0 transactions needs one of the
    fixed reasons; those reasons are not allowed on any other row."""
    if txn == 0 and remark not in _ZERO_REASONS:
        return "has 0 transactions, so Remarks must be one of: " + ", ".join(_ZERO_REASONS)
    if txn != 0 and remark in _ZERO_REASONS:
        return "has a zero-transaction reason, but its Number of Transactions is not 0"
    return None


def _clean_station_id(v):
    """Station ID as typed, trimmed, inner whitespace collapsed; '' when blank."""
    if v is None or pd.isna(v):
        return ""
    return re.sub(r"\s+", " ", str(v)).strip()


def _mbu_entry_problem(txn, remark, sid, required=True):
    """Why an entry cannot be saved, or None.

    A row left completely blank is a cleared entry and is allowed. Any other row needs
    Number of Transactions plus the remark rule for 0 transactions, and a Station ID when
    `required` - which is only the case for camps added by a sheet uploaded after the
    Station ID rule was introduced. Camps that were already in the database stay optional.
    """
    if txn is None and not remark and not sid:
        return None
    if required and not sid:
        return "needs a Station ID (mandatory)"
    if txn is None:
        return "needs Number of Transactions"
    return _mbu_remark_problem(txn, remark)


def _mbu_col_map(values):
    found = {}
    for idx, c in enumerate(values):
        k = _nk(c)
        for field, names in _MBU_HEADERS.items():
            if k in names and field not in found:
                found[field] = idx
    return found


def _parse_camp_date(v):
    if v is None or pd.isna(v) or str(v).strip() == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if isinstance(v, (int, float)) and not isinstance(v, bool) and 20000 < float(v) < 80000:
        return (datetime(1899, 12, 30) + timedelta(days=float(v))).date()
    d = pd.to_datetime(str(v).strip(), dayfirst=True, errors="coerce")
    return None if pd.isna(d) else d.date()


_DATE_TOKEN = re.compile(r"\d{1,2}[./-]\d{1,2}[./-]\d{2,4}")
_RANGE_SPLIT = re.compile(r"\s+(?:to|till|upto|up to|se)\s+|\s*[\u2013\u2014~]\s*|\s+-\s+", re.I)


def _parse_camp_range(v):
    """Camp Date cell -> (start, end, error). `end` is None for a one-day camp.

    Accepts a single date, or a range such as '15-11-2026 to 17-11-2026',
    '15/11/2026 - 17/11/2026', '15 to 17-11-2026' (month and year taken from the end date).
    `start` is None when the cell cannot be read.
    """
    if not isinstance(v, str):
        d = _parse_camp_date(v)
        return d, None, None
    s = v.strip()
    if not s:
        return None, None, None
    toks = _DATE_TOKEN.findall(s)
    if len(toks) == 2:
        parts = toks
    else:
        d = _parse_camp_date(s)
        if d:
            return d, None, None
        parts = [x for x in _RANGE_SPLIT.split(s) if x and x.strip()]
        if len(parts) != 2:
            return None, None, None
    a, b = (x.strip() for x in parts)
    end = _parse_camp_date(b)
    if end is None:
        return None, None, None
    if re.fullmatch(r"\d{1,2}", a):
        try:
            start = end.replace(day=int(a))
        except ValueError:
            return None, None, None
    else:
        start = _parse_camp_date(a)
    if start is None:
        return None, None, None
    if end < start:
        return None, None, "has an end date earlier than the start date."
    if end == start:
        return start, None, None
    return start, end, None


def _camp_date_text(start, end):
    """'dd-mm-yyyy' for a one-day camp, 'dd-mm-yyyy to dd-mm-yyyy' for a range."""
    def fmt(x):
        try:
            return datetime.strptime(str(x)[:10], "%Y-%m-%d").strftime("%d-%m-%Y")
        except ValueError:
            return str(x)
    if end is None or str(end).strip() in ("", "None", "nan"):
        return fmt(start)
    return f"{fmt(start)} to {fmt(end)}"


def parse_mbu_sheet(f, master_divisions):
    """Read an uploaded MBU camp sheet. Returns (rows, problems, dup_in_file).

    The header row is searched in the first 15 rows, so a title line above the
    table does not matter. Every problem row is listed; the caller refuses the
    whole file if there is any, so nothing is silently dropped.
    """
    if f.name.lower().endswith(".csv"):
        raw = pd.read_csv(f, header=None, dtype=object, encoding_errors="replace")
    else:
        raw = pd.read_excel(f, header=None, dtype=object)
    head, cmap = None, {}
    for i in range(min(15, len(raw))):
        cm = _mbu_col_map(raw.iloc[i].tolist())
        if all(k in cm for k in ("division", "location", "date")):  # District is optional
            head, cmap = i, cm
            break
    if head is None:
        raise ValueError("Header row not found. The sheet must have these columns: "
                         "Division, District, Camp Location, Camp Date.")
    canon = {parsers.norm(d): d for d in master_divisions}
    rows, problems, seen, dup = [], [], set(), 0
    for idx in range(head + 1, len(raw)):
        r = raw.iloc[idx].tolist()
        dv_raw, loc_raw, dt_raw = r[cmap["division"]], r[cmap["location"]], r[cmap["date"]]
        if all((x is None or pd.isna(x) or str(x).strip() == "") for x in (dv_raw, loc_raw, dt_raw)):
            continue  # blank line
        n = idx + 1  # row number as Excel shows it
        dist_raw = r[cmap["district"]] if "district" in cmap else ""
        district = "" if dist_raw is None or pd.isna(dist_raw) else re.sub(r"\s+", " ", str(dist_raw)).strip()
        dv_txt = "" if pd.isna(dv_raw) else str(dv_raw).strip()
        loc = "" if pd.isna(loc_raw) else re.sub(r"\s+", " ", str(loc_raw)).strip()
        d, d_end, d_err = _parse_camp_range(dt_raw)
        div = canon.get(parsers.norm(dv_txt))
        if not dv_txt or div is None:
            problems.append(f"Row {n}: Division '{dv_txt}' is not in the master sheet.")
        if not loc:
            problems.append(f"Row {n}: Camp Location is empty.")
        if d is None:
            problems.append(f"Row {n}: Camp Date '{dt_raw}' " + (d_err or "is not a valid date or date range."))
        if not (div and loc and d):
            continue
        # One-day camps keep the old key format, so camps loaded earlier still match on re-upload.
        key = (f"{d.isoformat()}|{_nk(div)}|{_nk(loc)}" if d_end is None
               else f"{d.isoformat()}~{d_end.isoformat()}|{_nk(div)}|{_nk(loc)}")
        if key in seen:
            dup += 1
            continue
        seen.add(key)
        rows.append({"division": div, "district": district, "location": loc, "date": d.isoformat(),
                     "end_date": d_end.isoformat() if d_end else "", "key": key})
    if not rows and not problems:
        problems.append("No camp rows found below the header.")
    return rows, problems, dup


def save_mbu_batch(rows, filename, by):
    """Add the new camps of one uploaded sheet. Returns (added, already_existing)."""
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    con = connect()
    try:
        cur = con.execute("INSERT INTO mbu_camp_batches(filename, uploaded_by, uploaded_at, rows_in_file)"
                          " VALUES (?,?,?,?)", (filename, by, now, len(rows)))
        batch_id, added = cur.lastrowid, 0
        for r in rows:
            c = con.execute(
                "INSERT OR IGNORE INTO mbu_camps(batch_id, camp_date, camp_end_date, division, district, location,"
                " dedupe_key, created_by, created_at, sid_required) VALUES (?,?,?,?,?,?,?,?,?,1)",
                (batch_id, r["date"], r.get("end_date") or None, r["division"], r["district"], r["location"],
                 r["key"], by, now))
            added += c.rowcount
            if c.rowcount == 0 and r["district"]:
                # Camp already exists: only fill a blank district (e.g. camps loaded before
                # the District column existed). Transactions/remarks are never touched.
                con.execute("UPDATE mbu_camps SET district=? WHERE dedupe_key=?"
                            " AND (district IS NULL OR district='')", (r["district"], r["key"]))
        if added == 0:
            con.execute("DELETE FROM mbu_camp_batches WHERE id=?", (batch_id,))  # no empty batch left behind
            con.commit()  # keeps any blank districts that were filled in
        else:
            con.execute("UPDATE mbu_camp_batches SET rows_added=? WHERE id=?", (added, batch_id))
            con.commit()
    finally:
        con.close()
    if added:
        audit("mbu_camp.upload", f"{filename}: {added} new, {len(rows) - added} already existed")
        kv_sync.request_backup()
    return added, len(rows) - added


def update_mbu_entries(changes, by):
    """Save Station ID / Number of Transactions / Remarks. changes = {id: (transactions|None, remarks, station_id)}.

    The division check is repeated here, not left to the editor widget: a
    non-admin can only change rows of the division their login is linked to.
    """
    admin = is_admin()
    mine = parsers.norm(user_division() or "")
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    saved = 0
    con = connect()
    try:
        for cid, (txn, rem, sid) in changes.items():
            row = con.execute("SELECT division, sid_required FROM mbu_camps WHERE id=?", (cid,)).fetchone()
            if row is None or (not admin and parsers.norm(row["division"]) != mine):
                continue
            sid = _clean_station_id(sid)
            if _mbu_entry_problem(txn, rem, sid, bool(row["sid_required"])):  # repeated server-side
                continue
            con.execute("UPDATE mbu_camps SET station_id=?, transactions=?, remarks=?, updated_by=?, updated_at=?"
                        " WHERE id=?", (sid or None, txn, rem, by, now, cid))
            saved += 1
        con.commit()
    finally:
        con.close()
    if saved:
        audit("mbu_camp.entry", f"{saved} camp row(s) updated")
        kv_sync.request_backup()
    return saved


def _iso_to_date(v):
    """'YYYY-MM-DD' (as stored in mbu_camps) -> date, or None when blank/invalid."""
    try:
        return date.fromisoformat(str(v).strip()[:10])
    except (TypeError, ValueError):
        return None


def update_mbu_camp_date(cid, start, end, by):
    """Admin only: change the date (or date range) of one MBU camp. Returns (ok, message).

    The admin check is repeated here, not left to the button that calls it. dedupe_key
    contains the date, so it is rebuilt in the same format the sheet parser uses;
    otherwise re-uploading the sheet would not recognise the camp and would add it again.
    Station ID, transactions and remarks are not touched.
    """
    if not is_admin():  # server-side guard
        return False, "Only the admin can change a camp date."
    if start is None:
        return False, "Camp date is required."
    if end is not None and end == start:
        end = None
    if end is not None and end < start:
        return False, "End date cannot be before the start date."
    con = connect()
    try:
        row = con.execute("SELECT division, location, camp_date, camp_end_date FROM mbu_camps WHERE id=?",
                          (cid,)).fetchone()
        if row is None:
            return False, "Camp row not found."
        d, d_end = start.isoformat(), (end.isoformat() if end else None)
        key = (f"{d}|{_nk(row['division'])}|{_nk(row['location'])}" if d_end is None
               else f"{d}~{d_end}|{_nk(row['division'])}|{_nk(row['location'])}")
        try:
            con.execute("UPDATE mbu_camps SET camp_date=?, camp_end_date=?, dedupe_key=? WHERE id=?",
                        (d, d_end, key, cid))
            con.commit()
        except sqlite3.IntegrityError:
            return False, ("A camp with the same Division, Location and date already exists, "
                           "so this date cannot be used.")
        old = _camp_date_text(row["camp_date"], row["camp_end_date"])
    finally:
        con.close()
    audit("mbu_camp.date_change", f"#{cid} {row['division']} / {row['location']}: {old} -> {_camp_date_text(d, d_end)}")
    kv_sync.request_backup()
    return True, f"Camp date changed from {old} to {_camp_date_text(d, d_end)}."


def _months_touched(start, end):
    """Every 'YYYY-MM' a camp covers: one for a one-day camp, several for a range that crosses a month."""
    try:
        y, m = int(start[:4]), int(start[5:7])
        ey, em = (int(end[:4]), int(end[5:7])) if end else (y, m)
    except (TypeError, ValueError):
        return [str(start)[:7]]
    out = []
    while (y, m) <= (ey, em) and len(out) < 24:
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out or [f"{start[:7]}"]


def _month_label(m):
    if m == "ALL":
        return "All months"
    try:
        return datetime.strptime(m + "-01", "%Y-%m-%d").strftime("%B %Y")
    except ValueError:
        return m


def mbu_upload_panel():
    if not is_admin():  # server-side guard
        return
    with st.expander("Upload MBU camp sheet (admin)"):
        st.caption("Columns: Division, District, Camp Location, Camp Date, and a blank Station ID column (divisions fill it "
                   "while entering figures). Camp Date can be one date or a date range "
                   "(e.g. 15-11-2026 to 17-11-2026). Upload one sheet per month. Camps already "
                   "present (same date + division + location) are left untouched, so entries already made "
                   "are never lost; only new camps are added. Division names must match the master sheet. "
                   "If a date or location was wrong in an earlier upload, delete that row below and upload again.")
        st.download_button("Download sample format (CSV)",
                           "Division,District,Camp Location,Camp Date,Station ID\nSample Division,Sample District,Sample Post Office,15-11-2026,\n"
                           "Sample Division,Sample District,Sample Post Office 2,18-11-2026 to 20-11-2026,\n"
                           .encode("utf-8-sig"), "mbu_camps_sample.csv", "text/csv", key="mbu_sample_dl")
        if not get_divisions():
            st.info("Upload the master sheet first, so division names can be checked.")
            return
        with st.form("mbu_upload_form", clear_on_submit=True):
            f = st.file_uploader("MBU camp sheet", type=["xlsx", "xls", "csv"], key="mbu_uploader")
            if f is not None:
                st.caption(f"Selected file: **{f.name}** ({f.size / 1024:.1f} KB) - ready to save.")
            if st.form_submit_button("Save MBU camp sheet"):
                if not f:
                    st.warning("No file detected. Please choose the file again, wait until its name appears "
                               "above, then click 'Save MBU camp sheet' again.")
                else:
                    try:
                        rows, problems, dup = parse_mbu_sheet(f, get_divisions())
                    except Exception as e:
                        st.error(f"Could not read the file: {e}")
                    else:
                        if problems:
                            st.error(f"{len(problems)} problem(s) found - nothing was saved. Fix the sheet "
                                     "and upload again.")
                            st.code("\n".join(problems[:30]) + (f"\n... and {len(problems) - 30} more"
                                                                if len(problems) > 30 else ""), language=None)
                        else:
                            added, existed = save_mbu_batch(rows, f.name, st.session_state["user"]["username"])
                            msg = f"MBU camp sheet saved: {added} new camp(s) added"
                            if existed:
                                msg += f", {existed} already existed (kept as they are)"
                            if dup:
                                msg += f", {dup} duplicate row(s) inside the file ignored"
                            flash(msg + ".")

    batches = read_sql("SELECT b.id, b.filename, b.uploaded_by, b.uploaded_at, b.rows_added,"
                       " (SELECT COUNT(*) FROM mbu_camps c WHERE c.batch_id=b.id AND c.transactions IS NOT NULL)"
                       " AS entered FROM mbu_camp_batches b ORDER BY b.id DESC")
    if batches.empty:
        return
    with st.expander("Uploaded MBU sheets / delete (admin)"):
        st.dataframe(batches.rename(columns={"id": "ID", "filename": "File", "uploaded_by": "Uploaded by",
                                             "uploaded_at": "Uploaded at", "rows_added": "Camps added",
                                             "entered": "Entries made so far"}),
                     hide_index=True, use_container_width=True)
        opts = {f"#{r.id}: {r.filename} ({r.uploaded_at})": r.id for r in batches.itertuples()}
        pick = st.selectbox("Sheet to delete", list(opts), key="mbu_del_batch_pick")
        bid = opts[pick]
        n_entered = int(batches.loc[batches["id"] == bid, "entered"].iloc[0])
        st.warning(f"This removes all camps added by that sheet, including {n_entered} entr"
                   f"{'y' if n_entered == 1 else 'ies'} already made on them.")
        ok = st.checkbox("I confirm: delete this sheet and its camps", key=f"mbu_del_batch_ok_{bid}")
        if st.button("Delete sheet", disabled=not ok, key="mbu_del_batch_btn"):
            run("DELETE FROM mbu_camps WHERE batch_id=?", (bid,))
            run("DELETE FROM mbu_camp_batches WHERE id=?", (bid,))
            audit("mbu_camp.delete_batch", f"sheet #{bid} ({n_entered} entries)")
            kv_sync.request_backup()
            flash("MBU camp sheet deleted.")


def mbu_camps_section():
    mbu_upload_panel()
    df = read_sql("SELECT id, camp_date, camp_end_date, division, district, location, station_id, sid_required,"
                  " transactions, remarks, updated_by, updated_at"
                  " FROM mbu_camps ORDER BY camp_date, division, location")
    if df.empty:
        st.info("No MBU camp sheet has been uploaded yet." + (" Please contact the admin." if not is_admin() else ""))
        return
    df["transactions"] = pd.to_numeric(df["transactions"], errors="coerce")  # all-NULL column arrives as object
    df["district"] = df["district"].fillna("")
    df["station_id"] = df["station_id"].map(_clean_station_id)
    df["sid_required"] = pd.to_numeric(df["sid_required"], errors="coerce").fillna(0).astype(int)
    df["camp_end_date"] = df["camp_end_date"].fillna("")
    df["_camp_text"] = [_camp_date_text(a, b) for a, b in zip(df["camp_date"], df["camp_end_date"])]
    # A range that crosses a month boundary is listed under every month it touches.
    df["_months"] = [_months_touched(a, b or None) for a, b in zip(df["camp_date"], df["camp_end_date"])]
    months = sorted({x for ms in df["_months"] for x in ms}, reverse=True)  # latest month first = the default view

    f1, f2, f3 = st.columns(3)
    # Default = the current calendar month (e.g. October 2026 while it is October 2026);
    # if that month has no camps, the nearest earlier month, else the latest one. Every
    # other month stays selectable.
    _cur = date.today().strftime("%Y-%m")
    _default_month = _cur if _cur in months else next((x for x in months if x <= _cur), months[0])
    month_opts = months + ["ALL"]
    month = f1.selectbox("Month", month_opts, index=month_opts.index(_default_month),
                         format_func=_month_label, key="mbu_month")
    dv = f2.selectbox("Division", ["All"] + sorted(df["division"].unique()), key="mbu_div")
    status = f3.selectbox("Status", ["All", "Pending (not entered)", "Entered"], key="mbu_status")
    pool = df if month == "ALL" else df[df["_months"].map(lambda ms: month in ms)]
    if dv != "All":
        pool = pool[pool["division"] == dv]
    if status.startswith("Pending"):
        pool = pool[pool["transactions"].isna()]
    elif status == "Entered":
        pool = pool[pool["transactions"].notna()]

    k = st.columns(4)
    k[0].metric("Camps", f"{len(pool):,}")
    k[1].metric("Entries made", f"{int(pool['transactions'].notna().sum()):,}")
    k[2].metric("Pending", f"{int(pool['transactions'].isna().sum()):,}")
    k[3].metric("Total transactions", f"{int(pool['transactions'].fillna(0).sum()):,}")

    # ---- entry grid: only Station ID, Transactions and Remarks can be changed
    st.subheader("Enter transactions")
    if is_admin():
        editable = pool
    else:
        my_div = user_division()
        if not my_div:
            st.warning("Your login is not linked to any Division, so you cannot enter MBU camp figures. "
                       "Please contact the admin.")
            editable = pool.iloc[0:0]
        else:
            editable = pool[pool["division"].map(parsers.norm) == parsers.norm(my_div)]
            st.caption(f"You can fill only the camps of your own Division ({my_div}). "
                       "Other divisions are visible in the report below.")
    if editable.empty:
        st.info("No camps to fill for the selected filters.")
    else:
        st.caption("Division, District, Camp Location and Camp Date are fixed here (only the admin can change a Camp Date, in the 'Edit camp date' section below). Fill Station ID (mandatory for camps from the newly uploaded sheet), Number of "
                   "Transactions and Remarks, then click Save entries; such a row without a Station ID is not saved. "
                   "If Number of Transactions is 0, choose the reason in Remarks "
                   "(" + ", ".join(_ZERO_REASONS) + "); no other remark is accepted for a 0-transaction camp.")
        g = editable.set_index("id")[["division", "district", "location", "_camp_text", "station_id",
                                      "transactions", "remarks"]].copy()
        g["transactions"] = pd.to_numeric(g["transactions"], errors="coerce").astype("Int64")
        g["remarks"] = g["remarks"].fillna("").astype(str).str.strip()
        # Free-text remarks saved before this rule are kept in the database but shown blank in the
        # dropdown (a dropdown cannot show a value that is not one of its options).
        legacy = {int(i): r for i, r in g["remarks"].items() if r and r not in _ZERO_REASONS}
        g["remarks"] = g["remarks"].where(g["remarks"].isin(_ZERO_REASONS), None).astype(object)
        g.columns = ["Division", "District", "Camp Location", "Camp Date", _MBU_SID, _MBU_TXN, _MBU_REM]
        ver = st.session_state.get("mbu_ver", 0)  # new key after a save, so stale edits are not replayed
        # A data editor outside a form reruns the whole page on every cell edit.
        # The form batches all edits and pays for one rerun when Save is pressed.
        with st.form(f"mbu_entry_form_{ver}_{month}_{dv}_{status}"):
            edited = st.data_editor(
                g, hide_index=True, use_container_width=True, num_rows="fixed",
                disabled=["Division", "District", "Camp Location", "Camp Date"],
                column_config={_MBU_SID: st.column_config.TextColumn(max_chars=40, help="Mandatory for camps from the new sheet onward; older camps may stay blank."),
                               _MBU_TXN: st.column_config.NumberColumn(min_value=0, step=1, format="%d"),
                               _MBU_REM: st.column_config.SelectboxColumn(options=_ZERO_REASONS, required=False)},
                key=f"mbu_grid_{ver}_{month}_{dv}_{status}")
            save_entries = st.form_submit_button("Save entries", type="primary")

        if save_entries:
            sid_req = {int(i): bool(v) for i, v in editable.set_index("id")["sid_required"].items()}
            changes, bad, bad_rem = {}, [], []
            for cid in g.index:
                o_t = None if pd.isna(g.at[cid, _MBU_TXN]) else int(g.at[cid, _MBU_TXN])
                o_raw = g.at[cid, _MBU_REM]
                o_r = "" if o_raw is None or pd.isna(o_raw) else str(o_raw).strip()
                raw_t, raw_r = edited.at[cid, _MBU_TXN], edited.at[cid, _MBU_REM]
                o_s = _clean_station_id(g.at[cid, _MBU_SID])
                n_s = _clean_station_id(edited.at[cid, _MBU_SID])
                n_r = "" if raw_r is None or pd.isna(raw_r) else str(raw_r).strip()
                if raw_t is None or pd.isna(raw_t):
                    n_t = None
                elif float(raw_t) != int(raw_t) or float(raw_t) < 0:
                    bad.append(f"{g.at[cid, 'Camp Location']} ({g.at[cid, 'Camp Date']})")
                    continue
                else:
                    n_t = int(raw_t)
                if (o_t, o_r, o_s) != (n_t, n_r, n_s):
                    if n_r == "" and n_t != 0 and int(cid) in legacy:
                        n_r = legacy[int(cid)]  # an older free-text remark is not wiped by editing the figure
                    why = _mbu_entry_problem(n_t, n_r, n_s, sid_req[int(cid)])
                    if why:
                        bad_rem.append(f"{g.at[cid, 'Camp Location']} ({g.at[cid, 'Camp Date']}) {why}")
                        continue
                    changes[int(cid)] = (n_t, n_r, n_s)
            if bad:
                st.error("Number of Transactions must be a whole number, 0 or more: " + "; ".join(bad))
            if bad_rem:
                st.error("Entries not accepted - fix these rows before saving:\n\n- " + "\n- ".join(bad_rem))
            if not changes:
                st.info("No changes to save.")
            elif not bad and not bad_rem:
                n = update_mbu_entries(changes, st.session_state["user"]["username"])
                st.session_state["mbu_ver"] = ver + 1
                flash(f"{n} MBU camp entr{'y' if n == 1 else 'ies'} saved.")

    # ---- read-only report for everyone
    st.divider()
    st.subheader("MBU camp report")
    show = pool.assign(camp_date=pool["_camp_text"], station_id=pool["station_id"],
                       transactions=pool["transactions"].astype("Int64"),
                       remarks=pool["remarks"].fillna("")
                       )[["division", "district", "location", "camp_date", "station_id", "transactions", "remarks",
                                                                  "updated_by", "updated_at"]]
    show = show.rename(columns={"division": "Division", "district": "District", "location": "Camp Location", "camp_date": "Camp Date",
                                "station_id": _MBU_SID, "transactions": _MBU_TXN, "remarks": _MBU_REM,
                                "updated_by": "Last updated by", "updated_at": "Last updated at"})
    st.dataframe(show, hide_index=True, use_container_width=True)
    d1, d2 = st.columns(2)
    d1.download_button("Download CSV", show.to_csv(index=False).encode("utf-8-sig"),
                       "mbu_camp_report.csv", "text/csv", key="mbu_dl_csv")
    with d2:
        excel_download(show, "MBU Camps", "mbu_camp_report.xlsx", "Download Excel", bold_last_row=False)

    st.subheader("Division-wise MBU camp summary")
    summ = (pool.groupby("division", as_index=False)
            .agg(camps=("id", "size"), entered=("transactions", "count"),
                 transactions=("transactions", "sum")).sort_values("division"))
    summ["pending"] = summ["camps"] - summ["entered"]
    summ = summ[["division", "camps", "entered", "pending", "transactions"]]
    summ.columns = ["Division", "Camps", "Entries made", "Pending", "Total Transactions"]
    for c in summ.columns[1:]:
        summ[c] = summ[c].fillna(0).astype(int)
    grand = pd.DataFrame([["Grand Total"] + [int(summ[c].sum()) for c in summ.columns[1:]]], columns=summ.columns)
    summ_out = pd.concat([summ, grand], ignore_index=True)
    st.dataframe(summ_out, hide_index=True, use_container_width=True)
    e1, e2 = st.columns(2)
    e1.download_button("Download CSV", summ_out.to_csv(index=False).encode("utf-8-sig"),
                       "mbu_camp_division_summary.csv", "text/csv", key="mbu_summ_csv")
    with e2:
        excel_download(summ_out, "MBU Summary", "mbu_camp_division_summary.xlsx", "Download Excel")

    if is_admin() and len(pool):
        opts = {f"{r['_camp_text']} - {r['location']} ({r['division']}) #{r['id']}": r["id"]
                for _, r in pool.iterrows()}
        with st.expander("Edit camp date (admin)"):
            st.caption("Only the date of the camp changes. Station ID, transactions and remarks stay as they are. "
                       "If you later re-upload an old sheet that still has the old date, that camp will be added again.")
            pick_d = st.selectbox("Select camp", list(opts), key="mbu_date_pick")
            cid_d = int(opts[pick_d])
            cur = pool[pool["id"] == cid_d].iloc[0]
            cur_start, cur_end = _iso_to_date(cur["camp_date"]), _iso_to_date(cur["camp_end_date"])
            multi = st.checkbox("Camp runs for more than one day", value=cur_end is not None,
                                key=f"mbu_date_multi_{cid_d}")
            c1, c2 = st.columns(2)
            n_start = c1.date_input("Start date" if multi else "Camp date", value=cur_start,
                                    format="DD-MM-YYYY", key=f"mbu_date_start_{cid_d}")
            n_end = (c2.date_input("End date", value=cur_end or cur_start, format="DD-MM-YYYY",
                                   key=f"mbu_date_end_{cid_d}") if multi else None)
            if st.button("Save camp date", key="mbu_date_btn", type="primary"):
                ok, msg = update_mbu_camp_date(cid_d, n_start, n_end, st.session_state["user"]["username"])
                if ok:
                    flash(msg)
                else:
                    st.error(msg)
        with st.expander("Delete a single MBU camp row (admin)"):
            pick = st.selectbox("Select camp", list(opts), key="mbu_del_row_pick")
            ok = st.checkbox("I confirm: delete this camp row", key=f"mbu_del_row_ok_{opts[pick]}")
            if st.button("Delete this camp", disabled=not ok, key="mbu_del_row_btn"):
                run("DELETE FROM mbu_camps WHERE id=?", (opts[pick],))
                audit("mbu_camp.delete", opts[pick])
                kv_sync.request_backup()
                flash("MBU camp row deleted.")


def consolidated_camp_report():
    """One row per Division combining general camps and MBU camps.

    Shown at the very end of the Camps tab, whichever section is open. The
    period defaults to the current month start through the latest camp date;
    earlier months can be picked manually. MBU camps are placed by their start date.
    """
    st.divider()
    st.subheader("Consolidated Division-wise camp report")

    gen = read_sql("SELECT camp_date, division, sub_division, transactions FROM camps") if table_exists("camps") \
        else pd.DataFrame(columns=["camp_date", "division", "sub_division", "transactions"])
    mbu = read_sql("SELECT camp_date, division, transactions FROM mbu_camps") if table_exists("mbu_camps") \
        else pd.DataFrame(columns=["camp_date", "division", "transactions"])
    gen["_d"] = pd.to_datetime(gen["camp_date"], format="%d-%m-%Y", errors="coerce").dt.date
    gen = relabel_camps(gen, gen["_d"])  # Division as on the camp date
    mbu["_d"] = pd.to_datetime(mbu["camp_date"], format="%Y-%m-%d", errors="coerce").dt.date
    for df in (gen, mbu):
        df["transactions"] = pd.to_numeric(df["transactions"], errors="coerce")
    dates = list(gen["_d"].dropna()) + list(mbu["_d"].dropna())
    if not dates:
        st.info("No camp data yet.")
        return

    lo, hi = min(dates), max(dates)
    default_start = max(lo, date.today().replace(day=1))
    if default_start > hi:
        default_start = max(lo, hi.replace(day=1))
    rng = st.date_input("Date range (from - to)", value=(default_start, hi), min_value=lo, max_value=hi,
                        format="DD-MM-YYYY", key="camp_consol_rng")
    if not (isinstance(rng, tuple) and len(rng) == 2):
        st.info("Select the end date to complete the range.")
        return
    start, end = rng
    gen = gen[gen["_d"].notna() & (gen["_d"] >= start) & (gen["_d"] <= end)]
    mbu = mbu[mbu["_d"].notna() & (mbu["_d"] >= start) & (mbu["_d"] <= end)]

    def _by_div(df, prefix):
        out = df.assign(_k=df["division"].map(parsers.norm)).groupby("_k").agg(
            **{f"{prefix}_name": ("division", "first"), f"{prefix}_n": ("division", "size"),
               f"{prefix}_tx": ("transactions", "sum"), f"{prefix}_done": ("transactions", "count")})
        return out

    g, m = _by_div(gen, "g"), _by_div(mbu, "m")
    c = g.join(m, how="outer")
    if c.empty:
        st.info("No camps fall in this date range.")
        return
    c["Division"] = c["g_name"].fillna(c["m_name"])
    for col in ("g_n", "g_tx", "m_n", "m_tx", "m_done"):
        c[col] = c[col].fillna(0).astype(int)
    out = pd.DataFrame({
        "Division": c["Division"],
        "Camps": c["g_n"], "Camp Transactions": c["g_tx"],
        "MBU Camps": c["m_n"], "MBU Pending": c["m_n"] - c["m_done"], "MBU Transactions": c["m_tx"],
    }).sort_values("Division").reset_index(drop=True)
    grand = pd.DataFrame([["Grand Total"] + [int(out[col].sum()) for col in out.columns[1:]]],
                         columns=out.columns)
    out = pd.concat([out, grand], ignore_index=True)
    st.caption("Camps = general camp entries. MBU Pending = MBU camps with no transactions entered yet.")
    st.dataframe(out, hide_index=True, use_container_width=True)
    e1, e2 = st.columns(2)
    e1.download_button("Download CSV", out.to_csv(index=False).encode("utf-8-sig"),
                       "aadhaar_camp_consolidated_division_report.csv", "text/csv", key="camp_consol_csv")
    with e2:
        excel_download(out, "Consolidated", "aadhaar_camp_consolidated_division_report.xlsx", "Download Excel")


@st.fragment
def camps_tab():
    section = st.radio("Camps", ["Camps", "MBU Camps"], horizontal=True, key="camps_section",
                       label_visibility="collapsed")
    if section == "MBU Camps":
        mbu_camps_section()
    else:
        general_camps_section()
    consolidated_camp_report()


def general_camps_section():
    camp_entry_form()
    st.divider()
    st.subheader("Camp reports")
    if not table_exists("camps") or not run("SELECT 1 FROM camps", one=True):
        st.info("No camp entry has been made yet.")
        return
    camps = read_sql("SELECT * FROM camps ORDER BY id DESC")
    camps["_d"] = pd.to_datetime(camps["camp_date"], format="%d-%m-%Y", errors="coerce")
    camps = relabel_camps(camps, camps["_d"])  # Division / Sub Division as on the camp date

    f1, f2, f3 = st.columns([1, 1, 2])
    dv = f1.selectbox("Division", ["All"] + sorted(camps["division"].unique()), key="camp_rep_dv")
    pool = camps if dv == "All" else camps[camps["division"] == dv]
    valid = pool["_d"].dropna()
    if len(valid):
        lo, hi = valid.min().date(), valid.max().date()
        rng = f2.date_input("Date range", value=(lo, hi), min_value=lo, max_value=hi,
                            format="DD-MM-YYYY", key="camp_rep_rng")
        if isinstance(rng, tuple) and len(rng) == 2:
            start, end = rng
            pool = pool[(pool["_d"].dt.date >= start) & (pool["_d"].dt.date <= end)]
        else:
            st.info("Select the end date to complete the range.")
    q = f3.text_input("Search location / sub division", key="camp_rep_q").strip().lower()
    if q:
        blob = (pool["location"] + " " + pool["sub_division"]).str.lower()
        pool = pool[blob.str.contains(q, regex=False)]

    k1, k2, k3 = st.columns(3)
    k1.metric("Total camps", f"{len(pool):,}")
    k2.metric("Total transactions", f"{int(pool['transactions'].sum()):,}")
    k3.metric("Divisions covered", f"{pool['division'].nunique():,}")

    pool = pool.assign(station_id=pool["station_id"].map(_clean_station_id))
    show = pool[["camp_date", "division", "sub_division", "location", "station_id", "transactions", "remarks",
                "created_by"]].rename(columns={
        "camp_date": "Date", "division": "Division", "sub_division": "Sub Division",
        "location": "Camp Location", "station_id": "Station ID", "transactions": "Transactions",
        "remarks": "Remarks", "created_by": "Entered by"})
    st.dataframe(show, hide_index=True, use_container_width=True)
    d1, d2 = st.columns(2)
    d1.download_button("Download CSV", show.to_csv(index=False).encode("utf-8-sig"),
                       "aadhaar_camp_report.csv", "text/csv", key="camp_dl_csv")
    with d2:
        excel_download(show, "Camps", "aadhaar_camp_report.xlsx", "Download Excel",
                       bold_last_row=False)

    st.divider()
    st.subheader("Division-wise camp summary")
    summ = (pool.groupby(["division", "sub_division"], as_index=False)
            .agg(camps=("id", "size"), transactions=("transactions", "sum"))
            .sort_values(["division", "sub_division"]))
    summ.columns = ["Division", "Sub Division", "No. of Camps", "Total Transactions"]
    grand = pd.DataFrame([["Grand Total", "", summ["No. of Camps"].sum(), summ["Total Transactions"].sum()]],
                         columns=summ.columns)
    summ_out = pd.concat([summ, grand], ignore_index=True)
    st.dataframe(summ_out, hide_index=True, use_container_width=True)
    e1, e2 = st.columns(2)
    e1.download_button("Download CSV", summ_out.to_csv(index=False).encode("utf-8-sig"),
                       "aadhaar_camp_division_summary.csv", "text/csv", key="camp_summ_dl_csv")
    with e2:
        excel_download(summ_out, "Camp Summary", "aadhaar_camp_division_summary.xlsx", "Download Excel")

    if is_admin() and len(pool):
        with st.expander("Set / change Station ID of a camp entry (admin)"):
            st.caption("Camp entries saved before the Station ID field existed have no Station ID, so their "
                       "transactions cannot be picked from the daily data. Fill it here.")
            opts_sid = {f"{r['camp_date']} - {r['location']} ({r['division']}) [{r['station_id'] or 'no Station ID'}] "
                        f"#{r['id']}": r for _, r in pool.iterrows()}
            pick_sid = st.selectbox("Select entry", list(opts_sid), key="camp_sid_pick")
            chosen = opts_sid[pick_sid]
            new_sid = st.text_input("Station ID", value=chosen["station_id"], max_chars=40,
                                    key=f"camp_sid_new_{chosen['id']}")
            if st.button("Save Station ID", key="camp_sid_btn"):
                run("UPDATE camps SET station_id=? WHERE id=?", (_clean_station_id(new_sid) or None, int(chosen["id"])))
                audit("camp.station_id", f"#{chosen['id']} -> {new_sid}")
                kv_sync.request_backup()
                flash("Station ID saved.")
        with st.expander("Delete a camp entry"):
            opts = {f"{r['camp_date']} - {r['location']} ({r['division']}/{r['sub_division']}) #{r['id']}": r["id"]
                    for _, r in pool.iterrows()}
            pick = st.selectbox("Select entry", list(opts), key="camp_del_pick")
            sure_camp = st.checkbox("I confirm: delete this camp entry", key=f"camp_del_ok_{opts[pick]}")
            if st.button("Delete this entry", disabled=not sure_camp):
                run("DELETE FROM camps WHERE id=?", (opts[pick],))
                audit("camp.delete", opts[pick])
                kv_sync.request_backup()
                flash("Camp entry deleted.")


# ---------------------------------------------------------------- main
# Put this before the login/setup screens so the same no-fade policy applies
# while signed out and signed in.
st.markdown(NO_ANIMATION_CSS, unsafe_allow_html=True)
init_db()
if "flash" in st.session_state:
    st.success(st.session_state.pop("flash"))

if not run("SELECT 1 FROM users WHERE role='admin'", one=True):
    setup_screen()
    st.stop()

# Idle timeout. Streamlit reruns the whole script on every interaction, so this
# is a reliable activity signal: an unattended browser stops touching widgets and
# gets logged out. The point is that these are shared logins handed to divisions,
# so a station left open stays usable by whoever walks up to it.
_timed_out = False
if "user" in st.session_state:
    last_seen = st.session_state.get("last_seen")
    if SESSION_TIMEOUT_MINUTES and last_seen and \
            (datetime.now() - last_seen).total_seconds() > SESSION_TIMEOUT_MINUTES * 60:
        st.session_state.clear()
        _timed_out = True

if "user" not in st.session_state:
    if _timed_out:
        st.info(f"You were signed out after {SESSION_TIMEOUT_MINUTES} minutes of inactivity. "
                "Please log in again.")
    login_screen()
    st.stop()
st.session_state["last_seen"] = datetime.now()
if st.session_state["user"].get("must_change"):
    force_change_password_screen()
    st.stop()

PAGES = {"Dashboard": dashboard, "Operator Analysis": operator_analysis_tab, "Report": report_tab,
        "Camps": camps_tab}
if is_admin():
    PAGES["Upload data"] = upload_tab
    PAGES["Manage users"] = users_tab
    PAGES["Backup status"] = backup_tab

page = sidebar(list(PAGES))
st.title(APP_NAME)
PAGES[page]()
