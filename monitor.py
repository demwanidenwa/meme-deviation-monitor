"""Meme multi-coin 15m MA5 deviation monitor (Hyperliquid perps) - GitHub Actions version.

2026-12-23: switched to 15m candles, "return-into-5%" reversal-confirmation entries,
and the top-100 Hyperliquid main perps by 24h volume (see COINS).
2026-12-25: expanded to 120 coins (appended 20 more active main perps with 24h volume >= $100k).

Watches COINS, detects 15m MA5 deviation signals, and POSTs them to a routine webhook.
Does not place trades itself.

Architecture:
  * Startup seed (once): fetch recent 15m candleSnapshot for every coin (weight 20 each,
    paced by WeightBudget) and store the last 4 completed 15m closes plus the deviation of
    the last completed 15m bar (used to pre-arm the reversal state).
  * Main loop: poll allMids (weight 2) every POLL_SEC seconds; live MA5 =
    (sum(last 4 completed 15m closes) + live mid) / 5. When the 15m bucket rolls over, the
    last observed mid of the finished bucket becomes its close.
  * clearinghouseState (weight 2) every CH_SYNC_SEC seconds to sync real positions.

Secrets come from the environment (GitHub Actions secrets):
  WEBHOOK_URL, WEBHOOK_SECRET, HL_USER
State is kept in memory only; positions are derived from Hyperliquid.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

HL_INFO_URL = "https://api.hyperliquid.xyz/info"
HL_USER = os.environ.get("HL_USER", "")
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "")
SECRET_ENV = "WEBHOOK_SECRET"
RUN_SECONDS = float(os.environ.get("RUN_SECONDS", "3300"))  # ~55 min
# After we POST a signal, trust our in-memory position for this long (the routine needs
# time to trade/deposit) before reconciling with Hyperliquid positions again.
PENDING_GRACE_SEC = 900
TZ = ZoneInfo("Asia/Tokyo")
TIMEFRAME = "15m"

# Hyperliquid main perps (metaAndAssetCtxs, isDelisted excluded).
# First 100: top-100 by 24h notional volume (maxLeverage >= 2), snapshot 2026-12-23 ~10:50 JST.
# 2026-12-25 ~03:48 JST: kept those 100 and appended the 20 highest-volume additional active
# main perps with 24h volume >= $100,000 (all maxLeverage >= 3) -> 120 coins.
COINS = [
    "BTC",
    "ZEC",
    "ETH",
    "HYPE",
    "SOL",
    "NEAR",
    "XRP",
    "PUMP",
    "STRK",
    "ONDO",
    "INIT",
    "XMR",
    "WLD",
    "ENA",
    "LIT",
    "VVV",
    "TAO",
    "DOGE",
    "kPEPE",
    "AAVE",
    "UNI",
    "ADA",
    "BNB",
    "ALGO",
    "LTC",
    "SUI",
    "LINK",
    "XPL",
    "USELESS",
    "FET",
    "CRV",
    "AVAX",
    "TRUMP",
    "XTEN",
    "ARB",
    "AERO",
    "WLFI",
    "HBAR",
    "MEME",
    "PONS",
    "MON",
    "FARTCOIN",
    "TRX",
    "INJ",
    "CC",
    "ICP",
    "ZRO",
    "GRASS",
    "KAS",
    "JUP",
    "PAXG",
    "BCH",
    "MORPHO",
    "WIF",
    "GRIFFAIN",
    "kBONK",
    "ETHFI",
    "APE",
    "FOGO",
    "RESOLV",
    "PURR",
    "DOT",
    "ATOM",
    "GALA",
    "APT",
    "EIGEN",
    "CASHCAT",
    "KAITO",
    "OP",
    "XLM",
    "GRAM",
    "PENDLE",
    "FIL",
    "ASTER",
    "SKY",
    "RENDER",
    "PENGU",
    "SPX",
    "IMX",
    "POL",
    "LAYER",
    "DASH",
    "LDO",
    "SKR",
    "MNT",
    "kSHIB",
    "W",
    "STX",
    "NIL",
    "ZETA",
    "RUNE",
    "VIRTUAL",
    "TIA",
    "2Z",
    "ZK",
    "PYTH",
    "SEI",
    "BERA",
    "BSV",
    "AR",
    # added 2026-12-25 (snapshot ~03:48 JST), highest 24h volume first
    "BABY",
    "NOT",
    "MET",
    "BLUR",
    "CHIP",
    "JTO",
    "SYRUP",
    "BIO",
    "SAGA",
    "ZORA",
    "TNSR",
    "0G",
    "ETC",
    "MEGA",
    "CAKE",
    "MELANIA",
    "USUAL",
    "COMP",
    "SUSHI",
    "MINA",
]

CANDLE_WEIGHT = 20
MIDS_WEIGHT = 2
CH_STATE_WEIGHT = 2
MAX_WEIGHT_PER_MIN = 1000  # leave headroom under 1200
INTERVAL_MS = 15 * 60 * 1000
CANDLE_LOOKBACK = 10  # ~10 x 15m bars requested at seed
POLL_SEC = float(os.environ.get("POLL_SEC", "5.0"))
CH_SYNC_SEC = 30.0
DEBOUNCE_SEC = 60
POST_ATTEMPTS = 4  # initial + up to 3 retries
POST_RETRY_SLEEP = 2

# Reversal-confirmation ("5% return") entry, 2026-12-23:
#   flat: arm short when dev > +5%, arm long when dev < -5%;
#   armed_short fires open_short when +1% < dev <= +5% (returned toward MA);
#   armed_long  fires open_long  when -5% <= dev < -1%;
#   armed_short with dev <= +1% (or armed_long with dev >= -1%) -> cancel (already in TP zone).
ENTRY_ARM_PCT = 5.0
ENTRY_MAX_PCT = 5.0
TP_PCT = 1.0
# Stop loss 5% (2026-12-21, approved by deki after 55-trade loss analysis).
SL_LONG_MULT = 0.95
SL_SHORT_MULT = 1.05
# Entry gate: set env ALLOW_NEW_ENTRIES=false to pause new entries while keeping exits active.
ALLOW_NEW_ENTRIES = os.environ.get("ALLOW_NEW_ENTRIES", "true").strip().lower() in ("1", "true", "yes", "on")
ENTRY_SIGNALS = ("open_long", "open_short")
# Long-only markets (2026-12-14): skip open_short new entries for these coins.
LONG_ONLY_COINS = {"PONS"}
FETCH_TIMEOUT = 15
HTTP_RETRIES = 3


def now_iso() -> str:
    return datetime.now(TZ).isoformat()


def fmt_px(x: float) -> str:
    return f"{x:.10f}".rstrip("0").rstrip(".")


def log(msg: str) -> None:
    print(f"{now_iso()} {msg}", flush=True)


class WeightBudget:
    """Simple sliding-window weight limiter for the HL IP cap."""

    def __init__(self, max_weight: int = MAX_WEIGHT_PER_MIN, window: float = 60.0) -> None:
        self.max_weight = max_weight
        self.window = window
        self.events: list[tuple[float, int]] = []

    def _used(self, now: float) -> int:
        cutoff = now - self.window
        self.events = [(t, w) for t, w in self.events if t > cutoff]
        return sum(w for _, w in self.events)

    def acquire(self, weight: int) -> None:
        while True:
            now = time.time()
            used = self._used(now)
            if used + weight <= self.max_weight:
                self.events.append((now, weight))
                return
            oldest = self.events[0][0]
            sleep_for = max(0.05, oldest + self.window - now)
            log(f"weight budget {used}+{weight}>{self.max_weight}, sleep {sleep_for:.1f}s")
            time.sleep(sleep_for)


WEIGHT = WeightBudget()


def default_coin_state() -> dict:
    return {
        "position": "flat",
        "last_post_ts": None,
        "entry_price": None,
        "pending_until": 0.0,
        # market data
        "closes": [],          # completed 15m closes, oldest -> newest (last 5 kept)
        "bucket": None,        # 15m bucket (open ms) that closes refer to as "current"
        "last_mid": None,      # last mid observed (used as close when the bucket rolls)
        "prev_dev": None,      # deviation of the last completed 15m bar
        "seeded": False,
        # reversal-confirmation state
        "armed_short": False,
        "armed_long": False,
        "armed_peak_dev": None,
    }


def _parse_entry(value: object) -> float | None:
    if value is None or value == "":
        return None
    try:
        px = float(value)
    except (TypeError, ValueError):
        return None
    if px <= 0:
        return None
    return px


def new_state() -> dict:
    return {"coins": {c: default_coin_state() for c in COINS}}


def hl_post(payload: dict, weight: int, timeout: int = FETCH_TIMEOUT) -> object:
    """POST to Hyperliquid /info. Backs off on 429. Never used for the webhook."""
    body = json.dumps(payload).encode("utf-8")
    last_err: Exception | None = None
    backoff = 10.0
    for attempt in range(1, HTTP_RETRIES + 1):
        WEIGHT.acquire(weight)
        req = urllib.request.Request(
            HL_INFO_URL,
            data=body,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
            return json.loads(raw)
        except urllib.error.HTTPError as e:
            code = e.code
            try:
                e.read()
            except Exception:
                pass
            last_err = e
            if code == 429:
                retry_after = e.headers.get("Retry-After") if e.headers else None
                try:
                    sleep_for = float(retry_after) if retry_after else backoff
                except (TypeError, ValueError):
                    sleep_for = backoff
                sleep_for = min(max(sleep_for, 1.0), 60.0)
                log(f"HL 429 attempt={attempt} backoff={sleep_for:.1f}s")
                time.sleep(sleep_for)
                backoff = min(backoff * 2, 60.0)
                continue
            raise
        except Exception as e:
            last_err = e
            log(f"HL request error {type(e).__name__} attempt={attempt}")
            if attempt < HTTP_RETRIES:
                time.sleep(2)
                continue
            raise
    raise last_err or RuntimeError("HL request failed")


def fetch_all_mids() -> dict[str, float]:
    data = hl_post({"type": "allMids"}, weight=MIDS_WEIGHT)
    if not isinstance(data, dict):
        raise ValueError(f"unexpected allMids type: {type(data)}")
    out: dict[str, float] = {}
    for k, v in data.items():
        try:
            out[str(k)] = float(v)
        except (TypeError, ValueError):
            continue
    return out


def fetch_hl_entries() -> dict[str, dict]:
    """Map coin -> {side, entry_px} from the user's Hyperliquid perps."""
    data = hl_post({"type": "clearinghouseState", "user": HL_USER}, weight=CH_STATE_WEIGHT)
    if not isinstance(data, dict):
        raise ValueError(f"unexpected clearinghouseState type: {type(data)}")
    out: dict[str, dict] = {}
    for row in data.get("assetPositions") or []:
        if not isinstance(row, dict):
            continue
        pos = row.get("position") or {}
        if not isinstance(pos, dict):
            continue
        coin = pos.get("coin")
        entry = _parse_entry(pos.get("entryPx"))
        try:
            szi = float(pos.get("szi") or 0)
        except (TypeError, ValueError):
            szi = 0.0
        if not coin or entry is None or szi == 0:
            continue
        out[str(coin)] = {"side": "long" if szi > 0 else "short", "entry_px": entry}
    return out


def current_bucket_ms(now_ms: int | None = None) -> int:
    now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    return (now_ms // INTERVAL_MS) * INTERVAL_MS


def fetch_completed_closes(coin: str, bucket: int, now_ms: int) -> list[tuple[int, float]]:
    """Completed 15m bars (open time, close) that opened before the given bucket, oldest first."""
    start_ms = bucket - CANDLE_LOOKBACK * INTERVAL_MS
    data = hl_post(
        {
            "type": "candleSnapshot",
            "req": {"coin": coin, "interval": TIMEFRAME, "startTime": start_ms, "endTime": now_ms},
        },
        weight=CANDLE_WEIGHT,
    )
    if not isinstance(data, list) or not data:
        raise ValueError(f"{coin}: empty candleSnapshot")
    rows = sorted(((int(c["t"]), float(c["c"])) for c in data), key=lambda r: r[0])
    return [r for r in rows if r[0] < bucket]


def bar_deviation(closes5: list[float]) -> float | None:
    """Deviation (%) of the last close vs the MA5 of the 5 closes ending there."""
    if len(closes5) < 5:
        return None
    w = closes5[-5:]
    ma = sum(w) / 5.0
    if ma == 0:
        return None
    return (w[-1] - ma) / ma * 100.0


def disarm(cs: dict) -> None:
    cs["armed_short"] = False
    cs["armed_long"] = False
    cs["armed_peak_dev"] = None


def arm_from_prev_dev(coin: str, cs: dict) -> None:
    """Pre-arm from the last completed bar so setups formed before a restart aren't lost."""
    disarm(cs)
    pd = cs.get("prev_dev")
    if pd is None or cs["position"] != "flat":
        return
    if pd > ENTRY_ARM_PCT:
        cs["armed_short"] = True
        cs["armed_peak_dev"] = pd
        log(f"seed arm coin={coin} armed_short prev_dev={pd:.4f}")
    elif pd < -ENTRY_ARM_PCT:
        cs["armed_long"] = True
        cs["armed_peak_dev"] = pd
        log(f"seed arm coin={coin} armed_long prev_dev={pd:.4f}")


def disarm_if_already_returned(coin: str, cs: dict, mid: float | None) -> None:
    """After (re)seeding: if price already came back into the TP zone, the setup is gone."""
    if mid is None or mid <= 0 or not (cs["armed_short"] or cs["armed_long"]):
        return
    try:
        _, dev = live_ma(cs, mid)
    except ValueError:
        return
    if cs["armed_short"] and dev <= TP_PCT:
        log(f"seed armed cancel coin={coin} armed_short live_dev={dev:.4f}")
        disarm(cs)
    elif cs["armed_long"] and dev >= -TP_PCT:
        log(f"seed armed cancel coin={coin} armed_long live_dev={dev:.4f}")
        disarm(cs)


def load_closes(coin: str, cs: dict, bucket: int) -> None:
    now_ms = int(time.time() * 1000)
    b = current_bucket_ms(now_ms)
    done = fetch_completed_closes(coin, b, now_ms)
    if len(done) < 4:
        raise ValueError(f"{coin}: only {len(done)} completed 15m candles")
    closes = [c for _, c in done]
    cs["closes"] = closes[-5:]
    cs["bucket"] = b
    cs["prev_dev"] = bar_deviation(closes)
    cs["seeded"] = True


def seed_all(state: dict) -> tuple[int, float]:
    t0 = time.time()
    errors = 0
    for coin in COINS:
        try:
            load_closes(coin, state["coins"][coin], current_bucket_ms())
        except Exception as e:
            errors += 1
            log(f"seed error coin={coin} {type(e).__name__}: {e}")
    # Bars may have closed while seeding (seed takes ~2 min). Catch up from candles.
    errors += refresh_rolled_buckets(state, rearm=False)
    mids: dict[str, float] = {}
    try:
        mids = fetch_all_mids()
    except Exception as e:
        errors += 1
        log(f"seed allMids error {type(e).__name__}: {e}")
    for coin in COINS:
        cs = state["coins"][coin]
        if not cs["seeded"]:
            continue
        arm_from_prev_dev(coin, cs)
        disarm_if_already_returned(coin, cs, mids.get(coin))
    seeded = sum(1 for c in COINS if state["coins"][c]["seeded"])
    elapsed = time.time() - t0
    armed_s = [c for c in COINS if state["coins"][c]["armed_short"]]
    armed_l = [c for c in COINS if state["coins"][c]["armed_long"]]
    log(
        f"seed done coins={seeded}/{len(COINS)} errors={errors} elapsed={elapsed:.1f}s "
        f"armed_short={armed_s} armed_long={armed_l}"
    )
    return errors, elapsed


def refresh_rolled_buckets(state: dict, rearm: bool = True) -> int:
    """For unseeded coins or coins whose 15m bucket changed unseen, reload closes from candles."""
    errors = 0
    bucket = current_bucket_ms()
    for coin in COINS:
        cs = state["coins"][coin]
        if cs["bucket"] == bucket and cs["seeded"]:
            continue
        was_seeded = cs["seeded"]
        try:
            load_closes(coin, cs, bucket)
            cs["last_mid"] = None
            log(
                f"{'bucket refresh' if was_seeded else 'seed retry'} coin={coin} "
                f"closes={[fmt_px(x) for x in cs['closes'][-4:]]}"
            )
            if rearm and not was_seeded:
                arm_from_prev_dev(coin, cs)
        except Exception as e:
            errors += 1
            log(f"bucket refresh error coin={coin} {type(e).__name__}: {e}")
    return errors


def roll_bucket(coin: str, cs: dict, bucket: int) -> None:
    """15m bucket changed: the previous bucket's last observed mid becomes its close."""
    if (
        cs["last_mid"] is not None
        and cs["last_mid"] > 0
        and cs["bucket"] is not None
        and bucket - cs["bucket"] == INTERVAL_MS
    ):
        cs["closes"] = (cs["closes"] + [cs["last_mid"]])[-5:]
        cs["prev_dev"] = bar_deviation(cs["closes"])
        cs["bucket"] = bucket
        pd = cs["prev_dev"]
        log(f"bucket roll coin={coin} close={fmt_px(cs['last_mid'])} prev_dev={'-' if pd is None else f'{pd:.4f}'}")
    else:
        cs["bucket"] = None  # unseen bucket(s) -> reload exact closes from candles


def live_ma(cs: dict, mid: float) -> tuple[float, float]:
    closes = cs["closes"][-4:]
    if len(closes) < 4:
        raise ValueError("fewer than 4 completed closes")
    ma5 = (sum(closes) + mid) / 5.0
    if ma5 == 0:
        raise ValueError("MA5 is 0")
    return ma5, (mid - ma5) / ma5 * 100.0


def resolve_entry(coin: str, position: str, state_entry: float | None, hl_entries: dict) -> float | None:
    hl = hl_entries.get(coin)
    if position in ("long", "short") and hl and hl.get("side") == position:
        return hl["entry_px"]
    return state_entry


def decide_exit(position: str, dev_pct: float, price: float, entry_price: float | None) -> str | None:
    if position == "short":
        if entry_price is not None and price >= entry_price * SL_SHORT_MULT:
            return "close_sl"
        if abs(dev_pct) <= TP_PCT:
            return "close_tp"
        return None
    if position == "long":
        if entry_price is not None and price <= entry_price * SL_LONG_MULT:
            return "close_sl"
        if abs(dev_pct) <= TP_PCT:
            return "close_tp"
        return None
    return None


def update_armed_and_entry(coin: str, cs: dict, dev_pct: float) -> tuple[str | None, float | None]:
    """Reversal-confirmation state machine for a flat coin.

    Returns (signal, armed_peak_dev_at_trigger). Mutates armed_* in cs.
    """
    # 1) cancel armed setups that ran all the way back into the TP zone
    if cs["armed_short"] and dev_pct <= TP_PCT:
        log(f"armed cancel coin={coin} armed_short dev={dev_pct:.4f} (<= +{TP_PCT}%)")
        disarm(cs)
    elif cs["armed_long"] and dev_pct >= -TP_PCT:
        log(f"armed cancel coin={coin} armed_long dev={dev_pct:.4f} (>= -{TP_PCT}%)")
        disarm(cs)
    # 2) (re)arm on fresh extremes
    if dev_pct > ENTRY_ARM_PCT:
        if not cs["armed_short"]:
            log(f"armed coin={coin} armed_short dev={dev_pct:.4f}")
        cs["armed_short"] = True
        cs["armed_long"] = False
        peak = cs["armed_peak_dev"]
        cs["armed_peak_dev"] = dev_pct if peak is None else max(peak, dev_pct)
        return None, None
    if dev_pct < -ENTRY_ARM_PCT:
        if not cs["armed_long"]:
            log(f"armed coin={coin} armed_long dev={dev_pct:.4f}")
        cs["armed_long"] = True
        cs["armed_short"] = False
        peak = cs["armed_peak_dev"]
        cs["armed_peak_dev"] = dev_pct if peak is None else min(peak, dev_pct)
        return None, None
    # 3) return into the entry zone
    if cs["armed_short"] and TP_PCT < dev_pct <= ENTRY_MAX_PCT:
        peak = cs["armed_peak_dev"]
        disarm(cs)
        return "open_short", peak
    if cs["armed_long"] and -ENTRY_MAX_PCT <= dev_pct < -TP_PCT:
        peak = cs["armed_peak_dev"]
        disarm(cs)
        return "open_long", peak
    return None, None


def next_position(signal: str) -> str:
    if signal == "open_short":
        return "short"
    if signal == "open_long":
        return "long"
    return "flat"


def in_debounce(coin_state: dict) -> bool:
    ts = coin_state.get("last_post_ts")
    if not ts:
        return False
    try:
        last = datetime.fromisoformat(ts)
        if last.tzinfo is None:
            last = last.replace(tzinfo=TZ)
        elapsed = (datetime.now(TZ) - last).total_seconds()
        return elapsed < DEBOUNCE_SEC
    except (TypeError, ValueError):
        return False


def post_signal(secret: str, payload: dict) -> int:
    body = json.dumps(payload).encode("utf-8")
    last_status = 0
    last_err = None
    coin = payload.get("coin", "?")
    signal = payload.get("signal", "?")
    for attempt in range(1, POST_ATTEMPTS + 1):
        req = urllib.request.Request(
            WEBHOOK_URL,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {secret}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                status = resp.status
                resp.read()
            log(f"POST coin={coin} signal={signal} status={status} attempt={attempt}")
            return status
        except urllib.error.HTTPError as e:
            last_status = e.code
            try:
                e.read()
            except Exception:
                pass
            last_err = f"HTTP {e.code}"
            log(f"POST coin={coin} signal={signal} status={e.code} attempt={attempt}")
        except Exception as e:
            last_status = 0
            last_err = type(e).__name__
            log(f"POST coin={coin} signal={signal} status=0 error={type(e).__name__} attempt={attempt}")
        if attempt < POST_ATTEMPTS:
            time.sleep(POST_RETRY_SLEEP)
    log(f"POST failed after {POST_ATTEMPTS} attempts coin={coin} signal={signal} last={last_err}")
    return last_status


def apply_signal(
    state: dict,
    coin: str,
    secret: str,
    signal: str,
    price: float,
    ma5: float,
    dev_pct: float,
    dry_run: bool,
    armed_peak_dev: float | None = None,
) -> dict:
    payload = {
        "coin": coin,
        "signal": signal,
        "price": price,
        "ma5": ma5,
        "dev_pct": dev_pct,
        "ts": now_iso(),
        "timeframe": TIMEFRAME,
        "armed_peak_dev": armed_peak_dev,
    }
    peak_tag = "" if armed_peak_dev is None else f" armed_peak_dev={armed_peak_dev:.4f}"
    log(
        f"SIGNAL coin={coin} {signal} price={fmt_px(price)} ma5={fmt_px(ma5)} "
        f"dev={dev_pct:.4f}{peak_tag}" + (" dry-run" if dry_run else "")
    )
    if dry_run:
        state.setdefault("dry_signals", []).append(payload)
        return state
    status = post_signal(secret, payload)
    coin_state = state["coins"][coin]
    coin_state["last_post_ts"] = now_iso()
    if 200 <= status < 300:
        pos = next_position(signal)
        coin_state["position"] = pos
        coin_state["pending_until"] = time.time() + PENDING_GRACE_SEC
        coin_state["entry_price"] = price if pos in ("long", "short") else None
        disarm(coin_state)
        log(
            f"state {coin} -> {pos}"
            + (f" entry={fmt_px(price)}" if pos in ("long", "short") else "")
        )
    else:
        log(f"state {coin} unchanged (POST did not succeed)")
    return state


def evaluate_coin(
    state: dict,
    coin: str,
    mid: float,
    hl_entries: dict,
    secret: str | None,
    dry_run: bool,
    print_row: bool,
    bucket: int,
) -> dict:
    cs = state["coins"][coin]
    if not cs["seeded"]:
        return state
    ma5, dev_pct = live_ma(cs, mid)
    cs["last_mid"] = mid
    price = mid
    pos = cs["position"]
    state_entry = _parse_entry(cs.get("entry_price"))
    entry = resolve_entry(coin, pos, state_entry, hl_entries)
    if entry is not None and entry != state_entry and pos in ("long", "short"):
        cs["entry_price"] = entry

    armed_peak: float | None = None
    if pos == "flat":
        signal, armed_peak = update_armed_and_entry(coin, cs, dev_pct)
    else:
        if cs["armed_short"] or cs["armed_long"]:
            disarm(cs)
        signal = decide_exit(pos, dev_pct, price, entry)

    if print_row:
        sig = signal or ""
        entry_col = fmt_px(entry) if entry is not None else "-"
        arm = "S" if cs["armed_short"] else ("L" if cs["armed_long"] else "-")
        pd = cs["prev_dev"]
        pd_s = "-" if pd is None else f"{pd:.4f}"
        print(
            f"{coin:<10} {fmt_px(price):>16} {fmt_px(ma5):>16} "
            f"{dev_pct:>8.4f}  {pd_s:>8}  {pos:<6} {arm:<3} {entry_col:>12} {sig}"
        )
    if not signal:
        return state
    if signal in ENTRY_SIGNALS and not ALLOW_NEW_ENTRIES:
        log(
            f"entry gate closed: skip coin={coin} signal={signal} "
            f"dev={dev_pct:.4f} (allow_new_entries=False, exits still monitored)"
        )
        return state
    if signal == "open_short" and coin in LONG_ONLY_COINS:
        log(
            f"long-only filter: skip coin={coin} signal={signal} "
            f"dev={dev_pct:.4f} (long-only market)"
        )
        return state
    if in_debounce(cs) and not dry_run:
        log(f"debounce skip coin={coin} signal={signal}")
        return state
    if secret is None and not dry_run:
        raise RuntimeError("missing webhook secret")
    return apply_signal(state, coin, secret or "", signal, price, ma5, dev_pct, dry_run, armed_peak)


def _parse_iso_ms(value: object) -> int | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return int(dt.timestamp() * 1000)


def fetch_stop_sl_closes(lookback_min: float = 90.0) -> list[dict]:
    """Recent reduce-only Stop Market close fills for this account."""
    if not HL_USER:
        return []
    since = int((time.time() - lookback_min * 60) * 1000)
    fills = hl_post({"type": "userFills", "user": HL_USER}, weight=20)
    hist = hl_post({"type": "historicalOrders", "user": HL_USER}, weight=20)
    if not isinstance(fills, list) or not isinstance(hist, list):
        return []
    stop_oids: set[int] = set()
    for item in hist:
        if not isinstance(item, dict):
            continue
        order = item.get("order") or {}
        if str(order.get("orderType") or "") != "Stop Market":
            continue
        if not order.get("reduceOnly"):
            continue
        if item.get("status") != "filled":
            continue
        try:
            stop_oids.add(int(order["oid"]))
        except (KeyError, TypeError, ValueError):
            continue
    grouped: dict[int, dict] = {}
    for fill in fills:
        if not isinstance(fill, dict):
            continue
        try:
            oid = int(fill.get("oid") or 0)
            ts = int(fill.get("time") or 0)
        except (TypeError, ValueError):
            continue
        if oid not in stop_oids or ts < since:
            continue
        direction = str(fill.get("dir") or "")
        if not direction.startswith("Close"):
            continue
        coin = str(fill.get("coin") or "")
        g = grouped.setdefault(oid, {
            "coin": coin,
            "side": "long" if "Long" in direction else "short",
            "notional": 0.0,
            "size": 0.0,
            "closed_pnl": 0.0,
            "fee": 0.0,
            "time_ms": ts,
            "oid": oid,
            "tid": fill.get("tid"),
            "dir": direction,
        })
        sz = float(fill.get("sz") or 0)
        px = float(fill.get("px") or 0)
        g["notional"] += px * sz
        g["size"] += sz
        g["closed_pnl"] += float(fill.get("closedPnl") or 0)
        g["fee"] += float(fill.get("fee") or 0)
        g["time_ms"] = max(g["time_ms"], ts)
        if g.get("tid") is None:
            g["tid"] = fill.get("tid")
    out = []
    for g in grouped.values():
        size = g["size"]
        g["fill_px"] = (g["notional"] / size) if size else None
        out.append(g)
    return out


def _already_emitted(state: dict, oid: int) -> bool:
    return int(oid) in {int(x) for x in state.get("exchange_sl_oids") or []}


def emit_exchange_sl(
    state: dict,
    coin: str,
    fill: dict,
    secret: str | None,
    dry_run: bool,
) -> bool:
    """POST close_sl with exchange_sl_filled so the routine can notify even if price SL was skipped."""
    oid = int(fill["oid"])
    if _already_emitted(state, oid):
        return True
    cs = state["coins"][coin]
    price = fill.get("fill_px")
    payload = {
        "coin": coin,
        "signal": "close_sl",
        "action": "close_sl",
        "exchange_sl_filled": True,
        "price": price,
        "ma5": None,
        "dev_pct": None,
        "ts": now_iso(),
        "timeframe": TIMEFRAME,
        "armed_peak_dev": None,
        "fill": {
            "coin": coin,
            "side": fill.get("side"),
            "fill_px": price,
            "size": fill.get("size"),
            "closed_pnl": fill.get("closed_pnl"),
            "fee": fill.get("fee"),
            "oid": oid,
            "tid": fill.get("tid"),
            "time_ms": fill.get("time_ms"),
            "dir": fill.get("dir"),
        },
    }
    log(
        f"EXCHANGE_SL coin={coin} oid={oid} px={fmt_px(price) if isinstance(price, float) else price} "
        f"sz={fill.get('size')} pnl={fill.get('closed_pnl')}" + (" dry-run" if dry_run else "")
    )
    if dry_run:
        state.setdefault("dry_signals", []).append(payload)
        state.setdefault("exchange_sl_oids", []).append(oid)
        cs["position"] = "flat"
        cs["entry_price"] = None
        cs["pending_until"] = 0.0
        return True
    if not secret:
        log(f"exchange SL webhook skipped coin={coin}: missing secret")
        return False
    status = post_signal(secret, payload)
    if 200 <= status < 300:
        state.setdefault("exchange_sl_oids", []).append(oid)
        cs["last_post_ts"] = now_iso()
        cs["position"] = "flat"
        cs["entry_price"] = None
        cs["pending_until"] = time.time() + PENDING_GRACE_SEC
        return True
    log(f"exchange SL webhook failed coin={coin} oid={oid}")
    return False


def _stop_fill_for_coin(fills: list[dict], coin: str, after_ms: int | None) -> dict | None:
    matches = []
    for fill in fills:
        if fill.get("coin") != coin:
            continue
        if after_ms is not None and int(fill.get("time_ms") or 0) + 5000 < after_ms:
            continue
        matches.append(fill)
    if not matches:
        return None
    matches.sort(key=lambda f: int(f.get("time_ms") or 0))
    return matches[-1]


def reconcile_with_hl(
    state: dict,
    hl_entries: dict,
    secret: str | None = None,
    dry_run: bool = False,
    stop_fills: list[dict] | None = None,
) -> dict:
    """Derive in-position state from Hyperliquid unless we just POSTed a signal for the coin.

    If a tracked position disappears because the exchange-native stop filled, POST close_sl
    with exchange_sl_filled=true. Positions on coins outside COINS are logged and left alone.
    """
    now = time.time()
    disappeared: list[str] = []
    for coin in COINS:
        cs = state["coins"][coin]
        hl = hl_entries.get(coin)
        pos = hl["side"] if hl else "flat"
        pending = now < float(cs.get("pending_until") or 0.0)
        if cs["position"] in ("long", "short") and pos == "flat":
            disappeared.append(coin)
            continue
        if pending:
            continue
        if pos != cs["position"]:
            log(f"reconcile coin={coin} {cs['position']} -> {pos} (from Hyperliquid)")
            cs["position"] = pos
            if pos != "flat":
                disarm(cs)
        cs["entry_price"] = hl["entry_px"] if hl else None

    if disappeared:
        if stop_fills is None:
            try:
                stop_fills = fetch_stop_sl_closes()
            except Exception as e:
                log(f"stop fill lookup error {type(e).__name__}: {e}")
                stop_fills = []
        for coin in disappeared:
            cs = state["coins"][coin]
            pending = now < float(cs.get("pending_until") or 0.0)
            after_ms = _parse_iso_ms(cs.get("last_post_ts"))
            fill = _stop_fill_for_coin(stop_fills or [], coin, after_ms)
            if fill is not None and not _already_emitted(state, int(fill["oid"])):
                emit_exchange_sl(state, coin, fill, secret, dry_run)
                continue
            if fill is not None and _already_emitted(state, int(fill["oid"])):
                cs["position"] = "flat"
                cs["entry_price"] = None
                continue
            if pending:
                # Entry or our own close may still be in flight, and no exchange SL fill yet.
                continue
            log(f"reconcile coin={coin} {cs['position']} -> flat (from Hyperliquid)")
            cs["position"] = "flat"
            cs["entry_price"] = None

    outside = sorted(c for c in hl_entries if c not in state["coins"])
    if outside != state.get("outside_positions"):
        state["outside_positions"] = outside
        if outside:
            log(f"positions outside COINS (not monitored): {outside}")
    return state


def scan_startup_exchange_sl(state: dict, secret: str | None, dry_run: bool) -> None:
    """A restarted monitor starts flat, so look back for recent native SL fills."""
    try:
        fills = fetch_stop_sl_closes(lookback_min=90.0)
    except Exception as e:
        log(f"startup stop fill lookup error {type(e).__name__}: {e}")
        return
    hl_entries = state.get("hl_entries") or {}
    for fill in fills:
        coin = str(fill.get("coin") or "")
        if coin not in state["coins"]:
            continue
        if coin in hl_entries:
            continue
        if _already_emitted(state, int(fill["oid"])):
            continue
        emit_exchange_sl(state, coin, fill, secret, dry_run)


def sync_positions(state: dict, secret: str | None = None, dry_run: bool = False) -> bool:
    try:
        hl_entries = fetch_hl_entries()
    except Exception as e:
        log(f"clearinghouseState error {type(e).__name__}: {e}")
        return False
    state["hl_entries"] = hl_entries
    reconcile_with_hl(state, hl_entries, secret=secret, dry_run=dry_run)
    state["last_ch_sync"] = time.time()
    return True


def poll_once(state: dict, secret: str | None, dry_run: bool, print_table: bool) -> dict:
    """One allMids poll over all coins. Counters go to state['_last_poll']."""
    stats = {"errors": 0, "mids_ok": False, "missing": []}
    try:
        mids = fetch_all_mids()
        stats["mids_ok"] = True
    except Exception as e:
        stats["errors"] += 1
        log(f"allMids error {type(e).__name__}: {e}")
        mids = {}
    if time.time() - float(state.get("last_ch_sync") or 0.0) >= CH_SYNC_SEC or "hl_entries" not in state:
        if not sync_positions(state, secret, dry_run):
            stats["errors"] += 1
    hl_entries = state.get("hl_entries") or {}
    if not mids:
        state["_last_poll"] = stats
        return state
    bucket = current_bucket_ms()
    # roll buckets first (cheap), then reload from candles anything unseeded / unseen
    for coin in COINS:
        cs = state["coins"][coin]
        if cs["seeded"] and cs["bucket"] is not None and cs["bucket"] != bucket:
            roll_bucket(coin, cs, bucket)
    if any((not state["coins"][c]["seeded"]) or state["coins"][c]["bucket"] != bucket for c in COINS):
        stats["errors"] += refresh_rolled_buckets(state)
    if print_table:
        print(
            f"{'coin':<10} {'price':>16} {'ma5':>16} {'dev_pct':>8}  {'prev_dev':>8}  "
            f"{'pos':<6} {'arm':<3} {'entry':>12} signal"
        )
    for coin in COINS:
        mid = mids.get(coin)
        if mid is None or mid <= 0:
            stats["missing"].append(coin)
            continue
        try:
            state = evaluate_coin(state, coin, mid, hl_entries, secret, dry_run, print_table, bucket)
        except Exception as e:
            stats["errors"] += 1
            log(f"coin error coin={coin} {type(e).__name__}: {e}")
    if stats["missing"]:
        log(f"no mid for coins: {stats['missing']}")
    state["_last_poll"] = stats
    return state


def main() -> int:
    parser = argparse.ArgumentParser(description="Meme multi-coin 15m MA5 deviation monitor")
    parser.add_argument("--once", action="store_true", help="seed, run a single allMids poll over all coins and exit")
    parser.add_argument("--dry-run", action="store_true", help="compute and print, do not POST")
    parser.add_argument("--polls", type=int, default=1, help="with --once: number of polls to run (default 1)")
    args = parser.parse_args()

    missing = [n for n, v in (("WEBHOOK_URL", WEBHOOK_URL), ("HL_USER", HL_USER)) if not v]
    secret = os.environ.get(SECRET_ENV)
    if not args.dry_run and not secret:
        missing.append(SECRET_ENV)
    if missing:
        print("missing env: " + ", ".join(missing), file=sys.stderr)
        return 1

    state = new_state()
    log(
        f"monitor init timeframe={TIMEFRAME} coins={len(COINS)} allow_new_entries={ALLOW_NEW_ENTRIES}"
        + ("" if ALLOW_NEW_ENTRIES else " (新規エントリー停止中、決済監視は継続)")
    )
    sync_positions(state, secret, args.dry_run)
    scan_startup_exchange_sl(state, secret, args.dry_run)
    seed_errors, seed_elapsed = seed_all(state)

    if args.once:
        total_errors = seed_errors
        n = max(1, args.polls)
        for i in range(n):
            if i:
                time.sleep(POLL_SEC)
            state = poll_once(state, secret, args.dry_run, print_table=True)
            total_errors += state["_last_poll"]["errors"]
        log(
            f"once done polls={n} seed_errors={seed_errors} seed_elapsed={seed_elapsed:.1f}s "
            f"total_errors={total_errors} dry_signals={len(state.get('dry_signals', []))}"
        )
        return 0

    deadline = time.time() + RUN_SECONDS
    log(
        f"monitor start coins={len(COINS)} tf={TIMEFRAME} poll={POLL_SEC:.0f}s "
        f"arm=±{ENTRY_ARM_PCT}% entry_return<=±{ENTRY_MAX_PCT}% tp=|{TP_PCT}%| sl=±5% run={RUN_SECONDS:.0f}s "
        f"allow_new_entries={ALLOW_NEW_ENTRIES}"
        + ("" if ALLOW_NEW_ENTRIES else " (新規エントリー停止中、決済監視は継続)")
    )
    polls = 0
    while time.time() < deadline:
        t0 = time.time()
        try:
            state = poll_once(state, secret, args.dry_run, print_table=False)
            polls += 1
            if polls % 60 == 0:
                armed = sum(1 for c in COINS if state["coins"][c]["armed_short"] or state["coins"][c]["armed_long"])
                held = [f"{c}:{state['coins'][c]['position']}" for c in COINS if state["coins"][c]["position"] != "flat"]
                log(f"heartbeat polls={polls} armed={armed} positions={held} last_errors={state['_last_poll']['errors']}")
        except Exception as e:
            log(f"poll error {type(e).__name__}: {e}")
        sleep_for = POLL_SEC - (time.time() - t0)
        if sleep_for > 0:
            time.sleep(min(sleep_for, max(0.0, deadline - time.time())))
    log("monitor run finished (deadline reached), exiting for next run")
    return 0


if __name__ == "__main__":
    sys.exit(main())
