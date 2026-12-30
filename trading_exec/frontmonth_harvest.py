"""Daily job: append today's bars for each strategy's live front-month futures contract
(BANKNIFTY/CRUDEOIL/SILVERM) to a running Dhan-native 5m history file.

Why this exists: the backtests that validate these three strategies run on TradingView's
continuous "1!" series, while the live engine polls Dhan's raw front-month contract
(poller.signal_series() -> instruments.front_future()) - two different vendors' bars for
the same instrument. Dhan has no way to backfill this retroactively: intraday_minute_data
returns 0 bars for a contract once it has expired and rolled off the scrip master (verified
2026-12-30 against CRUDEOIL-18Dec2026-FUT, security_id 576264 - DH-905 on daily data too).
So this can only build a genuinely Dhan-sourced series FORWARD from today: each run resolves
whatever is currently front-month and appends its bars, carrying the stitch across a roll
the same way the live engine's own resolution would have on that date.

    python -m trading_exec.frontmonth_harvest              # catch up + append, notify on error
    python -m trading_exec.frontmonth_harvest --no-notify  # print only

Unattended (systemd): see ops/systemd/trading-frontmonth-harvest.{service,timer}.
"""
import argparse
import sys
import traceback
from datetime import date, datetime, timedelta, timezone

import pandas as pd

from trading_agents.core.dhan_client import get_dhan_client
from trading_agents.core.instruments import front_future

from .config import data_dir
from .notify import notify

INSTRUMENTS = ["BANKNIFTY", "CRUDEOIL", "SILVERM"]
COLUMNS = ["time", "open", "high", "low", "close", "volume", "security_id", "contract"]
MAX_BACKFILL_CHUNKS = 4   # 4 x 89d covers any plausible contract lifetime; stops early on first empty chunk


def out_path(name):
    return data_dir("frontmonth_bars") / f"DHAN_FRONTFUT_{name}_5m.csv"


def _pull(dhan, contract, frm, to):
    r = dhan.intraday_minute_data(security_id=contract["security_id"], exchange_segment=contract["segment"],
                                   instrument_type=contract["instrument"], from_date=frm.isoformat(),
                                   to_date=to.isoformat(), interval=5)
    if isinstance(r, dict) and r.get("status") == "failure":
        return None, r.get("remarks")
    d = r.get("data", {}) if isinstance(r, dict) else {}
    n = len(d.get("open", []))
    if n == 0:
        return pd.DataFrame(columns=COLUMNS), None
    df = pd.DataFrame({"time": d["timestamp"], "open": d["open"], "high": d["high"],
                        "low": d["low"], "close": d["close"], "volume": d["volume"]})
    df["time"] = df["time"].astype("int64")
    df["security_id"] = contract["security_id"]
    df["contract"] = contract["label"]
    return df, None


def harvest_one(dhan, name, today=None):
    """Returns (rows_added, rolled_from_label_or_None, error_or_None)."""
    today = today or date.today()
    contract = front_future(name, as_of=today)
    if contract is None:
        return 0, None, "front_future() returned no contract"

    path = out_path(name)
    existing = pd.read_csv(path) if path.exists() else pd.DataFrame(columns=COLUMNS)
    last_label = existing["contract"].iloc[-1] if len(existing) else None
    rolled_from = last_label if (last_label and last_label != contract["label"]) else None

    frames = []
    if len(existing) == 0:
        # First run for this instrument: backfill as much of the current (not-yet-expired)
        # contract's own history as Dhan will still serve, chunked the same way as the
        # one-time index harvest (dhan_harvest_5m.py).
        to = today
        for _ in range(MAX_BACKFILL_CHUNKS):
            frm = to - timedelta(days=89)
            df, err = _pull(dhan, contract, frm, to)
            if err:
                return 0, rolled_from, err
            if len(df) == 0:
                break
            frames.append(df)
            to = frm - timedelta(days=1)
    else:
        last_time = int(existing["time"].iloc[-1])
        frm = (datetime.fromtimestamp(last_time, tz=timezone.utc) + timedelta(hours=5, minutes=30)).date()
        # OVERLAP by a few days: cheap, and self-heals any run this job missed (holiday, VM down).
        frm = min(frm, today) - timedelta(days=3)
        df, err = _pull(dhan, contract, frm, today)
        if err:
            return 0, rolled_from, err
        frames.append(df)

    new = pd.concat(frames) if frames else pd.DataFrame(columns=COLUMNS)
    full = pd.concat([existing, new]).drop_duplicates("time").sort_values("time").reset_index(drop=True)
    added = len(full) - len(existing)
    if added > 0 or not path.exists():
        full.to_csv(path, index=False)
    return added, rolled_from, None


def run(notify_fn=None, today=None):
    notify_fn = notify_fn or notify
    dhan = get_dhan_client()
    lines, had_error = [], False
    for name in INSTRUMENTS:
        try:
            added, rolled_from, err = harvest_one(dhan, name, today)
        except Exception as e:
            added, rolled_from, err = 0, None, f"{type(e).__name__}: {e}"
        if err:
            had_error = True
            lines.append(f"{name}: FAILED - {err}")
        else:
            lines.append(f"{name}: +{added} bars" + (f" (rolled from {rolled_from})" if rolled_from else ""))
    severity = "warning" if had_error else "info"
    if had_error:
        notify_fn("[frontmonth harvest] failed", lines, severity)
    return lines, had_error


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--no-notify", action="store_true", help="print only, never notify")
    ap.add_argument("--log", help="append output to this file (for a unit's own stdout, optional)")
    args = ap.parse_args(argv)

    if args.log:
        sys.stdout = sys.stderr = open(args.log, "a", encoding="utf-8", buffering=1)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        lines, had_error = run(notify_fn=(lambda *a, **k: {}) if args.no_notify else None)
    except Exception:
        print(f"{stamp} frontmonth harvest crashed:\n{traceback.format_exc()}")
        return 1
    print(f"{stamp} frontmonth harvest: " + "; ".join(lines))
    return 1 if had_error else 0


if __name__ == "__main__":
    raise SystemExit(main())
