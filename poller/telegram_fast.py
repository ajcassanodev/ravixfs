#!/usr/bin/env python3
"""Telegram connection check + score alerts (2026-12-12.8/.11).

Runs every minute via ravixfs-staging-telegram.timer so a member who
taps Connect Telegram -> Start gets the welcome within about a minute
instead of waiting for the 15-minute data poller, and so score
alerts land within about a minute of the scoring data updating.
Does the inbound getUpdates/linking work (app.telegram.poll_updates;
a no-op when TELEGRAM_INBOUND=webhook, since Telegram pushes updates
to the site instead and 409s getUpdates) plus score alerts
(app.telegram.run_score_alerts) -- no Tank01
calls, no reminders or lock warnings; those stay on the 15-minute
poller. Safe no-op without TELEGRAM_BOT_TOKEN. Overlap with the
15-minute poller is guarded by flocks inside both functions, so the
stored getUpdates offset can't race and alerts can't double-send.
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
    linked = 0
    alerts = 0
    try:
        linked = _telegram.poll_updates(con)
        row = con.execute(
            "SELECT MAX(season) AS s FROM games").fetchone()
        season = row["s"] if row and row["s"] else 2026
        alerts = _telegram.run_score_alerts(con, season)
    except Exception as exc:
        # Never fail the unit: the next minute retries. Class only --
        # never anything token-shaped.
        print(f"telegram check skipped: {type(exc).__name__}")
        return 0
    finally:
        con.close()
    if linked:
        print(f"telegram members connected: {linked}")
    if alerts:
        print(f"telegram score alerts sent: {alerts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
