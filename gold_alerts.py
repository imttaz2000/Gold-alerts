"""SALAR TRADES gold (XAU/USD) Telegram alerts: a Python port of the Pine script.

Needs three environment variables: TWELVE_KEY, TG_TOKEN, TG_CHAT_ID.
"""
import bisect
import json
import os
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# ---------------- settings you can change ----------------
TIMEFRAMES = ["5min", "15min", "1h"]   # any of "5min", "15min", "1h", "4h"
ENGINES = "both"      # "both", "salar" (EMA cross) or "probability"
SYMBOL = "XAU/USD"
# ---------------------------------------------------------

SECONDS = {"5min": 300, "15min": 900, "1h": 3600, "4h": 14400, "1day": 86400}
HIGHER = {"5min": "15min", "15min": "1h", "1h": "4h", "4h": "1day"}
# fast, slow, trend, rsi, atr, min score, stop multiplier (the script's "Auto" presets)
PRESETS = {"5min":  (5, 13, 34, 8, 10, 4, 0.8),    # Scalping
           "15min": (9, 21, 55, 13, 14, 5, 1.5),    # Default
           "1h":    (9, 21, 55, 13, 14, 5, 1.5),    # Default
           "4h":    (8, 18, 50, 11, 12, 3, 1.2)}    # Aggressive
STATE_FILE = "state.json"


def clamp(x, lo=-1.0, hi=1.0):
    return max(lo, min(hi, x))


def div(a, b, fallback=0.0):
    return fallback if abs(b) < 1e-10 else a / b


def ema(src, n):
    a, out = 2 / (n + 1), []
    for x in src:
        out.append(x if not out else a * x + (1 - a) * out[-1])
    return out


def rma(src, n):
    out, prev, seed = [], None, []
    for x in src:
        if prev is None:
            seed.append(x)
            if len(seed) == n:
                prev = sum(seed) / n
        else:
            prev = (prev * (n - 1) + x) / n
        out.append(prev)
    return out


def rsi(close, n):
    up = [0.0] + [max(b - a, 0) for a, b in zip(close, close[1:])]
    dn = [0.0] + [max(a - b, 0) for a, b in zip(close, close[1:])]
    out = []
    for u, d in zip(rma(up, n), rma(dn, n)):
        out.append(50.0 if u is None else 100.0 if d == 0 else 100 - 100 / (1 + u / d))
    return out


def true_range(h, l, c):
    return [h[0] - l[0]] + [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
                            for i in range(1, len(c))]


def atr(h, l, c, n):
    tr = true_range(h, l, c)
    return [tr[i] if v is None else v for i, v in enumerate(rma(tr, n))]


def dmi(h, l, c, n=14):
    plus, minus = [0.0], [0.0]
    for i in range(1, len(c)):
        up, down = h[i] - h[i - 1], l[i - 1] - l[i]
        plus.append(up if up > down and up > 0 else 0.0)
        minus.append(down if down > up and down > 0 else 0.0)
    tr = rma(true_range(h, l, c), n)
    p = [0.0 if t is None else 100 * div(v, t) for v, t in zip(rma(plus, n), tr)]
    m = [0.0 if t is None else 100 * div(v, t) for v, t in zip(rma(minus, n), tr)]
    dx = [div(abs(a - b), a + b) for a, b in zip(p, m)]
    adx = [0.0 if v is None else 100 * v for v in rma(dx, n)]
    return p, m, adx


def fetch(interval, size):
    query = urllib.parse.urlencode({
        "symbol": SYMBOL, "interval": interval, "outputsize": size,
        "timezone": "UTC", "order": "ASC", "apikey": os.environ["TWELVE_KEY"]})
    with urllib.request.urlopen("https://api.twelvedata.com/time_series?" + query, timeout=30) as r:
        data = json.load(r)
    if "values" not in data:
        raise SystemExit("Price data error: " + str(data.get("message", data)))
    bars = []
    now = datetime.now(timezone.utc)
    for v in data["values"]:
        fmt = "%Y-%m-%d %H:%M:%S" if " " in v["datetime"] else "%Y-%m-%d"
        t = datetime.strptime(v["datetime"], fmt).replace(tzinfo=timezone.utc)
        if t + timedelta(seconds=SECONDS[interval]) <= now:     # closed candles only
            bars.append((t, float(v["open"]), float(v["high"]), float(v["low"]), float(v["close"])))
    return bars


def salar_events(bars, timeframe):
    """EMA-cross engine with stop loss, take profit and trailing stop."""
    fast_n, slow_n, trend_n, rsi_n, atr_n, min_score, sl_mult = PRESETS[timeframe]
    t, o, h, l, c = map(list, zip(*bars))
    fast, slow, trend = ema(c, fast_n), ema(c, slow_n), ema(c, trend_n)
    rs, at = rsi(c, rsi_n), atr(h, l, c, atr_n)
    macd = [a - b for a, b in zip(ema(c, 12), ema(c, 26))]
    sig = ema(macd, 9)
    plus, minus, adx = dmi(h, l, c)

    events = []
    last_dir = trade_dir = entry_bar = 0
    entry = sl = tp1 = tp2 = tp3 = trail = 0.0
    hit1 = hit2 = hit3 = stopped = stopped_prev = False

    for i in range(1, len(c)):
        def score(d):
            s = 0.0
            s += 1.0 if d * (fast[i] - slow[i]) > 0 else 0
            s += 1.0 if d * (c[i] - trend[i]) > 0 else 0
            s += 1.0 if (50 < rs[i] < 75 if d == 1 else 25 < rs[i] < 50) else 0
            s += 1.0 if d * (macd[i] - sig[i]) > 0 else 0   # MACD histogram
            s += 1.0 if d * (macd[i] - sig[i]) > 0 else 0   # MACD line vs signal
            s += 1.0                                        # spot gold has no volume
            s += 1.0 if adx[i] > 20 and d * (plus[i] - minus[i]) > 0 else 0
            s += 1.5 if d * (fast[i - 1] - slow[i - 1]) > 0 else 0
            s += 0.5 if d * (c[i] - fast[i]) > 0 else 0
            return s

        ready = i >= max(trend_n, 50)
        up = fast[i] > slow[i] and fast[i - 1] <= slow[i - 1]
        down = fast[i] < slow[i] and fast[i - 1] >= slow[i - 1]
        need = max(min_score, 5.0)                           # C grades are hidden
        buy = (ready and up and c[i] > fast[i] and c[i] > slow[i] and rs[i] < 75
               and score(1) >= need and last_dir != 1)
        sell = (ready and down and c[i] < fast[i] and c[i] < slow[i] and rs[i] > 25
                and score(-1) >= need and last_dir != -1)

        if buy or sell:
            d = 1 if buy else -1
            last_dir = trade_dir = d
            entry, entry_bar = c[i], i
            stop = entry - d * at[i] * sl_mult
            window = range(max(0, i - 10), i + 1)
            if d == 1:
                stop = max(stop, min(l[j] for j in window) - at[i] * 0.2)
            else:
                stop = min(stop, max(h[j] for j in window) + at[i] * 0.2)
            if abs(entry - stop) < at[i] * 0.5:
                stop = entry - d * at[i] * 0.5
            risk = abs(entry - stop)
            sl = trail = stop
            tp1, tp2, tp3 = (entry + d * risk * m for m in (1, 2, 3))
            hit1 = hit2 = hit3 = stopped = False
            events.append((t[i], f"{'🟢 BUY' if buy else '🔴 SELL'} (EMA cross)\n"
                                 f"Entry {entry:.2f}\nStop loss {sl:.2f}\nTake profit {tp3:.2f}"))

        if i > entry_bar and trade_dir and not stopped:
            d, before = trade_dir, trail
            best = h[i] if d == 1 else l[i]
            worst = l[i] if d == 1 else h[i]
            if not hit1 and d * (best - tp1) >= 0:
                hit1, trail = True, entry
            if not hit2 and d * (best - tp2) >= 0:
                hit2, trail = True, tp1
            if not hit3 and d * (best - tp3) >= 0:
                hit3, trail = True, tp2
                events.append((t[i], f"🏆 TAKE PROFIT hit at {tp3:.2f}"))
            if d * (worst - before) <= 0:
                stopped = True
                events.append((t[i], f"🛑 STOP hit at {before:.2f}"))

        if stopped and not stopped_prev:
            last_dir = 0
        stopped_prev = stopped
    return events


def probability_events(bars, higher):
    """Weighted probability engine: alerts when BUY or SELL crosses 65%."""
    t, o, h, l, c = map(list, zip(*bars))
    fast, slow, trend = ema(c, 9), ema(c, 21), ema(c, 50)
    rs, at = rsi(c, 14), atr(h, l, c, 14)
    plus, minus, adx = dmi(h, l, c)

    ht, _, hh, hl, hc = map(list, zip(*higher))
    hfast, hslow, hrsi, hatr = ema(hc, 21), ema(hc, 50), rsi(hc, 14), atr(hh, hl, hc, 14)

    events, prev_buy = [], 50.0
    for i in range(50, len(c)):
        j = bisect.bisect_right(ht, t[i]) - 2                # last completed higher candle
        if j < 50:
            continue
        a = at[i]
        trend_part = clamp(0.45 * clamp(div(fast[i] - slow[i], a * 0.35))
                           + 0.35 * clamp(div(c[i] - trend[i], a * 1.2))
                           + 0.20 * clamp(div(slow[i] - slow[i - 3], a * 0.8)))
        top, bottom = max(h[i - 20:i]), min(l[i - 20:i])
        position = clamp(2 * div(c[i] - bottom, top - bottom) - 1)
        breakout = 1.0 if c[i] > top else -1.0 if c[i] < bottom else 0.0
        structure = clamp(0.65 * position + 0.35 * breakout)
        momentum = clamp(0.50 * clamp((rs[i] - 50) / 20)
                         + 0.35 * clamp(div(c[i] - c[i - 5], a * 2.5))
                         + 0.15 * clamp(div(c[i] - o[i], a)))
        strength = clamp(clamp(div(plus[i] - minus[i], plus[i] + minus[i]))
                         * clamp((adx[i] - 12) / 23, 0, 1))
        htf = clamp(0.70 * clamp(div(hfast[j] - hslow[j], hatr[j] * 0.75))
                    + 0.30 * clamp((hrsi[j] - 50) / 20))
        total = clamp(30 * trend_part + 25 * structure + 20 * momentum
                      + 15 * strength + 10 * htf, -100, 100)
        buy = 50 + 0.5 * total
        if buy >= 65 and prev_buy < 65:
            events.append((t[i], f"🟢 BUY setup {buy:.0f}% (probability)\nPrice {c[i]:.2f}"))
        if 100 - buy >= 65 and 100 - prev_buy < 65:
            events.append((t[i], f"🔴 SELL setup {100 - buy:.0f}% (probability)\nPrice {c[i]:.2f}"))
        prev_buy = buy
    return events


def send(text):
    url = f"https://api.telegram.org/bot{os.environ['TG_TOKEN']}/sendMessage"
    body = urllib.parse.urlencode({"chat_id": os.environ["TG_CHAT_ID"], "text": text}).encode()
    urllib.request.urlopen(url, data=body, timeout=30).read()


def get_bars(interval, cache):
    """Download candles only when a new one could have closed (saves API credits)."""
    bucket = int(datetime.now(timezone.utc).timestamp() // min(SECONDS[interval], 3600))
    saved = cache.get(interval)
    if not saved or saved["bucket"] != bucket:
        rows = [[b[0].isoformat(), *b[1:]] for b in fetch(interval, 1500)]
        cache[interval] = saved = {"bucket": bucket, "rows": rows}
    return [(datetime.fromisoformat(r[0]), *r[1:]) for r in saved["rows"]]


def main():
    try:
        with open(STATE_FILE) as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    seen = state.get("seen")
    seen = seen if isinstance(seen, dict) else {}
    cache = state.get("cache", {})

    messages, started = [], []
    for tf in TIMEFRAMES:
        bars = get_bars(tf, cache)
        events = []
        if ENGINES in ("both", "salar"):
            events += salar_events(bars, tf)
        if ENGINES in ("both", "probability"):
            events += probability_events(bars, get_bars(HIGHER[tf], cache))
        if tf not in seen:
            started.append(tf)
        else:
            last = datetime.fromisoformat(seen[tf])
            for when, text in events:
                if when > last:
                    closed = when + timedelta(seconds=SECONDS[tf])
                    messages.append((closed, f"XAU/USD {tf}\n{text}\nCandle closed {closed:%d %b %H:%M} UTC"))
        seen[tf] = bars[-1][0].isoformat()

    if started:
        send(f"✅ Gold alerts are running on {', '.join(started)}.")
    for _, text in sorted(messages, key=lambda m: m[0]):
        send(text)

    with open(STATE_FILE, "w") as f:
        json.dump({"seen": seen, "cache": cache}, f)


if __name__ == "__main__":
    main()
