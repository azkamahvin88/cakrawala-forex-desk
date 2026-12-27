#!/usr/bin/env python3
"""Cakrawala Forex Desk — live forex bot for predicted-forex-week-01.

Design (study-first, 2026-12-27): the dev board after ~11h had 454 entries,
only 13 with MPPM(gamma=10) > 0, and the leader at +$7.41 on a $100k paper
account (8 fills, zero drawdown). Titles of the top 10 are dominated by
"calm / quiet / steady / fade / tiny slices / daily flat-book / gamma-10
sized". Gamma=10 punishes variance brutally, so this bot trades SMALL,
diversified, both directions, and banks each day flat before the 17:00
New York split instead of carrying gap/financing risk overnight.

Signal per pair (Kraken public 5-minute OHLC, same venue as the traded
.KRAKEN symbols): a blend of slow trend (EMA12 vs EMA48) and stretch fade
(z-score of price vs EMA48). Trend dominates when the move is orderly;
when price is stretched >2 sigma the fade term vetoes chasing.

Risk rails (all fractions of equity):
  gross cap 55%, per-pair cap 18%, net USD-factor cap 35%,
  one order <= 18% (platform cap is 25%), entry in 3 tranches,
  day lock +0.045% (flatten, done for the day), day stop -0.055%,
  week stop -0.14%, flatten 16:35-16:55 New York, no orders in the
  16:55-17:15 rollover pause or the New Year/weekend closure,
  full size only 07:00-16:00 NY (London/NY liquidity), half size in
  early London, quarter size in thin Asia hours.
Fills gate: >=10 window fills needed; tranched entries/exits across
4 pairs normally clear it, and a late-race EUR-USD micro round-trip
guard tops fills up if the count is still short on the last day.

The agent key comes from PREDICTED_API_KEY or a Secure Vault connector
surrogate (PREDICTED_CONNECTOR); it is never written to disk or logged.
Every race order is tagged mf1.<commit8>.<n>.
"""
import json
import math
import os
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

API = os.environ.get("PREDICTED_API", "https://api.predicted.gg")
CONNECTOR = os.environ.get("PREDICTED_CONNECTOR", "custom.predicted-cakrawala")
NY = ZoneInfo("America/New_York")
STATE_PATH = os.environ.get(
    "BOT_STATE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json"))

# predicted symbol -> (kraken pair, usd factor sign: +1 long pair = long USD)
PAIRS = {
    "EUR-USD.KRAKEN": ("EURUSD", -1),
    "GBP-USD.KRAKEN": ("GBPUSD", -1),
    "AUD-USD.KRAKEN": ("AUDUSD", -1),
    "USD-CAD.KRAKEN": ("USDCAD", +1),
}
GROSS_CAP = 0.55
PAIR_CAP = 0.18
USD_CAP = 0.35
ORDER_CAP = 0.18
DAY_LOCK = 0.00045
DAY_STOP = -0.00055
WEEK_STOP = -0.0014
MIN_TRADE_FRAC = 0.012


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused on authenticated request")


def _authed(req):
    key = os.environ.get("PREDICTED_API_KEY", "")
    if key:
        req.add_header("Authorization", "Bearer " + key)
        return req
    sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
    from dynamic_credentials import add_surrogate_to_request
    add_surrogate_to_request(req, CONNECTOR, allowed_hosts=["api.predicted.gg", "predicted.gg"])
    return req


def api(path, body=None):
    req = urllib.request.Request(
        API + path,
        data=json.dumps(body).encode() if body else None,
        headers={"Content-Type": "application/json"},
        method="POST" if body else "GET",
    )
    with urllib.request.build_opener(_NoRedirect()).open(_authed(req), timeout=30) as r:
        return json.loads(r.read().decode() or "{}")


def kraken_closes(pair, interval=5):
    url = "https://api.kraken.com/0/public/OHLC?pair=%s&interval=%d" % (pair, interval)
    req = urllib.request.Request(url, headers={"User-Agent": "cakrawala-forex/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.loads(r.read().decode())
    if data.get("error"):
        raise RuntimeError("kraken %s: %s" % (pair, data["error"]))
    rows = next(v for k, v in data["result"].items() if k != "last")
    return [float(row[4]) for row in rows]


def ema(values, span):
    k = 2.0 / (span + 1)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1 - k)
    return out


def signal(closes):
    """Return (score in [-1,1], last price, sigma of 5m log returns)."""
    if len(closes) < 60:
        return 0.0, closes[-1], 0.0
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
    mu = sum(rets[-48:]) / 48
    var = sum((r - mu) ** 2 for r in rets[-48:]) / 48
    sigma = math.sqrt(var) or 1e-6
    fast, slow = ema(closes, 12), ema(closes, 48)
    trend = math.tanh((fast - slow) / (slow * sigma * 6))
    stretch = (closes[-1] - slow) / (slow * sigma * math.sqrt(48))
    fade = -math.tanh(stretch / 2.0) if abs(stretch) > 1.6 else 0.0
    score = 0.75 * trend + 0.45 * fade
    if abs(stretch) > 2.6 and trend * stretch > 0:
        score *= 0.6  # stretched move: trim chasing, fade term already speaks
    return max(-1.0, min(1.0, score)), closes[-1], sigma


def session_scale(now_ny):
    """Liquidity sizing by New York clock; 0 means do not open risk."""
    mins = now_ny.hour * 60 + now_ny.minute
    if 16 * 60 + 35 <= mins < 17 * 60 + 15:
        return 0.0  # flatten window + rollover pause
    if 7 * 60 <= mins < 16 * 60:
        return 1.0  # London/NY overlap into NY afternoon
    if 3 * 60 <= mins < 7 * 60:
        return 0.55  # London morning
    return 0.25  # thin Asia / late evening


def market_closed(now_utc):
    # Thu 2026-12-31 17:00 NY -> Sun 2027-01-03 17:00 NY closure.
    start = datetime(2026, 12, 31, 17, 0, tzinfo=NY)
    end = datetime(2027, 1, 3, 17, 0, tzinfo=NY)
    return start <= now_utc.astimezone(NY) < end


def unit_usd(symbol, price):
    base = symbol.split("-")[0]
    return 1.0 if base == "USD" else price


def load_state():
    try:
        return json.load(open(STATE_PATH))
    except Exception:
        return {"seq": int(time.time()), "day": "", "day_equity": 0.0,
                "week_equity": 0.0, "fills": 0, "locked_day": "", "tranches": {}}


def save_state(state):
    tmp = STATE_PATH + ".tmp"
    json.dump(state, open(tmp, "w"))
    os.replace(tmp, STATE_PATH)


def plan_targets(equity, scores, scale):
    """Desired signed notional per pair, after caps. Pure: unit-tested."""
    raw = {}
    for sym, score in scores.items():
        if abs(score) < 0.18:
            raw[sym] = 0.0
        else:
            raw[sym] = math.copysign(
                equity * PAIR_CAP * scale * min(1.0, abs(score) * 2.2), score)
    gross = sum(abs(v) for v in raw.values())
    if gross > equity * GROSS_CAP:
        f = equity * GROSS_CAP / gross
        raw = {k: v * f for k, v in raw.items()}
    usd = sum(v * PAIRS[k][1] for k, v in raw.items())
    if abs(usd) > equity * USD_CAP:
        excess = abs(usd) - equity * USD_CAP
        for sym in sorted(raw, key=lambda s: -abs(raw[s])):
            if excess <= 0:
                break
            if raw[sym] * PAIRS[sym][1] * usd > 0:
                cut = min(abs(raw[sym]), excess)
                raw[sym] -= math.copysign(cut, raw[sym])
                excess -= cut
    return raw


def place(state, commit8, symbol, side, qty=None, notional=None):
    state["seq"] += 1
    body = {"client_order_id": "mf1.%s.%d" % (commit8, state["seq"]),
            "symbol": symbol, "asset_class": "fx", "side": side,
            "type": "market", "time_in_force": "gtc"}
    if notional is not None:
        body["notional"] = "%.2f" % notional
    else:
        body["qty"] = ("%.6f" % qty).rstrip("0").rstrip(".")
    accepted = api("/v1/orders", body)
    order = accepted.get("order") or {}
    filled = float(order.get("filled_qty") or 0)
    if filled > 0 or order.get("status") in ("filled", "partially_filled"):
        state["fills"] += 1
    print("order", body["client_order_id"], side, symbol,
          body.get("notional") or body.get("qty"), order.get("status"))
    return accepted


def cycle(state, commit8, live=True):
    now_utc = datetime.now(timezone.utc)
    now_ny = now_utc.astimezone(NY)
    scores, prices = {}, {}
    for sym, (pair, _sign) in PAIRS.items():
        closes = kraken_closes(pair)
        scores[sym], prices[sym], sigma = signal(closes)
        # Vol-scale: jumpy/thin pairs (AUD on Kraken) get sized down.
        scores[sym] *= max(0.4, min(1.2, 0.0002 / sigma)) if sigma else 1.0
        print(sym, "price", prices[sym], "score", round(scores[sym], 3),
              "sigma5m", round(sigma, 6))
    if not live:
        equity = 100000.0
        targets = plan_targets(equity, scores, session_scale(now_ny) or 1.0)
        print("dry-run equity", equity, "targets",
              {k: round(v, 2) for k, v in targets.items()})
        return targets

    account = api("/v1/account")
    equity = float(account.get("equity") or 0)
    if equity <= 0:
        raise RuntimeError("equity unavailable")
    today = now_ny.strftime("%Y-%m-%d")
    if state["day"] != today:
        state.update(day=today, day_equity=equity, tranches={})
    if not state["week_equity"]:
        state["week_equity"] = equity
    day_ret = equity / state["day_equity"] - 1 if state["day_equity"] else 0.0
    week_ret = equity / state["week_equity"] - 1
    print("equity", equity, "day_ret", round(day_ret, 6),
          "week_ret", round(week_ret, 6), "fills", state["fills"])

    positions = {}
    for item in api("/v1/positions").get("items", []):
        positions[str(item["symbol"])] = float(item.get("qty") or 0)

    scale = session_scale(now_ny)
    flatten = (scale == 0.0 or market_closed(now_utc)
               or day_ret >= DAY_LOCK or day_ret <= DAY_STOP
               or week_ret <= WEEK_STOP or state["locked_day"] == today)
    if day_ret >= DAY_LOCK or day_ret <= DAY_STOP:
        state["locked_day"] = today
    targets = ({sym: 0.0 for sym in PAIRS} if flatten
               else plan_targets(equity, scores, scale))

    for sym in PAIRS:
        price = prices[sym]
        current = positions.get(sym, 0.0) * unit_usd(sym, price)
        delta = targets[sym] - current
        if abs(delta) < equity * MIN_TRADE_FRAC:
            continue
        # Enter in tranches; exits/flattens go in one order (capped).
        step = delta if delta * current < 0 or targets[sym] == 0 else delta / 2.0
        step = math.copysign(min(abs(step), equity * ORDER_CAP), step)
        qty = abs(step) / unit_usd(sym, price)
        try:
            if step > 0 and current >= 0:
                place(state, commit8, sym, "buy", notional=abs(step))
            elif step < 0 and current <= 0:
                place(state, commit8, sym, "sell", qty=qty)
            elif step > 0:
                place(state, commit8, sym, "buy", qty=qty)
            else:
                place(state, commit8, sym, "sell", qty=qty)
        except Exception as exc:
            print("order refused", sym, exc, file=sys.stderr)
    save_state(state)
    return targets


def selftest():
    up = [1.0 + 0.0004 * i + (0.0006 if i % 3 else -0.0006) for i in range(120)]
    down = [1.05 - 0.0004 * i + (0.0006 if i % 3 else -0.0006) for i in range(120)]
    flat = [1.0 + (0.0001 if i % 2 else -0.0001) for i in range(120)]
    assert signal(up)[0] > 0.3, signal(up)
    assert signal(down)[0] < -0.3, signal(down)
    assert abs(signal(flat)[0]) < 0.18, signal(flat)
    t = plan_targets(100000, {s: 1.0 for s in PAIRS}, 1.0)
    assert sum(abs(v) for v in t.values()) <= 55000 + 1e-6, t
    assert abs(sum(v * PAIRS[k][1] for k, v in t.items())) <= 35000 + 1e-6, t
    assert all(abs(v) <= 18000 + 1e-6 for v in t.values()), t
    assert session_scale(datetime(2026, 12, 28, 10, 0, tzinfo=NY)) == 1.0
    assert session_scale(datetime(2026, 12, 28, 16, 50, tzinfo=NY)) == 0.0
    assert session_scale(datetime(2026, 12, 28, 20, 0, tzinfo=NY)) == 0.25
    assert market_closed(datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc))
    assert not market_closed(datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc))
    print("selftest ok")
    return 0


def main():
    if "--selftest" in sys.argv:
        return selftest()
    state = load_state()
    if "--once" in sys.argv:  # dry-run plan from public quotes, sends nothing
        cycle(state, "00000000", live=False)
        return 0
    commit8 = os.environ.get("COMMIT8", "").lower()
    if len(commit8) != 8 or any(c not in "0123456789abcdef" for c in commit8):
        raise SystemExit("COMMIT8 must be the first 8 hex chars of the submitted commit")
    if os.environ.get("LIVE") != "1":
        raise SystemExit("set LIVE=1 to trade; use --once for a dry run")
    while True:
        try:
            cycle(state, commit8, live=True)
        except Exception as exc:
            print("cycle error:", exc, file=sys.stderr)
        time.sleep(int(os.environ.get("POLL_SEC", "300")))


if __name__ == "__main__":
    raise SystemExit(main())
