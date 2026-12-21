"""Optional Telegram pings for the trading bots.

Set repository secrets TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID (the same ones the
idx-sentiment repo uses). Without them this does nothing. A failed ping never
stops a bot.
"""
from __future__ import annotations

import os

import requests

ICONS = {"entry placed": "🎯", "entry filled": "✅", "target sell": "💰", "closed": "🛑",
         "stop re-placed": "🛡", "entry cancelled": "↩️", "entry gone": "↩️", "exit filled": "🏁",
         "order refused": "⚠️"}
QUIET = {"skipped"}  # too chatty for a phone


def lines(log: list[dict]) -> list[str]:
    out = []
    for e in log:
        if e.get("event") in QUIET:
            continue
        bits = [ICONS.get(e["event"], "•"), f"<b>{e['ticker']}</b>", e["event"]]
        if e.get("qty") not in ("", None):
            bits.append(f"{e['qty']} sh")
        if e.get("price") not in ("", None):
            bits.append(f"@ {e['price']}")
        if e.get("pnl_gbp") not in ("", None):
            bits.append(f"(£{e['pnl_gbp']})")
        if e.get("note"):
            bits.append(f"· {e['note']}")
        out.append(" ".join(str(b) for b in bits))
    return out


def send(title: str, body: list[str]) -> None:
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat or not body:
        return
    try:
        requests.post(f"https://api.telegram.org/bot{token}/sendMessage", timeout=15,
                      data={"chat_id": chat, "parse_mode": "HTML", "disable_web_page_preview": "true",
                            "text": f"<b>{title}</b>\n" + "\n".join(body)[:3900]})
    except Exception as e:  # noqa: BLE001
        print(f"Telegram ping failed: {e}")


if __name__ == "__main__":
    if not os.environ.get("TELEGRAM_BOT_TOKEN") or not os.environ.get("TELEGRAM_CHAT_ID"):
        raise SystemExit("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID secrets are not set")
    sample = [{"ticker": "TEST", "event": "entry filled", "qty": 1, "price": 100.0, "pnl_gbp": "", "note": "dummy ping"}]
    send("Swing Radar · test ping 👋", notify_lines := lines(sample))
    print("Sent:", notify_lines)
