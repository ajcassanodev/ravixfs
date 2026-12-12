#!/usr/bin/env python3
"""Telegram-only connection check (2026-12-12.8).

Runs every minute via ravixfs-staging-telegram.timer so a member who
taps Connect Telegram -> Start gets the welcome within about a minute
instead of waiting for the 15-minute data poller. Does ONLY the
inbound getUpdates/linking work (app.telegram.poll_updates) -- no
Tank01 calls, no scoring, no reminders or lock warnings; those stay
on the 15-minute poller. Safe no-op without TELEGRAM_BOT_TOKEN.
Overlap with the 15-minute poller is guarded by the flock inside
poll_updates, so the stored getUpdates offset can't race.
"""
import os
import sqlite3
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app import telegram as _telegram  # noqa: E402

DB_PATH = os.environ.get("RAVIXFS_DB", "/opt/ravixfs-staging/ravixfs.db")


def main() -> int:
    if not _telegram.configured():
        return 0
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        linked = _telegram.poll_updates(con)
    except Exception as exc:
        # Never fail the unit: the next minute retries. Class only --
        # never anything token-shaped.
        print(f"telegram check skipped: {type(exc).__name__}")
        return 0
    finally:
        con.close()
    if linked:
        print(f"telegram members connected: {linked}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
