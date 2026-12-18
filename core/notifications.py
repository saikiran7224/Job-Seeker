"""Optional Webhook / Telegram notifications for strong matches & scheduled run summaries."""

import httpx

from core import storage


def send_alert(engine, title, message, transport=None):
    """Best-effort notification via configured Webhook URL and/or Telegram Bot. Returns {channel: bool}."""
    cfg = storage.get_config(engine, "notifications", {}) or {}
    results = {}
    text = f"{title}\n{message}".strip()
    webhook = (cfg.get("webhook_url") or "").strip()
    tg_token = (cfg.get("telegram_bot_token") or "").strip()
    tg_chat = (cfg.get("telegram_chat_id") or "").strip()

    if not webhook and not (tg_token and tg_chat):
        return results

    try:
        with httpx.Client(transport=transport, timeout=8.0) as client:
            if webhook:
                try:
                    resp = client.post(webhook, json={"title": title, "text": text, "message": message})
                    results["webhook"] = 200 <= resp.status_code < 300
                except Exception:  # noqa: BLE001
                    results["webhook"] = False
            if tg_token and tg_chat:
                try:
                    url = f"https://api.telegram.org/bot{tg_token}/sendMessage"
                    resp = client.post(url, json={"chat_id": tg_chat, "text": text})
                    results["telegram"] = 200 <= resp.status_code < 300
                except Exception:  # noqa: BLE001
                    results["telegram"] = False
    except Exception:  # noqa: BLE001
        pass
    return results
