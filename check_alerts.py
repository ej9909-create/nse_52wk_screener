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

Prices come from Angel. Symbols Angel can't supply fall back to Yahoo, which can run
about 15 minutes late; those messages say so.

Env (GitHub secrets): ANGEL_* (as update_angel.py), SUPABASE_URL,
SUPABASE_SERVICE_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
"""
import html
import os
import sys
from datetime import datetime, time as dtime, timezone

import pandas as pd
import requests

import update_angel as angel

IST = angel.IST
# A little past the 15:30 close, so a delayed last run still counts.
OPEN, CLOSE = dtime(9, 15), dtime(15, 45)
LOGIN_WAITS = (5,)   # short: Yahoo is the fallback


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


def message(alert: dict, direction: str, level: float, price: float, now,
            delayed: bool = False) -> str:
    arrow = "🔺" if direction == "ABOVE" else "🔻"
    text = (f"{arrow} <b>{html.escape(alert['symbol'])}</b> crossed "
            f"<b>{direction}</b> ₹{level:,.2f}\n"
            f"Now ₹{price:,.2f}  ·  {now:%d %b %H:%M} IST")
    if delayed:
        text += "\nBackup price source, may be about 15 min late"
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


def angel_quotes(alerts: list[dict]) -> dict:
    """symbol -> (high, price, trade date); empty if Angel is unusable."""
    try:
        obj = angel.login(LOGIN_WAITS)
        tokens = tokens_for(alerts)
        return angel.fetch_quotes(obj, tokens, "") if tokens else {}
    except (Exception, SystemExit) as e:   # login() exits when it gives up
        print(f"Angel unavailable: {type(e).__name__}", file=sys.stderr)
        return {}


def yahoo_quotes(symbols: list[str]) -> dict:
    """Same shape as angel_quotes, from Yahoo's latest one-minute bars."""
    import logging
    import yfinance as yf
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)  # it logs symbols
    out = {}
    try:
        data = yf.download([s + ".NS" for s in symbols], period="1d", interval="1m",
                           group_by="ticker", auto_adjust=False, threads=6,
                           progress=False)
    except Exception as e:
        print(f"Yahoo unavailable: {type(e).__name__}", file=sys.stderr)
        return out
    if data is None or data.empty:
        return out
    for s in symbols:
        try:
            bars = (data[s + ".NS"] if isinstance(data.columns, pd.MultiIndex)
                    else data).dropna(subset=["Close"])
        except KeyError:
            continue
        if bars.empty:
            continue
        ts = bars.index[-1]
        ts = ts.tz_convert(IST) if ts.tzinfo else ts.tz_localize("UTC").tz_convert(IST)
        out[s] = (round(float(bars["High"].max()), 2),
                  round(float(bars["Close"].iloc[-1]), 2), ts.date().isoformat())
    return out


def process(alerts: list[dict], quotes: dict, now, delayed=frozenset()) -> tuple[int, int, int]:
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
                send_telegram(message(a, *fired, price, now,
                                      a["symbol"] in delayed))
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
    quotes = angel_quotes(alerts)
    missing = sorted({a["symbol"] for a in alerts} - set(quotes))
    backup = yahoo_quotes(missing) if missing else {}
    quotes.update(backup)
    checked, fired, failed = process(alerts, quotes, now, frozenset(backup))
    print(f"active {len(alerts)} | from Yahoo {len(backup)} | checked {checked} | fired {fired} | failed {failed}")
    if failed or not quotes:
        sys.exit(1)


if __name__ == "__main__":
    main()
