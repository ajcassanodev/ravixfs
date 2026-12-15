#!/usr/bin/env python3
"""Telegram webhook setup (2026-12-15.3).

Switches bot inbound delivery between webhook (Telegram pushes each
update to POST /telegram/webhook instantly) and getUpdates polling
(the 1-minute timer). Run on the server:

    venv/bin/python poller/telegram_webhook_setup.py set|delete|info

  set     Point Telegram at the webhook (url from
          TELEGRAM_WEBHOOK_BASE_URL, default
          https://staging.ravixfs.com, + /telegram/webhook) with
          secret_token from TELEGRAM_WEBHOOK_SECRET.
  delete  Remove the webhook; inbound reverts to polling.
  info    Print getWebhookInfo (url, pending count, last error).
          Never prints the token or secret.

Env comes from the process environment, falling back to
/etc/ravixfs.env (the systemd EnvironmentFile) so a manual run
works without sourcing it first. Values are never printed.

After `set`, /etc/ravixfs.env must carry:
    TELEGRAM_INBOUND=webhook
    TELEGRAM_WEBHOOK_SECRET=<the secret>
and the app must be restarted. After `delete`, set
TELEGRAM_INBOUND=poll (or remove the line) and restart. Telegram
forbids getUpdates while a webhook is set, which is why the mode
flag exists: poll_updates no-ops in webhook mode.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app import telegram as _telegram  # noqa: E402

ENV_FILE = "/etc/ravixfs.env"
ENV_KEYS = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_BOT_USERNAME",
            "TELEGRAM_INBOUND", "TELEGRAM_WEBHOOK_SECRET",
            "TELEGRAM_WEBHOOK_BASE_URL")


def _load_env_file(path=ENV_FILE):
    """Fill missing env vars from the server env file. Simple
    KEY=VALUE lines; existing process env wins. Values never
    printed."""
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key in ENV_KEYS and not os.environ.get(key):
            os.environ[key] = value.strip().strip('"').strip("'")


def cmd_set() -> int:
    if not _telegram.configured():
        print("TELEGRAM_BOT_TOKEN is not set; nothing done.")
        return 1
    if not _telegram.webhook_secret():
        print("TELEGRAM_WEBHOOK_SECRET is not set; nothing done.")
        print("Generate one (openssl rand -hex 24), add it to "
              f"{ENV_FILE}, then re-run.")
        return 1
    try:
        ok = _telegram.set_webhook()
    except Exception as exc:
        print(f"setWebhook failed: {type(exc).__name__}")
        return 1
    if not ok:
        print("setWebhook was rejected by Telegram; check `info`.")
        return 1
    print(f"Webhook set: {_telegram.webhook_url()}")
    print(f"Make sure {ENV_FILE} contains:")
    print("    TELEGRAM_INBOUND=webhook")
    print("    TELEGRAM_WEBHOOK_SECRET=<the secret you generated>")
    print("then restart the app: systemctl restart ravixfs-staging")
    return 0


def cmd_delete() -> int:
    if not _telegram.configured():
        print("TELEGRAM_BOT_TOKEN is not set; nothing done.")
        return 1
    try:
        ok = _telegram.delete_webhook()
    except Exception as exc:
        print(f"deleteWebhook failed: {type(exc).__name__}")
        return 1
    if not ok:
        print("deleteWebhook was rejected by Telegram; check `info`.")
        return 1
    print("Webhook deleted; inbound reverts to getUpdates polling.")
    print(f"Set in {ENV_FILE}:")
    print("    TELEGRAM_INBOUND=poll")
    print("then restart the app: systemctl restart ravixfs-staging")
    return 0


def cmd_info() -> int:
    if not _telegram.configured():
        print("TELEGRAM_BOT_TOKEN is not set; nothing done.")
        return 1
    try:
        info = _telegram.webhook_info()
    except Exception as exc:
        print(f"getWebhookInfo failed: {type(exc).__name__}")
        return 1
    if not isinstance(info, dict):
        print("getWebhookInfo returned nothing usable.")
        return 1
    print(f"url: {info.get('url') or '(none — polling mode)'}")
    print(f"pending_update_count: {info.get('pending_update_count', 0)}")
    if info.get("last_error_message"):
        print(f"last_error_date: {info.get('last_error_date')}")
        print(f"last_error_message: {info['last_error_message']}")
    print(f"inbound mode (env): {_telegram.inbound_mode()}")
    return 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 1 or argv[0] not in ("set", "delete", "info"):
        print(__doc__)
        return 2
    _load_env_file()
    return {"set": cmd_set, "delete": cmd_delete,
            "info": cmd_info}[argv[0]]()


if __name__ == "__main__":
    sys.exit(main())
