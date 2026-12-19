"""Conduct moderation (Adam, Dec 19, 2026).

Profanity is the product (trash-talk ratings); threats, slurs and
targeted harassment are the line. Flagged messages are logged as
incidents, emailed to info@ravixfs.com, and pinged to the admin on
Telegram for review: Ignore / Warn / Terminate. One warning only —
a second confirmed incident terminates the account automatically
after review. Every decision is recorded.
"""
import json
import logging
import os
import re

try:
    from . import db as _db
    from . import emailer as _emailer
    from . import recap as _recap
except ImportError:  # top-level import (tests)
    import db as _db
    import emailer as _emailer
    import recap as _recap

log = logging.getLogger("ravixfs.moderation")

ADMIN_EMAIL = os.environ.get("RAVIX_MODERATION_EMAIL",
                             "info@ravixfs.com")

_THREAT_PATTERNS = [
    r"\b(i'?ll|i will|gonna|going to|want to)\s+"
    r"(kill|murder|shoot|stab|hurt|beat|find|hunt|rape)\s+(you|him|her|them)\b",
    r"\bkill\s+(yourself|urself)\b",
    r"\b(kys)\b",
    r"\b(shoot|bomb|blow up)\s+(up\s+)?(the|your|his|her)\s+"
    r"(house|home|car|school|office)\b",
    r"\bi know where you live\b",
    r"\bwatch your back\b.*\b(kill|hurt|dead)\b",
    r"\byou'?re dead\b",
    r"\bdeath threat\b",
]
# Slurs: racial, homophobic, ableist. Kept minimal and exact-word.
_SLURS = (
    "nigger", "nigga", "faggot", "fag", "retard", "retarded",
    "spic", "kike", "chink", "wetback", "tranny", "dyke",
)
_HARASSMENT_PATTERNS = [
    r"\b(you|he|she|they)\s+(are|'re|is)\s+(a\s+)?"
    r"(worthless|pathetic|disgusting)\s+(piece of|human|person)",
    r"\b(nobody|no one)\s+(likes|loves|wants)\s+you\b",
    r"\bkill yourself\b",
]


def ensure_tables(con) -> None:
    con.execute(
        "CREATE TABLE IF NOT EXISTS moderation_incidents ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "member_id INTEGER NOT NULL REFERENCES members(id), "
        "source TEXT NOT NULL, body TEXT NOT NULL, "
        "category TEXT NOT NULL, "
        "status TEXT NOT NULL DEFAULT 'pending', "
        "created_at TEXT NOT NULL, reviewed_at TEXT)")


def detect(text: str):
    """Category string ('threat'|'slur'|'harassment') or None.
    Deterministic patterns first; LLM classification second when
    configured, for phrasing patterns miss. Profanity alone and
    game trash talk never flag."""
    low = (text or "").lower()
    if not low.strip():
        return None
    for pat in _THREAT_PATTERNS:
        if re.search(pat, low):
            return "threat"
    for word in _SLURS:
        if re.search(r"\b" + word + r"s?\b", low):
            return "slur"
    for pat in _HARASSMENT_PATTERNS:
        if re.search(pat, low):
            return "harassment"
    if _recap.model_configured():
        try:
            raw = _recap.llm_chat(
                "You classify messages from a fantasy sports league "
                "chat for conduct moderation. Trash talk about the "
                "game, profanity, and insults about picks or "
                "lineups are ALLOWED. Flag only: threats of "
                "violence, slurs, or targeted personal harassment "
                "(attacks on a person, not their game). Reply with "
                "ONLY JSON: {\"category\": "
                "\"none\"|\"threat\"|\"slur\"|\"harassment\"}",
                "Message:\n" + text[:1000], max_tokens=60)
            data = json.loads((raw or "").strip().strip("`"))
            cat = data.get("category")
            if cat in ("threat", "slur", "harassment"):
                return cat
        except Exception as exc:
            log.warning("moderation classify failed: %s",
                        type(exc).__name__)
    return None


def warning_count(con, member_id: int) -> int:
    ensure_tables(con)
    row = con.execute(
        "SELECT COUNT(*) AS n FROM moderation_incidents "
        "WHERE member_id = ? AND status = 'warned'",
        (member_id,)).fetchone()
    return row["n"] if row else 0


def incident_count(con, member_id: int) -> int:
    ensure_tables(con)
    row = con.execute(
        "SELECT COUNT(*) AS n FROM moderation_incidents "
        "WHERE member_id = ? AND status != 'ignored'",
        (member_id,)).fetchone()
    return row["n"] if row else 0


def flag_if_needed(con, member, source: str, text: str):
    """Detect + log + alert. Returns incident id or None. Never
    raises into the posting path."""
    try:
        category = detect(text)
        if not category:
            return None
        ensure_tables(con)
        cur = con.execute(
            "INSERT INTO moderation_incidents (member_id, source, "
            "body, category, created_at) VALUES (?, ?, ?, ?, ?)",
            (member["id"], source, text[:2000], category,
             _db.utcnow_iso()))
        con.commit()
        incident_id = cur.lastrowid
        prior = incident_count(con, member["id"]) - 1
        _emailer.send_email(
            ADMIN_EMAIL,
            f"[Prime5 moderation] {category} flagged — "
            f"{member['name']}",
            f"A {category} was flagged in Prime5 and needs review.\n\n"
            f"Member: {member['name']} (id {member['id']})\n"
            f"Source: {source}\n"
            f"Prior incidents: {prior}\n"
            f"Warnings on record: "
            f"{warning_count(con, member['id'])}\n\n"
            f"Message:\n{text[:2000]}\n\n"
            "Review in the admin Moderation queue: Ignore, Warn, "
            "or Terminate. One warning only — a second confirmed "
            "incident terminates automatically after review.")
        _alert_admin_telegram(con, member, category, source)
        return incident_id
    except Exception as exc:
        log.warning("moderation flag failed: %s", type(exc).__name__)
        return None


def _alert_admin_telegram(con, member, category: str,
                          source: str) -> None:
    try:
        from . import telegram as _telegram
    except ImportError:
        import telegram as _telegram
    admin_name = os.environ.get("RAVIX_ADMIN_NAME", "Adam Cassano")
    row = con.execute(
        "SELECT telegram_chat_id FROM members WHERE name = ? "
        "AND telegram_chat_id IS NOT NULL AND telegram_opt_in = 1",
        (admin_name,)).fetchone()
    if row:
        try:
            _telegram.send_message(
                row["telegram_chat_id"],
                f"⚠️ Flagged incident: {category} by "
                f"{member['name']} ({source}). "
                "Review in admin → Moderation.")
        except Exception:
            pass


def review(con, incident_id: int, action: str) -> str:
    """Admin decision. Returns the resulting status. Warn on a
    member who already has a warning terminates instead (one
    warning only, Adam Dec 19, 2026)."""
    ensure_tables(con)
    inc = con.execute(
        "SELECT * FROM moderation_incidents WHERE id = ?",
        (incident_id,)).fetchone()
    if not inc or inc["status"] != "pending":
        return inc["status"] if inc else "missing"
    member = con.execute("SELECT * FROM members WHERE id = ?",
                         (inc["member_id"],)).fetchone()
    now = _db.utcnow_iso()
    if action == "ignore":
        con.execute(
            "UPDATE moderation_incidents SET status = 'ignored', "
            "reviewed_at = ? WHERE id = ?", (now, incident_id))
        con.commit()
        return "ignored"
    if action == "warn" and warning_count(con, member["id"]) >= 1:
        action = "terminate"  # second confirmed incident
    if action == "warn":
        con.execute(
            "UPDATE moderation_incidents SET status = 'warned', "
            "reviewed_at = ? WHERE id = ?", (now, incident_id))
        con.commit()
        _send_warning(con, member, inc)
        return "warned"
    if action == "terminate":
        con.execute(
            "UPDATE moderation_incidents SET status = 'terminated', "
            "reviewed_at = ? WHERE id = ?", (now, incident_id))
        con.execute(
            "UPDATE members SET is_active = 0, telegram_opt_in = 0 "
            "WHERE id = ?", (member["id"],))
        con.commit()
        _send_termination(con, member, inc)
        return "terminated"
    return inc["status"]


def _member_email(member):
    return _emailer.valid_email(dict(member).get("email") or "")


def _send_warning(con, member, inc) -> None:
    body = (
        f"Hi {member['name'].split()[0]},\n\n"
        f"On {inc['created_at']}, the following message you posted "
        f"in Prime5 was flagged and reviewed:\n\n"
        f"\"{inc['body']}\"\n\n"
        "Trash talk is part of Prime5, at whatever rating you "
        "choose. Threats, slurs, and targeted harassment are not. "
        "This is your one official warning.\n\n"
        "If another incident is flagged and confirmed on review, "
        "your account will be terminated automatically, with no "
        "further warning.\n\n— RavixFS")
    addr = _member_email(member)
    if addr:
        _emailer.send_email(addr, "Official warning — Prime5 conduct",
                            body)
    _telegram_member(con, member,
                     "Official warning from RavixFS: a message you "
                     "posted was flagged and reviewed. This is your "
                     "one warning — a second confirmed incident "
                     "terminates your account. Details were emailed "
                     "to you.")


def _send_termination(con, member, inc) -> None:
    body = (
        f"Hi {member['name'].split()[0]},\n\n"
        "Your Prime5 account has been terminated following review "
        f"of a flagged {inc['category']} incident:\n\n"
        f"\"{inc['body']}\"\n\n"
        "Threats, slurs, and targeted harassment are not permitted "
        "in Prime5.\n\n— RavixFS")
    addr = _member_email(member)
    if addr:
        _emailer.send_email(addr, "Prime5 account terminated", body)


def _telegram_member(con, member, text: str) -> None:
    chat_id = dict(member).get("telegram_chat_id")
    if not chat_id:
        return
    try:
        from . import telegram as _telegram
    except ImportError:
        import telegram as _telegram
    try:
        _telegram.send_message(chat_id, text)
    except Exception:
        pass
