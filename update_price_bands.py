"""
Nightly per-symbol price-band feed via Angel One SmartAPI.

Angel's full quote returns each stock's upper/lower circuit limits, from which we
derive the daily price band % (2 / 5 / 10 / 20). We fetch bands for the NON-F&O
universe (F&O stocks have no band) and write data/price_bands.csv, which the
screener reads for the "Upper circuit = 20%" filter.

Runs unattended in GitHub Actions — SmartAPI supports programmatic login via a
TOTP secret, so no manual step. Requires these env vars (GitHub secrets):
    ANGEL_API_KEY, ANGEL_CLIENT_CODE, ANGEL_PIN, ANGEL_TOTP_SECRET

    python update_price_bands.py

If Angel can't be used, the bands come from NSE's own daily list instead (free, no
login). Yahoo isn't an option here: it doesn't publish circuit limits.
"""

import io
import os
import sys
import time
from datetime import datetime
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

import pandas as pd
import requests

IST = ZoneInfo("Asia/Kolkata")
UNIVERSE_PATH = "data/nse_equity_list.csv"
FO_PATH = "data/fo_stocks.csv"
OUT_PATH = "data/price_bands.csv"
SCRIP_MASTER = ("https://margincalculator.angelbroking.com/OpenAPI_File/"
                "files/OpenAPIScripMaster.json")

NSE_BANDS = "https://nsearchives.nseindia.com/content/equities/sec_list.csv"
NSE_SERIES = ["EQ", "BE", "BZ"]   # cash-market series, preferred first

STANDARD_BANDS = [2, 5, 10, 20]
FULL_BATCH = 50          # SmartAPI FULL-quote token limit per request
SLEEP_BETWEEN = 1.0      # be polite to the rate limiter
MIN_SUCCESS_FRAC = 0.5   # abort (keep yesterday's file) if we get less than this


def _env(name: str) -> str:
    v = os.getenv(name)
    if not v:
        print(f"ERROR: missing env var {name}", file=sys.stderr)
        sys.exit(2)
    return v


def login():
    from SmartApi import SmartConnect
    import pyotp
    api_key = _env("ANGEL_API_KEY")
    client = _env("ANGEL_CLIENT_CODE")
    pin = _env("ANGEL_PIN")
    totp_secret = _env("ANGEL_TOTP_SECRET")
    obj = SmartConnect(api_key=api_key)
    totp = pyotp.TOTP(totp_secret).now()
    sess = obj.generateSession(client, pin, totp)
    if not sess or not sess.get("status"):
        print(f"ERROR: Angel login failed: {sess}", file=sys.stderr)
        sys.exit(3)
    return obj


def non_fno_symbols() -> set[str]:
    uni = pd.read_csv(UNIVERSE_PATH)
    uni.columns = [c.strip() for c in uni.columns]
    syms = set(uni["SYMBOL"].astype(str).str.strip().str.upper())
    try:
        fo = pd.read_csv(FO_PATH)
        fno = set(fo[fo.columns[0]].astype(str).str.strip().str.upper())
    except Exception:
        fno = set()
    return syms - fno


def token_map(target: set[str]) -> dict[str, str]:
    """Map NSE equity Symbol -> Angel symbolToken from the public scrip master."""
    r = requests.get(SCRIP_MASTER, timeout=60)
    r.raise_for_status()
    out: dict[str, str] = {}
    for row in r.json():
        if row.get("exch_seg") != "NSE":
            continue
        sym = str(row.get("symbol", ""))
        if not sym.endswith("-EQ"):
            continue
        name = str(row.get("name", "")).strip().upper()
        if name in target and name not in out:
            out[name] = str(row.get("token"))
    return out


def _band_from(upper, close):
    try:
        upper, close = float(upper), float(close)
    except (TypeError, ValueError):
        return None
    if close <= 0 or upper <= close:
        return None
    raw = (upper - close) / close * 100.0
    nearest = min(STANDARD_BANDS, key=lambda b: abs(b - raw))
    return nearest if abs(nearest - raw) <= 1.0 else int(round(raw))


def fetch_bands(obj, sym_token: dict[str, str]) -> dict[str, int]:
    tok_sym = {v: k for k, v in sym_token.items()}
    tokens = list(sym_token.values())
    bands: dict[str, int] = {}
    for i in range(0, len(tokens), FULL_BATCH):
        chunk = tokens[i:i + FULL_BATCH]
        try:
            resp = obj.getMarketData(mode="FULL", exchangeTokens={"NSE": chunk})
            fetched = (resp or {}).get("data", {}).get("fetched", []) or []
        except Exception as e:
            print(f"  batch {i}: error {e}", file=sys.stderr)
            fetched = []
        for row in fetched:
            tok = str(row.get("symbolToken"))
            band = _band_from(row.get("upperCircuit"), row.get("close"))
            if band is not None and tok in tok_sym:
                bands[tok_sym[tok]] = band
        time.sleep(SLEEP_BETWEEN)
    return bands


def angel_bands(target: set[str]) -> tuple[dict[str, int], str]:
    """({symbol: band}, as-of date). Exits if Angel can't supply enough bands."""
    obj = login()
    sym_token = token_map(target)
    print(f"mapped {len(sym_token)} symbols to Angel tokens")
    if not sym_token:
        print("ERROR: no tokens mapped", file=sys.stderr)
        sys.exit(4)

    bands = fetch_bands(obj, sym_token)
    frac = len(bands) / max(1, len(sym_token))
    print(f"got bands for {len(bands)}/{len(sym_token)} ({frac:.0%})")
    if frac < MIN_SUCCESS_FRAC:
        print("ERROR: too few bands", file=sys.stderr)
        sys.exit(5)
    try:
        obj.terminateSession(_env("ANGEL_CLIENT_CODE"))
    except Exception:
        pass
    return bands, datetime.now(IST).strftime("%Y-%m-%d")


def nse_bands(target: set[str]) -> tuple[dict[str, int], str]:
    """Same shape as angel_bands, from NSE's list, dated by when NSE published it."""
    r = requests.get(NSE_BANDS, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    as_of = parsedate_to_datetime(r.headers["Last-Modified"]).astimezone(IST)
    df = pd.read_csv(io.StringIO(r.content.decode("utf-8-sig")), dtype=str,
                     keep_default_na=False)
    df.columns = [c.strip() for c in df.columns]
    df["Symbol"] = df["Symbol"].str.strip().str.upper()
    df["rank"] = df["Series"].str.strip().map({x: i for i, x in enumerate(NSE_SERIES)})
    df = df[df["Symbol"].isin(target) & df["rank"].notna()]
    df = df.sort_values("rank").drop_duplicates("Symbol")
    df["Band"] = pd.to_numeric(df["Band"], errors="coerce")   # "No Band" -> dropped
    df = df.dropna(subset=["Band"])
    if len(df) < MIN_SUCCESS_FRAC * len(target):
        raise ValueError(f"only {len(df)} of {len(target)} symbols in NSE's list")
    return dict(zip(df["Symbol"], df["Band"].astype(int))), as_of.strftime("%Y-%m-%d")


def saved_as_of() -> str:
    try:
        return str(pd.read_csv(OUT_PATH)["AsOf"].dropna().iloc[0])
    except Exception:
        return ""


def main():
    target = non_fno_symbols()
    print(f"{len(target)} non-F&O symbols to price")
    source = "Angel"
    try:
        bands, as_of = angel_bands(target)
    except (Exception, SystemExit) as e:   # the Angel helpers exit when they give up
        # type only: the text can hold request details
        print(f"Angel unavailable ({type(e).__name__}); using NSE's list")
        source = "NSE"
        bands, as_of = nse_bands(target)
        if as_of < saved_as_of():
            print(f"NSE's list ({as_of}) is older than the saved bands; keeping those")
            return

    out = pd.DataFrame(
        [{"Symbol": s, "Band": b, "AsOf": as_of} for s, b in sorted(bands.items())]
    )
    out.to_csv(OUT_PATH, index=False)
    n20 = int((out["Band"] == 20).sum())
    print(f"Wrote {len(out)} bands from {source} to {OUT_PATH} (as of {as_of}); "
          f"{n20} at 20%")


if __name__ == "__main__":
    main()
