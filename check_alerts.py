"""One pass over the price alerts: fetch live prices, fire any crossings, exit.

Run about every 5 minutes in market hours by .github/workflows/check-alerts.yml.
Each pass compares the price's side of a level with the side saved by the last
pass, so a crossing between passes (including an overnight gap) is caught. A spike
that crosses and comes back between two passes is not.

- The first pass for an alert only saves a baseline; it never fires.
- One-shot: a fired alert is retired until it is re-armed in the app.
- If Telegram fails, nothing is saved for that alert, so the next pass retries.

The repo is public, so its Actions logs are too: log counts and alert ids only,
never symbols, levels or credentials.

Env (GitHub secrets): ANGEL_* (as update_angel.py), SUPABASE_URL,
SUPABASE_SERVICE_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
"""
import html
import os
import sys
import time
from datetime import datetime, time as dtime, timezone

import requests

import update_angel as angel

IST = angel.IST
# A little past the 15:30 close, so a delayed last run still counts.
OPEN, CLOSE = dtime(9, 15), dtime(15, 45)
LOGIN_TRIES = 3


def market_window(now) -> bool:
    return now.weekday() < 5 and OPEN <= now.time() <= CLOSE


def evaluate(alert: dict, price: float):
    """Return (fired, sides): fired is (direction, level) or None."""
    fired, sides = None, {"last_side_upper": None, "last_side_lower": None}
    upper, lower = alert.get("upper_price"), alert.get("lower_price")
    if upper is not None:
        sides["last_side_upper"] = "above" if price >= float(upper) else "below"
        if (alert.get("last_side_upper"), sides["last_side_upper"]) == ("below", "above"):
            fired = ("ABOVE", float(upper))
    if lower is not None:
        sides["last_side_lower"] = "below" if price <= float(lower) else "above"
        if (alert.get("last_side_lower"), sides["last_side_lower"]) == ("above", "below"):
            fired = fired or ("BELOW", float(lower))
    return fired, sides


def message(alert: dict, direction: str, level: float, price: float, now) -> str:
    arrow = "🔺" if direction == "ABOVE" else "🔻"
    text = (f"{arrow} <b>{html.escape(alert['symbol'])}</b> crossed "
            f"<b>{direction}</b> ₹{level:,.2f}\n"
            f"Now ₹{price:,.2f}  ·  {now:%d %b %H:%M} IST")
    if alert.get("note"):
        text += f"\n<i>{html.escape(alert['note'])}</i>"
    return text


def _db(method: str, params: dict, body: dict | None = None):
    key = angel._env("SUPABASE_SERVICE_KEY")
    r = requests.request(
        method, angel._env("SUPABASE_URL").rstrip("/") + "/rest/v1/alerts",
        params=params, json=body, timeout=20,
        headers={"apikey": key, "Authorization": f"Bearer {key}"})
    r.raise_for_status()
    return r.json() if method == "GET" else None


def update_alert(alert_id: int, fields: dict) -> None:
    _db("PATCH", {"id": f"eq.{alert_id}"}, fields)


def send_telegram(text: str) -> None:
    r = requests.post(
        f"https://api.telegram.org/bot{angel._env('TELEGRAM_BOT_TOKEN')}/sendMessage",
        json={"chat_id": angel._env("TELEGRAM_CHAT_ID"), "text": text,
              "parse_mode": "HTML", "disable_web_page_preview": True}, timeout=20)
    if not r.ok:
        raise RuntimeError(f"Telegram HTTP {r.status_code}")


def login():
    for attempt in range(1, LOGIN_TRIES + 1):
        try:
            return angel.login()
        except Exception as e:   # network trouble; a rejected login exits instead
            print(f"Angel login attempt {attempt} failed: {type(e).__name__}")
            if attempt == LOGIN_TRIES:
                raise SystemExit(3) from None
            time.sleep(10)


def tokens_for(alerts: list[dict]) -> dict[str, str]:
    """symbol -> Angel token. Saved on the alert after the first lookup, because
    the instrument list is a ~37 MB download."""
    known = {a["symbol"]: a["angel_token"] for a in alerts if a.get("angel_token")}
    missing = {a["symbol"] for a in alerts} - set(known)
    if missing:
        found = angel.token_map(missing)
        for a in alerts:
            if a["symbol"] in found:
                update_alert(a["id"], {"angel_token": found[a["symbol"]]})
        known.update(found)
    return known


def process(alerts: list[dict], quotes: dict, now) -> tuple[int, int, int]:
    """Returns (checked, fired, failed)."""
    checked = fired_n = failed = 0
    today = now.strftime("%Y-%m-%d")
    for a in alerts:
        quote = quotes.get(a["symbol"])
        if not quote or quote[2] != today:   # no quote, or a holiday's stale one
            continue
        price = quote[1]
        checked += 1
        fired, sides = evaluate(a, price)
        try:
            if fired:
                send_telegram(message(a, *fired, price, now))
                fired_n += 1
                # Sides are cleared so that re-arming starts from a new baseline.
                update_alert(a["id"], {
                    "active": False, "last_price": price,
                    "last_alert_at": datetime.now(timezone.utc).isoformat(),
                    "last_side_upper": None, "last_side_lower": None})
            else:
                update_alert(a["id"], {"last_price": price, **sides})
        except Exception as e:
            failed += 1
            # type only: request errors can contain the bot token in the URL
            print(f"alert {a['id']}: {type(e).__name__}", file=sys.stderr)
    return checked, fired_n, failed


def main():
    if "--test" in sys.argv[1:]:
        _db("GET", {"select": "id", "limit": "1"})
        send_telegram("✅ Price-alert check: test message, setup OK.")
        print("Supabase OK, test message sent")
        return
    now = datetime.now(IST)
    if not market_window(now):
        print("outside market hours; nothing to do")
        return
    alerts = _db("GET", {"select": "*", "active": "eq.true"})
    if not alerts:
        print("no active alerts")
        return
    for a in alerts:
        a["symbol"] = str(a["symbol"]).strip().upper()
    obj = login()
    tokens = tokens_for(alerts)
    quotes = angel.fetch_quotes(obj, tokens, "") if tokens else {}
    checked, fired, failed = process(alerts, quotes, now)
    print(f"active {len(alerts)} | checked {checked} | fired {fired} | failed {failed}")
    if failed or not quotes:
        sys.exit(1)


if __name__ == "__main__":
    main()
