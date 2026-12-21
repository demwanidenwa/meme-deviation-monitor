"""Meme multi-coin 5m MA5 deviation monitor (Hyperliquid perps) - GitHub Actions version.

Cycles through 34 perps (16 memes + 8 added + 10 added), detects MA5 deviation signals, and POSTs them
to a routine webhook. Does not place trades itself.

Secrets come from the environment (GitHub Actions secrets):
  WEBHOOK_URL, WEBHOOK_SECRET, HL_USER
State is kept in memory only; positions are derived from Hyperliquid each cycle.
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

COINS = [
    "USELESS",
    "CASHCAT",
    "kFLOKI",
    "ANIME",
    # 2026-12-21: replaced delisted PNUT with ZEC (still 34 coins)
    "ZEC",
    "TURBO",
    "POPCAT",
    "PEOPLE",
    "WIF",
    "BOME",
    "ORDI",
    "BRETT",
    "PENGU",
    "GRIFFAIN",
    "kBONK",
    "FARTCOIN",
    # added 2026-12-10 (3.0% backtest: both halves positive, PF>=1.5, n>=10, 24h vol >= 1M USD)
    "XMR",
    "PONS",
    "NEAR",
    "LIT",
    "PUMP",
    "ONDO",
    "UNI",
    "EIGEN",
    # added 2026-12-11 (strict set +10 from expand30 backtest)
    "TAO",
    "UMA",
    "JUP",
    "ETHFI",
    "JTO",
    "STX",
    "MET",
    "BIO",
    "BSV",
    "IO",
]

# ~40s full cycle so each coin is checked every 30–60s.
# candleSnapshot weight is 20 (+1 per 60 candles); we fetch ~12 bars so weight stays 20.
# 24 * 20 = 480 weight/cycle; at 40s that is ~720/min, under the 1200/min IP cap.
TARGET_CYCLE_SEC = 40.0
CANDLE_WEIGHT = 20
MIDS_WEIGHT = 2
CH_STATE_WEIGHT = 2
MAX_WEIGHT_PER_MIN = 1000  # leave headroom under 1200
INTERVAL_MS = 5 * 60 * 1000
CANDLE_LOOKBACK = 12
DEBOUNCE_SEC = 60
POST_ATTEMPTS = 4  # initial + up to 3 retries
POST_RETRY_SLEEP = 2
ENTRY_PCT = 3.0
TP_PCT = 1.0
# Stop loss tightened 8% -> 5% (2026-12-21, approved by deki after 55-trade loss analysis).
SL_LONG_MULT = 0.95
SL_SHORT_MULT = 1.05
# Entry gate (2026-12-12): new entries resumed (2x isolated leverage in routine).
# Set env ALLOW_NEW_ENTRIES=false to pause new entries while keeping exit monitoring active.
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
    return {"position": "flat", "last_post_ts": None, "entry_price": None, "pending_until": 0.0}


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


def save_state(state: dict) -> None:
    """State is in-memory only on Actions (no-op, kept for call-site parity)."""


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


def fetch_snapshot(coin: str, mid: float | None) -> tuple[float, float, float, bool]:
    """Return (price, ma5, dev_pct, used_mid_fallback)."""
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - CANDLE_LOOKBACK * INTERVAL_MS
    data = hl_post(
        {
            "type": "candleSnapshot",
            "req": {
                "coin": coin,
                "interval": "5m",
                "startTime": start_ms,
                "endTime": now_ms,
            },
        },
        weight=CANDLE_WEIGHT,
    )
    if not isinstance(data, list) or not data:
        raise ValueError(f"{coin}: empty candleSnapshot")
    candles = sorted(data, key=lambda c: int(c["t"]))
    bucket = current_bucket_ms(now_ms)
    last_open = int(candles[-1]["t"])
    used_mid = False
    closes = [float(c["c"]) for c in candles]
    # Completed bars = bars opened before the current 5m bucket; the in-progress bar
    # (if present) is dropped. 2026-12-21: always use the live allMids price as the
    # current price, so entry deviation and stop-loss are judged on the latest price
    # rather than on a (possibly stale) candle close.
    completed = [c for c, t in zip(closes, (int(c["t"]) for c in candles)) if t < bucket]
    if mid is not None and mid > 0:
        if len(completed) < 4:
            raise ValueError(f"{coin}: only {len(completed)} completed candles")
        window = completed[-4:] + [mid]
        used_mid = True
    else:
        # allMids unavailable: fall back to the latest candle close.
        fallback = closes[:-1] if last_open > bucket else closes
        if len(fallback) < 5:
            raise ValueError(f"{coin}: only {len(fallback)} candles, no mid")
        window = fallback[-5:]
    price = window[-1]
    ma5 = sum(window) / 5.0
    if ma5 == 0:
        raise ValueError(f"{coin}: MA5 is 0")
    dev_pct = (price - ma5) / ma5 * 100.0
    return price, ma5, dev_pct, used_mid


def resolve_entry(coin: str, position: str, state_entry: float | None, hl_entries: dict) -> float | None:
    hl = hl_entries.get(coin)
    if position in ("long", "short") and hl and hl.get("side") == position:
        return hl["entry_px"]
    return state_entry


def decide(position: str, dev_pct: float, price: float, entry_price: float | None) -> str | None:
    if position == "flat":
        if dev_pct >= ENTRY_PCT:
            return "open_short"
        if dev_pct <= -ENTRY_PCT:
            return "open_long"
        return None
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
) -> dict:
    payload = {
        "coin": coin,
        "signal": signal,
        "price": price,
        "ma5": ma5,
        "dev_pct": dev_pct,
        "ts": now_iso(),
    }
    log(
        f"SIGNAL coin={coin} {signal} price={fmt_px(price)} ma5={fmt_px(ma5)} "
        f"dev={dev_pct:.4f}" + (" dry-run" if dry_run else "")
    )
    if dry_run:
        return state
    status = post_signal(secret, payload)
    state = json.loads(json.dumps(state))  # shallow-safe copy
    coin_state = state["coins"][coin]
    coin_state["last_post_ts"] = now_iso()
    if 200 <= status < 300:
        pos = next_position(signal)
        coin_state["position"] = pos
        coin_state["pending_until"] = time.time() + PENDING_GRACE_SEC
        if pos in ("long", "short"):
            coin_state["entry_price"] = price
        else:
            coin_state["entry_price"] = None
        save_state(state)
        log(
            f"state {coin} -> {pos}"
            + (f" entry={fmt_px(price)}" if pos in ("long", "short") else "")
        )
    else:
        save_state(state)
        log(f"state {coin} unchanged (POST did not succeed)")
    return state


def maybe_store_hl_entry(state: dict, coin: str, entry: float | None, source: str) -> dict:
    if entry is None:
        return state
    current = _parse_entry(state["coins"][coin].get("entry_price"))
    if current is not None and abs(current - entry) / max(abs(entry), 1e-12) < 1e-9:
        return state
    state = json.loads(json.dumps(state))
    state["coins"][coin]["entry_price"] = entry
    save_state(state)
    if current is None:
        log(f"entry {coin} set from {source} {fmt_px(entry)}")
    else:
        log(f"entry {coin} updated from {source} {fmt_px(current)} -> {fmt_px(entry)}")
    return state


def check_coin(
    state: dict,
    coin: str,
    mid: float | None,
    hl_entries: dict,
    secret: str | None,
    dry_run: bool,
    print_row: bool,
) -> dict:
    price, ma5, dev_pct, used_mid = fetch_snapshot(coin, mid)
    pos = state["coins"][coin]["position"]
    state_entry = _parse_entry(state["coins"][coin].get("entry_price"))
    entry = resolve_entry(coin, pos, state_entry, hl_entries)
    if entry is not None and entry != state_entry and pos in ("long", "short"):
        src = "hl" if hl_entries.get(coin) and hl_entries[coin].get("side") == pos else "state"
        if src == "hl":
            state = maybe_store_hl_entry(state, coin, entry, "hl")
    mid_tag = " mid-fallback" if used_mid else ""
    entry_tag = f" entry={fmt_px(entry)}" if entry is not None else ""
    log(
        f"check coin={coin} price={fmt_px(price)} ma5={fmt_px(ma5)} "
        f"dev={dev_pct:.4f} pos={pos}{entry_tag}{mid_tag}"
    )
    signal = decide(pos, dev_pct, price, entry)
    if print_row:
        sig = signal or ""
        flag = " mid*" if used_mid else ""
        entry_col = fmt_px(entry) if entry is not None else "-"
        print(
            f"{coin:<10} {fmt_px(price):>16} {fmt_px(ma5):>16} "
            f"{dev_pct:>8.4f}  {pos:<6} {entry_col:>12} {sig}{flag}"
        )
    if not signal:
        return state
    if signal in ENTRY_SIGNALS and not ALLOW_NEW_ENTRIES:
        log(
            f"entry gate closed: skip coin={coin} signal={signal} "
            f"dev={dev_pct:.4f} (allow_new_entries=False, exits still monitored)"
        )
        if print_row:
            print(f"{'':<10} -> entry gate closed, {signal} not sent")
        return state
    if signal == "open_short" and coin in LONG_ONLY_COINS:
        log(
            f"long-only filter: skip coin={coin} signal={signal} "
            f"dev={dev_pct:.4f} (long-only market)"
        )
        if print_row:
            print(f"{'':<10} -> long-only filter, {signal} not sent")
        return state
    if in_debounce(state["coins"][coin]) and not dry_run:
        log(f"debounce skip coin={coin} signal={signal}")
        return state
    if secret is None and not dry_run:
        raise RuntimeError("missing webhook secret")
    return apply_signal(state, coin, secret or "", signal, price, ma5, dev_pct, dry_run)


def pace_cycle(cycle_start: float, index: int, n: int) -> None:
    expected = (index + 1) * (TARGET_CYCLE_SEC / n)
    elapsed = time.time() - cycle_start
    if expected > elapsed:
        time.sleep(expected - elapsed)


def reconcile_with_hl(state: dict, hl_entries: dict) -> dict:
    """Derive in-position state from Hyperliquid unless we just POSTed a signal for the coin."""
    now = time.time()
    for coin in COINS:
        cs = state["coins"][coin]
        if now < float(cs.get("pending_until") or 0.0):
            continue
        hl = hl_entries.get(coin)
        pos = hl["side"] if hl else "flat"
        if pos != cs["position"]:
            log(f"reconcile coin={coin} {cs['position']} -> {pos} (from Hyperliquid)")
            cs["position"] = pos
        cs["entry_price"] = hl["entry_px"] if hl else None
    return state


def run_cycle(state: dict, secret: str | None, dry_run: bool, print_table: bool, paced: bool) -> dict:
    n = len(COINS)
    cycle_start = time.time()
    mids: dict[str, float] = {}
    hl_entries: dict[str, dict] = {}
    try:
        mids = fetch_all_mids()
    except Exception as e:
        log(f"allMids error {type(e).__name__}: {e}")
    hl_ok = False
    try:
        hl_entries = fetch_hl_entries()
        hl_ok = True
    except Exception as e:
        log(f"clearinghouseState error {type(e).__name__}: {e}")
    if hl_ok:
        state = reconcile_with_hl(state, hl_entries)
    if print_table:
        print(
            f"{'coin':<10} {'price':>16} {'ma5':>16} {'dev_pct':>8}  "
            f"{'pos':<6} {'entry':>12} signal"
        )
    for i, coin in enumerate(COINS):
        try:
            state = check_coin(
                state, coin, mids.get(coin), hl_entries, secret, dry_run, print_table
            )
        except Exception as e:
            log(f"error coin={coin} {type(e).__name__}: {e}")
            if print_table:
                print(f"{coin:<10} {'ERROR':>16} {type(e).__name__}: {e}")
        if paced:
            pace_cycle(cycle_start, i, n)
    elapsed = time.time() - cycle_start
    log(f"cycle done elapsed={elapsed:.1f}s interval_per_coin~{elapsed / n:.2f}s")
    return state


def main() -> int:
    parser = argparse.ArgumentParser(description="Meme multi-coin MA5 deviation monitor")
    parser.add_argument("--once", action="store_true", help="run a single cycle over all coins and exit")
    parser.add_argument("--dry-run", action="store_true", help="compute and print, do not POST")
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
        f"monitor init allow_new_entries={ALLOW_NEW_ENTRIES}"
        + ("" if ALLOW_NEW_ENTRIES else " (新規エントリー停止中、決済監視は継続)")
    )

    if args.once:
        run_cycle(state, secret, args.dry_run, print_table=True, paced=False)
        return 0

    deadline = time.time() + RUN_SECONDS
    log(
        f"monitor start coins={len(COINS)} cycle={TARGET_CYCLE_SEC:.0f}s "
        f"entry=±{ENTRY_PCT}% tp=|{TP_PCT}%| sl=±5% run={RUN_SECONDS:.0f}s "
        f"allow_new_entries={ALLOW_NEW_ENTRIES}"
        + ("" if ALLOW_NEW_ENTRIES else " (新規エントリー停止中、決済監視は継続)")
    )
    while time.time() < deadline:
        try:
            state = run_cycle(state, secret, dry_run=args.dry_run, print_table=False, paced=True)
        except Exception as e:
            log(f"cycle error {type(e).__name__}: {e}")
            time.sleep(5)
    log("monitor run finished (deadline reached), exiting for next run")
    return 0


if __name__ == "__main__":
    sys.exit(main())
