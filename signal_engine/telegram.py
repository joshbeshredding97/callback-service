import json
import logging
import urllib.request

from . import config

log = logging.getLogger("telegram")


def format_signal(s):
    return "\n".join([
        f"{'🟢' if s['side'] == 'BUY' else '🔴'} {s['side']} {s['outcome']}  |  Score {s['score']}/100",
        f"📊 {s['market']}",
        f"💵 Whale entry {s['price'] * 100:.1f}c  |  you now ~{s['follow_price'] * 100:.1f}c"
        + (f" (buying the other side)" if s["side"] == "SELL" else ""),
        f"🐋 {s['wallet']}",
        f"💰 Amount ${s['usd']:,.0f}",
        f"🎯 Win rate {s['win_rate']:.0%} ({s['resolved_markets']} markets)",
        f"📈 Lifetime P&L ${s['lifetime_pnl']:,.0f}",
        f"🤝 {s['confirming']} profitable whale(s) confirming, {s['opposing']} opposing",
        f"🧠 {s['explanation']}",
        f"🔗 {s['url']}",
    ])


def format_result(s):
    icon = {"WIN": "✅", "LOSS": "❌", "PUSH": "➖"}[s["status"]]
    return (f"{icon} {s['status']}: {s['side']} {s['outcome']} | {s['market']}\n"
            f"Paper P&L on ${config.PAPER_STAKE:.0f}: {s['pnl']:+.2f}")


def send(text):
    """No-op unless both Telegram variables are set."""
    if not (config.TELEGRAM_BOT_TOKEN and config.TELEGRAM_CHAT_ID):
        return
    try:
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/sendMessage",
            data=json.dumps({"chat_id": config.TELEGRAM_CHAT_ID, "text": text[:4000],
                             "disable_web_page_preview": True}).encode(),
            headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=15).close()
    except Exception as exc:
        # never log the URL: it contains the bot token
        log.warning("Telegram send failed: %s", type(exc).__name__)
