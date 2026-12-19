"""ravixfs - NFL defensive Prime5 league site."""
import hmac
import json
import logging
import os
import random
import secrets
from datetime import date, datetime, timezone
from urllib.parse import parse_qsl, quote, urlencode, urlparse, urlunparse

from fastapi import Body, FastAPI, Form, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import db as _db
from . import gamestate as _gamestate
from . import scoring
from . import sms as _sms
from . import emailer as _emailer
from . import matchup
from . import cpu_picks as _cpu
from . import audit as _audit
from . import bonus as _bonus
from . import recap as _recap
from . import telegram as _telegram
from . import pick_actions as _pick_actions
from . import vs_cpu as _vs_cpu
from . import analytics as _analytics
from . import accuracy as _accuracy
from . import moderation as _moderation
from shared import identity as _identity

ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
# Staging gate: staging.ravixfs.com requires a personal pick link.
# No shared key: a member opens their STAGING pick link once (or pastes it
# on /locked), and the browser stays unlocked. Production never gates.
# Cookie is host-only (no Domain=) so a staging pick token is never sent
# to production, and never accepted there.
STAGING_PICK_COOKIE = "staging_pick"
BASE = os.path.dirname(__file__)

app = FastAPI(title="ravixfs")
app.mount("/static", StaticFiles(directory=os.path.join(BASE, "static")), name="static")
templates = Jinja2Templates(directory=os.path.join(BASE, "templates"))

# Cache-bust the stylesheet: browsers hold onto /static/style.css, so every
# deploy that changes it must change the URL. The file's mtime moves on
# every git pull, and the app restarts on deploy, so this is always fresh.
try:
    _CSS_VERSION = str(int(os.path.getmtime(os.path.join(BASE, "static", "style.css"))))
except OSError:
    _CSS_VERSION = "1"
templates.env.globals["css_version"] = _CSS_VERSION


def _load_releases():
    """Full release history from app/releases.json, newest first.

    To ship a new version: prepend one entry (version, date, title,
    notes). The banner automatically shows the first entry; /releases
    shows the whole history. No other file needs to change.
    """
    try:
        with open(os.path.join(BASE, "releases.json"), encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return [r for r in data
                    if isinstance(r, dict) and r.get("version") and r.get("title")]
    except Exception:
        pass
    return []


RELEASES = _load_releases()
RELEASE = RELEASES[0] if RELEASES else None
templates.env.globals["release"] = RELEASE


def _request_pick_token(request: Request):
    """Pick token identifying this browser, or None.

    Shared session first; staging fallback cookie second. The fallback
    cookie is only honored on staging / localhost — never on production,
    so a staging token can't leak into prod identity even if a cookie
    were somehow sent there. Callers look the token up in the per-game
    DB, so a forged/unknown token simply resolves to no member.
    """
    try:
        sm = _identity.session_member(request)
        if sm and sm.get("pick_token"):
            return sm["pick_token"]
    except Exception:
        pass
    host = (request.headers.get("host", "") or "").lower().split(":")[0]
    if host.startswith("staging.") or host in ("localhost", "127.0.0.1"):
        tok = (request.cookies.get(STAGING_PICK_COOKIE, "") or "").strip()
        return tok or None
    return None


def _settings_context(request):
    """Header settings-menu context for signed-in members (2026-12-12.4).

    Pick reminders + auto-picks moved off the dashboard into the
    baseball-style gear dropdown in base.html, so every signed-in page
    needs the member's current settings. Unique keys so page contexts
    that already carry member/token (dashboard, projections, admin)
    are never clobbered. Never raises — a settings lookup failure
    just hides the gear.
    """
    try:
        token = _request_pick_token(request)
        if not token:
            return {}
        con = _db.connect()
        try:
            m = con.execute(
                "SELECT * FROM members WHERE pick_token = ?",
                (token,)).fetchone()
            if not m or dict(m).get("is_active", 1) == 0:
                return {}
            method = ("Vix" if _cpu.get_auto_method(con) == "smart"
                      else "Random")
            member = dict(m)
            # Telegram section (2026-12-12.7): hidden entirely until
            # TELEGRAM_BOT_USERNAME is set on the server.
            tg_username = _telegram.bot_username()
            tg_connected = bool(member.get("telegram_chat_id"))
            tg_url = ""
            if tg_username and not tg_connected:
                tg_url = _telegram.connect_url(con, member["id"])
            # Connect popup (2026-12-15.4): only members who have
            # not connected and have not permanently dismissed it.
            # ?telegram_popup=preview forces it for the signed-in
            # member so the commissioner can preview his own copy.
            tg_popup = bool(
                tg_username and not tg_connected
                and not member.get("telegram_popup_dismissed"))
            if request.query_params.get("telegram_popup") == "preview":
                tg_popup = bool(tg_username)
                if tg_popup and not tg_url:
                    tg_url = _telegram.connect_url(con, member["id"])
            ua = (request.headers.get("user-agent", "") or "").lower()
            if "iphone" in ua or "ipad" in ua or "ipod" in ua:
                tg_platform = "ios"
            elif "android" in ua:
                tg_platform = "android"
            else:
                tg_platform = ""
        finally:
            con.close()
        return {"settings_member": member, "settings_token": token,
                "settings_auto_method": method,
                "settings_telegram_username": tg_username,
                "settings_telegram_connected": tg_connected,
                "settings_telegram_popup": tg_popup,
                "settings_telegram_platform": tg_platform,
                "settings_telegram_opt_in": bool(
                    member.get("telegram_opt_in")),
                "settings_telegram_analytics_opt_in": bool(
                    member.get("telegram_analytics_opt_in")),
                "settings_telegram_alert_level": (
                    member.get("telegram_alert_level")
                    if member.get("telegram_alert_level")
                    in _telegram.ALERT_LEVELS else "big"),
                "settings_trash_rating": (
                    member.get("trash_rating")
                    if member.get("trash_rating")
                    in _telegram.TRASH_RATINGS else "G"),
                "settings_telegram_url": tg_url}
    except Exception:
        return {}


templates.context_processors.append(_settings_context)


def _staging_token_member(token: str):
    """Member row for a staging pick token, or None. DB-validated."""
    token = (token or "").strip()
    if not token:
        return None
    try:
        con = _db.connect()
        try:
            return con.execute(
                "SELECT * FROM members WHERE pick_token = ?", (token,)
            ).fetchone()
        finally:
            con.close()
    except Exception:
        import logging, traceback
        logging.getLogger(__name__).exception("accuracy backtest failed")
        return {"error": traceback.format_exc(limit=3)}


def _set_staging_pick_cookie(response, request: Request, token: str) -> None:
    """Host-only staging cookie carrying the member's own pick token.

    The pick token IS the credential (same as the pick link itself), so
    storing it in an HttpOnly cookie is no weaker than the link. Host-only
    (no Domain=) so it never goes to production. Secure on real hosts.
    """
    host = (request.headers.get("host", "") or "").split(":")[0].lower()
    kwargs = dict(key=STAGING_PICK_COOKIE, value=token, path="/",
                  httponly=True, samesite="lax",
                  max_age=180 * 24 * 3600)
    if host not in ("localhost", "127.0.0.1"):
        kwargs["secure"] = True
    response.set_cookie(**kwargs)


def _extract_pick_token(text: str) -> str:
    """Pull a pick token out of a pasted pick link or a bare token."""
    text = (text or "").strip()
    if not text:
        return ""
    if "/submit/" in text:
        text = text.split("/submit/", 1)[1]
        text = text.split("?")[0].split("#")[0].split("/")[0]
    return text.strip()


def _clean_url_without_token(request: Request) -> str:
    """Same URL with the ?token= param stripped, so the pick token doesn't
    linger in the address bar, history, or logs."""
    parsed = urlparse(str(request.url))
    kept = [(k, v) for k, v in parse_qsl(parsed.query) if k != "token"]
    return urlunparse(parsed._replace(query=urlencode(kept)))


def _staging_unlocked(request: Request) -> bool:
    """True when this browser has proven a staging pick link."""
    try:
        if _identity.session_member(request) is not None:
            return True
    except Exception:
        pass
    cookie = request.cookies.get(STAGING_PICK_COOKIE, "")
    return _staging_token_member(cookie) is not None


@app.middleware("http")
async def _staging_gate(request: Request, call_next):
    """Gate staging.ravixfs.com behind a personal staging pick link.

    - /locked, /unlock (compat redirect), and /static/* always pass.
    - /submit/<token> always passes: it IS the front door, and opening it
      sets both the shared session and the staging fallback cookie.
    - /admin/* always passes through: the handler still enforces ADMIN_TOKEN.
    - ?token=<staging pick token> on any URL unlocks, then redirects to
      the same URL minus the token.
    - Otherwise a shared session or a validated fallback cookie passes;
      everyone else goes to /locked.
    Localhost / pollers hit 127.0.0.1 directly (not the staging host), so
    they bypass the gate. Production never gates.
    """
    host = (request.headers.get("host", "") or "").lower()
    if not host.startswith("staging."):
        return await call_next(request)
    path = request.url.path
    if path in ("/locked", "/unlock") or path.startswith("/static/"):
        return await call_next(request)
    if path.startswith("/submit/") or path.startswith("/admin/"):
        return await call_next(request)
    # Telegram webhook (2026-12-15.3): Telegram's servers carry no
    # pick link; the handler enforces the webhook secret instead.
    if path == "/telegram/webhook":
        return await call_next(request)
    token_param = request.query_params.get("token", "")
    if token_param and _staging_token_member(token_param) is not None:
        resp = RedirectResponse(_clean_url_without_token(request) or "/", status_code=303)
        _set_staging_pick_cookie(resp, request, token_param.strip())
        return resp
    if _staging_unlocked(request):
        return await call_next(request)
    nxt = request.url.path
    kept = [(k, v) for k, v in parse_qsl(request.url.query) if k != "token"]
    if kept:
        nxt += "?" + urlencode(kept)
    return RedirectResponse(f"/locked?next={quote(nxt, safe='')}", status_code=303)


@app.get("/locked", response_class=HTMLResponse)
def staging_locked(request: Request, next: str = "/", token: str = ""):
    """Staging lock page. ?token= here also unlocks (same as on any URL)."""
    if token and _staging_token_member(token) is not None:
        resp = RedirectResponse(next or "/", status_code=303)
        _set_staging_pick_cookie(resp, request, token.strip())
        return resp
    if _staging_unlocked(request):
        return RedirectResponse(next or "/", status_code=303)
    return templates.TemplateResponse(request, "lock.html", {
        "request": request, "next_url": next or "/", "error": False,
    })


@app.post("/locked", response_class=HTMLResponse)
def staging_locked_post(request: Request, pick_link: str = Form(""),
                        next: str = Form("/")):
    token = _extract_pick_token(pick_link)
    if token and _staging_token_member(token) is not None:
        resp = RedirectResponse(next or "/", status_code=303)
        _set_staging_pick_cookie(resp, request, token)
        return resp
    return templates.TemplateResponse(request, "lock.html", {
        "request": request, "next_url": next or "/", "error": True,
    })


@app.get("/unlock", response_class=HTMLResponse)
def staging_unlock_compat(request: Request, next: str = "/"):
    """Old lock URL from the brief shared-key build: send to /locked."""
    return RedirectResponse(f"/locked?next={quote(next or '/', safe='')}", status_code=303)


@app.post("/telegram/webhook")
def telegram_webhook(
        payload: dict = Body(...),
        x_telegram_bot_api_secret_token: str = Header(default="")):
    """Telegram webhook delivery (2026-12-15.3): Telegram pushes each
    bot update here the instant it happens, replacing the 1-minute
    getUpdates poll for inbound messages. Security is the
    secret_token set via setWebhook, echoed by Telegram in the
    X-Telegram-Bot-Api-Secret-Token header and compared in constant
    time; no secret configured means the route is disabled (403)
    and polling remains the inbound path. Handled/ignored updates
    always return 200 — even on a handler error (logged by class
    only) — so Telegram doesn't retry-storm; update_id dedupe in
    handle_update makes any redelivery harmless. Sync handler:
    FastAPI runs it in the threadpool, so the LLM intent call
    (8s timeout) never blocks the event loop."""
    secret = _telegram.webhook_secret()
    if not secret or not hmac.compare_digest(
            x_telegram_bot_api_secret_token or "", secret):
        return JSONResponse({"ok": False}, status_code=403)
    con = _db.connect()
    try:
        _telegram.handle_update(con, payload)
    except _telegram.TelegramBlocked:
        pass  # member blocked the bot; send paths mark them off
    except Exception as exc:
        logging.getLogger("ravixfs.telegram").warning(
            "telegram webhook handling failed: %s", type(exc).__name__)
    finally:
        con.close()
    return JSONResponse({"ok": True})


@app.on_event("startup")
def _init_shared_identity():
    # Idempotent; no-op when SHARED_MEMBER_DB is not configured.
    # Part of the cross-game member identity (docs/shared-identity.md).
    try:
        _identity.init_shared_db()
    except Exception:
        pass
    # Run schema migrations on every startup so deploys that add columns
    # (e.g. email/email_opt_in) apply themselves. Idempotent.
    try:
        _db.init_db()
    except Exception:
        pass


def _establish_session(response, request, member_row) -> None:
    """Shared cross-subdomain session: opening a pick link signs the member
    in on every Ravix subdomain. Adopts the member into the shared store
    (preserving their pick token) when needed. No-op when unconfigured.
    Never raises."""
    try:
        con = _identity.connect_shared()
        if con is None:
            return
        try:
            m = _identity.import_member(
                con, member_row["name"], member_row["pick_token"],
                bool(member_row["is_test"]),
            )
            _identity.ensure_membership(con, m["id"], "pick5f")
            shared_id = m["id"]
        finally:
            con.close()
        _identity.set_session_cookie(response, request, shared_id)
    except Exception:
        pass


def _admin_ok(token: str) -> bool:
    return bool(ADMIN_TOKEN) and secrets.compare_digest(token, ADMIN_TOKEN)


def _resolve_player(con, name: str):
    """Name -> single player row (defense only). Returns (row, error)."""
    name = (name or "").strip()
    if not name:
        return None, "empty pick"
    rows = con.execute(
        "SELECT * FROM players WHERE lower(name) = lower(?) "
        "AND position_group IN ('DB','DL','LB')",
        (name,),
    ).fetchall()
    if not rows:
        return None, f"no defensive player found for '{name}'"
    if len(rows) > 1:
        teams = ", ".join(r["team"] or "?" for r in rows)
        return None, f"'{name}' is ambiguous ({teams}) -- be more specific"
    return rows[0], None


def _is_staging_host(host: str) -> bool:
    """True on the staging instance (staging.ravixfs.com). Used to relax
    test-member filtering there so the ticker is visible during the test pass."""
    return (host or "").lower().startswith("staging.")


# ---- Ticker headline ---------------------------------------------------
# After each set of games (Thu night, Sun 1pm, Sun 4pm, SNF, MNF) the
# ticker gains a HEADLINE segment summarizing the window that just
# finished: its top picked player plus what the window did to the week's
# lead. Windows are kickoff clusters; a window "closes" 3.5h after its
# last kickoff, when its games are final and the stats have landed. A
# player's points belong to the window his game kicked off in (subs swap
# within a window, so stint points stay in-window). Returns "" until a
# closed window actually has points in it, so the segment never shows
# stale or empty copy. The final window is the exception: it headlines
# (and posts) once closed even with no points, since it carries the
# week's final record and the season standings.
#
# VARIETY: each situation (first lead, lead change, extends, holds, tie,
# break-the-tie, final) has a small family of voices in
# _headline_for_window; the pick is seeded per window (season + week +
# window date/part), so the ticker never flickers on refresh but
# different weeks/windows read differently. Finals are margin-aware:
# close (margin <= 1.0) reads like a squeaker, a runaway (margin >= 5.0)
# reads like one — weekly totals usually land ~5-15 pts.
#
# TIE RULE: the headline never claims a sole lead when the top of the
# leaderboard is tied (entries[0] is just sort order on a tie). A tied
# top reads as a tie ("tied on top" / "dead heat"), a lead change into
# a tie reads as caught, and breaking a tie reads as breaking it. A
# 0.0-0.0 top is not a tie — it falls through to the old wording.

def _window_key(kickoff_utc):
    """((ET date, daypart), kickoff datetime) for a kickoff ISO string."""
    try:
        ko = datetime.fromisoformat(str(kickoff_utc).replace("Z", "+00:00"))
        if ko.tzinfo is None:
            ko = ko.replace(tzinfo=timezone.utc)
        from zoneinfo import ZoneInfo
        local = ko.astimezone(ZoneInfo("America/New_York"))
    except Exception:
        return None
    part = "early" if local.hour < 16 else "late" if local.hour < 19 else "night"
    return (local.date(), part), ko


def _window_label(key) -> str:
    day, part = key
    wd = day.weekday()  # Mon=0 .. Sun=6
    if wd == 6:
        return {"early": "SUNDAY 1 PM", "late": "SUNDAY 4 PM",
                "night": "SUNDAY NIGHT"}[part]
    if wd == 0:
        return "MONDAY NIGHT" if part == "night" else "MONDAY"
    if wd == 3:
        return "THURSDAY NIGHT" if part == "night" else "THURSDAY"
    if wd == 4:
        return "FRIDAY NIGHT" if part == "night" else "FRIDAY"
    if wd == 5:
        return "SATURDAY NIGHT" if part == "night" else "SATURDAY"
    return day.strftime("%A").upper()


def _headline_desc(stats) -> str:
    """Short stat-line flavor: 'pick-six', 'interception + sack', '11 tackles'."""
    if not stats:
        return "big game"

    def g(k):
        try:
            return float(stats.get(k) or 0)
        except Exception:
            return 0.0

    parts = []
    if g("interceptions") >= 1 and g("def_tds") >= 1:
        parts.append("pick-six")
    elif g("fumble_recoveries") >= 1 and g("def_tds") >= 1:
        parts.append("scoop-and-score")
    elif g("def_tds") >= 1:
        parts.append("defensive TD")
    if g("interceptions") >= 1 and "pick-six" not in parts:
        n = g("interceptions")
        parts.append("interception" if n == 1 else f"{n:g} interceptions")
    if g("safeties") >= 1:
        parts.append("safety")
    if g("sacks") >= 1:
        n = g("sacks")
        parts.append("sack" if n == 1 else f"{n:g} sacks")
    if g("forced_fumbles") >= 1:
        parts.append("forced fumble")
    if g("fumble_recoveries") >= 1 and not any("scoop" in p for p in parts):
        parts.append("fumble recovery")
    if len(parts) < 2 and g("tackles") >= 6:
        parts.append(f"{int(g('tackles'))} tackles")
    return " + ".join(parts[:2]) if parts else "big game"


def _week_windows(con, season: int, week: int, entries, member_lines):
    """The week's kickoff windows with per-window member gains and picked
    players, oldest first. Each window: {key, label, close, gains, players,
    entries} — entries being the week leaderboard AS OF that window's end
    (cumulative window gains), so archived headlines stay true to their
    moment even when generated later.
    """
    from datetime import timedelta
    games = con.execute(
        "SELECT kickoff_utc FROM games WHERE season = ? AND week = ?",
        (season, week)).fetchall()
    windows = {}
    for g in games:
        got = _window_key(g["kickoff_utc"])
        if not got:
            continue
        key, ko = got
        w = windows.setdefault(key, {"key": key, "last_ko": ko,
                                     "gains": {}, "players": {}})
        w["last_ko"] = max(w["last_ko"], ko)
    ordered = sorted(windows.values(), key=lambda w: w["last_ko"])
    for w in ordered:
        w["label"] = _window_label(w["key"])
        w["close"] = w["last_ko"] + timedelta(hours=3, minutes=30)
    for mname, lines in member_lines.items():
        for pid, pname, _team, _src, pts, stats in lines:
            if not pts:
                continue
            ko = _db.player_kickoff(con, pid, season, week)
            got = _window_key(ko) if ko else None
            if not got:
                continue
            w = windows.get(got[0])
            if w is None:
                continue
            w["gains"][mname] = round(w["gains"].get(mname, 0.0) + pts, 2)
            cur = w["players"].get(pid)
            if cur is None or pts > cur["pts"]:
                w["players"][pid] = {"name": pname, "pts": pts,
                                     "stats": stats, "owners": set()}
            w["players"][pid]["owners"].add(mname)
    running = {e["name"]: 0.0 for e in entries}
    for w in ordered:
        for n, g in w["gains"].items():
            running[n] = round(running.get(n, 0.0) + g, 2)
        w["entries"] = sorted(
            ({"name": n, "points": p} for n, p in running.items()),
            key=lambda e: e["points"], reverse=True)
    # Completed Leg 1 challenges, attached per window for the headline
    # fold-in and the recap body. The events table predates some DBs,
    # so a missing table just means no challenges yet.
    try:
        ev_by_window = {}
        for ev in _bonus.leg1_events(con, season, week):
            ev_by_window.setdefault(ev["window_key"], []).append(ev)
        for w in ordered:
            w["leg1"] = ev_by_window.get(_window_key_str(w["key"]), [])
    except Exception:
        for w in ordered:
            w["leg1"] = []
    return ordered


def _first_names(totals):
    """First-name lookup for prose; full name when two members share one."""
    def first(name):
        fn = name.split()[0] if name else name
        return name if sum(1 for n in totals if n.split()[0] == fn) > 1 else fn
    return first


def _headline_seed(season: int, week: int, active) -> random.Random:
    """Deterministic voice picker for one window.

    Seeded on season + week + the window's (date, daypart), so the same
    window always reads the same (the ticker re-renders every 60s and
    News posts are generated once) while different weeks/windows usually
    read differently. Never unseeded randomness or time.
    """
    key = active.get("key")
    src = ""
    if key:
        try:
            # Real shape from _week_windows: key = (date, part).
            # Tolerate the ((date, part), ko) shape too so the seed
            # string is identical either way.
            first = key[0]
            if isinstance(first, (tuple, list)):
                src = f"{first[0].isoformat()}:{first[1]}"
            else:
                src = f"{first.isoformat()}:{key[1]}"
        except Exception:
            src = ""
    if not src:
        src = active.get("label", "")
    return random.Random(f"headline-{season}-{week}-{src}")


def _tie_names(first, names):
    """'A and B' / 'A, B and C' for the tied leaders, first names."""
    ns = [first(n) for n in names]
    if len(ns) == 2:
        return f"{ns[0]} and {ns[1]}"
    return ", ".join(ns[:-1]) + f" and {ns[-1]}"


# ---- Completed challenges in the headlines ---------------------------
# When a member banks Leg 1 (clears the week's challenge with one base
# pick), the bank is an event, not just a number: it shows live in the
# ticker as a COMPLETED CHALLENGE item, gets a quick Prime5 Wire
# announcement post, and folds into the window's headline + recap once
# the window closes. Wording rotates (Adam, Nov 21): several voices per
# situation (first banker, second, room to spare), seeded per
# (season, week, window, member) like _headline_seed, so a bank's copy
# never flickers on the 60s refresh but reads differently across weeks
# and members. Events live in bonus_leg1_events (bonus.py), one row per
# member per week, written idempotently when first observed during
# ticker build (_observe_leg1_banks) — the same lazy pattern as
# _ensure_news_posts, no scheduled job.

def _ordinal(n) -> str:
    """'1st' / '2nd' / '3rd' / '5th' for a counted value."""
    try:
        n = int(n)
    except Exception:
        return f"{n}"
    if 10 <= n % 100 <= 20:
        suf = "th"
    else:
        suf = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suf}"


def _challenge_hit_desc(kind, stats, value):
    """(count phrase, ordinal phrase) for the stat that cleared Leg 1.

    e.g. tackles 5 -> ("5 tackles", "5th tackle"). A turnover play names
    the actual stat (interception / forced fumble / fumble recovery) when
    exactly one did it; a multi-play total reads as turnover plays.
    """
    stats = stats or {}
    v = value or 0

    def _g(x):
        return f"{x:g}"

    if kind == "turnover_play":
        if v == 1:
            for col, sing in (
                    ("interceptions", "interception"),
                    ("forced_fumbles", "forced fumble"),
                    ("fumble_recoveries", "fumble recovery")):
                if (stats.get(col) or 0) >= 1:
                    art = "an" if sing[0] in "aeiou" else "a"
                    return f"{art} {sing}", f"1st {sing}"
            return "a turnover play", "1st turnover play"
        return f"{_g(v)} turnover plays", f"{_ordinal(v)} turnover play"
    if kind == "sacks":
        if v == 1:
            return "a sack", "1st sack"
        return f"{_g(v)} sacks", f"{_ordinal(v)} sack"
    if kind == "solo_tackles":
        if v == 1:
            return "1 solo tackle", "1st solo tackle"
        return f"{_g(v)} solo tackles", f"{_ordinal(v)} solo tackle"
    if kind == "pass_defended":
        if v == 1:
            return "a pass defended", "1st pass defended"
        return f"{_g(v)} passes defended", f"{_ordinal(v)} pass defended"
    if v == 1:
        return "1 tackle", "1st tackle"
    return f"{_g(v)} tackles", f"{_ordinal(v)} tackle"


def _challenge_hit_verb(kind, desc):
    """'hits 5 tackles' / 'records a sack' / 'comes up with an
    interception' — the verb that reads right for the stat."""
    if kind in ("sacks", "pass_defended"):
        return f"records {desc}"
    if kind == "turnover_play":
        return f"comes up with {desc}"
    return f"hits {desc}"


def _leg1_seed(season, week, window_key, member_id, what):
    """Deterministic voice picker for one bank (mirrors _headline_seed).

    Seeded on season + week + window + member, so the same bank always
    reads the same while different weeks/windows/members usually read
    differently. `what` separates the ticker item's stream from the
    announcement post's, so the two never march in lockstep.
    """
    return random.Random(
        f"leg1-{what}-{season}-{week}-{window_key}-{member_id}")


def _leg1_window_label(window_key):
    """'SUNDAY 1 PM' for a stored '2026-11-29:early' window key."""
    try:
        d, part = window_key.split(":")
        return _window_label((date.fromisoformat(d), part))
    except Exception:
        return "that window"


def _leg1_hit_parts(challenge, ev):
    """(desc, singular) for an event row, from its stored stat key."""
    kind = (challenge or {}).get("kind", "tackles")
    stat_key = ev.get("stat_key") or kind
    return _challenge_hit_desc(
        kind, {stat_key: ev["value"]}, ev["value"])


def _leg1_ticker_text(season, week, ev, rank, first_banker, first, challenge):
    """One COMPLETED CHALLENGE ticker item's text (after the tag).

    ev: a leg1_events row (member_name, player_name, value, window_key).
    rank: 1-based banker order for the week (1 = first to clear it).
    first_banker: the first banker's first name, for the 'joins …' voice.
    first: the _first_names lookup. Voices rotate per situation; the
    pick is seeded per member+window.
    """
    kind = (challenge or {}).get("kind", "tackles")
    threshold = (challenge or {}).get("threshold", 0) or 0
    desc, singular = _leg1_hit_parts(challenge, ev)
    verb = _challenge_hit_verb(kind, desc)
    who = first(ev["member_name"])
    player = ev["player_name"]
    rng = _leg1_seed(season, week, ev["window_key"], ev["member_id"],
                     "ticker")
    if ev["value"] >= threshold + 2:
        # Cleared it with room to spare (e.g. 7 tackles vs a 5 threshold).
        return rng.choice([
            f"{who} clears it with room to spare — {desc} by {player}",
            f"{player} racks up {desc} — {who} clears it with room to spare",
        ])
    if rank == 1:
        return rng.choice([
            f"{who} first to clear it — {desc} by {player}",
            f"{who} banks it — {player} {verb}",
            f"First to clear it — {who}, {desc} by {player}",
        ])
    if rank == 2:
        return rng.choice([
            f"{who} joins {first_banker} — {desc} by {player}",
            f"{who} second to complete it — {desc} by {player}",
            f"{player}'s {singular} seals it for {who}",
        ])
    return rng.choice([
        f"{who} completes the challenge — {desc} by {player}",
        f"{player}'s {singular} seals it for {who}",
        f"{who} clears it — {desc} by {player}",
    ])


def _leg1_post_headline(season, week, ev, rank, first_banker, first, challenge):
    """Headline for the quick Prime5 Wire announcement post per banker."""
    kind = (challenge or {}).get("kind", "tackles")
    threshold = (challenge or {}).get("threshold", 0) or 0
    desc, _singular = _leg1_hit_parts(challenge, ev)
    who = first(ev["member_name"])
    player = ev["player_name"]
    rng = _leg1_seed(season, week, ev["window_key"], ev["member_id"], "post")
    if ev["value"] >= threshold + 2:
        return rng.choice([
            f"CHALLENGE COMPLETED — {who} clears it with room to spare",
            f"CHALLENGE COMPLETED — {player} racks up {desc} for {who}",
        ])
    if rank == 1:
        return rng.choice([
            f"CHALLENGE COMPLETED — {who} first to clear it",
            f"CHALLENGE COMPLETED — {who} clears the Week {week} challenge",
        ])
    if rank == 2:
        return rng.choice([
            f"{who} joins {first_banker} — {player} delivers {desc}",
            f"CHALLENGE COMPLETED — {who} second to complete it",
        ])
    return rng.choice([
        f"CHALLENGE COMPLETED — {who} clears the Week {week} challenge",
        f"{who} completes the challenge — {desc} by {player}",
    ])


def _leg1_post_body(season, week, ev, challenge):
    """Body for the quick announcement post: who, what cleared it, and
    that Leg 2 is now unlocked."""
    _desc, singular = _leg1_hit_parts(challenge, ev)
    label = _leg1_window_label(ev["window_key"])
    return (f"{ev['player_name']}'s {singular} ({label}) completes the "
            f"Week {week} challenge for {ev['member_name']}. Leg 2 is now "
            "unlocked — beat Vix for a 2nd bonus pick, or cash out "
            "for 1.")


def _headline_for_window(week: int, active, is_final: bool, season: int = 0) -> str:
    """Ticker headline for one completed window, plus the Leg 1 fold-in.

    The base headline judges the leaderboard as of the window's end; when
    members completed the week's challenge in this window (active['leg1'],
    attached by _week_windows), a clause names them ('— Chris completes
    the challenge'). The clause is seeded per window like the base
    voices, so archived headlines stay stable.
    """
    base = _headline_for_window_base(week, active, is_final, season)
    events = active.get("leg1") or []
    if not base or not events:
        return base
    totals = {e["name"]: e["points"] for e in active["entries"]}
    first = _first_names(totals)
    rng = _headline_seed(season, week, active)
    names = [ev["member_name"] for ev in events]
    if len(names) == 1:
        who = first(names[0])
        clause = rng.choice([
            f"{who} completes the challenge",
            f"{who} clears the challenge",
            f"{who} banks it",
        ])
    else:
        who = _tie_names(first, names)
        clause = rng.choice([
            f"{who} complete the challenge",
            f"{who} clear the challenge",
        ])
    return f"{base} — {clause}"


def _headline_for_window_base(week: int, active, is_final: bool, season: int = 0) -> str:
    """The ticker headline text for one completed window, judged on the
    leaderboard as of that window's end (active['entries']).

    Voices rotate per situation (first lead, lead change, extends,
    holds, tie, break-the-tie, final) via a per-window seed, and finals
    read their margin (close <= 1.0, blowout >= 5.0). The tie rule: a
    tied top never reads as a sole lead.
    """
    entries = active["entries"]
    if not entries:
        return ""
    totals = {e["name"]: e["points"] for e in entries}
    first = _first_names(totals)
    leader = entries[0]["name"]
    runner = entries[1]["name"] if len(entries) > 1 else None
    before = {n: round(totals[n] - active["gains"].get(n, 0.0), 2)
              for n in totals}
    before_top = max(before.values()) if before else 0.0
    # Leaders before this window: [] when nobody had scored yet, one
    # name for a sole leader, several when the top was already tied.
    before_leaders = ([n for n, v in before.items() if v == before_top]
                      if before_top > 0 else [])
    top_score = entries[0]["points"]
    # Tied on top now (only when somebody has actually scored — a
    # 0.0-0.0 top is not a tie).
    tied_now = ([e["name"] for e in entries if e["points"] == top_score]
                if top_score > 0 else [])
    top = None
    if active["players"]:
        top = max(active["players"].values(), key=lambda d: d["pts"])
    desc = _headline_desc(top["stats"]) if top else ""
    rng = _headline_seed(season, week, active)
    label = active["label"]
    player_clause = ""
    if top and top["pts"] >= 1.0:
        player_clause = f"{top['name']}'s {desc} ({top['pts']:.1f} pts)"
    owned = bool(top) and leader in top["owners"]

    if is_final:
        a = totals[leader]
        b = totals[runner] if runner else 0.0
        margin = round(a - b, 2)
        if len(tied_now) >= 2:
            tied = _tie_names(first, tied_now)
            if len(tied_now) == 2:
                clause = rng.choice([
                    f"{tied} finish tied at {a:.1f}",
                    f"dead heat — {tied} level at {a:.1f}",
                    f"{tied} can't be separated at {a:.1f}",
                ])
            else:
                n = len(tied_now)
                clause = rng.choice([
                    f"{'three-way' if n == 3 else f'{n}-way'} tie on top "
                    f"at {a:.1f}",
                    f"{tied} finish level at {a:.1f}",
                ])
            if top and top["pts"] >= 1.0:
                tail = rng.choice([
                    f"{top['name']}'s {desc} ({top['pts']:.1f} pts) "
                    "can't break the tie",
                    f"{top['name']}'s {desc} leaves it level",
                ])
                return f"WEEK {week} FINAL — {clause}; {tail}"
            return f"WEEK {week} FINAL — {clause}"
        if runner is None:
            lead_clause = f"{first(leader)} wins it, {a:.1f}"
        elif a == 0.0:
            # Scoreless week: no winner to name — keep the old neutral
            # wording rather than "edges by 0.0" or a tie claim.
            lead_clause = (f"{first(leader)} holds off {first(runner)} "
                           f"{a:.1f}–{b:.1f}")
        else:
            # A new leader at the end (not in the before-top set) vs the
            # same leader holding on — breaking a before-tie counts as a
            # new leader here, since the week still ends with one winner.
            changed = not before_leaders or leader not in before_leaders
            if changed:
                close_opts = [
                    f"{first(leader)} edges {first(runner)} by {margin:.1f}",
                    f"{first(leader)} survives {first(runner)} "
                    f"{a:.1f}–{b:.1f} by a hair",
                    f"{first(leader)} beats {first(runner)} {a:.1f}–{b:.1f}",
                ]
                mid_opts = [
                    f"{first(leader)} beats {first(runner)} {a:.1f}–{b:.1f}",
                    f"{first(leader)} takes it {a:.1f}–{b:.1f} "
                    f"over {first(runner)}",
                ]
                blow_opts = [
                    f"{first(leader)} cruises past {first(runner)} "
                    f"{a:.1f}–{b:.1f}",
                    f"{first(leader)} runs away with it, {a:.1f}–{b:.1f}",
                    f"{first(leader)} beats {first(runner)} {a:.1f}–{b:.1f}",
                ]
            else:
                close_opts = [
                    f"{first(leader)} holds off {first(runner)} "
                    f"{a:.1f}–{b:.1f}",
                    f"{first(leader)} edges {first(runner)} by {margin:.1f}",
                    f"{first(leader)} survives {first(runner)} "
                    f"{a:.1f}–{b:.1f} by a hair",
                ]
                mid_opts = [
                    f"{first(leader)} holds off {first(runner)} "
                    f"{a:.1f}–{b:.1f}",
                    f"{first(leader)} takes it {a:.1f}–{b:.1f} "
                    f"over {first(runner)}",
                ]
                blow_opts = [
                    f"{first(leader)} cruises past {first(runner)} "
                    f"{a:.1f}–{b:.1f}",
                    f"{first(leader)} runs away with it, {a:.1f}–{b:.1f}",
                    f"{first(leader)} holds off {first(runner)} "
                    f"{a:.1f}–{b:.1f}",
                ]
            if margin <= 1.0:
                lead_clause = rng.choice(close_opts)
            elif margin >= 5.0:
                lead_clause = rng.choice(blow_opts)
            else:
                lead_clause = rng.choice(mid_opts)
        if top and top["pts"] >= 1.0:
            if leader in top["owners"]:
                tail = rng.choice([
                    f"{top['name']}'s {desc} seals it",
                    f"{top['name']}'s {desc} the difference",
                    f"{top['name']}'s {desc} delivers",
                ])
            else:
                tail = rng.choice([
                    f"{top['name']}'s {desc} ({top['pts']:.1f} pts) "
                    "headlines the finale",
                    f"{top['name']}'s {desc} ({top['pts']:.1f} pts) "
                    "steals the finale spotlight",
                ])
            return f"WEEK {week} FINAL — {lead_clause}; {tail}"
        return f"WEEK {week} FINAL — {lead_clause}"

    # Non-final window. A tied top never reads as a sole lead.
    if len(tied_now) >= 2:
        tied = _tie_names(first, tied_now)
        caught = (len(before_leaders) == 1
                  and before_leaders[0] in tied_now)
        was_tied = len(before_leaders) >= 2
        if len(tied_now) == 2:
            opts = [
                f"{tied} tied on top",
                f"dead heat at the top — {tied} level at {top_score:.1f}",
            ]
            if player_clause:
                opts.append(f"{player_clause}; {tied} tied on top")
                opts.append(f"{player_clause} — dead heat at the top")
            if caught:
                opts.append(
                    f"{tied} tied on top — "
                    f"{first(before_leaders[0])} caught at the top")
            if was_tied:
                opts.append(f"{tied} still tied on top")
        else:
            n = len(tied_now)
            opts = [
                f"{'three-way' if n == 3 else f'{n}-way'} tie on top "
                f"at {top_score:.1f}",
                f"{tied} tied on top",
            ]
            if player_clause:
                opts.append(f"{player_clause}; "
                            f"{'three-way' if n == 3 else f'{n}-way'} "
                            "tie on top")
        return f"{label} — {rng.choice(opts)}"

    if not before_leaders:
        # First lead of the week.
        if owned:
            body = rng.choice([
                f"{player_clause} puts {first(leader)} on top early",
                f"{top['name']} goes off for {top['pts']:.1f} and "
                f"{first(leader)} jumps in front",
                f"a {desc} from {top['name']} hands {first(leader)} "
                "the early lead",
                f"{first(leader)} rides {top['name']}'s {desc} into "
                "first place",
            ])
        elif player_clause:
            body = rng.choice([
                f"{player_clause}; {first(leader)} leads early",
                f"{player_clause} — {first(leader)} moves in front",
            ])
        else:
            body = f"{first(leader)} leads early"
        return f"{label} — {body}"

    if len(before_leaders) >= 2:
        # Broke a tie at the top.
        if owned:
            body = rng.choice([
                f"{player_clause} — {first(leader)} breaks the tie",
                f"{player_clause}; {first(leader)} breaks clear "
                "of the tie",
                f"{first(leader)} breaks the tie at the top",
            ])
        elif player_clause:
            body = rng.choice([
                f"{player_clause}; {first(leader)} breaks the tie",
                f"{first(leader)} breaks the tie at the top",
            ])
        else:
            body = rng.choice([
                f"{first(leader)} breaks the tie",
                f"{first(leader)} breaks clear at the top",
            ])
        return f"{label} — {body}"

    before_leader = before_leaders[0]
    if before_leader != leader:
        # Lead change.
        if owned:
            body = rng.choice([
                f"{player_clause} lifts {first(leader)} into the lead",
                f"{player_clause}; {first(leader)} snatches the lead",
                f"{first(leader)} leapfrogs {first(before_leader)} "
                "into first",
            ])
        elif player_clause:
            body = rng.choice([
                f"{player_clause}; {first(leader)} takes the lead",
                f"{player_clause} — {first(leader)} moves in front",
            ])
        else:
            body = f"{first(leader)} takes the lead"
        return f"{label} — {body}"

    # Same leader as before.
    margin = round(totals[leader] - (totals[runner] if runner else 0.0), 2)
    if active["gains"].get(leader, 0) > 0:
        opts = [f"{first(leader)} pads the lead"]
        if runner:
            opts.append(
                f"{first(leader)} stretches the lead to {margin:.1f}")
            opts.append(
                f"{first(leader)} pulls away — {margin:.1f} clear now")
        if player_clause:
            body = rng.choice([f"{player_clause}; {o}" for o in opts])
        else:
            body = rng.choice(opts)
        return f"{label} — {body}"
    if player_clause:
        body = rng.choice([
            f"{player_clause}; {first(leader)} stays on top",
            f"{top['name']} steals the show ({top['pts']:.1f} pts) but "
            f"{first(leader)} still leads",
        ])
    else:
        body = rng.choice([
            f"{first(leader)} stays on top",
            f"no change at the top — {first(leader)} still leads",
        ])
    return f"{label} — {body}"


def _active_window(ordered):
    """Latest closed window that actually has points in it, or the final
    window once closed even with none, or None."""
    now = datetime.now(timezone.utc)
    active = None
    for w in ordered:
        if now >= w["close"] and (
                w is ordered[-1]
                or any(v > 0 for v in w["gains"].values())):
            active = w
    return active


def _ticker_headline(con, season: int, week: int, entries, member_lines) -> str:
    """HEADLINE segment text for the ticker, or "" when none is earned yet.

    entries: the ticker's [{name, points}] sorted desc. member_lines:
    {member name: member_week_points lines for `week`}.
    """
    if not week or not entries:
        return ""
    ordered = _week_windows(con, season, week, entries, member_lines)
    active = _active_window(ordered)
    if active is None:
        return ""
    return _headline_for_window(week, active, active is ordered[-1], season)


def _subs_for_window(con, season: int, week: int, wkey, member_names):
    """(member name, sub outcome) for subs whose out-player game falls in
    this window, oldest first. A sub belongs to the window its outgoing
    player's game kicked off in (subs swap within a window). Never breaks
    the report: any failure yields no sub block."""
    lines = []
    try:
        for m in con.execute("SELECT id, name FROM members"):
            if member_names is not None and m["name"] not in member_names:
                continue
            for o in scoring.sub_outcomes(con, m["id"], season, week):
                ko = _db.player_kickoff(con, o["out_player_id"],
                                        season, week)
                got = _window_key(ko) if ko else None
                if got and got[0] == wkey:
                    lines.append((m["name"], o))
    except Exception:
        return []
    lines.sort(key=lambda t: t[1]["subbed_at"])
    return lines


def _news_body_for_window(con, season: int, week: int, w,
                          is_final: bool, member_lines=None) -> str:
    """Recap body for a window's League News post (plain text; blank-line
    separated blocks, lines inside a block joined by single newlines).
    The leaderboard shown is the week's as of this window's end."""
    entries = w["entries"]
    blocks = []
    # Prime5 Wire AI paragraph (Adam, Dec 16, 2026): model-written
    # story under the deterministic headline, grounded in the same
    # facts; omitted entirely when no model is configured.
    try:
        wire = _recap.write_wire({
            "season_year": season, "week": week,
            "window_key": _window_key_str(w["key"]),
            "window_label": w.get("label"), "is_final": is_final,
            "headline": _headline_for_window(week, w, is_final, season),
            "leaderboard": [{"name": e["name"], "points": e["points"]}
                            for e in entries],
            "window_gains": {n: g for n, g in w["gains"].items()
                             if g > 0},
            "top_players": [
                {"name": p["name"], "points": p["pts"],
                 "owners": sorted(p["owners"])}
                for p in sorted(w["players"].values(),
                                key=lambda d: d["pts"], reverse=True)
                if p["pts"] > 0][:3],
            "leg1_banked": [ev.get("member_name")
                            for ev in (w.get("leg1") or [])],
        }, con)
    except Exception:
        wire = ""
    if wire:
        blocks.append(wire)
    players = sorted(w["players"].values(), key=lambda d: d["pts"],
                     reverse=True)
    players = [p for p in players if p["pts"] > 0][:3]
    if players:
        lines = [f"Top performers — {w['label']}:"]
        for p in players:
            owners = ", ".join(sorted(p["owners"]))
            lines.append(f"• {p['name']} — {p['pts']:.1f} pts · "
                         f"{_headline_desc(p['stats'])} · picked by {owners}")
        blocks.append("\n".join(lines))
    gains = sorted(((n, g) for n, g in w["gains"].items() if g > 0),
                   key=lambda kv: -kv[1])
    if gains:
        blocks.append("Window scoring:\n" + " · ".join(
            f"{n} +{g:.1f}" for n, g in gains))
    subs = _subs_for_window(con, season, week, w["key"],
                            set(member_lines) if member_lines else None)
    if subs:
        lines = ["Substitutions — did the swap pay off?:"]
        for mname, o in subs:
            out_after = round(o["earned"] - o["net"], 2)
            verdict = ("Paid off" if o["net"] > 0 else
                       "Wash" if o["net"] == 0 else "Backfired")
            clock = f" ({o['game_label']})" if o["game_label"] else ""
            lines.append(
                f"• {mname} — {o['out_name']} out "
                f"({o['banked']:.1f} banked) → {o['in_name']} in{clock}: "
                f"{o['in_name']} +{o['earned']:.1f} since entry · "
                f"{o['out_name']} +{out_after:.1f} after → "
                f"net {o['net']:+.1f} · {verdict}")
        blocks.append("\n".join(lines))
    leg1 = w.get("leg1") or []
    if leg1:
        try:
            challenge = _bonus.challenge_for(con, season, week)
        except Exception:
            challenge = None
        kind = (challenge or {}).get("kind", "tackles")
        lines = ["Completed challenges:"]
        for ev in leg1:
            desc, _sing = _challenge_hit_desc(
                kind, {ev.get("stat_key") or kind: ev["value"]}, ev["value"])
            lines.append(f"• {ev['member_name']} — {ev['player_name']}, {desc}")
        blocks.append("\n".join(lines))
    if entries:
        blocks.append(f"Week {week} leaderboard:\n" + " · ".join(
            f"{i}. {e['name']} {e['points']:.1f}"
            for i, e in enumerate(entries, 1)))
    if is_final and entries:
        blocks.append(f"{entries[0]['name']} takes Week {week}.")
        try:
            real, test = scoring.standings(con, season, through_week=week)
            table = real or test
            if table:
                blocks.append(
                    f"Season standings after Week {week}:\n" + " · ".join(
                        f"{i}. {n} {t:.1f}"
                        for i, (_id, n, t) in enumerate(table, 1)))
        except Exception:
            pass
    return "\n\n".join(blocks)


def _window_key_str(key) -> str:
    return f"{key[0].isoformat()}:{key[1]}"


def _ensure_news_posts(con, season: int, week: int, entries, member_lines):
    """Generate any missing League News auto posts for the week's closed
    windows. Returns (posts_by_window_key, active_post_id). Idempotent:
    posts are unique per (season, week, window); windows the admin
    deleted stay deleted via news_deleted_windows tombstones.
    """
    if not week or not entries:
        return {}, None, []
    try:
        existing = {r["window_key"]: r["id"] for r in con.execute(
            "SELECT id, window_key FROM news_posts "
            "WHERE season = ? AND week = ? AND window_key IS NOT NULL",
            (season, week))}
        deleted = {r["window_key"] for r in con.execute(
            "SELECT window_key FROM news_deleted_windows "
            "WHERE season = ? AND week = ?", (season, week))}
    except Exception:
        return {}, None, []  # news tables predate this deploy
    ordered = _week_windows(con, season, week, entries, member_lines)
    now = datetime.now(timezone.utc)
    changed = False
    for w in ordered:
        wk = _window_key_str(w["key"])
        if wk in existing or wk in deleted:
            continue
        # The final window is the week's record (and carries the season
        # standings), so it posts once closed even when the finale itself
        # scores nothing — a quiet Monday night must not swallow it.
        if now < w["close"] or (
                w is not ordered[-1]
                and not any(v > 0 for v in w["gains"].values())):
            continue
        is_final = w is ordered[-1]
        cur = con.execute(
            "INSERT INTO news_posts (season, week, window_key, kind, "
            "headline, body, author, created_at) VALUES (?, ?, ?, 'auto', "
            "?, ?, 'Prime5 Wire', ?)",
            (season, week, wk,
             _headline_for_window(week, w, is_final, season),
             _news_body_for_window(con, season, week, w, is_final,
                                   member_lines),
             w["close"].strftime("%Y-%m-%dT%H:%M:%SZ")))
        existing[wk] = cur.lastrowid
        changed = True
    if changed:
        con.commit()
    active = _active_window(ordered)
    active_id = None
    if active is not None:
        active_id = existing.get(_window_key_str(active["key"]))
    return existing, active_id, ordered


# ---- The Recap card ---------------------------------------------------
# One paragraph of sports-wire prose on the dashboard, between the
# ticker and MY PICKS, rewritten at each kickoff-window close (the
# final window's close makes it the full week recap). Before any
# window closes in the pick week it shows the most recent completed
# recap — normally the previous week's final, labeled as such — and
# hides entirely when nothing has completed yet (Week 1 pre-Thursday).
#
# The writer lives in app/recap.py behind write_recap(facts, con):
# facts in, paragraph out. Since 2026-12-12.3 the writer is an LLM
# (MODEL_PROVIDER preset, OpenAI default since 2026-12-15.1) when
# MODEL_API_KEY is set, with the v1 composition
# engine as the permanent fallback; LLM text is cached in recap_cache
# per season+week+window+member against a hash of the story facts, so
# the 60s poll never re-calls the API and a corrected score refreshes
# the text. Without a key the paragraph is composed deterministically
# from current data on each load, exactly as v1. Facts judge the
# leaderboard as of the window's end, like the ticker headline; the
# stat strip under the paragraph is live (this week's points so far,
# the Leg 1 challenge, season rank).
#
# The league judged is the member's own standings table (test table
# for test members — on staging that is everyone, CPU included; the
# real table in production), so the prose always agrees with the rank
# the dashboard shows. CPU members never sign in, so they never see a
# card. All scoring facts are stint-aware counted points, the same
# rule as every other scoring surface.

def _window_prose(key):
    """(subject, adverbial, short label) prose forms for a window key:
    ('Thursday night', 'Thursday night', 'Thursday night') or
    ('The Sunday early window', 'in the Sunday early window',
    'Sunday 1 PM')."""
    day, part = key
    wd = day.weekday()  # Mon=0 .. Sun=6
    if wd == 6:
        return {"early": ("The Sunday early window",
                          "in the Sunday early window", "Sunday 1 PM"),
                "late": ("The Sunday late window",
                         "in the Sunday late window", "Sunday 4 PM"),
                "night": ("Sunday night", "Sunday night",
                          "Sunday night")}[part]
    if wd == 0:
        if part == "night":
            return ("Monday night", "Monday night", "Monday night")
        return ("Monday", "on Monday", "Monday")
    if wd == 3:
        if part == "night":
            return ("Thursday night", "Thursday night", "Thursday night")
        return ("Thursday", "on Thursday", "Thursday")
    if wd == 5:
        return {"early": ("Saturday's early window",
                          "in Saturday's early window", "Saturday early"),
                "late": ("Saturday's late window",
                         "in Saturday's late window", "Saturday late"),
                "night": ("Saturday night", "Saturday night",
                          "Saturday night")}[part]
    if wd == 4:
        if part == "night":
            return ("Friday night", "Friday night", "Friday night")
        return ("Friday", "on Friday", "Friday")
    name = day.strftime("%A")
    if part == "night":
        return (f"{name} night", f"{name} night", f"{name} night")
    return (name, f"on {name}", name)


_NUM_WORDS = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five",
              6: "six", 7: "seven", 8: "eight", 9: "nine", 10: "ten"}


def _stat_phrase(stats) -> str:
    """Prose stat line for a counted stint: 'a sack and five tackles',
    'an interception', '2 sacks and 11 tackles'. Same stat order as
    _headline_desc; tackles spelled out to ten, and only named when
    they are the story (no big play, or four-plus of them)."""
    stats = stats or {}

    def g(k):
        try:
            return float(stats.get(k) or 0)
        except Exception:
            return 0.0

    parts = []
    if g("interceptions") >= 1 and g("def_tds") >= 1:
        parts.append("a pick-six")
    elif g("fumble_recoveries") >= 1 and g("def_tds") >= 1:
        parts.append("a scoop-and-score")
    elif g("def_tds") >= 1:
        parts.append("a defensive touchdown")
    if g("interceptions") >= 1 and "a pick-six" not in parts:
        n = g("interceptions")
        parts.append("an interception" if n == 1
                     else f"{n:g} interceptions")
    if g("safeties") >= 1:
        n = g("safeties")
        parts.append("a safety" if n == 1 else f"{n:g} safeties")
    if g("sacks") >= 0.5:
        n = g("sacks")
        parts.append("a sack" if n == 1 else
                     "half a sack" if n == 0.5 else f"{n:g} sacks")
    if g("forced_fumbles") >= 1:
        n = g("forced_fumbles")
        parts.append("a forced fumble" if n == 1
                     else f"{n:g} forced fumbles")
    if g("fumble_recoveries") >= 1 and "a scoop-and-score" not in parts:
        n = g("fumble_recoveries")
        parts.append("a fumble recovery" if n == 1
                     else f"{n:g} fumble recoveries")
    tackles = g("tackles")
    if tackles >= 1 and (not parts or tackles >= 4):
        n = int(tackles)
        word = _NUM_WORDS.get(n, str(n))
        parts.append(f"{word} tackle" if n == 1 else f"{word} tackles")
    if not parts:
        return "a scoreless line"
    if len(parts) == 1:
        return parts[0]
    return ", ".join(parts[:-1]) + f" and {parts[-1]}"


def _hit_past_verb(kind, desc) -> str:
    """Past-tense Leg 1 hit tail: 'recorded a sack', 'hit 5 tackles'."""
    if kind in ("sacks", "pass_defended"):
        return f"recorded {desc}"
    if kind == "turnover_play":
        return f"came up with {desc}"
    return f"hit {desc}"


def _recap_active_window(ordered, now):
    """Latest closed window with points in it, or the final window
    once closed even with none — _active_window with an injectable
    clock, so window selection is testable."""
    active = None
    for w in ordered:
        if now >= w["close"] and (
                w is ordered[-1]
                or any(v > 0 for v in w["gains"].values())):
            active = w
    return active


def _recap_facts(con, member, season, week, pick_week, w, is_final,
                 member_lines, rank, total, now):
    """The facts dict for app/recap.py's writer. Plain JSON-able data;
    every number the paragraph may use is in here, judged as of the
    window's end (remaining picks and Leg 1 status are current)."""
    mid, mname = member["id"], member["name"]
    entries = w["entries"]
    totals = {e["name"]: e["points"] for e in entries}
    first = _first_names(totals)

    # Dashboard prose calls CPU Smart "Vix" (Adam, 2026-12-12). The
    # underlying member name is unchanged everywhere else; only the
    # recap/Vix facts carry the display name.
    def display(name):
        return "Vix" if name == "CPU Smart" else name

    def display_first(name):
        return "Vix" if name == "CPU Smart" else first(name)

    def entry_fact(e):
        if e is None:
            return None
        return {"name": display(e["name"]),
                "first": display_first(e["name"]),
                "points": e["points"], "is_me": e["name"] == mname,
                "window_gain": w["gains"].get(e["name"], 0.0)}

    leader = entries[0] if entries else None
    runner = entries[1] if len(entries) > 1 else None
    top_score = leader["points"] if leader else 0.0
    tied = ([entry_fact(e) for e in entries if e["points"] == top_score]
            if top_score > 0 else [])
    if len(tied) < 2:
        tied = []
    before = {n: round(totals[n] - w["gains"].get(n, 0.0), 2)
              for n in totals}
    before_top = max(before.values()) if before else 0.0
    before_leaders = ([{"name": display(n),
                        "first": display_first(n)}
                       for n, v in before.items() if v == before_top]
                      if before_top > 0 else [])

    players = sorted((p for p in w["players"].values() if p["pts"] > 0),
                     key=lambda d: (-d["pts"], d["name"]))

    def player_fact(p):
        return {"name": p["name"], "pts": p["pts"],
                "phrase": _stat_phrase(p["stats"]),
                "owners_first": [display_first(o)
                                 for o in sorted(p["owners"])
                                 if o != mname],
                "mine": mname in p["owners"]}

    # The member's own counted lines this week / in this window.
    my_lines = member_lines.get(mname, [])
    my_window, had_window_pick = [], False
    for pid, pname, _team, _src, pts, stats in my_lines:
        ko = _db.player_kickoff(con, pid, season, week)
        got = _window_key(ko) if ko else None
        if got and got[0] == w["key"]:
            had_window_pick = True
            if pts > 0:
                my_window.append({"name": pname, "pts": pts,
                                  "phrase": _stat_phrase(stats)})
    my_window.sort(key=lambda d: -d["pts"])
    my_best_week = None
    scored = [(pts, pname, stats)
              for _pid, pname, _t, _s, pts, stats in my_lines if pts > 0]
    if scored:
        pts, pname, stats = max(scored, key=lambda t: t[0])
        my_best_week = {"name": pname, "pts": pts,
                        "phrase": _stat_phrase(stats)}
    my_week_points = totals.get(mname, 0.0)
    my_rank = 1 + sum(1 for e in entries if e["points"] > my_week_points)
    my_tied = (my_week_points > 0 and sum(
        1 for e in entries if e["points"] == my_week_points) > 1)

    # Picks still to play (live weeks only; a final has none left).
    remaining, remaining_base, remaining_bonus = [], [], []
    if not is_final and week == pick_week:
        try:
            bonus_map = _bonus.stint_bonus_map(con, mid, season, week)
        except Exception:
            bonus_map = {}
        groups = {}
        for st in scoring.member_week_stints(con, mid, season, week):
            if not st["active"]:
                continue
            ko = _db.player_kickoff(con, st["player_id"], season, week)
            got = _window_key(ko) if ko else None
            if not got or got[1] <= now:
                continue
            _subj, _adv, lab = _window_prose(got[0])
            groups.setdefault((got[1], lab), []).append(st["name"])
            (remaining_bonus if bonus_map.get(st["player_id"])
             else remaining_base).append(st["name"])
        remaining = [{"when": lab, "names": names}
                     for (_ko, lab), names in sorted(groups.items())]

    # Leg 1: this window's bankers, the week's bankers, my status.
    leg1 = None
    try:
        challenge = _bonus.challenge_for(con, season, week)
    except Exception:
        challenge = None
    if challenge:
        banked, hit_player, _val = _bonus.leg1_banked(
            con, mid, season, week, challenge)

        def banker_fact(ev):
            desc, _sing = _challenge_hit_desc(
                challenge["kind"],
                {ev.get("stat_key") or challenge["kind"]: ev["value"]},
                ev["value"])
            return {"first": display_first(ev["member_name"]),
                    "player": ev["player_name"], "desc": desc,
                    "is_me": ev["member_id"] == mid,
                    "hit_phrase": f"{ev['player_name']} "
                                  f"{_hit_past_verb(challenge['kind'], desc)}"}

        leg1 = {"label": challenge["label"],
                "short": challenge["label"].replace(" by one player", ""),
                "window_bankers": [banker_fact(ev)
                                   for ev in w.get("leg1") or []],
                "week_bankers": [banker_fact(ev) for ev in
                                 _bonus.leg1_events(con, season, week)],
                "my_banked": banked, "my_hit_player": hit_player}

    # Vix (CPU Smart) benchmark for the Leg 2 beat (base picks only).
    smart = None
    try:
        sid = _vs_cpu.smart_id(con)
    except Exception:
        sid = None
    if sid is not None and sid != mid:
        smart = {"my_base": _bonus.member_base_points(con, mid, season, week),
                 "smart_base": _bonus.member_base_points(con, sid, season, week)}

    # Season wrap for finals: standings through the recap week, so the
    # paragraph stays true to its moment even when read days later.
    season_fact = None
    if is_final:
        real, test = scoring.standings(con, season, through_week=week)
        is_test = bool(member["is_test"]) if "is_test" in member.keys() else False
        table = test if is_test else real
        for i, (tmid, _tname, ttotal) in enumerate(table):
            if tmid == mid:
                second = table[1] if len(table) > 1 else None
                season_fact = {
                    "my_rank": i + 1, "my_total": ttotal,
                    "is_leader": i == 0,
                    "leader_first": display_first(table[0][1]),
                    "gap": round(table[0][2] - ttotal, 2),
                    "chaser_first": (display_first(second[1])
                                     if second else None),
                    "lead_margin": (round(ttotal - second[2], 2)
                                    if second else None),
                }
                break

    subj, adv, lab = _window_prose(w["key"])
    # Object form for "headlined the Sunday early window".
    name_form = ("the " + subj[4:]) if subj.startswith("The ") else subj
    return {
        "seed": f"recap-{season}-{week}-{_window_key_str(w['key'])}-{mid}",
        # Cache identity for the LLM writer (app/recap.py); stripped
        # from the prompt, never part of the story. ("season" below
        # is the season-wrap fact, not the year.)
        "member_id": mid, "window_key": _window_key_str(w["key"]),
        "season_year": season,
        "week": week, "is_final": is_final,
        "is_previous": week != pick_week,
        "window_subj": subj, "window_adv": adv, "window_name": name_form,
        "window_label": lab,
        "leader": entry_fact(leader), "runner": entry_fact(runner),
        "margin": (round(leader["points"] - runner["points"], 2)
                   if leader and runner else 0.0),
        "tied": tied, "before_leaders": before_leaders,
        "top_player": player_fact(players[0]) if players else None,
        "second_player": player_fact(players[1]) if len(players) > 1 else None,
        "scorers": sum(1 for v in w["gains"].values() if v > 0),
        "members": len(entries),
        "leg1": leg1, "smart": smart, "season": season_fact,
        "me": {
            "first": first(mname),
            "week_points": my_week_points,
            "window_gain": w["gains"].get(mname, 0.0),
            "week_rank": my_rank, "tied_rank": my_tied,
            "pick_count": len(my_lines),
            "had_window_pick": had_window_pick,
            "my_best_window_pick": my_window[0] if my_window else None,
            "my_best_week_pick": my_best_week,
            "remaining": remaining,
            "remaining_base_names": remaining_base,
            "remaining_bonus_names": remaining_bonus,
            "season_rank": rank, "season_total": total,
        },
    }


def _vix_facts(con, member, season, week, w, ordered, is_final,
               member_lines, recap_facts, vs_cpu):
    """Facts for Vix's one line under the recap (app/recap.py
    write_vix). Scores are week totals as of this window's end, so
    the line is stable across polls and caches like the recap."""
    totals = {e["name"]: e["points"] for e in w["entries"]}
    lines = member_lines.get("Vix")
    if lines is None:
        # Vix may not be in the member's standings table (production
        # real table); fetch her lines directly.
        try:
            sid = _vs_cpu.smart_id(con)
        except Exception:
            sid = None
        lines = (scoring.member_week_points(con, sid, season, week)[1]
                 if sid is not None else [])
    allowed = set()
    for ow in ordered:
        allowed.add(ow["key"])
        if ow["key"] == w["key"]:
            break
    vix_points = totals.get("Vix")
    if vix_points is None:
        vix_points = 0.0
        for pid, _pname, _t, _s, pts, _stats in lines:
            ko = _db.player_kickoff(con, pid, season, week)
            got = _window_key(ko) if ko else None
            if got and got[0] in allowed:
                vix_points = round(vix_points + pts, 2)
    top = None
    for pid, pname, _t, _s, pts, stats in lines:
        if pts <= 0:
            continue
        ko = _db.player_kickoff(con, pid, season, week)
        got = _window_key(ko) if ko else None
        if got and got[0] == w["key"] and (
                top is None or pts > top["pts"]):
            top = {"name": pname, "pts": pts,
                   "phrase": _stat_phrase(stats)}
    me = recap_facts.get("me") or {}
    remaining_names = [n for g in (me.get("remaining") or [])
                       for n in (g.get("names") or [])]
    record = None
    if vs_cpu and vs_cpu.get("opted_in"):
        wins = losses = 0
        try:
            wins_s, losses_s = str(vs_cpu.get("record", "0-0")).split("-")
            wins, losses = int(wins_s), int(losses_s)
        except Exception:
            pass
        record = {"wins": wins, "losses": losses,
                  "ties": vs_cpu.get("ties") or 0,
                  "streak": vs_cpu.get("streak_label"),
                  "opt_in_week": vs_cpu.get("opt_in_week")}
    member_points = me.get("week_points") or 0.0
    return {
        "seed": f"vix-{season}-{week}-{_window_key_str(w['key'])}"
                f"-{member['id']}",
        "member_id": member["id"],
        "window_key": _window_key_str(w["key"]),
        "season_year": season, "week": week, "is_final": is_final,
        "window_name": recap_facts.get("window_name"),
        "window_label": recap_facts.get("window_label"),
        "member_first": me.get("first"),
        "member_week_points": member_points,
        "vix_week_points": vix_points,
        "margin": round(vix_points - member_points, 2),
        "vix_top_player": top,
        "member_best_window_pick": me.get("my_best_window_pick"),
        "remaining_names": remaining_names,
        "leg1": ({"short": (recap_facts.get("leg1") or {}).get("short"),
                  "my_banked": bool((recap_facts.get("leg1") or {})
                                    .get("my_banked"))}
                 if recap_facts.get("leg1") else None),
        "vs_record": record,
    }


def _window_recap_text(con, member, season, week, pick_week, ordered, w,
                       member_lines, rank, total, now, vs_cpu=None):
    """(label, paragraph, vix_line) for one specific window — the
    shared core of the dashboard card and Telegram recap delivery
    (2026-12-12.10), so the message a member gets is the same text
    the card shows, through the same writer/cache."""
    is_final = w is ordered[-1]
    facts = _recap_facts(con, member, season, week, pick_week, w,
                         is_final, member_lines, rank, total, now)
    label = (f"Week {week} final" if is_final
             else f"{facts['window_label']} · Week {week}")
    vix_line = None
    try:
        vix_line = _recap.write_vix(
            _vix_facts(con, member, season, week, w, ordered,
                       is_final, member_lines, facts, vs_cpu), con)
    except Exception:
        vix_line = None
    return label, _recap.write_recap(facts, con), vix_line


def _pick_week_at(con, season, now):
    """current_pick_week's rule with an injectable clock: earliest
    week whose last kickoff is still in the future (+4h grace), else
    the last week with games."""
    from datetime import timedelta
    rows = con.execute(
        "SELECT week, MAX(kickoff_utc) AS last FROM games "
        "WHERE season = ? GROUP BY week ORDER BY week", (season,)
    ).fetchall()
    for r in rows:
        try:
            last = datetime.fromisoformat(
                str(r["last"]).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            continue
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        if last + timedelta(hours=4) > now:
            return r["week"]
    return rows[-1]["week"] if rows else 1


def recap_delivery_windows(con, season, now):
    """Closed, recap-eligible windows for Telegram delivery
    (2026-12-12.10), oldest first: the pick week and the week before
    it (the final's late-night hold releases Tuesday morning, after
    the pick week has rolled). A non-final window is eligible only
    for a standings table it actually scored in — a scoreless window
    never becomes a recap, same rule as the card; the final window
    is eligible for both tables once closed. Each entry:
    {week, pick_week, window_key, label, close, is_final,
    scored_by_test: {0: bool, 1: bool}}."""
    pick_week = _pick_week_at(con, season, now)
    out = []
    for week in (pick_week - 1, pick_week):
        if week < 1:
            continue
        by_key = {}
        for is_test in (0, 1):
            members = [(r["id"], r["name"]) for r in con.execute(
                "SELECT id, name FROM members "
                "WHERE COALESCE(is_active, 1) = 1 "
                "AND COALESCE(is_test, 0) = ? ORDER BY name",
                (is_test,))]
            entries, member_lines = [], {}
            for i, n in members:
                pts, lines = scoring.member_week_points(
                    con, i, season, week)
                entries.append({"name": n, "points": pts})
                member_lines[n] = lines
            ordered = _week_windows(con, season, week, entries,
                                    member_lines)
            for w in ordered:
                wk = _window_key_str(w["key"])
                entry = by_key.setdefault(wk, {
                    "week": week, "pick_week": pick_week,
                    "window_key": wk, "close": w["close"],
                    "is_final": w is ordered[-1],
                    "scored_by_test": {0: False, 1: False},
                    "_key": w["key"],
                })
                if any(v > 0 for v in w["gains"].values()):
                    entry["scored_by_test"][is_test] = True
        for entry in sorted(by_key.values(), key=lambda e: e["close"]):
            if now < entry["close"]:
                continue
            _subj, _adv, lab = _window_prose(entry.pop("_key"))
            entry["label"] = (f"Week {week} final" if entry["is_final"]
                              else f"{lab} · Week {week}")
            out.append(entry)
    return out


def member_window_recap(con, member, season, week, pick_week,
                        window_key, now):
    """{label, text, vix_line} for one member and one window, or
    None when the window doesn't exist. Rank/total are the member's
    standings line through the recap week; the vs-CPU record follows
    the dashboard's closed-weeks rule."""
    mid, mname = member["id"], member["name"]
    is_test = bool(member["is_test"]) if "is_test" in member.keys() else False
    members = [(r["id"], r["name"]) for r in con.execute(
        "SELECT id, name FROM members WHERE COALESCE(is_active, 1) = 1 "
        "AND COALESCE(is_test, 0) = ? ORDER BY name",
        (1 if is_test else 0,))]
    if not any(i == mid for i, _n in members):
        members.append((mid, mname))
    entries, member_lines = [], {}
    for i, n in members:
        pts, lines = scoring.member_week_points(con, i, season, week)
        entries.append({"name": n, "points": pts})
        member_lines[n] = lines
    ordered = _week_windows(con, season, week, entries, member_lines)
    w = next((x for x in ordered
              if _window_key_str(x["key"]) == window_key), None)
    if w is None:
        return None
    rank, total = 1, 0.0
    try:
        real, test = scoring.standings(con, season, through_week=week)
        for i, (tmid, _tname, ttotal) in enumerate(
                test if is_test else real):
            if tmid == mid:
                rank, total = i + 1, ttotal
                break
    except Exception:
        pass
    vs_cpu = None
    try:
        vs_cpu = _vs_cpu.member_vs_cpu(
            con, mid, season,
            _vs_cpu.closed_record_week(con, season, week))
    except Exception:
        vs_cpu = None
    label, text, vix_line = _window_recap_text(
        con, member, season, week, pick_week, ordered, w,
        member_lines, rank, total, now, vs_cpu=vs_cpu)
    return {"label": label, "text": text, "vix_line": vix_line}


def _week_analytics(con, season, pick_week, members):
    """{member_name: analytics} for the open pick week, or {}.

    Banked = points already scored this week; remaining = active
    picks whose game has not kicked off, at their Adj projection.
    """
    try:
        through = max(1, pick_week - 1)
        rows = scoring.projections(con, season, through)
        matchup.annotate_rows(con, season, pick_week, through, rows,
                              scoring.scoring_map(con))
        adj = {r["player_id"]: r.get("adj_pts", r["proj_pts"])
               for r in rows}
        now = datetime.now(timezone.utc)
        field = []
        for mid, name in members:
            pts, lines = scoring.member_week_points(
                con, mid, season, pick_week)
            remaining = []
            for pid, _pn, _pt, _src, _p, _st in lines:
                ko = _db.player_kickoff(con, pid, season, pick_week)
                if not ko:
                    continue
                try:
                    ko_dt = datetime.fromisoformat(ko)
                except (TypeError, ValueError):
                    continue
                if ko_dt.tzinfo is None:
                    ko_dt = ko_dt.replace(tzinfo=timezone.utc)
                if ko_dt > now and pid in adj:
                    remaining.append((pid, adj[pid]))
            field.append({"name": name, "banked": pts,
                          "remaining": remaining})
        if not any(m["remaining"] for m in field):
            return {}
        return _analytics.simulate(field)
    except Exception:
        return {}


def _recap_card(con, member, season, pick_week, week_total, rank, total,
                bonus, now=None, vs_cpu=None):
    """The dashboard recap card dict {label, text, strip}, or None when
    no window has completed yet. The strip is live current-week data;
    the paragraph is the most recent completed window's story."""
    now = now or datetime.now(timezone.utc)
    mid, mname = member["id"], member["name"]
    is_test = bool(member["is_test"]) if "is_test" in member.keys() else False
    members = [(r["id"], r["name"]) for r in con.execute(
        "SELECT id, name FROM members WHERE COALESCE(is_active, 1) = 1 "
        "AND COALESCE(is_test, 0) = ? ORDER BY name",
        (1 if is_test else 0,))]
    if not any(i == mid for i, _n in members):
        members.append((mid, mname))
    for week in (pick_week, pick_week - 1):
        if week < 1:
            continue
        entries, member_lines = [], {}
        for i, n in members:
            pts, lines = scoring.member_week_points(con, i, season, week)
            entries.append({"name": n, "points": pts})
            member_lines[n] = lines
        ordered = _week_windows(con, season, week, entries, member_lines)
        if not ordered:
            continue
        active = _recap_active_window(ordered, now)
        if active is None:
            continue
        label, text, vix_line = _window_recap_text(
            con, member, season, week, pick_week, ordered, active,
            member_lines, rank, total, now, vs_cpu=vs_cpu)
        challenge_label = ((bonus or {}).get("challenge") or {}).get(
            "label", "")
        return {
            "label": label,
            "text": text,
            "vix_line": vix_line,
            # Deduped 2026-12-12.4: season rank/points live in the
            # status strip only; the recap strip keeps week + Leg 1.
            "strip": {
                "week_points": week_total,
                "leg1_short": (challenge_label.replace(
                    " by one player", "") or None),
                "leg1_banked": bool(bonus and bonus["leg1"]["banked"]),
                # Analytics for the open week (Adam, Dec 16, 2026):
                # win chance, beat-Vix chance, projection, projected
                # finish. Model estimate; None once the week is done.
                "analytics": _week_analytics(
                    con, season, pick_week, members).get(mname),
                "analytics_week": pick_week,
            },
        }
    return None


def _hit_stat_key(kind, stats):
    """The stat column that cleared the challenge, for the event row.

    For a turnover_play the value is a composite, so name the actual
    stat (interception / forced fumble / fumble recovery); every other
    kind reads its own column.
    """
    if kind == "turnover_play":
        for col in _bonus.TURNOVER_COLS:
            if (stats or {}).get(col) or 0:
                return col
        return "turnover_play"
    return kind


def _observe_leg1_banks(con, season: int, week: int, include_test: bool):
    """Detect first-time Leg 1 banks for the week, record them, and post
    the quick Prime5 Wire announcement per banker.

    Lazy, like _ensure_news_posts: runs during ticker build (every
    dashboard load), not as a scheduled job. Idempotent — one event row
    and one announcement post per member per week (UNIQUE on the event
    row; a second process racing the same bank hits INSERT OR IGNORE).
    Banks are detectable live for tackles, sacks and turnover plays;
    solo_tackles / pass_defended only register once finals land. The
    event's window is the hit player's game kickoff window, and
    candidates are recorded in window order so the banker order (id)
    reads chronologically. Returns the week's events, first banker
    first. Never raises — the ticker must never break over challenge
    news. (Choice over the poller: the ticker build is where recaps
    already happen lazily, and banks need to surface within a minute of
    the threshold being crossed, not on the 15-minute poller cycle.)
    """
    try:
        challenge = _bonus.challenge_for(con, season, week)
        if not challenge:
            return []
        existing = _bonus.leg1_events(con, season, week)
        seen = {e["member_id"] for e in existing}
        where = ("WHERE COALESCE(is_active, 1) = 1 " if include_test
                 else "WHERE COALESCE(is_test, 0) = 0 "
                 "AND COALESCE(is_active, 1) = 1 ")
        names = {r["id"]: r["name"] for r in con.execute(
            "SELECT id, name FROM members " + where)}
        first = _first_names({n: 0.0 for n in names.values()})
        cands = []
        for mid, name in names.items():
            if mid in seen:
                continue
            hit = _bonus.leg1_hit(con, mid, season, week, challenge)
            if not hit:
                continue
            ko = _db.player_kickoff(con, hit["player_id"], season, week)
            got = _window_key(ko) if ko else None
            if not got:
                continue
            cands.append((got[1], mid, name, hit, _window_key_str(got[0])))
        cands.sort(key=lambda c: (c[0], c[2]))
        changed = False
        for _ko, mid, name, hit, wk in cands:
            rank = len(existing) + 1  # recorded events are all earlier
            first_banker = (first(existing[0]["member_name"]) if existing
                            else first(cands[0][2]))
            stat_key = _hit_stat_key(challenge["kind"], hit["stats"])
            now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            cur = con.execute(
                "INSERT OR IGNORE INTO bonus_leg1_events "
                "(season, week, member_id, player_id, player_name, value, "
                "window_key, stat_key, observed_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (season, week, mid, hit["player_id"], hit["name"],
                 hit["value"], wk, stat_key, now))
            if cur.rowcount != 1:
                continue  # another process recorded it first
            ev = {"season": season, "week": week, "member_id": mid,
                  "member_name": name, "player_id": hit["player_id"],
                  "player_name": hit["name"], "value": hit["value"],
                  "window_key": wk, "stat_key": stat_key}
            post = con.execute(
                "INSERT INTO news_posts (season, week, window_key, kind, "
                "headline, body, author, created_at) VALUES (?, ?, NULL, "
                "'leg1', ?, ?, 'Prime5 Wire', ?)",
                (season, week,
                 _leg1_post_headline(season, week, ev, rank, first_banker,
                                     first, challenge),
                 _leg1_post_body(season, week, ev, challenge), now))
            con.execute(
                "UPDATE bonus_leg1_events SET post_id = ? "
                "WHERE season = ? AND week = ? AND member_id = ?",
                (post.lastrowid, season, week, mid))
            ev["id"] = cur.lastrowid
            ev["post_id"] = post.lastrowid
            existing.append(ev)
            changed = True
        if changed:
            con.commit()
        return existing
    except Exception:
        try:
            con.rollback()
        except Exception:
            pass
        import traceback
        traceback.print_exc()
        return []


def _ticker_data(con, season: int, include_test: bool = False) -> dict:
    """Live points data: current (latest-scored) week.

    Uses the latest week with stats rows (what the 15-min poller updates).
    Test members are excluded from the ticker, except on staging where
    they are included so the ticker is visible during the test pass.
    """
    wrow = con.execute(
        "SELECT MAX(week) AS w FROM weekly_stats WHERE season = ?", (season,)
    ).fetchone()
    week = wrow["w"] or 0
    pick_week = _db.current_pick_week(con, season)
    if not week:
        week = pick_week
    elif pick_week != week:
        # Live scoring: while the pick week's games are in progress (or
        # before the batch feed publishes), its live_stats rows are fresher
        # than last week's finals.
        try:
            has_live = con.execute(
                "SELECT 1 FROM live_stats WHERE season = ? AND week = ? LIMIT 1",
                (season, pick_week),
            ).fetchone()
        except Exception:
            has_live = None  # live_stats table predates this deploy
        if has_live:
            week = pick_week
    entries = []
    member_lines = {}
    where = ("WHERE COALESCE(is_active, 1) = 1 " if include_test
             else "WHERE COALESCE(is_test, 0) = 0 AND COALESCE(is_active, 1) = 1 ")
    for m in con.execute(
        "SELECT id, name FROM members " + where + "ORDER BY name"
    ):
        pts, lines = scoring.member_week_points(con, m["id"], season, week)
        entries.append({"name": m["name"], "points": pts})
        member_lines[m["name"]] = lines
    entries.sort(key=lambda e: e["points"], reverse=True)
    # "LIVE" while any game of this week has kicked off and it's the
    # current pick week (i.e. games may still be in progress).
    live = False
    games = con.execute(
        "SELECT kickoff_utc FROM games WHERE season = ? AND week = ?",
        (season, week),
    ).fetchall()
    if games and week == _db.current_pick_week(con, season):
        now = datetime.now(timezone.utc)
        for g in games:
            ko = datetime.fromisoformat(g["kickoff_utc"])
            if ko.tzinfo is None:
                ko = ko.replace(tzinfo=timezone.utc)
            if ko <= now:
                live = True
                break
    try:
        from zoneinfo import ZoneInfo
        stamp = datetime.now(ZoneInfo("America/New_York")).strftime("%-I:%M %p ET")
    except Exception:
        stamp = datetime.now(timezone.utc).strftime("%H:%M UTC")
    # Completed Leg 1 challenges: observe any banks first, so the
    # headline fold-in and the recap bodies in this same build see them.
    leg1_events = _observe_leg1_banks(con, season, week, include_test)
    try:
        headline = _ticker_headline(con, season, week, entries, member_lines)
    except Exception:
        import traceback
        traceback.print_exc()
        headline = ""  # the ticker must never break over a headline
    headline_id = None
    posted, ordered = {}, []
    if headline:
        try:
            posted, headline_id, ordered = _ensure_news_posts(
                con, season, week, entries, member_lines)
        except Exception:
            headline_id = None  # link is a bonus; the headline still shows
    # Recent substitutions in the same week, newest first: every completed
    # sub scrolls in the ticker with a SUB tag, alongside the headline.
    # Same test-member rule as the entries: staging shows test members so
    # the feature is visible during the test pass, production hides them.
    # Once a window's report is out (published, or deleted by the admin),
    # that window's subs leave the ticker — the report is the record now.
    reported = set()
    sub_news = []
    try:
        reported = set()
        try:
            for r in con.execute(
                    "SELECT window_key FROM news_posts "
                    "WHERE season = ? AND week = ? AND window_key IS NOT NULL",
                    (season, week)):
                reported.add(r["window_key"])
            for r in con.execute(
                    "SELECT window_key FROM news_deleted_windows "
                    "WHERE season = ? AND week = ?", (season, week)):
                reported.add(r["window_key"])
        except Exception:
            reported = set()
        test_filter = ("AND COALESCE(m.is_active, 1) = 1 " if include_test
                       else "AND COALESCE(m.is_test, 0) = 0 AND COALESCE(m.is_active, 1) = 1 ")
        for s in con.execute(
                "SELECT s.out_player_id, s.game_label, m.name AS member_name, "
                "po.name AS out_name, pi.name AS in_name "
                "FROM weekly_subs s JOIN members m ON m.id = s.member_id "
                "JOIN players po ON po.player_id = s.out_player_id "
                "JOIN players pi ON pi.player_id = s.in_player_id "
                "WHERE s.season = ? AND s.week = ? " + test_filter +
                "ORDER BY s.subbed_at DESC LIMIT 20",
                (season, week)):
            ko = _db.player_kickoff(con, s["out_player_id"], season, week)
            got = _window_key(ko) if ko else None
            if got and _window_key_str(got[0]) in reported:
                continue
            text = f"{s['member_name']} subs {s['out_name']} → {s['in_name']}"
            if s["game_label"]:
                text += f" ({s['game_label']})"
            sub_news.append({"text": text})
            if len(sub_news) >= 5:
                break
    except Exception:
        sub_news = []  # the ticker must never break over sub news
    # Completed Leg 1 challenges in this week, newest first: one ticker
    # item per banker, tagged COMPLETED CHALLENGE. Same test-member rule
    # as subs, same cap of 5, and the same rule that items leave once
    # their window's report is published — the report becomes the record.
    leg1_news = []
    try:
        challenge = _bonus.challenge_for(con, season, week)
        totals = {e["name"]: e["points"] for e in entries}
        first = _first_names(totals)
        by_id = sorted(leg1_events, key=lambda e: e["id"])
        rank_of = {e["id"]: i + 1 for i, e in enumerate(by_id)}
        first_banker = first(by_id[0]["member_name"]) if by_id else ""
        for ev in sorted(leg1_events, key=lambda e: e["id"], reverse=True):
            if ev["window_key"] in reported:
                continue
            leg1_news.append({
                "text": _leg1_ticker_text(
                    season, week, ev, rank_of[ev["id"]], first_banker,
                    first, challenge)})
            if len(leg1_news) >= 5:
                break
    except Exception:
        leg1_news = []  # the ticker must never break over challenge news
    # Correction notices: stat drops in the most recently reported window
    # scroll in the ticker (linking to the amended post) until the next
    # window's report goes out. Older corrections stay in their posts.
    corrections = []
    try:
        latest_key, latest_id = None, None
        for w in ordered:
            wk = _window_key_str(w["key"])
            if wk in posted:
                latest_key, latest_id = wk, posted[wk]
        if latest_key:
            for r in con.execute(
                    "SELECT c.*, p.name AS pname FROM stat_corrections c "
                    "JOIN players p ON p.player_id = c.player_id "
                    "WHERE c.season = ? AND c.week = ? "
                    "ORDER BY c.detected_at DESC LIMIT 10",
                    (season, week)):
                ko = _db.player_kickoff(con, r["player_id"], season, week)
                got = _window_key(ko) if ko else None
                if not got or _window_key_str(got[0]) != latest_key:
                    continue
                label = _CORRECTION_STAT_LABELS.get(
                    r["stat_key"], r["stat_key"])
                corrections.append({
                    "text": f"{r['pname']}'s {label} corrected "
                            f"({r['old_total']:g} → {r['new_total']:g})",
                    "post_id": latest_id})
                if len(corrections) >= 3:
                    break
    except Exception:
        corrections = []  # the ticker must never break over corrections
    return {"week": week, "entries": entries, "live": live,
            "updated": stamp, "headline": headline,
            "headline_id": headline_id, "sub_news": sub_news,
            "leg1_news": leg1_news, "corrections": corrections}


@app.get("/ticker.json")
def ticker_json(request: Request):
    con = _db.connect()
    season = _db.current_season(con)
    data = _ticker_data(con, season, include_test=_is_staging_host(request.headers.get("host", "")))
    con.close()
    return JSONResponse(data)


_SUMMARY_PLAYS = {
    "sacks": ("Sack", "Sacks"),
    "interceptions": ("Interception", "Interceptions"),
    "forced_fumbles": ("Forced fumble", "Forced fumbles"),
    "fumble_recoveries": ("Fumble recovery", "Fumble recoveries"),
    "safeties": ("Safety", "Safeties"),
    "def_tds": ("Defensive TD", "Defensive TDs"),
}


def _et_event_label(iso_ts):
    """'Thu 9:41 PM' in Eastern for a scoring event timestamp."""
    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        from zoneinfo import ZoneInfo
        return dt.astimezone(ZoneInfo("America/New_York")).strftime("%a %-I:%M %p")
    except Exception:
        return ""


def _scoring_summary(con, mid, season, week, limit=12):
    """The member's scoring plays for the week, newest first.

    Built from scoring_events (the same feed as the scoring popups),
    but only the plays that actually counted: a play is kept only if it
    falls inside the player's active stint — past his entry snapshot
    and no further than his sub-out snapshot. So a subbed-out player's
    later plays don't show (they scored nothing for the member), and a
    replacement's pre-entry plays don't either. Cumulative totals are
    the bounds, so poller timing can't misplace a play. Big plays stay
    individual; tackle events are grouped per player so the list isn't
    drowned in +0.1 rows. Finally, each player+stat is clamped to the
    stint's own stat points: the event ledger only records climbs, so
    after a downward revision or a feed switch it can sum higher than
    what the stint counted, and the summary must never show more than
    the points that count.
    """
    stints = scoring.member_week_stints(con, mid, season, week)
    by_pid = {s["player_id"]: s for s in stints}
    if not by_pid:
        return []
    cfg = scoring.scoring_map(con)
    # Clamp: the event ledger only ever records climbs, so after any
    # downward revision (or a feed switch, e.g. Tank01 -> nflverse) the
    # summed events can exceed what the stint actually counted. Cap each
    # player+stat at the stint's own stat points, so the summary never
    # shows more than the points that count.
    caps = {}
    for s in stints:
        for k, d in s["stats"].items():
            caps[(s["player_id"], k)] = max(0.0, round(d * cfg.get(k, 0), 2))
    ph = ",".join("?" * len(by_pid))
    rows = con.execute(
        "SELECT e.player_id, e.stat_key, e.old_total, e.new_total, "
        "e.points_delta, e.created_at, p.name, p.team "
        "FROM scoring_events e JOIN players p ON p.player_id = e.player_id "
        f"WHERE e.season = ? AND e.week = ? AND e.player_id IN ({ph}) "
        "ORDER BY e.created_at DESC",
        (season, week, *by_pid.keys())).fetchall()
    out, tackles = [], {}
    for r in rows:
        st = by_pid[r["player_id"]]
        if not scoring.stint_counts_event(st, r["stat_key"], r["new_total"]):
            continue
        delta = round(r["new_total"] - r["old_total"], 2)
        if r["stat_key"] == "tackles":
            g = tackles.setdefault(r["player_id"], {
                "name": r["name"], "team": r["team"], "big": False,
                "count": 0.0, "points": 0.0, "at": r["created_at"]})
            g["count"] += delta
            g["points"] = round(g["points"] + r["points_delta"], 2)
            continue
        sing, plur = _SUMMARY_PLAYS.get(
            r["stat_key"], (r["stat_key"], r["stat_key"]))
        play = sing if delta <= 1 else f"{plur} ×{delta:g}"
        out.append({"name": r["name"], "team": r["team"], "big": True,
                    "play": play, "points": r["points_delta"],
                    "at": r["created_at"], "pid": r["player_id"],
                    "stat": r["stat_key"]})
    # Clamp big plays per player+stat: drop the oldest rows first until
    # the group's summed points fit the stint's cap.
    big_by_key: dict = {}
    for e in out:
        big_by_key.setdefault((e["pid"], e["stat"]), []).append(e)
    drop_ids = set()
    for (pid, stat), rows in big_by_key.items():
        cap = caps.get((pid, stat))
        if cap is None:
            continue
        total = round(sum(r["points"] for r in rows), 2)
        if total <= cap + 1e-9:
            continue
        for r in sorted(rows, key=lambda r: r["at"]):
            if total <= cap + 1e-9:
                break
            drop_ids.add(id(r))
            total = round(total - r["points"], 2)
    out = [e for e in out if id(e) not in drop_ids]
    for e in out:
        e.pop("pid", None)
        e.pop("stat", None)
    for pid, g in tackles.items():
        cap = caps.get((pid, "tackles"))
        if cap is not None:
            if g["points"] > cap + 1e-9:
                g["points"] = cap
            tdelta = by_pid[pid]["stats"].get("tackles", 0) or 0
            if g["count"] > tdelta:
                g["count"] = tdelta
        n = g.pop("count")
        g["play"] = "Tackle" if n == 1 else f"Tackles ×{n:g}"
        out.append(g)
    out.sort(key=lambda e: e["at"], reverse=True)
    for e in out:
        e["when"] = _et_event_label(e.pop("at"))
    return out[:limit]


def _session_member(con, request):
    """members row for the pick-link session, or None."""
    token = _request_pick_token(request)
    if not token:
        return None
    return con.execute(
        "SELECT * FROM members WHERE pick_token = ?", (token,)).fetchone()


def _why_changed(con, mid, season, week, limit=30):
    """The member's own audit trail for a week, newest first.

    Two precise sources, one list: the member's own pick/sub events
    (member_id = mid) plus stat events for the players in the member's
    stints, kept only when the movement falls inside the stint window
    (same rule as the scoring summary, so a subbed-out player's later
    plays and a replacement's pre-entry plays never appear). Stat
    events are league-wide rows (member_id NULL); the stint filter is
    what makes them "mine".
    """
    try:
        stints = scoring.member_week_stints(con, mid, season, week)
    except Exception:
        return []
    by_pid = {s["player_id"]: s for s in stints}
    try:
        names = {r["player_id"]: r["name"] for r in con.execute(
            "SELECT player_id, name FROM players")}
    except Exception:
        names = {}
    try:
        own = con.execute(
            "SELECT * FROM audit_events WHERE season = ? AND week = ? "
            "AND member_id = ? ORDER BY created_at DESC, id DESC",
            (season, week, mid)).fetchall()
        stat_rows = []
        if by_pid:
            ph = ",".join("?" * len(by_pid))
            stat_rows = con.execute(
                "SELECT * FROM audit_events WHERE season = ? AND week = ? "
                "AND member_id IS NULL "
                "AND kind IN ('stat_observed','stat_corrected','feed_switched') "
                f"AND player_id IN ({ph}) ORDER BY created_at DESC, id DESC",
                (season, week, *by_pid.keys())).fetchall()
    except Exception:
        return []  # audit_events predates this deploy
    lines = []
    for r in list(own) + list(stat_rows):
        d = dict(r)
        if d["kind"] in _audit.STAT_KINDS:
            st = by_pid.get(d["player_id"])
            if st is None:
                continue
            if d["stat_key"] and d["new_value"] is not None:
                if not scoring.stint_counts_event(
                        st, d["stat_key"], d["new_value"]):
                    continue
        f = _audit.format_event(d, names)
        lines.append({"when": _et_event_label(d["created_at"]),
                      "text": f["text"], "points": f["points"],
                      "tag": f["tag"],
                      "sort": d["created_at"]})
    lines.sort(key=lambda e: e["sort"], reverse=True)
    for e in lines:
        e.pop("sort", None)
    return lines[:limit]


def _dashboard_context(con, request):
    """Dashboard context for a signed-in member, or None.

    Signed in = pick-link session cookie or staging pick cookie resolves
    to a members row.
    Rank includes the live week when it has data (same as the ticker).
    """
    token = _request_pick_token(request)
    if not token:
        return None
    m = con.execute(
        "SELECT * FROM members WHERE pick_token = ?", (token,)).fetchone()
    if not m:
        return None
    mid = m["id"]
    season = _db.current_season(con)
    pick_week = _db.current_pick_week(con, season)
    wrow = con.execute(
        "SELECT MAX(week) AS w FROM weekly_stats WHERE season = ?", (season,)).fetchone()
    try:
        lrow = con.execute(
            "SELECT MAX(week) AS w FROM live_stats WHERE season = ?", (season,)).fetchone()
        live_max = lrow["w"] or 0
    except Exception:
        live_max = 0
    through_week = max(wrow["w"] or 0, live_max)

    # Rank (same table the standings page would put them in).
    table_now, test_table = scoring.standings(con, season, through_week)
    table = test_table if m["is_test"] else table_now
    rank = total = None
    leader_name, leader_total = "", 0.0
    for i, (tmid, tname, ttotal) in enumerate(table):
        if i == 0:
            leader_name, leader_total = tname, ttotal
        if tmid == mid:
            rank, total = i + 1, ttotal

    # Season pie: per-player points across the ranked weeks.
    season_by_player = {}
    for w in range(1, through_week + 1):
        _, lines = scoring.member_week_points(con, mid, season, w)
        for pid, pname, pteam, _src, pts, _st in lines:
            d = season_by_player.setdefault(
                pid, {"name": pname, "team": pteam, "points": 0.0})
            d["points"] = round(d["points"] + pts, 2)
    season_pie = sorted(season_by_player.values(),
                        key=lambda d: d["points"], reverse=True)
    if len(season_pie) > 5:
        # Top 5 contributors only; everyone else folds into one "Other"
        # slice so the donut still adds up to the true season total.
        rest = round(sum(d["points"] for d in season_pie[5:]), 2)
        season_pie = season_pie[:5]
        if rest > 0:
            season_pie.append({"name": "Other", "team": "", "points": rest})

    # This week: picks with live game status (stints include live subs).
    stints = scoring.member_week_stints(con, mid, season, pick_week)
    week_total = round(sum(s["points"] for s in stints), 2)
    sub_rows = scoring.week_subs(con, mid, season, pick_week)
    subs_left = max(0, scoring.MAX_SUBS - len(sub_rows))
    states = _gamestate.fetch_states(pick_week, con)
    now = datetime.now(timezone.utc)
    picks, next_lock = [], None
    try:
        bonus_map = _bonus.stint_bonus_map(con, mid, season, pick_week)
    except Exception:
        bonus_map = {}
    try:
        _names = {r["player_id"]: r["name"] for r in con.execute(
            "SELECT player_id, name FROM players")}
    except Exception:
        _names = {}
    receipts = []
    injuries = _injuries_map(con)
    for st in stints:
        pid, pname, pteam = st["player_id"], st["name"], st["team"]
        pts = st["points"]
        status, label = _pick_game_label(
            pteam, states, _db.player_kickoff(con, pid, season, pick_week))
        prow = con.execute(
            "SELECT * FROM players WHERE player_id = ?", (pid,)).fetchone()
        # SUB button: same liveness as the sub validation — the feed's
        # "live" state, or the kickoff window when the feed is empty.
        # The display status alone hid the button whenever the feed
        # was down (Week 12: no button all week).
        live, _ = (_sub_game_live(con, prow, season, pick_week, states)
                   if prow else (False, None))
        picks.append({
            "name": pname, "team": pteam, "src": st["source"],
            "player_id": pid, "points": pts, "status": status, "label": label,
            "chip": injuries.get(pid) or scoring.status_chip(
                prow["status"] if prow else ""),
            "auto": st.get("pick_source") == "auto",
            "is_bonus": bool(bonus_map.get(pid, False)),
            "subbed_out": not st["active"],
            "out_label": st["sub"]["game_label"] if st["sub"] else None,
            "in_label": (st["opened_by"]["game_label"]
                         if st["opened_by"] else None),
            "can_sub": bool(st["active"] and live and subs_left > 0),
        })
        # Lock receipt for this row (popup data): picked-at, locked-at,
        # source, and sub history. Sub-ins entered via sub, not via pick.
        if st["source"] == "sub" and st["opened_by"] is not None:
            op = st["opened_by"]
            receipts.append({
                "name": pname, "team": pteam,
                "picked": _et_stamp(op["subbed_at"]),
                "locked": "Entered via sub",
                "source": "Sub",
                "sub": f"Subbed in {op['game_label'] or ''} for "
                       f"{_names.get(op['out_player_id'], op['out_player_id'])}",
            })
        else:
            wp = con.execute(
                "SELECT submitted_at, source FROM weekly_picks "
                "WHERE member_id = ? AND season = ? AND week = ? "
                "AND player_id = ?",
                (mid, season, pick_week, pid)).fetchone()
            ko2 = _db.player_kickoff(con, pid, season, pick_week)
            sub_txt = None
            if st["sub"] is not None:
                srow = st["sub"]
                sub_txt = (f"Subbed out {srow['game_label'] or ''} for "
                           f"{_names.get(srow['in_player_id'], srow['in_player_id'])}, "
                           f"banked {pts:.1f}")
            receipts.append({
                "name": pname, "team": pteam,
                "picked": _et_stamp(wp["submitted_at"]) if wp else "—",
                "locked": _et_kickoff_label(ko2) if ko2 else "Bye (no game)",
                "source": "AUTO" if (wp and wp["source"] == "auto") else "You",
                "sub": sub_txt,
            })
        ko = _db.player_kickoff(con, pid, season, pick_week)
        if ko:
            kdt = datetime.fromisoformat(ko)
            if kdt.tzinfo is None:
                kdt = kdt.replace(tzinfo=timezone.utc)
            if kdt > now and (next_lock is None or kdt < next_lock[0]):
                g = con.execute(
                    "SELECT away_team, home_team FROM games WHERE season = ? "
                    "AND week = ? AND (away_team = ? OR home_team = ?) LIMIT 1",
                    (season, pick_week, pteam, pteam)).fetchone()
                matchup = f"{g['away_team']} @ {g['home_team']}" if g else pteam
                next_lock = (kdt, {"matchup": matchup,
                                   "label": _et_kickoff_label(ko)})
    week_live = any(p["status"] == "live" for p in picks)
    week_pie = sorted(
        ({"name": p["name"], "team": p["team"], "points": p["points"]}
         for p in picks),
        key=lambda d: d["points"], reverse=True)

    # Top 5 performers league-wide this week.
    try:
        pids = [r["player_id"] for r in con.execute(
            "SELECT player_id FROM weekly_stats WHERE season = ? AND week = ? "
            "UNION SELECT player_id FROM live_stats WHERE season = ? AND week = ?",
            (season, pick_week, season, pick_week))]
    except Exception:
        pids = [r["player_id"] for r in con.execute(
            "SELECT player_id FROM weekly_stats WHERE season = ? AND week = ?",
            (season, pick_week))]
    perf = []
    for pid in pids:
        pts, _ = scoring.player_week_points(con, pid, season, pick_week)
        prow = con.execute(
            "SELECT name, team FROM players WHERE player_id = ?", (pid,)).fetchone()
        if prow:
            perf.append({"name": prow["name"], "team": prow["team"],
                         "points": pts})
    perf.sort(key=lambda r: (-r["points"], r["name"]))
    top5 = perf[:5]

    # Weekly trend.
    trend = []
    for w in range(1, pick_week + 1):
        t, _ = scoring.member_week_points(con, mid, season, w)
        trend.append({"week": w, "points": t})

    # Sub history for the MY PICKS header (banked = the closed stint's points).
    closed = {s["player_id"]: s for s in stints if not s["active"]}
    subs_hist = []
    for s in sub_rows:
        orow = con.execute("SELECT name FROM players WHERE player_id = ?",
                           (s["out_player_id"],)).fetchone()
        irow = con.execute("SELECT name FROM players WHERE player_id = ?",
                           (s["in_player_id"],)).fetchone()
        out_st = closed.get(s["out_player_id"])
        subs_hist.append({
            "label": s["game_label"] or "",
            "out_name": orow["name"] if orow else s["out_player_id"],
            "in_name": irow["name"] if irow else s["in_player_id"],
            "banked": out_st["points"] if out_st else 0.0})

    bonus = _bonus.bonus_status(con, mid, season, pick_week)
    # Vs-CPU record covers closed weeks only (see closed_record_week):
    # the open week must never be judged on partial scores, even
    # though the dashboard's live through_week already includes it.
    # Computed before the recap so Vix's line can nod to the record.
    vs_cpu = _vs_cpu.member_vs_cpu(
        con, mid, season,
        _vs_cpu.closed_record_week(con, season, through_week))
    ticker = _ticker_data(
        con, season,
        include_test=_is_staging_host(request.headers.get("host", "")))
    # The Recap card, composed after the ticker build so Leg 1 banks
    # observed this request are already recorded for the prose. Never
    # breaks the dashboard — a failed recap just hides the card.
    try:
        recap = _recap_card(con, m, season, pick_week, week_total,
                            rank, total, bonus, vs_cpu=vs_cpu)
    except Exception:
        import traceback
        traceback.print_exc()
        recap = None
    return {
        "member_name": m["name"], "season": season, "week": pick_week,
        "token": token, "member": m,
        "auto_method": ("Vix" if _cpu.get_auto_method(con) == "smart"
                        else "Random"),
        "week_live": week_live, "rank": rank, "total": total,
        "leader_name": leader_name,
        "leader_total": leader_total,
        "gap": round(leader_total - (total or 0), 2),
        "season_pie": season_pie, "week_pie": week_pie,
        "week_total": week_total, "picks": picks,
        "top5": top5, "trend": trend,
        "subs_left": subs_left, "subs": subs_hist,
        "summary": _scoring_summary(con, mid, season, pick_week),
        "why_changed": _why_changed(con, mid, season, pick_week),
        "receipts": receipts,
        "bonus": bonus,
        "recap": recap,
        "vs_cpu": vs_cpu,
        "next_lock": next_lock[1] if next_lock else None,
        "ticker": ticker,
    }


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(request: Request):
    con = _db.connect()
    ctx = _dashboard_context(con, request)
    con.close()
    if ctx is None:
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(
        request, "dashboard.html", {"request": request, **ctx})


@app.get("/dashboard.json")
def dashboard_json(request: Request):
    """Live-refresh payload for the signed-in member's dashboard.

    Same auth as /dashboard (pick-link session cookie). Returns only the
    dynamic bits; the ticker has its own endpoint. 401 when signed out so
    the page's poller can stand down quietly.
    """
    con = _db.connect()
    ctx = _dashboard_context(con, request)
    con.close()
    if ctx is None:
        return JSONResponse({"detail": "Not signed in"}, status_code=401)
    return JSONResponse({
        "week": ctx["week"],
        "week_live": ctx["week_live"],
        "rank": ctx["rank"],
        "total": ctx["total"],
        "gap": ctx["gap"],
        "leader_name": ctx["leader_name"],
        "week_total": ctx["week_total"],
        "season_pie": ctx["season_pie"],
        "week_pie": ctx["week_pie"],
        "picks": ctx["picks"],
        "top5": ctx["top5"],
        "trend": ctx["trend"],
        "summary": ctx["summary"],
        "why_changed": ctx["why_changed"],
        "bonus": ctx["bonus"],
        "recap": ctx["recap"],
        "vs_cpu": ctx["vs_cpu"],
        "next_lock": ctx["next_lock"],
    })


@app.get("/scoring-events.json")
def scoring_events_json(request: Request, since: str = ""):
    """Recent scoring plays for picked players, for the notification popups.

    `since` is an ISO timestamp; only events after it are returned. Players
    are limited to this week's picked set (weekly picks plus sub-ins,
    league-wide). Each event carries mine=true when the viewer -- identified
    by the pick-link session / staging pick cookie -- has that player in an
    active stint and the play falls inside it (same rule as the scoring
    summary), so a subbed-out player's later plays never badge YOUR PICK.
    """
    con = _db.connect()
    try:
        season = _db.current_season(con)
        week = _db.current_pick_week(con, season)
        picked = {r["player_id"] for r in con.execute(
            "SELECT player_id FROM weekly_picks WHERE season = ? AND week = ? "
            "UNION SELECT in_player_id FROM weekly_subs "
            "WHERE season = ? AND week = ?",
            (season, week, season, week))}
        mine_stints = {}
        if picked:
            token = _request_pick_token(request)
            if token:
                m = con.execute(
                    "SELECT * FROM members WHERE pick_token = ?",
                    (token,)).fetchone()
                if m:
                    mine_stints = {
                        s["player_id"]: s for s in
                        scoring.member_week_stints(con, m["id"], season, week)}
        events = []
        if picked:
            q = ("SELECT e.*, p.name, p.team FROM scoring_events e "
                 "JOIN players p ON p.player_id = e.player_id "
                 "WHERE e.season = ? AND e.week = ?")
            args: list = [season, week]
            if since:
                q += " AND e.created_at > ?"
                args.append(since)
            q += " ORDER BY e.created_at ASC LIMIT 50"
            for r in con.execute(q, args):
                if r["player_id"] not in picked:
                    continue
                st = mine_stints.get(r["player_id"])
                mine = (st is not None and scoring.stint_counts_event(
                    st, r["stat_key"], r["new_total"]))
                events.append({
                    "player": r["name"],
                    "team": r["team"],
                    "stat": r["stat_key"],
                    "delta": round(r["new_total"] - r["old_total"], 2),
                    "points": r["points_delta"],
                    "at": r["created_at"],
                    "mine": mine,
                })
        return JSONResponse({"events": events, "now": _db.utcnow_iso()})
    finally:
        con.close()


def _enrich_table(table_now, table_prev, through_week, bonus_counts=None,
                  vs_cpu=None):
    """Standings card dicts: rank, behind-leader, avg/week, weekly movement."""
    bonus_counts = bonus_counts or {}
    vs_cpu = vs_cpu or {}
    rank_prev = {mid: i + 1 for i, (mid, _, _) in enumerate(table_prev)}
    leader_total = table_now[0][2] if table_now else 0.0
    cards = []
    for i, (mid, name, total) in enumerate(table_now):
        rank = i + 1
        pr = rank_prev.get(mid)
        if pr is None:
            move_class, move_arrow, move_n = "move-same", "–", 0
        elif pr > rank:
            move_class, move_arrow, move_n = "move-up", f"▲{pr - rank}", pr - rank
        elif pr < rank:
            move_class, move_arrow, move_n = "move-down", f"▼{rank - pr}", pr - rank
        else:
            move_class, move_arrow, move_n = "move-same", "–", 0
        if move_n > 0:
            move_title = f"up {move_n} this week"
        elif move_n < 0:
            move_title = f"down {-move_n} this week"
        else:
            move_title = "no change this week"
        cards.append({
            "rank": rank, "name": name, "total": total,
            "member_id": mid, "bonus": bonus_counts.get(mid, 0),
            "vs_cpu": vs_cpu.get(mid),
            "move_class": move_class, "move_arrow": move_arrow,
            "move_title": move_title,
            "behind": round(leader_total - total, 2),
            "avg": round(total / through_week, 2) if through_week else 0.0,
        })
    return cards


def _standings_context(con, request):
    """Standings rows with behind-leader and avg/week, plus ticker."""
    season = _db.current_season(con)
    wrow = con.execute(
        "SELECT MAX(week) AS w FROM weekly_stats WHERE season = ?", (season,)
    ).fetchone()
    through_week = wrow["w"] or 0
    table_now, test_now = scoring.standings(con, season, through_week)
    if through_week > 1:
        table_prev, test_prev = scoring.standings(con, season, through_week - 1)
    else:
        table_prev, test_prev = [], []
    bonus_counts = {}
    for mid, _, _ in table_now + test_now:
        try:
            bonus_counts[mid] = _bonus.season_bonus_earned(con, mid, season)
        except Exception:
            bonus_counts[mid] = 0
    # Vs-CPU records (Week 10): closed weeks only — the record must not
    # judge the open week on partial scores. Smart's base computed once,
    # shared, through the same closed week. Standings totals/averages
    # still use the live through_week above.
    vs_cpu = {}
    try:
        record_week = _vs_cpu.closed_record_week(con, season, through_week)
        sid = _vs_cpu.smart_id(con)
        sbase = (_vs_cpu.base_by_week(con, sid, season, record_week)
                 if sid is not None else {})
        for mid, _, _ in table_now + test_now:
            vs_cpu[mid] = _vs_cpu.member_vs_cpu(
                con, mid, season, record_week, sid=sid, smart_base=sbase)
    except Exception:
        vs_cpu = {}
    return {
        "season": season,
        "standings": _enrich_table(table_now, table_prev, through_week, bonus_counts, vs_cpu),
        "test_cards": _enrich_table(test_now, test_prev, through_week, bonus_counts, vs_cpu),
        "ticker": _ticker_data(
            con, season,
            include_test=_is_staging_host(request.headers.get("host", ""))),
        "through_week": through_week, "scoring": scoring.scoring_map(con),
    }


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    con = _db.connect()
    dash = _dashboard_context(con, request)
    if dash is not None:
        con.close()
        return templates.TemplateResponse(
            request, "dashboard.html", {"request": request, **dash})
    ctx = _standings_context(con, request)
    con.close()
    return templates.TemplateResponse(request, "index.html", {
        "request": request, **ctx,
    })


@app.get("/standings", response_class=HTMLResponse)
def standings_page(request: Request):
    """The standings, always -- even for signed-in members."""
    con = _db.connect()
    ctx = _standings_context(con, request)
    con.close()
    return templates.TemplateResponse(request, "index.html", {
        "request": request, **ctx,
    })


@app.get("/member/{member_id}.json")
def member_card(member_id: int):
    """Member popup data for the standings page: bonus picks earned,
    points off bonuses, subs used + success rate, best week, and the
    weekly breakdown. Follows the player-card popup pattern."""
    con = _db.connect()
    m = con.execute(
        "SELECT id, name FROM members WHERE id = ?", (member_id,)).fetchone()
    if not m:
        con.close()
        raise HTTPException(status_code=404, detail="unknown member")
    season = _db.current_season(con)
    wrow = con.execute(
        "SELECT MAX(week) AS w FROM weekly_stats WHERE season = ?", (season,)
    ).fetchone()
    through_week = wrow["w"] or 0
    # Vs-CPU record covers closed weeks only: the record week is the
    # last week before the current pick week, so the open week is never
    # judged on partial scores and the append branch below fires.
    record_week = _vs_cpu.closed_record_week(con, season, through_week)
    stats = _bonus.member_bonus_stats(con, m["id"], season, record_week)
    # Vs-CPU record (Week 10): per-week W/L/T onto the weekly
    # breakdown, plus the open week as "—" for opted-in members.
    vsc = _vs_cpu.member_vs_cpu(con, m["id"], season, record_week)
    for wk in stats["weeks"]:
        wk["vs_cpu"] = vsc["results"].get(wk["week"], "—")
    if vsc["opted_in"]:
        pick_week = _db.current_pick_week(con, season)
        if pick_week > record_week:
            total, _lines = scoring.member_week_points(
                con, m["id"], season, pick_week)
            outs = scoring.sub_outcomes(con, m["id"], season, pick_week)
            stats["weeks"].append({
                "week": pick_week, "points": total,
                "base_points": _bonus.member_base_points(
                    con, m["id"], season, pick_week),
                "bonus_points": _bonus.member_bonus_points(
                    con, m["id"], season, pick_week),
                "bonus_earned": 0, "subs": len(outs),
                "vs_cpu": "—", "open": True,
            })
    con.close()
    return JSONResponse({"member_id": m["id"], "name": m["name"], **stats,
                         "vs_cpu": {
                             **vsc,
                             "results": {str(k): v
                                         for k, v in vsc["results"].items()},
                         }})


@app.get("/week/{season}/{week}", response_class=HTMLResponse)
def week_view(request: Request, season: int, week: int):
    con = _db.connect()
    members = con.execute("SELECT id, name FROM members ORDER BY name").fetchall()
    detail = []
    for m in members:
        total, lines = scoring.member_week_points(con, m["id"], season, week)
        detail.append((m["name"], total, lines))
    detail.sort(key=lambda r: r[1], reverse=True)
    stat_keys = scoring.STAT_KEYS
    ticker = _ticker_data(con, season, include_test=_is_staging_host(request.headers.get("host", "")))
    con.close()
    return templates.TemplateResponse(request, "week.html", {
        "request": request, "season": season, "week": week,
        "detail": detail, "stat_keys": stat_keys, "ticker": ticker,
    })


def _et_kickoff_label(ko_iso: str) -> str:
    """'2026-10-11T20:20Z' -> 'Sun 8:20 PM' (America/New_York)."""
    try:
        from zoneinfo import ZoneInfo
        ko = datetime.fromisoformat(ko_iso)
        if ko.tzinfo is None:
            ko = ko.replace(tzinfo=timezone.utc)
        return ko.astimezone(ZoneInfo("America/New_York")).strftime("%a %-I:%M %p")
    except Exception:
        return ""



def _injuries_map(con):
    """player_id -> injury chip from Tank01 designations (Dec 16, 2026).

    Empty when the table does not exist yet (first poll creates it).
    """
    try:
        return {r["player_id"]: scoring.injury_chip(r["designation"],
                                                     r["detail"] or "")
                for r in con.execute(
                    "SELECT player_id, designation, detail "
                    "FROM player_injuries")}
    except Exception:
        return {}

def _pick_game_label(team, states, kickoff_utc):
    """(status, label) for one picked player's game.

    The live feed is authoritative while games are in progress, but a
    team missing from the feed is NOT necessarily on a bye — the feed
    can come back empty before the week's games appear. So a missing
    feed entry falls back to the DB kickoff: a team with a kickoff
    shows its kickoff time, and only a team with no kickoff at all
    shows Bye.
    """
    # A game that has not kicked off is upcoming, whatever a stale
    # feed row claims (Week 15 picks showed "Final" before Thursday
    # kickoff, Dec 16, 2026).
    if kickoff_utc:
        try:
            ko = datetime.fromisoformat(kickoff_utc)
            if ko.tzinfo is None:
                ko = ko.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) < ko:
                return "upcoming", _et_kickoff_label(kickoff_utc)
        except (TypeError, ValueError):
            pass
    game = _gamestate.player_game(team, states)
    if game is None:
        if kickoff_utc:
            return "upcoming", _et_kickoff_label(kickoff_utc)
        return "bye", "Bye"
    if game["state"] == "in":
        return "live", _gamestate.live_label(game)
    if game["state"] == "post":
        return "final", game["detail"] or "Final"
    return ("upcoming",
            _et_kickoff_label(kickoff_utc) if kickoff_utc
            else (game["detail"] or "Scheduled"))


def _et_stamp(iso_utc: str) -> str:
    """'2026-10-13T18:37:49.646235+00:00' -> 'Tue 10/13 2:37 PM' (America/New_York)."""
    if not iso_utc:
        return "—"
    try:
        from zoneinfo import ZoneInfo
        dt = datetime.fromisoformat(iso_utc)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(ZoneInfo("America/New_York")).strftime("%a %-m/%-d %-I:%M %p")
    except Exception:
        return iso_utc


@app.get("/live", response_class=HTMLResponse)
def live_view(request: Request):
    """Who's playing right now: every picked player with their game status
    (live quarter, final, upcoming kickoff, or bye)."""
    con = _db.connect()
    season = _db.current_season(con)
    week = _db.current_pick_week(con, season)
    states = _gamestate.fetch_states(week, con)
    feed_down = not states
    members = []
    live_count = 0
    injuries = _injuries_map(con)
    for m in con.execute("SELECT id, name FROM members ORDER BY name"):
        total, lines = scoring.member_week_points(con, m["id"], season, week)
        picks = []
        for pid, pname, pteam, src, pts, _stats in lines:
            status, label = _pick_game_label(
                pteam, states, _db.player_kickoff(con, pid, season, week))
            if status == "live":
                live_count += 1
            prow = con.execute(
                "SELECT status FROM players WHERE player_id = ?",
                (pid,)).fetchone()
            picks.append({
                "name": pname, "team": pteam, "src": src,
                "points": pts, "status": status, "label": label,
                "chip": injuries.get(pid) or scoring.status_chip(
                    prow["status"] if prow else ""),
            })
        members.append({"name": m["name"], "total": total, "picks": picks})
    members.sort(key=lambda e: e["total"], reverse=True)
    ticker = _ticker_data(con, season, include_test=_is_staging_host(request.headers.get("host", "")))
    con.close()
    return templates.TemplateResponse(request, "live.html", {
        "request": request, "season": season, "week": week,
        "members": members, "ticker": ticker,
        "live_count": live_count, "feed_down": feed_down,
    })


@app.get("/guide", response_class=HTMLResponse)
def guide(request: Request):
    return templates.TemplateResponse(request, "guide.html", {"request": request})


@app.get("/releases", response_class=HTMLResponse)
def releases_page(request: Request):
    """Release notes for every version, newest first."""
    return templates.TemplateResponse(request, "releases.html", {
        "request": request, "releases": RELEASES,
    })


# ---------------- audit surfaces (2026-10-30) ----------------
# All read from audit_events; none of them write scores.

@app.get("/history", response_class=HTMLResponse)
def pick_history(request: Request):
    """The member's pick history: every week, every pick, with lock
    receipts and sub history inline."""
    con = _db.connect()
    m = _session_member(con, request)
    if m is None:
        con.close()
        return RedirectResponse("/", status_code=303)
    season = _db.current_season(con)
    pick_week = _db.current_pick_week(con, season)
    try:
        players = {r["player_id"]: r for r in con.execute(
            "SELECT player_id, name, team FROM players")}
    except Exception:
        players = {}
    weeks = []
    for w in range(pick_week, 0, -1):
        rows = con.execute(
            "SELECT wp.player_id, wp.submitted_at, wp.source, p.name, p.team "
            "FROM weekly_picks wp JOIN players p ON p.player_id = wp.player_id "
            "WHERE wp.member_id = ? AND wp.season = ? AND wp.week = ?",
            (m["id"], season, w)).fetchall()
        if not rows:
            continue
        subs = scoring.week_subs(con, m["id"], season, w)
        sub_out = {s["out_player_id"]: s for s in subs}
        sub_in = {s["in_player_id"]: s for s in subs}
        picks = []
        for r in rows:
            ko = _db.player_kickoff(con, r["player_id"], season, w)
            sub_txt = None
            s = sub_out.get(r["player_id"])
            if s is not None:
                prow = players.get(s["in_player_id"])
                sub_txt = (f"Subbed out {s['game_label'] or ''} for "
                           f"{prow['name'] if prow else s['in_player_id']}")
            picks.append({
                "name": r["name"], "team": r["team"],
                "picked": _et_stamp(r["submitted_at"]),
                "locked": _et_kickoff_label(ko) if ko else "Bye (no game)",
                "source": "AUTO" if r["source"] == "auto" else "You",
                "sub": sub_txt})
        for pid, s in sub_in.items():
            prow = players.get(pid)
            orow = players.get(s["out_player_id"])
            picks.append({
                "name": prow["name"] if prow else pid,
                "team": prow["team"] if prow else "",
                "picked": _et_stamp(s["subbed_at"]),
                "locked": "Entered via sub", "source": "Sub",
                "sub": f"Subbed in {s['game_label'] or ''} for "
                       f"{orow['name'] if orow else s['out_player_id']}"})
        weeks.append({"week": w, "picks": picks})
    con.close()
    return templates.TemplateResponse(request, "history.html", {
        "request": request, "member_name": m["name"], "season": season,
        "weeks": weeks})


@app.get("/corrections", response_class=HTMLResponse)
def corrections_feed(request: Request):
    """Every correction that moved a scored total, newest first.

    Reads the unified log (from deploy forward; older corrections live
    in their News posts). A YOUR PICKS badge marks corrections to the
    viewer's lineup for that week. Tackle corrections appear here even
    though they never hit the ticker.
    """
    con = _db.connect()
    m = _session_member(con, request)
    if m is None:
        con.close()
        return RedirectResponse("/", status_code=303)
    season = _db.current_season(con)
    try:
        players = {r["player_id"]: r for r in con.execute(
            "SELECT player_id, name, team FROM players")}
    except Exception:
        players = {}
    names = {pid: r["name"] for pid, r in players.items()}
    try:
        rows = con.execute(
            "SELECT * FROM audit_events WHERE kind = 'stat_corrected' "
            "ORDER BY created_at DESC, id DESC LIMIT 100").fetchall()
    except Exception:
        rows = []  # audit_events predates this deploy
    lineups = {}
    for r in rows:
        w = r["week"]
        if w not in lineups:
            pids = {x["player_id"] for x in con.execute(
                "SELECT player_id FROM weekly_picks WHERE member_id = ? "
                "AND season = ? AND week = ?",
                (m["id"], season, w))}
            pids |= {x["in_player_id"] for x in con.execute(
                "SELECT in_player_id FROM weekly_subs WHERE member_id = ? "
                "AND season = ? AND week = ?",
                (m["id"], season, w))}
            lineups[w] = pids
    items = []
    for r in rows:
        d = dict(r)
        f = _audit.format_event(d, names)
        prow = players.get(d["player_id"])
        items.append({
            "when": _et_stamp(d["created_at"]),
            "week": d["week"], "text": f["text"], "points": f["points"],
            "mine": d["player_id"] in lineups.get(d["week"], set()),
            "name": prow["name"] if prow else (d["player_id"] or ""),
            "team": prow["team"] if prow else "",
        })
    con.close()
    return templates.TemplateResponse(request, "corrections.html", {
        "request": request, "member_name": m["name"], "items": items})


@app.get("/formula", response_class=HTMLResponse)
def formula_page(request: Request):
    """Scoring table, lock rules, corrections policy — the rulebook."""
    con = _db.connect()
    cfg = {r["stat_key"]: r["points"] for r in con.execute(
        "SELECT * FROM scoring_config")}
    con.close()
    table = [{"stat": _audit.STAT_NOUNS.get(k, k), "key": k,
              "points": cfg.get(k, 0)} for k in scoring.STAT_KEYS]
    return templates.TemplateResponse(request, "formula.html", {
        "request": request, "table": table})


@app.get("/admin/{token}/audit", response_class=HTMLResponse)
def admin_audit(request: Request, token: str, week: int = 0, kind: str = "",
                member: int = 0):
    """Admin audit view: the full log, filterable, plus the tripwire.

    The tripwire surfaces score writes since the audit log began that
    have no audit row — a write with no feed/pick/sub cause.
    """
    if not _admin_ok(token):
        raise HTTPException(404, "not found")
    con = _db.connect()
    season = _db.current_season(con)
    members = con.execute("SELECT id, name FROM members ORDER BY name").fetchall()
    try:
        weeks = [r["week"] for r in con.execute(
            "SELECT DISTINCT week FROM audit_events WHERE season = ? ORDER BY week",
            (season,))]
        kinds = [r["kind"] for r in con.execute(
            "SELECT DISTINCT kind FROM audit_events ORDER BY kind")]
    except Exception:
        weeks, kinds = [], []
    q = "SELECT * FROM audit_events WHERE season = ?"
    args: list = [season]
    if week:
        q += " AND week = ?"
        args.append(week)
    if kind:
        q += " AND kind = ?"
        args.append(kind)
    if member:
        q += " AND member_id = ?"
        args.append(member)
    q += " ORDER BY created_at DESC, id DESC LIMIT 200"
    try:
        rows = con.execute(q, args).fetchall()
    except Exception:
        rows = []
    try:
        names = {r["player_id"]: r["name"] for r in con.execute(
            "SELECT player_id, name FROM players")}
    except Exception:
        names = {}
    member_names = {mm["id"]: mm["name"] for mm in members}
    events = []
    for r in rows:
        d = dict(r)
        f = _audit.format_event(d, names)
        events.append({
            "when": _et_stamp(d["created_at"]), "week": d["week"],
            "member": member_names.get(d["member_id"], "—")
                      if d["member_id"] else "League",
            "text": f["text"], "points": f["points"], "tag": f["tag"],
            "feed": d["source_feed"] or "—",
        })
    started, orphans = _audit.tripwire_orphans(con)
    orphan_rows = []
    for o in orphans:
        orphan_rows.append({
            "source": o["source"], "when": _et_stamp(o["when"]),
            "week": o["week"],
            "player": names.get(o["player_id"], o["player_id"] or ""),
            "member": member_names.get(o["member_id"], "")
                      if o["member_id"] else "",
            "stat": o["stat_key"] or "sub",
        })
    con.close()
    return templates.TemplateResponse(request, "admin_audit.html", {
        "request": request, "token": token, "season": season,
        "members": members, "weeks": weeks, "kinds": kinds,
        "week": week, "kind": kind, "member": member,
        "events": events, "tripwire_started": started,
        "orphans": orphan_rows})


def _et_news_stamp(iso_ts) -> str:
    """'Thu Oct 22 · 11:50 PM ET' for a League News timestamp."""
    try:
        dt = datetime.fromisoformat(str(iso_ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        from zoneinfo import ZoneInfo
        return dt.astimezone(ZoneInfo("America/New_York")).strftime(
            "%a %b %-d · %-I:%M %p ET")
    except Exception:
        return ""


_CORRECTION_STAT_LABELS = {
    "sacks": "sacks", "interceptions": "interceptions",
    "forced_fumbles": "forced fumbles",
    "fumble_recoveries": "fumble recoveries",
    "safeties": "safeties", "def_tds": "defensive TDs",
}


def _corrections_for_window(con, season: int, week: int, wkey_str: str):
    """Correction blocks for one published window, oldest first.

    Read-time only: the stored post is never rewritten. Each block groups
    one player's corrections in the window — the stat changes plus the
    player's total old → new (current total minus the summed deltas;
    exact when nothing else changed for that player since, which is the
    normal overturn case). Owners are the members with a stint for that
    player this week. Never breaks the post: any failure yields no blocks.
    """
    try:
        rows = con.execute(
            "SELECT c.*, p.name AS pname FROM stat_corrections c "
            "JOIN players p ON p.player_id = c.player_id "
            "WHERE c.season = ? AND c.week = ? ORDER BY c.detected_at",
            (season, week)).fetchall()
    except Exception:
        return []
    blocks = []
    try:
        by_player = {}
        for r in rows:
            ko = _db.player_kickoff(con, r["player_id"], season, week)
            got = _window_key(ko) if ko else None
            if not got or _window_key_str(got[0]) != wkey_str:
                continue
            by_player.setdefault(r["player_id"], []).append(r)
        for pid, rs in by_player.items():
            pname = rs[0]["pname"]
            total_delta = round(sum(r["points_delta"] for r in rs), 2)
            try:
                cur, _ = scoring.player_week_points(con, pid, season, week)
            except Exception:
                cur = 0.0
            old_total = round(cur - total_delta, 2)
            owners = set()
            for m in con.execute("SELECT id, name FROM members"):
                try:
                    stints = scoring.member_week_stints(
                        con, m["id"], season, week)
                except Exception:
                    continue
                if any(s["player_id"] == pid for s in stints):
                    owners.add(m["name"])
            stamp = _et_news_stamp(rs[0]["detected_at"])
            lines = [f"Correction — {stamp}:" if stamp else "Correction:"]
            for r in rs:
                label = _CORRECTION_STAT_LABELS.get(
                    r["stat_key"], r["stat_key"])
                line = (
                    f"• {pname} — {label} {r['old_total']:g} → "
                    f"{r['new_total']:g} ({r['points_delta']:+.1f} pts); "
                    f"total {old_total:.1f} → {cur:.1f}")
                if owners:
                    line += f" · picked by {', '.join(sorted(owners))}"
                lines.append(line)
            blocks.append(lines)
    except Exception:
        return []
    return blocks


def _news_post_view(con, r, viewer_rating: str = "G") -> dict:
    comments = con.execute(
        "SELECT c.body, c.created_at, "
        "COALESCE(c.source, 'web') AS source, m.name AS author "
        "FROM news_comments c "
        "JOIN members m ON m.id = c.member_id WHERE c.post_id = ? ORDER BY c.id",
        (r["id"],)).fetchall()
    # Stored posts from before the rename say CPU Smart; she is Vix
    # everywhere now (Adam, Dec 16, 2026).
    body = (r["body"] or "").replace("CPU Smart", "Vix")
    blocks = [b.split("\n") for b in body.split("\n\n")] if body else []
    updated = False
    if r["kind"] == "auto" and r["window_key"]:
        try:
            corr = _corrections_for_window(
                con, r["season"], r["week"], r["window_key"])
        except Exception:
            corr = []
        if corr:
            blocks.extend(corr)
            updated = True
    return {
        "id": r["id"],
        "headline": (r["headline"] or "").replace("CPU Smart", "Vix"),
        "author": (r["author"] or "").replace("CPU Smart", "Vix"),
        "kind": r["kind"], "when": _et_news_stamp(r["created_at"]),
        "blocks": blocks, "updated": updated,
        "comments": [{"author": c["author"],
                      "body": _telegram.filter_text(c["body"],
                                                    viewer_rating),
                      "source": c["source"],
                      "when": _et_news_stamp(c["created_at"])}
                     for c in comments],
    }


@app.get("/news", response_class=HTMLResponse)
def news_page(request: Request):
    """League News: auto recaps for each set of games (the ticker headline
    links here), commissioner posts (rule changes, announcements), and
    member replies on every post."""
    con = _db.connect()
    season = _db.current_season(con)
    ticker = _ticker_data(
        con, season,
        include_test=_is_staging_host(request.headers.get("host", "")))
    member = None
    tok = _request_pick_token(request)
    if tok:
        member = con.execute(
            "SELECT * FROM members WHERE pick_token = ?", (tok,)).fetchone()
    posts = []
    try:
        rows = con.execute(
            "SELECT * FROM news_posts WHERE season = ? "
            "ORDER BY created_at DESC, id DESC", (season,)).fetchall()
        _telegram.ensure_tables(con)
        viewer_rating = (_telegram.trash_rating(member)
                         if member else "G")
        posts = [_news_post_view(con, r, viewer_rating)
                 for r in rows]
    except Exception:
        posts = []  # news tables predate this deploy
    con.close()
    return templates.TemplateResponse(request, "news.html", {
        "request": request, "ticker": ticker, "posts": posts,
        "member": member, "season": season})


@app.post("/news/{post_id}/reply")
def news_reply(request: Request, post_id: int, body: str = Form("")):
    tok = _request_pick_token(request)
    if not tok:
        raise HTTPException(403, "open your pick link to reply")
    body = (body or "").strip()[:2000]
    if not body:
        return RedirectResponse(f"/news#post-{post_id}", status_code=303)
    con = _db.connect()
    member = con.execute(
        "SELECT * FROM members WHERE pick_token = ?", (tok,)).fetchone()
    post = con.execute(
        "SELECT * FROM news_posts WHERE id = ?", (post_id,)).fetchone()
    if member is None or post is None:
        con.close()
        raise HTTPException(404, "not found")
    con.execute(
        "INSERT INTO news_comments (post_id, member_id, body, created_at) "
        "VALUES (?, ?, ?, ?)",
        (post_id, member["id"], body,
         datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")))
    con.commit()
    _moderation.flag_if_needed(con, member, "League News reply", body)
    try:
        _telegram.notify_news_reply(con, post, member, body)
    except Exception:
        pass  # notification never blocks the reply itself
    con.close()
    return RedirectResponse(f"/news#post-{post_id}", status_code=303)


@app.get("/admin/{token}/news", response_class=HTMLResponse)
def admin_news(request: Request, token: str):
    if not _admin_ok(token):
        raise HTTPException(404, "not found")
    con = _db.connect()
    season = _db.current_season(con)
    ticker = _ticker_data(
        con, season,
        include_test=_is_staging_host(request.headers.get("host", "")))
    posts = []
    try:
        for r in con.execute(
                "SELECT p.*, (SELECT COUNT(*) FROM news_comments c "
                "WHERE c.post_id = p.id) AS replies FROM news_posts "
                "WHERE season = ? ORDER BY created_at DESC, id DESC",
                (season,)):
            posts.append({"id": r["id"], "headline": r["headline"],
                          "kind": r["kind"], "author": r["author"],
                          "replies": r["replies"],
                          "when": _et_news_stamp(r["created_at"])})
    except Exception:
        posts = []  # news tables predate this deploy
    con.close()
    return templates.TemplateResponse(request, "admin_news.html", {
        "request": request, "token": token, "season": season,
        "posts": posts, "ticker": ticker})


@app.post("/admin/{token}/news")
def admin_news_create(token: str, headline: str = Form(""),
                      body: str = Form("")):
    if not _admin_ok(token):
        raise HTTPException(404, "not found")
    headline = (headline or "").strip()[:200]
    body = (body or "").strip()[:8000]
    if not headline:
        raise HTTPException(400, "headline required")
    con = _db.connect()
    season = _db.current_season(con)
    week = _db.current_pick_week(con, season)
    con.execute(
        "INSERT INTO news_posts (season, week, window_key, kind, headline, "
        "body, author, created_at) VALUES (?, ?, NULL, 'admin', ?, ?, "
        "'Commissioner', ?)",
        (season, week, headline, body,
         datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")))
    _audit.log(con, season, week, "admin_action", "news_post",
               source_feed="admin", actor="admin",
               detail={"action": "news_post", "headline": headline})
    con.commit()
    con.close()
    return RedirectResponse(f"/admin/{token}/news", status_code=303)


@app.post("/admin/{token}/news/{post_id}/delete")
def admin_news_delete(token: str, post_id: int):
    if not _admin_ok(token):
        raise HTTPException(404, "not found")
    con = _db.connect()
    row = con.execute(
        "SELECT * FROM news_posts WHERE id = ?", (post_id,)).fetchone()
    if row is not None:
        if row["window_key"]:
            # Tombstone so the generator doesn't resurrect an auto post.
            con.execute(
                "INSERT OR IGNORE INTO news_deleted_windows "
                "(season, week, window_key) VALUES (?, ?, ?)",
                (row["season"], row["week"], row["window_key"]))
        con.execute("DELETE FROM news_comments WHERE post_id = ?", (post_id,))
        con.execute("DELETE FROM news_posts WHERE id = ?", (post_id,))
        _audit.log(con, row["season"], row["week"], "admin_action",
                   "news_delete", source_feed="admin", actor="admin",
                   detail={"action": "news_delete", "post_id": post_id})
        con.commit()
    con.close()
    return RedirectResponse(f"/admin/{token}/news", status_code=303)


@app.get("/submit/{token}", response_class=HTMLResponse)
def submit_form(request: Request, token: str):
    """Personal pick link: establish the member's session, then send them
    to their dashboard (the member home page). Picks are made on
    /projections; reminder settings live on the dashboard.
    """
    con = _db.connect()
    m = con.execute("SELECT * FROM members WHERE pick_token = ?", (token,)).fetchone()
    con.close()
    if not m:
        raise HTTPException(404, "bad pick link")
    resp = RedirectResponse("/dashboard", status_code=302)
    _establish_session(resp, request, m)
    # Staging fallback: opening the pick link unlocks staging even when
    # the shared session secret isn't configured on the server.
    _set_staging_pick_cookie(resp, request, token)
    return resp


@app.get("/pick", response_class=HTMLResponse)
def pick_redirect(request: Request):
    """Cross-game entry point: resolve the session / staging pick cookie
    to this member's Prime5 pick link. Additive only -- existing links untouched."""
    token = _request_pick_token(request)
    if not token:
        raise HTTPException(404, "no Ravix session -- open your pick link first")
    return RedirectResponse(f"/submit/{token}", status_code=302)


@app.post("/submit/{token}/reminders")
def save_reminders(request: Request, token: str, phone: str = Form(None),
                   sms_opt_in: str = Form(None), email: str = Form(""),
                   email_opt_in: str = Form("")):
    """Save a member's email reminder settings from the header
    settings menu. JSON when the menu's fetch asks for it (confirm
    inside the menu), otherwise a redirect back to the dashboard
    (plain-form fallback).

    SMS rows left the menu in 2026-12-12.7 (Telegram replaced them);
    the SMS backend stays dormant, so absent phone/sms fields preserve
    whatever is stored instead of wiping it."""
    wants_json = "application/json" in request.headers.get("accept", "")
    con = _db.connect()
    m = con.execute("SELECT * FROM members WHERE pick_token = ?", (token,)).fetchone()
    if not m:
        con.close()
        raise HTTPException(404, "bad pick link")
    if not isinstance(phone, str):
        # Absent field (or a direct call in tests): keep stored SMS.
        phone = dict(m).get("phone") or ""
        opt_in = 1 if dict(m).get("sms_opt_in") else 0
    else:
        phone = phone.strip()
        opt_in = 1 if sms_opt_in == "1" else 0
    e164 = _sms.normalize_phone(phone) if phone else None
    if opt_in and phone and not e164:
        con.close()
        if wants_json:
            return JSONResponse(
                {"ok": False,
                 "error": "That phone number doesn't look like a valid "
                          "US mobile number — reminders not changed."},
                status_code=400)
        return RedirectResponse(f"/dashboard?reminders=badphone", status_code=303)
    email = (email or "").strip()
    email_opt = 1 if email_opt_in == "1" else 0
    clean_email = _emailer.valid_email(email) if email else None
    if email_opt and email and not clean_email:
        con.close()
        if wants_json:
            return JSONResponse(
                {"ok": False,
                 "error": "That email address doesn't look valid — "
                          "reminders not changed."},
                status_code=400)
        return RedirectResponse(f"/dashboard?reminders=bademail", status_code=303)
    con.execute(
        "UPDATE members SET phone = ?, sms_opt_in = ?, email = ?, email_opt_in = ? WHERE id = ?",
        (e164, opt_in, clean_email, email_opt, m["id"]),
    )
    con.commit()
    con.close()
    if wants_json:
        return JSONResponse({"ok": True, "phone": e164 or "",
                             "sms_opt_in": bool(opt_in),
                             "email": clean_email or "",
                             "email_opt_in": bool(email_opt)})
    return RedirectResponse(f"/dashboard?reminders=saved", status_code=303)


@app.post("/submit/{token}/autopicks")
def save_autopicks(request: Request, token: str,
                   auto_picks: str = Form("")):
    """Save a member's auto-picks toggle from the header settings
    menu. JSON for the menu's fetch, redirect for plain forms."""
    wants_json = "application/json" in request.headers.get("accept", "")
    con = _db.connect()
    m = con.execute("SELECT * FROM members WHERE pick_token = ?", (token,)).fetchone()
    if not m:
        con.close()
        raise HTTPException(404, "bad pick link")
    try:
        con.execute(
            "UPDATE members SET auto_picks = ? WHERE id = ?",
            (1 if auto_picks == "1" else 0, m["id"]),
        )
        con.commit()
    except Exception:
        con.close()
        if wants_json:
            return JSONResponse(
                {"ok": False,
                 "error": "Couldn't save that setting — try again."},
                status_code=500)
        return RedirectResponse("/dashboard?autopicks=error", status_code=303)
    con.close()
    if wants_json:
        return JSONResponse({"ok": True,
                             "auto_picks": auto_picks == "1"})
    return RedirectResponse("/dashboard?autopicks=saved", status_code=303)


@app.post("/submit/{token}/telegram")
def save_telegram(request: Request, token: str, action: str = Form("save"),
                  telegram_opt_in: str = Form(""),
                  telegram_alert_level: str = Form(""),
                  telegram_analytics_opt_in: str = Form(""),
                  trash_rating: str = Form("")):
    """Telegram settings from the gear menu (2026-12-12.7): opt-in
    toggle + score-alert tier (action=save), test message
    (action=test), disconnect (action=disconnect). JSON for the
    menu's fetch, redirect for plain forms — same pattern as
    reminders/autopicks."""
    wants_json = "application/json" in request.headers.get("accept", "")
    con = _db.connect()
    m = con.execute("SELECT * FROM members WHERE pick_token = ?", (token,)).fetchone()
    if not m:
        con.close()
        raise HTTPException(404, "bad pick link")
    member = dict(m)
    _telegram.ensure_tables(con)
    connected = bool(member.get("telegram_chat_id"))
    result = {"ok": True, "connected": connected,
              "telegram_opt_in": bool(member.get("telegram_opt_in")),
              "telegram_alert_level": (
                  member.get("telegram_alert_level")
                  if member.get("telegram_alert_level")
                  in _telegram.ALERT_LEVELS else "big")}
    status = "saved"
    if action == "disconnect":
        _telegram.mark_disconnected(con, member["id"])
        con.commit()
        result.update(connected=False, telegram_opt_in=False,
                      connect_url=_telegram.connect_url(con, member["id"]))
        status = "disconnected"
    elif action == "test":
        if not connected:
            result = {"ok": False,
                      "error": "Connect Telegram first, then send a test."}
            status = "error"
        else:
            try:
                ok = _telegram.send_message(member["telegram_chat_id"],
                                            _telegram.TEST_MESSAGE)
            except _telegram.TelegramBlocked:
                _telegram.mark_disconnected(con, member["id"])
                con.commit()
                result = {"ok": False, "connected": False,
                          "telegram_opt_in": False,
                          "error": "The bot is blocked in Telegram — "
                                   "you've been disconnected."}
                status = "blocked"
            else:
                if ok:
                    result["test_sent"] = True
                    status = "test"
                else:
                    result = {"ok": False,
                              "error": "Couldn't send the test message — "
                                       "try again in a minute."}
                    status = "error"
    else:  # save the opt-in toggle + score-alert tier
        opt_in = 1 if (telegram_opt_in == "1" and connected) else 0
        level = (telegram_alert_level
                 if telegram_alert_level in _telegram.ALERT_LEVELS
                 else result["telegram_alert_level"])
        analytics_opt = 1 if (
            telegram_analytics_opt_in == "1" and connected) else 0
        rating = (trash_rating
                  if trash_rating in _telegram.TRASH_RATINGS
                  else (member.get("trash_rating")
                        if member.get("trash_rating")
                        in _telegram.TRASH_RATINGS else "G"))
        con.execute(
            "UPDATE members SET telegram_opt_in = ?, "
            "telegram_alert_level = ?, "
            "telegram_analytics_opt_in = ?, "
            "trash_rating = ? WHERE id = ?",
            (opt_in, level, analytics_opt, rating, member["id"]))
        con.commit()
        result["telegram_opt_in"] = bool(opt_in)
        result["telegram_alert_level"] = level
        result["telegram_analytics_opt_in"] = bool(analytics_opt)
        result["trash_rating"] = rating
    con.close()
    if wants_json:
        return JSONResponse(result,
                            status_code=200 if result["ok"] else 400)
    return RedirectResponse(f"/dashboard?telegram={status}",
                            status_code=303)


@app.post("/submit/{token}/telegram-popup-dismiss")
def dismiss_telegram_popup(request: Request, token: str):
    """Permanent "Don't show again" for the Telegram connect popup
    (2026-12-15.4). JSON for the popup's fetch, redirect for plain
    forms — same pattern as the settings endpoints."""
    wants_json = "application/json" in request.headers.get("accept", "")
    con = _db.connect()
    m = con.execute("SELECT * FROM members WHERE pick_token = ?", (token,)).fetchone()
    if not m:
        con.close()
        raise HTTPException(404, "bad pick link")
    try:
        _telegram.dismiss_connect_popup(con, m["id"])
        con.commit()
    except Exception:
        con.close()
        if wants_json:
            return JSONResponse(
                {"ok": False,
                 "error": "Couldn't save that — try again."},
                status_code=500)
        return RedirectResponse("/dashboard", status_code=303)
    con.close()
    if wants_json:
        return JSONResponse({"ok": True, "dismissed": True})
    return RedirectResponse("/dashboard", status_code=303)


# ---- Live substitutions (Week 7 rule) ----

def _log_sub_event(con, m, season, week, event, out_pid="", in_pid="",
                   detail=""):
    """Record one step of sub-flow engagement (admin report funnel).

    Best-effort: a logging failure must never break the member's flow.
    """
    try:
        con.execute(
            "INSERT INTO sub_events (member_id, season, week, event, "
            "out_player_id, in_player_id, detail, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (m["id"], season, week, event, out_pid or "", in_pid or "",
             detail or "", _db.utcnow_iso()))
        con.commit()
    except Exception:
        pass

# Sub validation/apply live in app/pick_actions.py (2026-12-15.2),
# shared with the Telegram picks bot. Aliases keep existing callers.
_sub_game_live = _pick_actions.sub_game_live
_validate_sub = _pick_actions.validate_sub


def _sub_member_or_404(con, token):
    m = con.execute("SELECT * FROM members WHERE pick_token = ?",
                    (token,)).fetchone()
    if not m:
        raise HTTPException(404, "bad pick link")
    if dict(m).get("is_active", 1) == 0:
        raise HTTPException(404, "account deactivated")
    return m


@app.get("/submit/{token}/sub", response_class=HTMLResponse)
def sub_choose(request: Request, token: str, out: str = "",
               err: str = ""):
    """Sub step 1: choose the replacement (same kickoff window, live only)."""
    con = _db.connect()
    m = _sub_member_or_404(con, token)
    season = _db.current_season(con)
    week = _db.current_pick_week(con, season)
    states = _gamestate.fetch_states(week, con)
    stints = scoring.member_week_stints(con, m["id"], season, week)
    active = {s["player_id"]: s for s in stints if s["active"]}
    seen = {s["player_id"] for s in stints}
    subs_used = len(scoring.week_subs(con, m["id"], season, week))
    out_stint = active.get(out)
    options, out_info = [], None
    if subs_used >= scoring.MAX_SUBS:
        err = err or "You've used both subs this week."
    elif out_stint is None:
        err = err or "That player isn't in your active lineup."
    else:
        out_row = con.execute("SELECT * FROM players WHERE player_id = ?",
                              (out,)).fetchone()
        live, label = _sub_game_live(con, out_row, season, week, states)
        if not live:
            err = err or "Subs are only allowed while the game is live."
        else:
            ko = _db.player_kickoff(con, out, season, week)
            ko_by_team = {}
            for g in con.execute(
                    "SELECT away_team, home_team, kickoff_utc FROM games "
                    "WHERE season = ? AND week = ?", (season, week)):
                ko_by_team[g["away_team"]] = g["kickoff_utc"]
                ko_by_team[g["home_team"]] = g["kickoff_utc"]
            out_info = {"name": out_stint["name"], "team": out_stint["team"],
                        "points": out_stint["points"], "label": label,
                        "player_id": out}
            for c in con.execute(
                    "SELECT * FROM players "
                    "WHERE position_group IN ('DB','DL','LB')").fetchall():
                if c["player_id"] in seen:
                    continue
                if ko_by_team.get(c["team"]) != ko:
                    continue
                clive, _ = _sub_game_live(con, c, season, week, states)
                if not clive:
                    continue
                pts, stats = scoring.player_week_points(
                    con, c["player_id"], season, week)
                options.append({"player_id": c["player_id"],
                                "name": c["name"], "team": c["team"],
                                "position": c["position"],
                                "points": pts, "stats": stats})
            options.sort(key=lambda o: (-o["points"], o["name"]))
    if out_info is not None:
        _log_sub_event(con, m, season, week, "choose", out_pid=out)
    ticker = _ticker_data(
        con, season,
        include_test=_is_staging_host(request.headers.get("host", "")))
    con.close()
    return templates.TemplateResponse(request, "sub.html", {
        "request": request, "token": token, "member_name": m["name"],
        "week": week, "step": "choose", "err": err or None,
        "out": out_info, "options": options,
        "subs_left": scoring.MAX_SUBS - subs_used, "ticker": ticker})


@app.post("/submit/{token}/sub/review", response_class=HTMLResponse)
def sub_review(request: Request, token: str, out: str = Form(""),
               inn: str = Form("")):
    """Sub step 2: confirm the swap (subs can't be undone)."""
    con = _db.connect()
    m = _sub_member_or_404(con, token)
    season = _db.current_season(con)
    week = _db.current_pick_week(con, season)
    states = _gamestate.fetch_states(week, con)
    err, info = _validate_sub(con, m, season, week, out, inn, states)
    if err:
        con.close()
        from urllib.parse import quote
        return RedirectResponse(
            f"/submit/{token}/sub?out={out}&err={quote(err)}",
            status_code=303)
    _log_sub_event(con, m, season, week, "review", out_pid=out, in_pid=inn)
    ticker = _ticker_data(
        con, season,
        include_test=_is_staging_host(request.headers.get("host", "")))
    con.close()
    return templates.TemplateResponse(request, "sub.html", {
        "request": request, "token": token, "member_name": m["name"],
        "week": week, "step": "confirm", "err": None,
        "out": {"name": info["out_row"]["name"],
                "team": info["out_row"]["team"],
                "points": info["out_pts"], "player_id": out},
        "inn": {"name": info["in_row"]["name"],
                "team": info["in_row"]["team"],
                "position": info["in_row"]["position"],
                "points": info["in_pts"], "player_id": inn},
        "subs_left": info["subs_left"], "ticker": ticker})


@app.post("/submit/{token}/sub/apply")
def sub_apply(token: str, out: str = Form(""), inn: str = Form("")):
    """Sub step 3: write the sub (re-validated at write time)."""
    con = _db.connect()
    m = _sub_member_or_404(con, token)
    season = _db.current_season(con)
    week = _db.current_pick_week(con, season)
    states = _gamestate.fetch_states(week, con)
    err, info = _pick_actions.apply_sub(con, m, season, week, out, inn,
                                        states)
    if err:
        _log_sub_event(con, m, season, week, "rejected", out_pid=out,
                       in_pid=inn, detail=err)
        con.close()
        from urllib.parse import quote
        return RedirectResponse(f"/dashboard?suberr={quote(err)}",
                                status_code=303)
    con.close()
    return RedirectResponse("/dashboard?subbed=1", status_code=303)


# ---------------- admin ----------------

def _admin_dashboard_data(con, request, token: str) -> dict:
    """Everything the admin dashboard renders and polls.

    Cards are group-level only (per-member points/averages were
    explicitly rejected in the mock review): total points accumulated
    across all active members, and the group average per week.
    """
    season = _db.current_season(con)
    week = _db.current_pick_week(con, season)
    base = str(request.base_url).rstrip("/") + "/"
    try:
        members = con.execute("SELECT * FROM members ORDER BY name").fetchall()
    except Exception:
        members = []
    active = [m for m in members if dict(m).get("is_active", 1) == 1]
    rows = []
    group_total = 0.0
    for m in members:
        d = dict(m)
        mid = d["id"]
        try:
            cnt = con.execute(
                "SELECT COUNT(*) c FROM weekly_picks "
                "WHERE member_id=? AND season=? AND week=?",
                (mid, season, week)).fetchone()["c"]
        except Exception:
            cnt = 0
        method = _cpu.effective_member_method(con, m) \
            if "member_auto" in d else _cpu.get_auto_method(con)
        try:
            email_sent = con.execute(
                "SELECT 1 FROM email_reminders WHERE member_id=? AND season=? AND week=?",
                (mid, season, week)).fetchone() is not None
        except Exception:
            email_sent = False
        try:
            sms_sent = con.execute(
                "SELECT 1 FROM sms_reminders WHERE member_id=? AND season=? AND week=?",
                (mid, season, week)).fetchone() is not None
        except Exception:
            sms_sent = False
        if d.get("is_active", 1) == 1:
            for w in range(1, week + 1):
                try:
                    pts, _ = scoring.member_week_points(con, mid, season, w)
                except Exception:
                    pts = 0.0
                group_total += pts
        rows.append({
            "id": mid, "name": d["name"],
            "is_test": 1 if d.get("is_test") else 0,
            "is_active": 1 if d.get("is_active", 1) else 0,
            "auto_toggle": 1 if d.get("auto_picks") else 0,
            "auto_method": method,
            "picks": cnt,
            "pick_link": base + "submit/" + d["pick_token"],
            "email": d.get("email") or "",
            "email_opt_in": 1 if d.get("email_opt_in") else 0,
            "reminder_sent": email_sent or sms_sent,
        })
    try:
        weeks_elapsed = con.execute(
            "SELECT COUNT(DISTINCT week) c FROM games "
            "WHERE season=? AND week<=?", (season, week)).fetchone()["c"]
    except Exception:
        weeks_elapsed = 0
    group_total = round(group_total, 2)
    group_avg = round(group_total / weeks_elapsed, 2) if weeks_elapsed else 0.0
    try:
        subs_used = con.execute(
            "SELECT COUNT(*) c FROM weekly_subs s JOIN members m ON m.id = s.member_id "
            "WHERE s.season=? AND s.week=? AND COALESCE(m.is_active, 1) = 1",
            (season, week)).fetchone()["c"]
    except Exception:
        subs_used = 0
    sheets = len(active)
    full = sum(1 for r in rows if r["is_active"] and r["picks"] >= 5)
    try:
        started, orphans = _audit.tripwire_orphans(con)
    except Exception:
        started, orphans = False, []
    tripwire = ("not armed" if not started
                else ("clean" if not orphans else f"{len(orphans)} flagged"))
    activity = []
    try:
        names = {r["player_id"]: r["name"] for r in con.execute(
            "SELECT player_id, name FROM players")}
        member_names = {r["id"]: r["name"] for r in members}
        for r in con.execute(
                "SELECT * FROM audit_events WHERE season=? "
                "ORDER BY created_at DESC, id DESC LIMIT 5",
                (season,)).fetchall():
            d = dict(r)
            f = _audit.format_event(d, names)
            activity.append({
                "when": _et_stamp(d["created_at"]), "week": d["week"],
                "member": member_names.get(d["member_id"], "League")
                          if d["member_id"] else "League",
                "text": f["text"], "tag": f["tag"],
            })
    except Exception:
        activity = []
    cfg = con.execute("SELECT * FROM scoring_config").fetchall()
    scoring_rows = [{"stat_key": c["stat_key"], "points": c["points"]}
                    for c in cfg]
    summary = " · ".join(
        f"{c['stat_key']} {c['points']}" for c in scoring_rows)
    try:
        from zoneinfo import ZoneInfo
        updated = datetime.now(ZoneInfo("America/New_York")).strftime("%-I:%M:%S %p ET")
    except Exception:
        updated = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
    return {
        "season": season, "week": week,
        "cards": {
            "sheets": sheets, "full_picks": full,
            "group_total": group_total, "group_avg": group_avg,
            "weeks_elapsed": weeks_elapsed,
            "subs_used": subs_used, "subs_available": 2 * sheets,
            "tripwire": tripwire,
        },
        "members": rows, "activity": activity,
        "scoring": scoring_rows, "scoring_summary": summary,
        "updated": updated,
    }


@app.get("/admin/{token}", response_class=HTMLResponse)
def admin_home(request: Request, token: str):
    if not _admin_ok(token):
        raise HTTPException(404, "not found")
    con = _db.connect()
    data = _admin_dashboard_data(con, request, token)
    ticker = _ticker_data(con, data["season"],
                          include_test=_is_staging_host(request.headers.get("host", "")))
    con.close()
    return templates.TemplateResponse(request, "admin.html", {
        "request": request, "token": token, **data, "ticker": ticker,
    })



def _accuracy_public(con):
    try:
        row = con.execute(
            "SELECT value FROM settings WHERE key = 'accuracy_public'"
        ).fetchone()
        return bool(row and row[0] == "1")
    except Exception:
        return False


def _accuracy_card(con, season, through):
    try:
        return _accuracy.backtest(con, season, through)
    except Exception:
        return None



@app.get("/admin/{token}/moderation", response_class=HTMLResponse)
def admin_moderation(request: Request, token: str):
    """Moderation queue (Adam, Dec 19, 2026): flagged threats,
    slurs, harassment. Ignore / Warn / Terminate; one warning
    only, second confirmed incident auto-terminates on review."""
    if not _admin_ok(token):
        raise HTTPException(404, "not found")
    con = _db.connect()
    _moderation.ensure_tables(con)
    rows = con.execute(
        "SELECT i.*, m.name AS member_name FROM "
        "moderation_incidents i JOIN members m ON m.id = i.member_id "
        "ORDER BY (i.status = 'pending') DESC, i.id DESC "
        "LIMIT 100").fetchall()
    incidents = []
    for r in rows:
        d = dict(r)
        d["prior"] = _moderation.incident_count(con, r["member_id"]) - 1
        d["warnings"] = _moderation.warning_count(con, r["member_id"])
        incidents.append(d)
    pending = sum(1 for i in incidents if i["status"] == "pending")
    season = _db.current_season(con)
    ticker = _ticker_data(
        con, season,
        include_test=_is_staging_host(request.headers.get("host", "")))
    con.close()
    return templates.TemplateResponse(
        request, "admin_moderation.html",
        {"request": request, "token": token,
         "incidents": incidents, "pending": pending,
         "ticker": ticker})


@app.post("/admin/{token}/moderation/{incident_id}")
def admin_moderation_review(token: str, incident_id: int,
                            action: str = Form("")):
    if not _admin_ok(token):
        raise HTTPException(404, "not found")
    con = _db.connect()
    _moderation.review(con, incident_id, action)
    con.close()
    return RedirectResponse(f"/admin/{token}/moderation",
                            status_code=303)


@app.get("/admin/{token}/model", response_class=HTMLResponse)
def admin_model(request: Request, token: str):
    """Model tab: projection accuracy + public visibility switch
    (Adam, Dec 18, 2026)."""
    if not _admin_ok(token):
        raise HTTPException(404, "not found")
    con = _db.connect()
    season = _db.current_season(con)
    week = _db.current_pick_week(con, season)
    card = _accuracy_card(con, season, week - 1)
    public = _accuracy_public(con)
    ticker = _ticker_data(
        con, season,
        include_test=_is_staging_host(request.headers.get("host", "")))
    con.close()
    return templates.TemplateResponse(request, "admin_model.html", {
        "request": request, "token": token, "week": week,
        "accuracy": card, "accuracy_public": public, "ticker": ticker})


@app.post("/admin/{token}/model/visibility")
def admin_model_visibility(token: str, public: str = Form("")):
    if not _admin_ok(token):
        raise HTTPException(404, "not found")
    con = _db.connect()
    con.execute(
        "INSERT INTO settings (key, value) VALUES ('accuracy_public', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        ("1" if public == "1" else "0",))
    con.commit()
    con.close()
    return RedirectResponse(f"/admin/{token}/model", status_code=303)


@app.get("/admin/{token}/dashboard.json")
def admin_dashboard_json(request: Request, token: str):
    if not _admin_ok(token):
        return JSONResponse({"detail": "not found"}, status_code=404)
    con = _db.connect()
    data = _admin_dashboard_data(con, request, token)
    con.close()
    return JSONResponse(data)


@app.post("/admin/{token}/members/{mid}/settings")
def admin_member_settings(token: str, mid: int,
                          auto_method: str = Form(""),
                          is_test: int = Form(0),
                          is_active: int = Form(1)):
    if not _admin_ok(token):
        raise HTTPException(404, "not found")
    if auto_method not in ("off", "random", "smart"):
        raise HTTPException(400, "unknown auto-pick method")
    con = _db.connect()
    m = con.execute("SELECT * FROM members WHERE id = ?", (mid,)).fetchone()
    if not m:
        con.close()
        raise HTTPException(404, "no such member")
    con.execute(
        "UPDATE members SET member_auto=?, is_test=?, is_active=? WHERE id=?",
        (auto_method, 1 if is_test else 0, 1 if is_active else 0, mid))
    season = _db.current_season(con)
    _audit.log(con, season, _db.current_pick_week(con, season),
               "admin_action", "member_settings",
               source_feed="admin", actor="admin",
               detail={"action": "member_settings", "member_id": mid,
                       "name": m["name"], "auto_method": auto_method,
                       "is_test": 1 if is_test else 0,
                       "is_active": 1 if is_active else 0})
    con.commit()
    con.close()
    return JSONResponse({"ok": True})


@app.post("/admin/{token}/members/{mid}/remind")
def admin_member_remind(request: Request, token: str, mid: int):
    if not _admin_ok(token):
        raise HTTPException(404, "not found")
    con = _db.connect()
    m = con.execute("SELECT * FROM members WHERE id = ?", (mid,)).fetchone()
    if not m:
        con.close()
        return JSONResponse({"ok": False, "error": "no such member"})
    addr = _emailer.valid_email(m["email"]) if m["email"] else None
    if not addr:
        con.close()
        return JSONResponse({"ok": False, "error": "no email on file"})
    season = _db.current_season(con)
    week = _db.current_pick_week(con, season)
    base = str(request.base_url).rstrip("/") + "/"
    link = base + "submit/" + m["pick_token"]
    sent = _emailer.send_email(
        addr, f"Ravix Prime5: your pick link (Week {week})",
        f"Hi {m['name']},\n\nHere is your Prime5 pick link:\n{link}\n\n"
        f"Use it to make your Week {week} picks before kickoff.\n\n"
        f"— Ravix Fantasy Sports")
    if sent:
        _audit.log(con, season, week, "admin_action", "reminder_sent",
                   source_feed="admin", actor="admin",
                   detail={"action": "reminder_sent", "member_id": mid,
                           "name": m["name"], "channel": "email"})
        con.commit()
    con.close()
    if not sent:
        return JSONResponse({"ok": False,
                             "error": "email not configured or send failed"})
    return JSONResponse({"ok": True})


@app.post("/admin/{token}/members/add")
def admin_add_member(token: str, name: str = Form(""), is_test: int = Form(0)):
    if not _admin_ok(token):
        raise HTTPException(404, "not found")
    name = name.strip()
    if not name:
        raise HTTPException(400, "name required")
    con = _db.connect()
    pt = secrets.token_urlsafe(16)
    con.execute(
        "INSERT INTO members (name, pick_token, is_test, member_auto) VALUES (?,?,?, 'off')",
        (name, pt, 1 if is_test else 0),
    )
    _season = _db.current_season(con)
    _audit.log(con, _season, _db.current_pick_week(con, _season),
               "admin_action", "member_add",
               source_feed="admin", actor="admin",
               detail={"action": "member_add", "name": name,
                       "is_test": 1 if is_test else 0})
    con.commit()
    con.close()
    return RedirectResponse(f"/admin/{token}", status_code=303)


@app.post("/admin/{token}/scoring")
def admin_scoring(token: str, stat_key: str = Form(""), points: float = Form(0)):
    if not _admin_ok(token):
        raise HTTPException(404, "not found")
    if stat_key not in scoring.STAT_KEYS:
        raise HTTPException(400, "unknown stat")
    con = _db.connect()
    con.execute("UPDATE scoring_config SET points=? WHERE stat_key=?", (points, stat_key))
    # Audit: scoring-table edits recalculate every past week (see
    # scoring.py), so the change itself must be on the record.
    _season = _db.current_season(con)
    _audit.log(con, _season, _db.current_pick_week(con, _season),
               "admin_action", "scoring_change",
               source_feed="admin", actor="admin",
               detail={"action": "scoring_change", "stat_key": stat_key,
                       "points": points})
    con.commit()
    con.close()
    return RedirectResponse(f"/admin/{token}", status_code=303)


@app.post("/admin/{token}/autopicks-method")
def admin_autopicks_method(token: str, method: str = Form("")):
    if not _admin_ok(token):
        raise HTTPException(404, "not found")
    if method not in _cpu.METHODS:
        raise HTTPException(400, "unknown method")
    con = _db.connect()
    _cpu.set_auto_method(con, method)
    # set_auto_method commits internally; commit the audit row itself.
    _season = _db.current_season(con)
    _audit.log(con, _season, _db.current_pick_week(con, _season),
               "admin_action", "method_switch",
               source_feed="admin", actor="admin",
               detail={"action": "method_switch", "method": method})
    con.commit()
    return RedirectResponse(f"/admin/{token}", status_code=303)


@app.get("/admin/{token}/participation", response_class=HTMLResponse)
def admin_participation(request: Request, token: str, week: int = 0):
    if not _admin_ok(token):
        raise HTTPException(404, "not found")
    con = _db.connect()
    season = _db.current_season(con)
    weeks = [r["week"] for r in con.execute(
        "SELECT DISTINCT week FROM weekly_picks WHERE season=? ORDER BY week", (season,))]
    if week not in weeks:
        week = weeks[-1] if weeks else 0
    rows = []
    if week:
        for m in con.execute("SELECT * FROM members ORDER BY name").fetchall():
            cnt, first, last = con.execute(
                "SELECT COUNT(*), MIN(submitted_at), MAX(submitted_at) FROM weekly_picks "
                "WHERE member_id=? AND season=? AND week=?",
                (m["id"], season, week)).fetchone()
            sms = con.execute(
                "SELECT sent_at FROM sms_reminders WHERE member_id=? AND season=? AND week=?",
                (m["id"], season, week)).fetchone()
            email = con.execute(
                "SELECT sent_at FROM email_reminders WHERE member_id=? AND season=? AND week=?",
                (m["id"], season, week)).fetchone()
            md = dict(m)
            rows.append({
                "name": m["name"], "is_test": m["is_test"],
                "sms_opt_in": m["sms_opt_in"], "email_opt_in": m["email_opt_in"],
                "telegram": bool(md.get("telegram_chat_id")),
                "telegram_opt_in": bool(md.get("telegram_opt_in")),
                "telegram_since": _et_stamp(md.get("telegram_connected_at"))
                if md.get("telegram_connected_at") else "",
                "picks": cnt,
                "first": _et_stamp(first), "last": _et_stamp(last),
                "sms_sent": _et_stamp(sms["sent_at"]) if sms else "",
                "email_sent": _et_stamp(email["sent_at"]) if email else "",
            })
    # Substitution engagement for the selected week (Week 7 feature).
    sub_rows, sub_summary = [], None
    if week:
        funnel = {"choose": 0, "review": 0, "applied": 0, "rejected": 0}
        try:
            for r in con.execute(
                    "SELECT event, COUNT(*) c FROM sub_events "
                    "WHERE season=? AND week=? GROUP BY event",
                    (season, week)):
                if r["event"] in funnel:
                    funnel[r["event"]] = r["c"]
        except Exception:
            pass  # sub_events predates this deploy
        total_subs, members_with = 0, 0
        for m in con.execute("SELECT * FROM members ORDER BY name").fetchall():
            outs = scoring.sub_outcomes(con, m["id"], season, week)
            season_used = con.execute(
                "SELECT COUNT(*) c FROM weekly_subs "
                "WHERE member_id=? AND season=?",
                (m["id"], season)).fetchone()["c"]
            for o in outs:
                o["when"] = _et_stamp(o["subbed_at"])
            total_subs += len(outs)
            members_with += 1 if outs else 0
            sub_rows.append({
                "name": m["name"], "is_test": m["is_test"],
                "used": len(outs), "subs": outs,
                "net": round(sum(o["net"] for o in outs), 2),
                "season_used": season_used})
        sub_summary = {"total_subs": total_subs,
                       "members_with": members_with,
                       "members": len(sub_rows), "funnel": funnel}
    try:
        smart_learning = _cpu.learning_summary(con, season)
    except Exception:
        smart_learning = None
    con.close()
    return templates.TemplateResponse(request, "participation.html", {
        "request": request, "token": token, "season": season,
        "weeks": weeks, "week": week, "rows": rows,
        "sub_rows": sub_rows, "sub_summary": sub_summary,
        "smart_learning": smart_learning,
    })


# ---------------- projections + pick-from-report ----------------

PROJ_SORTS = {
    "proj": (lambda d: d["proj_pts"], True),
    "adj": (lambda d: d["adj_pts"], True),
    "player": (lambda d: d["name"].lower(), False),
    "team": (lambda d: d["team"], False),
    "pos": (lambda d: d["position"], False),
    "tkl": (lambda d: d["avg"]["tkl"], True),
    "sack": (lambda d: d["avg"]["sacks"], True),
    "ff": (lambda d: d["avg"]["ff"], True),
    "fr": (lambda d: d["avg"]["fr"], True),
    "int": (lambda d: d["avg"]["ints"], True),
    "td": (lambda d: d["avg"]["tds"], True),
    "season": (lambda d: d["season_pts"], True),
}


def _ko_started(ko_iso):
    if not ko_iso:
        return False
    ko = datetime.fromisoformat(ko_iso)
    if ko.tzinfo is None:
        ko = ko.replace(tzinfo=timezone.utc)
    return ko <= datetime.now(timezone.utc)


def _pick_counts(con, season: int, week: int) -> dict:
    """Live pick counts for the projections page: per player, how many
    members have selected them this week.

    Weekly picks plus sub-ins (a subbed-in player was selected too);
    each member counts once per player. CPU Smart/Random excluded —
    members only. Returns {player_id: count}.
    """
    try:
        rows = con.execute(
            "SELECT player_id, COUNT(DISTINCT member_id) AS n FROM ("
            " SELECT wp.player_id, wp.member_id FROM weekly_picks wp"
            " JOIN members m ON m.id = wp.member_id"
            " WHERE wp.season = ? AND wp.week = ? AND m.name NOT IN (?, ?)"
            " UNION ALL"
            " SELECT s.in_player_id, s.member_id FROM weekly_subs s"
            " JOIN members m ON m.id = s.member_id"
            " WHERE s.season = ? AND s.week = ? AND m.name NOT IN (?, ?)"
            ") GROUP BY player_id",
            (season, week, *_bonus.CPU_NAMES,
             season, week, *_bonus.CPU_NAMES)).fetchall()
    except Exception:
        # weekly_subs predates this deploy: fall back to picks alone.
        try:
            rows = con.execute(
                "SELECT wp.player_id, COUNT(DISTINCT wp.member_id) AS n"
                " FROM weekly_picks wp JOIN members m ON m.id = wp.member_id"
                " WHERE wp.season = ? AND wp.week = ?"
                " AND m.name NOT IN (?, ?)"
                " GROUP BY wp.player_id",
                (season, week, *_bonus.CPU_NAMES)).fetchall()
        except Exception:
            return {}
    return {r["player_id"]: r["n"] for r in rows}



_POS_COLORS = {"DL": "#f5c451", "LB": "#4ade80", "DB": "#38bdf8"}


def _donut_segments(shares):
    """SVG donut segments (dash, offset) for DL/LB/DB shares in %."""
    segs, acc = [], 0.0
    for g in ("DL", "LB", "DB"):
        pct = shares.get(g, 0.0)
        segs.append({"group": g, "color": _POS_COLORS[g],
                     "dash": f"{pct:.1f} {100 - pct:.1f}",
                     "offset": f"{25 - acc:.1f}"})
        acc += pct
    return segs


def _position_card(con, season, week, through, all_rows, pick_kos, member):
    """Points-by-position card (Adam, Dec 18, 2026): member's picks
    split vs league season points by DL/LB/DB, plus picking-help stats
    computed from weekly_stats. None when no completed weeks."""
    if through < 1 or not all_rows:
        return None
    league_pts = {g: 0.0 for g in _POS_COLORS}
    for r in all_rows:
        if r["position_group"] in league_pts:
            league_pts[r["position_group"]] += r["season_pts"]
    league_total = sum(league_pts.values())
    if league_total <= 0:
        return None
    league_share = {g: 100.0 * v / league_total
                    for g, v in league_pts.items()}
    your_counts = {g: 0 for g in _POS_COLORS}
    for p in pick_kos:
        if p["group"] in your_counts:
            your_counts[p["group"]] += 1
    n_picks = sum(your_counts.values())
    your_share = {g: (100.0 * c / n_picks if n_picks else 0.0)
                  for g, c in your_counts.items()}
    week_pts = season_total = None
    if member:
        week_pts = round(scoring.member_week_points(
            con, member["id"], season, week)[0], 1)
        season_total = round(sum(
            scoring.member_week_points(con, member["id"], season, w)[0]
            for w in range(1, week + 1)), 1)
    # Picking-help stats from completed weeks.
    cfg = scoring.scoring_map(con)
    stats = []
    try:
        sack_by = {r["g"]: (r["s"] or 0) for r in con.execute(
            "SELECT p.position_group AS g, SUM(ws.sacks) AS s "
            "FROM weekly_stats ws JOIN players p "
            "ON p.player_id = ws.player_id WHERE ws.season = ? "
            "AND ws.week <= ? GROUP BY p.position_group",
            (season, through))}
        sack_total = sum(sack_by.get(g, 0) for g in _POS_COLORS)
        if sack_total:
            stats.append({
                "value": f"{100.0 * sack_by.get('DL', 0) / sack_total:.0f}%",
                "label": "OF SACKS COME FROM DL"})
        to_by = {}
        for r in con.execute(
                "SELECT p.position_group AS g, COUNT(*) AS gp, "
                "SUM(ws.interceptions + ws.forced_fumbles + "
                "ws.fumble_recoveries) AS tos FROM weekly_stats ws "
                "JOIN players p ON p.player_id = ws.player_id "
                "WHERE ws.season = ? AND ws.week <= ? "
                "GROUP BY p.position_group", (season, through)):
            if r["gp"]:
                to_by[r["g"]] = (r["tos"] or 0) / r["gp"]
        if to_by.get("DL") and to_by.get("DB"):
            stats.append({
                "value": f"{to_by['DB'] / to_by['DL']:.1f}×",
                "label": "DB TURNOVER RATE VS DL"})
        dl_rows = [r for r in all_rows if r["position_group"] == "DL"]
        dl_rows.sort(key=lambda r: -r["proj_pts"])
        if dl_rows:
            top5 = dl_rows[:5]
            stats.append({
                "value": f"{sum(r['proj_pts'] for r in top5) / len(top5):.1f}",
                "label": "AVG PROJECTION, TOP 5 DL"})
    except Exception:
        stats = []
    legend = []
    for g in ("DL", "LB", "DB"):
        c = your_counts[g]
        yours = ("no picks selected" if c == 0 else
                 f"your {c} pick" + ("s" if c > 1 else ""))
        legend.append({"group": g, "color": _POS_COLORS[g],
                       "yours": yours,
                       "your_pct": round(your_share[g]),
                       "league_pts": round(league_pts[g], 1),
                       "league_pct": round(league_share[g])})
    return {"week": week, "week_pts": week_pts,
            "season_total": season_total,
            "league_total": round(league_total, 1),
            "your_counts": your_counts,
            "your_segments": _donut_segments(your_share),
            "league_segments": _donut_segments(league_share),
            "legend": legend, "stats": stats[:3]}


def _projections_context(con, request, token="", sort="proj", dir="",
                         pos="", q=""):
    season = _db.current_season(con)
    week = _db.current_pick_week(con, season)
    through = week - 1
    member = None
    if token:
        member = con.execute("SELECT * FROM members WHERE pick_token = ?",
                             (token,)).fetchone()
    rows, picks, picked_ids = [], [], set()
    all_rows = []
    if through >= 1:
        rows = scoring.projections(con, season, through)
        all_rows = list(rows)
        if pos in ("DB", "DL", "LB"):
            rows = [r for r in rows if r["position_group"] == pos]
        if q:
            ql = q.lower()
            rows = [r for r in rows if ql in r["name"].lower()]
        matchup.annotate_rows(con, season, week, through, rows,
                              scoring.scoring_map(con))
        keyfn, default_desc = PROJ_SORTS.get(sort, PROJ_SORTS["proj"])
        desc = (dir == "desc") if dir in ("asc", "desc") else default_desc
        rows.sort(key=keyfn, reverse=desc)
    if member:
        picks = con.execute(
            "SELECT wp.player_id, wp.is_bonus, p.name, p.team, "
            "p.position_group, p.status FROM weekly_picks wp "
            "JOIN players p ON p.player_id = wp.player_id "
            "WHERE wp.member_id = ? AND wp.season = ? AND wp.week = ?",
            (member["id"], season, week)).fetchall()
        picked_ids = {p["player_id"] for p in picks}
    # Pick-page cap: 5 base slots + 1 per bonus grant earned for this week (max 7).
    cap = (_bonus.cap_for(con, member["id"], season, week)
           if member else scoring.WEEKLY_PICKS)
    kos = {r["home_team"]: r["kickoff_utc"] for r in con.execute(
        "SELECT home_team, kickoff_utc FROM games WHERE season=? AND week=?",
        (season, week))}
    kos.update({r["away_team"]: r["kickoff_utc"] for r in con.execute(
        "SELECT away_team, kickoff_utc FROM games WHERE season=? AND week=?",
        (season, week))})
    # per-row pick state for the template
    counts = _pick_counts(con, season, week)
    injuries = _injuries_map(con)
    for r in rows:
        pid = r["player_id"]
        r["chip"] = injuries.get(pid) or scoring.status_chip(r["status"])
        r["pick_count"] = counts.get(pid, 0)
        if pid in picked_ids:
            r["state"] = "picked"
        else:
            ko = kos.get(r["team"])
            if ko and _ko_started(ko):
                r["state"] = "started"
            elif not ko:
                r["state"] = "bye"
            else:
                r["state"] = "open"
    pick_kos = []
    for p in picks:
        ko = _db.player_kickoff(con, p["player_id"], season, week)
        pick_kos.append({"name": p["name"], "team": p["team"],
                         "player_id": p["player_id"],
                         "group": p["position_group"] or "",
                         "chip": injuries.get(p["player_id"]) or
                         scoring.status_chip(p["status"] or ""),
                         "lock_label": (_et_kickoff_label(ko) if ko
                                        else "Bye (no game)"),
                         "is_bonus": bool(p["is_bonus"]),
                         "started": _ko_started(ko) if ko else False})
    pos_card = _position_card(con, season, week, through, all_rows,
                              pick_kos, member)
    return {
        "season": season, "week": week, "through": through,
        "rows": rows, "member": member,
        "picks": pick_kos, "cap": cap, "pos_card": pos_card,
        "accuracy": (_accuracy_card(con, season, through)
                     if _accuracy_public(con) else None),
        "scoring": scoring.scoring_map(con),
        "sort": sort if sort in PROJ_SORTS else "proj",
        "dir": dir if dir in ("asc", "desc") else "",
        "pos": pos, "q": q, "token": token,
        "sort_links": _sort_links(token, sort, dir, pos, q),
    }


@app.get("/projections", response_class=HTMLResponse)
def projections_page(request: Request, token: str = "", sort: str = "proj",
                     dir: str = "", pos: str = "", q: str = ""):
    if not token:
        # Member opened their personal pick link earlier? The session
        # cookie (or staging pick cookie) identifies them, so they don't
        # have to paste their token.
        token = _request_pick_token(request) or ""
    con = _db.connect()
    ctx = _projections_context(con, request, token, sort, dir, pos, q)
    con.close()
    return templates.TemplateResponse(request, "projections.html", {
        "request": request, **ctx,
        "notice": request.query_params.get("notice", ""),
    })


@app.get("/projections/pick-counts.json")
def projections_pick_counts_json(request: Request):
    """Live pick counts for the projections page poller.

    Same auth as the page (pick-link session cookie). 401 when signed
    out so the poller stands down quietly. Returns the current pick
    week's per-player member counts.
    """
    if not _request_pick_token(request):
        return JSONResponse({"detail": "Not signed in"}, status_code=401)
    con = _db.connect()
    season = _db.current_season(con)
    week = _db.current_pick_week(con, season)
    counts = _pick_counts(con, season, week)
    con.close()
    return JSONResponse({"week": week, "counts": counts})


SORT_LABELS = [
    ("player", "Player"), ("team", "Team"), ("pos", "Pos"), ("proj", "Proj"),
    ("adj", "Adj"),
    ("tkl", "Tkl/g"), ("sack", "Sack/g"), ("ff", "FF/g"), ("fr", "FR/g"),
    ("int", "INT/g"), ("td", "TD/g"), ("season", "Season"),
]


@app.get("/player/{player_id}.json")
def player_card(player_id: str):
    """Player popup data: info, injury/bye warnings, per-week game stats."""
    con = _db.connect()
    season = _db.current_season(con)
    p = con.execute(
        "SELECT player_id, name, team, position, position_group, status "
        "FROM players WHERE player_id = ?", (player_id,)
    ).fetchone()
    if not p:
        con.close()
        raise HTTPException(status_code=404, detail="unknown player")
    status = (p["status"] or "").upper()
    warnings = []
    if status and status != "ACT":
        label = {"RES": "On reserve (IR/out)", "INA": "Inactive"}.get(status, status)
        warnings.append({"kind": "injury", "text": label})
    # Bye weeks: weeks 1-18 where the player's team has no scheduled game.
    team_weeks = {r["week"] for r in con.execute(
        "SELECT week FROM games WHERE season = ? AND (home_team = ? OR away_team = ?)",
        (season, p["team"], p["team"])).fetchall()}
    cur_pick = _db.current_pick_week(con, season)
    byes = [w for w in range(1, 19) if w not in team_weeks and w >= cur_pick]
    for w in byes:
        warnings.append({"kind": "bye", "text": f"Bye week {w}"})
    cfg = scoring.scoring_map(con)
    weeks = []
    for r in con.execute(
        "SELECT * FROM weekly_stats WHERE player_id = ? AND season = ? ORDER BY week",
        (player_id, season)).fetchall():
        stats = {k: (r[k] or 0) for k in scoring.STAT_KEYS}
        pts = sum(stats[k] * cfg.get(k, 0) for k in scoring.STAT_KEYS)
        weeks.append({"week": r["week"], "stats": stats, "points": round(pts, 1)})
    season_summary = None
    try:
        pool = scoring.projections(con, season, cur_pick - 1)
        me = next((r for r in pool if r["player_id"] == player_id), None)
        if me:
            tot = me.get("tot") or {}
            season_summary = {
                "points": round(me["season_pts"], 1),
                "rank_label": me.get("pos_rank_label"),
                "per_game": round(me["season_pts"] / me["gp"], 1)
                if me.get("gp") else 0,
                "totals": {
                    "tackles": tot.get("tkl", 0), "sacks": tot.get("sacks", 0),
                    "forced_fumbles": tot.get("ff", 0),
                    "fumble_recoveries": tot.get("fr", 0),
                    "interceptions": tot.get("ints", 0),
                    "safeties": tot.get("saf", 0),
                    "def_tds": tot.get("tds", 0)}}
    except Exception:
        season_summary = None
    depth = []
    try:
        for r in con.execute(
                "SELECT slot, player_name FROM depth_chart "
                "WHERE team = ? AND position_group = ? ORDER BY slot",
                (p["team"], p["position_group"])):
            match = con.execute(
                "SELECT player_id FROM players WHERE name = ? AND team = ?",
                (r[1], p["team"])).fetchone()
            depth.append({"slot": r[0], "name": r[1],
                          "player_id": match[0] if match else None,
                          "me": r[1] == p["name"]})
    except Exception:
        depth = []
    con.close()
    return JSONResponse({
        "depth_chart": depth,
        "season": season_summary,
        "player_id": p["player_id"], "name": p["name"], "team": p["team"],
        "position": p["position"], "position_group": p["position_group"],
        "status": p["status"], "warnings": warnings, "weeks": weeks,
    })


def _sort_links(token, sort, dir, pos, q):
    from urllib.parse import urlencode
    links = []
    for key, label in SORT_LABELS:
        _, default_desc = PROJ_SORTS[key]
        cur = dir if dir in ("asc", "desc") else ("desc" if default_desc else "asc")
        if sort == key:
            ndir = "asc" if cur == "desc" else "desc"
            arrow, active = (" ▼" if cur == "desc" else " ▲"), True
        else:
            ndir, arrow, active = ("desc" if default_desc else "asc"), "", False
        params = {"token": token, "sort": key, "dir": ndir,
                  "pos": pos, "q": q}
        links.append({"label": label, "url": "/projections?" + urlencode(params),
                      "arrow": arrow, "active": active})
    return links


def _proj_redirect(token, sort, dir, pos, q, notice=""):
    from urllib.parse import urlencode
    params = {"token": token, "sort": sort, "dir": dir,
              "pos": pos, "q": q}
    if notice:
        params["notice"] = notice
    return RedirectResponse("/projections?" + urlencode(params),
                            status_code=303)


@app.post("/projections/pick", response_class=HTMLResponse)
def projections_pick(request: Request, token: str = Form(""),
                     player_id: str = Form(""), sort: str = Form("proj"),
                     dir: str = Form(""), pos: str = Form(""),
                     q: str = Form("")):
    con = _db.connect()
    m = con.execute("SELECT * FROM members WHERE pick_token = ?",
                    (token,)).fetchone()
    if not m:
        con.close()
        raise HTTPException(404, "bad pick link")
    if dict(m).get("is_active", 1) == 0:
        con.close()
        raise HTTPException(404, "account deactivated")
    season = _db.current_season(con)
    week = _db.current_pick_week(con, season)
    # Validation + write shared with the Telegram bot (pick_actions).
    err, info = _pick_actions.add_pick(con, m, season, week, player_id)
    con.close()
    if err:
        return _proj_redirect(token, sort, dir, pos, q, notice="err:" + err)
    return _proj_redirect(token, sort, dir, pos, q,
                          notice="ok:picked " + info["prow"]["name"])


@app.post("/projections/unpick", response_class=HTMLResponse)
def projections_unpick(request: Request, token: str = Form(""),
                       player_id: str = Form(""), sort: str = Form("proj"),
                       dir: str = Form(""), pos: str = Form(""),
                       q: str = Form("")):
    con = _db.connect()
    m = con.execute("SELECT * FROM members WHERE pick_token = ?",
                    (token,)).fetchone()
    if not m:
        con.close()
        raise HTTPException(404, "bad pick link")
    if dict(m).get("is_active", 1) == 0:
        con.close()
        raise HTTPException(404, "account deactivated")
    season = _db.current_season(con)
    week = _db.current_pick_week(con, season)
    err, info = _pick_actions.drop_pick(con, m, season, week, player_id)
    con.close()
    if err:
        # Unknown pick was a silent no-op before the extraction; keep
        # the locked-game notice, swallow the rest.
        if "locked" in err:
            return _proj_redirect(token, sort, dir, pos, q,
                                  notice="err:" + err)
        return _proj_redirect(token, sort, dir, pos, q)
    return _proj_redirect(token, sort, dir, pos, q,
                          notice="ok:removed " + info["row"]["name"])


@app.post("/submit/{token}/gamble")
def gamble_choice(request: Request, token: str, choice: str = Form("")):
    """Bonus-picks gamble: after banking Leg 1, CASH OUT (keep 1 bonus
    pick, guaranteed) or RIDE (2 if you beat Vix, 0 if you don't).

    Default is cash out; the choice stays changeable until the final
    window's kickoff. JSON when the dashboard's fetch asks for it,
    otherwise a redirect back to the dashboard (plain-form fallback).
    """
    con = _db.connect()
    m = con.execute("SELECT * FROM members WHERE pick_token = ?",
                    (token,)).fetchone()
    if not m:
        con.close()
        raise HTTPException(404, "bad pick link")
    if dict(m).get("is_active", 1) == 0:
        con.close()
        raise HTTPException(404, "account deactivated")
    season = _db.current_season(con)
    week = _db.current_pick_week(con, season)
    banked, _, _ = _bonus.leg1_banked(con, m["id"], season, week)
    if not banked:
        con.close()
        return JSONResponse({"ok": False, "error": "Leg 1 not banked yet"},
                            status_code=400)
    ok, reason = _bonus.set_gamble(con, m["id"], season, week, choice)
    if not ok:
        con.close()
        return JSONResponse({"ok": False, "error": reason}, status_code=400)
    status = _bonus.bonus_status(con, m["id"], season, week)
    con.close()
    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"ok": True, "choice": choice, "bonus": status})
    return RedirectResponse("/", status_code=303)


@app.post("/submit/{token}/vs-cpu-opt-in")
def vs_cpu_opt_in(request: Request, token: str):
    """Vs-CPU tracker opt-in: accept the Vix challenge.

    One-way and idempotent: sets vs_cpu_opt_in_week to the current
    pick week when NULL; a repeat tap is a no-op. The record counts
    from the opt-in week onward — no backfill. JSON when the
    dashboard's fetch asks for it, otherwise a redirect back to the
    dashboard (plain-form fallback). No audit row: this is a
    membership-state change, not a score change, and the audit log's
    contract is score changes (an untyped row would also render as a
    junk line in the member's why-my-score-changed feed).
    """
    con = _db.connect()
    m = con.execute("SELECT * FROM members WHERE pick_token = ?",
                    (token,)).fetchone()
    if not m:
        con.close()
        raise HTTPException(404, "bad pick link")
    if dict(m).get("is_active", 1) == 0:
        con.close()
        raise HTTPException(404, "account deactivated")
    season = _db.current_season(con)
    week = _db.current_pick_week(con, season)
    opted = dict(m).get("vs_cpu_opt_in_week")
    if opted is None:
        con.execute("UPDATE members SET vs_cpu_opt_in_week = ? WHERE id = ?",
                    (week, m["id"]))
        con.commit()
        opted = week
    con.close()
    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"ok": True, "opt_in_week": opted})
    return RedirectResponse("/", status_code=303)
