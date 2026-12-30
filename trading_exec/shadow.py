"""Shadow trades: what a signal would have bought, at real option prices, tracked to its exit.

This is the measurement that decides whether the strategies survive as option buys. Nothing here
places an order; it only ever holds a read-only client.

Rules, chosen to be pessimistic rather than flattering:
- entry at the ASK (a buyer crosses the spread), exit at the bar's close, plus a configured
  per-lot cost on both legs
- exits are the strategy's own: it is rerun on its signal series and this trade's exit read off it
  (stop, target, time stop, flatten, daily lock, reversal). Only a trade the strategy no longer
  has falls back to a plain stop/target scan, where a bar touching both assumes the stop
- a 30% premium stop (the journal's R4 rule) is tracked in parallel as a comparison, never as the
  real exit, so the month-end report can say which exit style would have served better
"""
import json
import os
from datetime import date, datetime, timedelta

from trading_agents.core import instruments
from trading_agents.core import option_symbols
from trading_agents.core import signals as v40
from trading_agents.core import signals_scalp as scalp
from trading_agents.core import trades as dhan_trades
from trading_agents.core.config import load_config as agents_config
from trading_agents.core.market_data import intraday_bars
from trading_agents.facts.journal import live_positions

from .config import data_dir, load_config


def _atomic_write_json(path, obj):
    """write-temp-then-replace: an OOM kill or power loss mid-write can never truncate the real
    file. Without this, a crash mid-save leaves shadow.load() raising JSONDecodeError forever -
    tick_safely catches it, sends one [checker error], and the loop then goes quiet for the day."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, default=str)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


STORE = "shadow_trades.json"


def path():
    return data_dir() / STORE


def load():
    p = path()
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else []


def save(trades):
    _atomic_write_json(path(), trades)


def open_trades(trades=None):
    return [t for t in (trades if trades is not None else load()) if t["status"] == "OPEN"]


def realised_today_inr(day=None, trades=None):
    """Only real shadow trades count against the daily loss limit; observational ones never do."""
    day = (day or date.today()).isoformat()
    return sum(t.get("net_inr") or 0 for t in (trades if trades is not None else load())
               if t["status"] == "CLOSED" and not t.get("observational")
               and str(t.get("exit_at", ""))[:10] == day)


def open_trade(signal, atm, premium_targets, now=None, observational=False):
    """Record the entry a live system would have made.

    observational=True means the guards refused it (today: below the DTE floor) and it is tracked
    only to measure what the refusal cost or saved. It never counts towards the verdict."""
    now = now or datetime.now()
    cfg = load_config()["shadow"]
    qty = atm["qty_units"]
    entry = atm["entry_premium"]
    costs = cfg["cost_per_lot_inr"] * atm["lots"] * 2          # both legs, charged up front
    return dict(
        id=f"{signal.instrument}-{signal.bar_time}-{signal.side}" + ("-obs" if observational else ""),
        observational=observational,
        signal_key=signal.key, strategy=signal.strategy, instrument=signal.instrument,
        side=signal.side, right=signal.right if hasattr(signal, "right") else signal.option_right,
        symbol=atm["symbol"], security_id=atm["security_id"], segment=atm["segment"],
        instrument_type=atm["instrument_type"], strike=atm["strike"],
        expiry=str(atm["expiry"]), dte_at_entry=atm["dte"],
        opened_at=now.replace(microsecond=0).isoformat(), bar_time=signal.bar_time,
        underlying_entry=atm.get("underlying_price"), sl=signal.sl, target=signal.target,
        signal_instrument=getattr(signal, "signal_instrument", "") or signal.instrument,
        signal_security_id=getattr(signal, "signal_security_id", ""),
        signal_segment=getattr(signal, "signal_segment", ""),
        signal_series_type=getattr(signal, "signal_series_type", ""),
        signal_label=getattr(signal, "signal_label", ""),
        signal_entry=signal.entry_hint,
        flat_at=getattr(signal, "flat_at", ""),
        risk_pts=signal.risk_pts, rr=signal.rr,
        lots=atm["lots"], qty_units=qty,
        entry_premium=entry, entry_bid=atm.get("bid"), entry_ask=atm.get("ask"),
        entry_iv=atm.get("iv"), entry_delta=atm.get("delta"), entry_theta=atm.get("theta"),
        entry_spread_pct=atm.get("spread_pct"),
        approx_sl_premium=premium_targets.get("approx_sl_premium"),
        approx_target_premium=premium_targets.get("approx_target_premium"),
        cost_inr=round(entry * qty, 2), costs_inr=round(costs, 2),
        status="OPEN", exit_at=None, exit_reason=None, underlying_exit=None, exit_premium=None,
        premium_high=None, premium_low=None, net_inr=None, pct=None,
        premium_stop_hit_at=None, premium_stop_premium=None, premium_stop_net_inr=None,
    )


def _underlying_bars(client, trade, now):
    """Exits track the SAME series the signal was computed on, since the stop and target are in its
    points: the front-month future through rollover, or a different contract entirely if the traded
    instrument's signal_from points elsewhere (no instrument currently does, as of 2026-09-18)."""
    start = datetime.fromisoformat(trade["bar_time"]).date()
    if trade.get("signal_security_id"):
        sid, seg, kind = trade["signal_security_id"], trade["signal_segment"], trade["signal_series_type"]
    elif trade.get("expiry"):               # records from before signal series were stored
        ref = instruments.reference_series(trade["instrument"], date.fromisoformat(trade["expiry"]))
        if ref is None:
            return None
        sid, seg, kind = ref["security_id"], ref["segment"], ref["instrument"]
    else:
        return None
    bars = intraday_bars(client, sid, seg, kind, start, now.date(), interval=5)
    return bars[bars["time"] > datetime.fromisoformat(trade["bar_time"])]


def _option_bars(client, trade, now):
    start = datetime.fromisoformat(trade["bar_time"]).date()
    bars = intraday_bars(client, trade["security_id"], trade["segment"], trade["instrument_type"],
                         start, now.date(), interval=5)
    return bars[bars["time"] >= datetime.fromisoformat(trade["bar_time"])]


def _exit_scan(trade, ubars):
    """First underlying touch of stop or target after entry. Stop wins a tie, as in simulate().
    A strategy with a same-day force-flat (BankNifty v0.4, flat_at 15:20) exits at that bar's open.

    trade["target"] is None for a reversal-exit strategy (Crude v4.2): there is no fixed target
    to scan for, so only the stop (and any force-flat) can close it here. The real reversal exit
    is a second, opposite-direction signal - not reproduced in this points-only scan, so a v4.2
    shadow trade that never hits its stop stays open longer than the live strategy actually would."""
    is_long = trade["side"] == "LONG"
    has_target = trade.get("target") is not None
    flat_at = None
    if trade.get("flat_at"):
        hh, mm = trade["flat_at"].split(":")
        flat_at = datetime.min.replace(hour=int(hh), minute=int(mm)).time()
    for r in ubars.to_dict("records"):
        if flat_at is not None and r["time"].time() >= flat_at:
            return r["time"], float(r["open"]), "EOD"
        hit_sl = r["low"] <= trade["sl"] if is_long else r["high"] >= trade["sl"]
        hit_tp = has_target and (r["high"] >= trade["target"] if is_long else r["low"] <= trade["target"])
        if hit_sl or hit_tp:
            return r["time"], (trade["sl"] if hit_sl else trade["target"]), ("SL" if hit_sl else "TARGET")
    return None, None, None


STILL_OPEN = "OPEN"
# simulate()'s result names -> the exit_reason the shadow book and reports use
_REASONS = {"TP": "TARGET"}
# exits the strategy fills at the bar's OPEN: the clock (TIME/FLAT) is known at the open, and a
# reversal decided on the previous close fills there too. SL/TARGET/DAY LIMIT use the bar's close.
OPEN_FILL_EXITS = {"EOD", "TIME", "FLAT", "REV"}


def _strategy_exit_scan(client, trade, now):
    """Reruns the strategy that produced this trade over its own signal series and reads this
    trade's exit off it. The strategies have more exits than a stop and a target - the scalps' 45-min
    time stop and 15:20 flatten, v4.0's daily loss lock, v4.2's reversal - and copying those rules
    here drifted from the real thing (2026-09-30: a Nifty short sat "open" 7h after the NSE close).
    Same window as live (30 days before the signal, closed bars only), so it is the same simulation.

    Returns (exit_time, exit_level, reason), STILL_OPEN, or None when the strategy has no such trade
    (e.g. a v0.4 record, or a series that has since changed) - the caller then falls back to the
    plain stop/target scan."""
    strat = (agents_config().get("strategy", {}) or {}).get(trade.get("signal_instrument") or trade["instrument"])
    engine = (strat or {}).get("engine", "v40")
    frames = {"v40": v40.v40_frame, "supertrend": scalp.supertrend_frame, "tenkan_kijun": scalp.tenkan_frame}
    sid, seg, kind = trade.get("signal_security_id"), trade.get("signal_segment"), trade.get("signal_series_type")
    if not strat or engine not in frames or not sid:
        return None
    bar_time = datetime.fromisoformat(trade["bar_time"])
    bars = intraday_bars(client, sid, seg, kind, bar_time.date() - timedelta(days=30), now.date(), interval=5)
    bars = bars[bars["time"] + timedelta(minutes=5) <= now] if not bars.empty else bars
    if bars.empty:
        return None
    df = frames[engine](bars, strat)
    sim_trades, pos, _pending = (v40.simulate(df, strat) if engine == "v40" else scalp.simulate_scalp(df, strat))
    for t in sim_trades:
        if t["signal_time"] == bar_time and t["side"] == trade["side"]:
            return t["exit_time"], float(t["exit"]), _REASONS.get(t["result"], t["result"])
    if pos and pos["signal_time"] == bar_time and pos["side"] == trade["side"]:
        return STILL_OPEN
    return None


def _exit(client, trade, ubars, now):
    """(time, level, reason) of this trade's exit, or (None, None, None) while it is still open."""
    res = _strategy_exit_scan(client, trade, now)
    if res == STILL_OPEN:
        return None, None, None
    return res if res is not None else _exit_scan(trade, ubars)


def mark(client, trade, now=None):
    """Update one open trade's premium path and close it if the underlying hit stop or target."""
    now = now or datetime.now()
    obars = _option_bars(client, trade, now)
    if not obars.empty:
        trade["premium_high"] = float(obars["high"].max())
        trade["premium_low"] = float(obars["low"].min())
        trade["last_premium"] = float(obars["close"].iloc[-1])
        trade["max_favourable_pts"] = round(trade["premium_high"] - trade["entry_premium"], 2)
        trade["max_adverse_pts"] = round(trade["premium_low"] - trade["entry_premium"], 2)

        stop_level = trade["entry_premium"] * (1 - load_config()["shadow"]["premium_stop_pct"] / 100)
        if trade["premium_stop_hit_at"] is None:
            hit = obars[obars["low"] <= stop_level]
            if not hit.empty:
                row = hit.iloc[0]
                trade["premium_stop_hit_at"] = row["time"].to_pydatetime().isoformat()
                trade["premium_stop_premium"] = round(stop_level, 2)
                trade["premium_stop_net_inr"] = round((stop_level - trade["entry_premium"]) * trade["qty_units"]
                                                      - trade["costs_inr"], 2)

    ubars = _underlying_bars(client, trade, now)
    if ubars is not None and not ubars.empty:
        t, level, reason = _exit(client, trade, ubars, now)
        if t is not None:
            at_exit = obars[obars["time"] <= t] if not obars.empty else obars
            exit_premium = float(at_exit["close"].iloc[-1]) if len(at_exit) else trade.get("last_premium")
            if reason in OPEN_FILL_EXITS and len(at_exit) and at_exit["time"].iloc[-1] == t:
                exit_premium = float(at_exit["open"].iloc[-1])          # these exits fill at the bar's open
            _close(trade, t, level, reason, exit_premium)
            return trade

    # The signal future expired under this trade (CRUDEOIL-21Sep2026-FUT signal on its own expiry
    # day): no more bars can ever reach its stop/target, so it would hold a position slot forever.
    # Seen when the option keeps trading on 2+ later days the signal series has no bars for.
    if ubars is not None and not obars.empty and str(trade.get("signal_series_type", "")).startswith("FUT"):
        last_u = ubars["time"].iloc[-1] if not ubars.empty else datetime.fromisoformat(trade["bar_time"])
        later_days = {d for d in obars["time"].dt.date if d > last_u.date()}
        if len(later_days) >= 2:
            at_exit = obars[obars["time"] <= last_u]
            exit_premium = float(at_exit["close"].iloc[-1]) if len(at_exit) else trade.get("last_premium")
            _close(trade, last_u, None, "SIGNAL_SERIES_EXPIRED", exit_premium)
            return trade

    if now >= expiry_close(trade):
        exit_premium = trade.get("last_premium") or 0.0
        _close(trade, min(now, expiry_close(trade)), trade.get("underlying_exit"), "EXPIRY", exit_premium)
    return trade


def expiry_close(trade):
    """The option stops trading at its market's close on expiry day, not at midnight before it: an
    expiry-day (DTE 0) observational trade must live through the session, not close as it opens."""
    session = agents_config()["instruments"].get(trade["instrument"], {}).get("session", ["09:00", "23:30"])
    hh, mm = (int(x) for x in session[1].split(":"))
    return datetime.combine(date.fromisoformat(trade["expiry"]), datetime.min.time()).replace(hour=hh, minute=mm)


def _close(trade, when, underlying_level, reason, exit_premium):
    when = when.to_pydatetime() if hasattr(when, "to_pydatetime") else when
    trade["status"] = "CLOSED"
    trade["exit_at"] = when.replace(microsecond=0).isoformat()
    trade["exit_reason"] = reason
    trade["underlying_exit"] = underlying_level
    trade["exit_premium"] = round(exit_premium, 2) if exit_premium is not None else None
    if exit_premium is not None:
        gross = (exit_premium - trade["entry_premium"]) * trade["qty_units"]
        trade["gross_inr"] = round(gross, 2)
        trade["net_inr"] = round(gross - trade["costs_inr"], 2)
        trade["pct"] = round((exit_premium / trade["entry_premium"] - 1) * 100, 2) if trade["entry_premium"] else None
        trade["hold_min"] = round((datetime.fromisoformat(trade["exit_at"])
                                   - datetime.fromisoformat(trade["opened_at"])).total_seconds() / 60, 1)
    return trade


def mark_all(client, now=None):
    """Mark every open trade. Returns (all_trades, newly_closed)."""
    trades = load()
    closed = []
    for t in trades:
        if t["status"] != "OPEN":
            continue
        before = t["status"]
        mark(client, t, now)
        if t["status"] == "CLOSED" and before == "OPEN":
            closed.append(t)
    save(trades)
    return trades, closed


def record(trade):
    trades = load()
    if any(t["id"] == trade["id"] for t in trades):
        return trades
    trades.append(trade)
    save(trades)
    return trades


# ---------------------------------------------------------------- Process B: confirmed real fills
# A second, independent ledger, built only from signals the trader actually acted on in Dhan.
# Process A (above) never changes: every signal keeps simulating on its own originally-signaled
# strike/entry, regardless of what really happened. This compares that against what your own
# trading actually produced - same strategy, real strike/entry, real fill timing.
CONFIRMED_STORE = "shadow_trades_confirmed.json"
CONFIRM_WINDOW_MIN = 5          # how long a signal waits for a matching real fill before it resets


def confirmed_path():
    return data_dir() / CONFIRMED_STORE


def load_confirmed():
    p = confirmed_path()
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else []


def save_confirmed(trades):
    _atomic_write_json(confirmed_path(), trades)


def real_open_instruments(client):
    """Underlyings the trader currently holds a real Dhan position in - any strike, any price,
    any strategy. Used to keep a script+strategy's Process-B slot occupied until the REAL
    position closes, not until the simulated exit fires."""
    return {option_symbols.underlying_of(p.get("symbol")) for p in live_positions(client)}


def _matching_fill(fills, instrument, opened):
    """All real fills for this signal's instrument inside the confirm window, grouped by contract
    (security_id) - a position built across several orders or partial fills on the SAME contract is
    one trade, not several. Returns the list of fills for whichever contract was actually traded
    (the one with the most matching fills; ties go to the earliest), or None if nothing matches."""
    matches = []
    for f in fills:
        if option_symbols.underlying_of(f.get("tradingSymbol")) != instrument:
            continue
        t = dhan_trades.parse_time(f.get("exchangeTime"))
        if t is not None and opened - timedelta(minutes=1) <= t <= opened + timedelta(minutes=CONFIRM_WINDOW_MIN):
            matches.append((t, f))
    if not matches:
        return None
    by_contract = {}
    for t, f in matches:
        by_contract.setdefault(f.get("securityId"), []).append((t, f))
    best = max(by_contract.values(), key=lambda grp: (len(grp), -min(t for t, _ in grp).timestamp()))
    return [f for _, f in sorted(best, key=lambda x: x[0])]


def open_confirmed_trade(orig, fills, now):
    """A Process-B trade: the REAL fill(s)' own contract/strike/entry/qty, but the ORIGINAL signal's
    sl/target/risk_pts/side/bar_time - the strategy's exit decision is about the underlying, not
    which contract was bought, so mark() drives this exactly like any Process-A trade. fills may be
    several partial/separate orders on the same contract - qty sums, entry is the qty-weighted average."""
    fill = fills[0]
    contract = option_symbols.from_fill(fill, trade_time=now)
    qty = sum(int(f.get("tradedQuantity") or 0) for f in fills)
    entry = (sum(int(f.get("tradedQuantity") or 0) * float(f.get("tradedPrice") or 0) for f in fills) / qty
             if qty else 0.0)
    ls = instruments.lot_size(orig["instrument"]) or 1
    costs = load_config()["shadow"]["cost_per_lot_inr"] * max(qty / ls, 1) * 2
    return dict(
        id=f"{orig['id']}-confirmed", confirmed_from=orig["id"], observational=False,
        signal_key=orig["signal_key"], strategy=orig["strategy"], instrument=orig["instrument"],
        side=orig["side"], right=contract.right if contract else orig.get("right"),
        symbol=fill.get("tradingSymbol"), security_id=fill.get("securityId"), segment=fill.get("exchangeSegment"),
        instrument_type=orig.get("instrument_type"),
        strike=contract.strike if contract else orig.get("strike"),
        expiry=str(contract.expiry) if contract and contract.expiry else orig.get("expiry"),
        dte_at_entry=orig.get("dte_at_entry"),
        opened_at=now.replace(microsecond=0).isoformat(), bar_time=orig["bar_time"],
        underlying_entry=orig.get("underlying_entry"), sl=orig["sl"], target=orig["target"],
        signal_instrument=orig.get("signal_instrument"), signal_security_id=orig.get("signal_security_id"),
        signal_segment=orig.get("signal_segment"), signal_series_type=orig.get("signal_series_type"),
        signal_label=orig.get("signal_label"), signal_entry=orig.get("signal_entry"),
        flat_at=orig.get("flat_at", ""),
        risk_pts=orig["risk_pts"], rr=orig["rr"],
        lots=round(qty / ls, 3) if ls else None, qty_units=qty,
        entry_premium=entry, entry_bid=None, entry_ask=None,
        entry_iv=None, entry_delta=None, entry_theta=None, entry_spread_pct=None,
        approx_sl_premium=None, approx_target_premium=None,
        cost_inr=round(entry * qty, 2), costs_inr=round(costs, 2),
        status="OPEN", exit_at=None, exit_reason=None, underlying_exit=None, exit_premium=None,
        premium_high=None, premium_low=None, net_inr=None, pct=None,
        premium_stop_hit_at=None, premium_stop_premium=None, premium_stop_net_inr=None,
    )


def _real_close(client, ct):
    """Has the REAL Dhan position for this exact contract actually gone flat, per the broker's own
    position ledger - never the strategy's simulated rule? If so: (exit_time, exit_premium) from the
    qty-weighted average of the closing (SELL) fill(s); None while the real account still holds it,
    or while it has gone flat but no matching closing fill is visible yet (a brief timing gap)."""
    r = client.get_positions()
    rows = r.get("data") if isinstance(r, dict) else None
    rows = rows if isinstance(rows, list) else []
    live = next((p for p in rows if str(p.get("securityId")) == str(ct["security_id"])), None)
    if live is not None and int(live.get("netQty") or 0) != 0:
        return None
    fills = dhan_trades.pull_today(client)
    sells = [f for f in fills if str(f.get("securityId")) == str(ct["security_id"])
             and f.get("transactionType") == "SELL"]
    sell_qty = sum(int(f.get("tradedQuantity") or 0) for f in sells)
    if not sells or sell_qty < ct["qty_units"]:
        return None
    exit_premium = (sum(int(f.get("tradedQuantity") or 0) * float(f.get("tradedPrice") or 0) for f in sells)
                     / sell_qty)
    exit_time = max(dhan_trades.parse_time(f.get("exchangeTime")) for f in sells)
    return exit_time, exit_premium


def sync_confirmed(client, now=None):
    """Called once per poll tick, alongside mark_all(). For every Process-A trade open >=5 min
    with no verdict yet: check for a matching real fill, tag it, and if found, open its Process-B
    counterpart. A Process-B trade is NEVER auto-closed by the strategy's own simulated stop/target/
    time-stop (that would misreport a still-open real position as exited) - it closes only once the
    real Dhan position itself has gone flat. While it's still open and the strategy's own rule has
    already fired (its time-stop passed, or price went through its stop/target), that's surfaced once
    as a risk warning instead - you're holding past where this strategy would have exited - not a
    repeat, and never an exit notice."""
    now = now or datetime.now()
    trades = load()
    confirmed = load_confirmed()
    changed = False
    pending = [t for t in trades if t["status"] == "OPEN" and t.get("real_fill_confirmed") is None
               and now - datetime.fromisoformat(t["opened_at"]) >= timedelta(minutes=CONFIRM_WINDOW_MIN)]
    if pending:
        fills = dhan_trades.pull_today(client)
        for t in pending:
            opened = datetime.fromisoformat(t["opened_at"])
            matched = _matching_fill(fills, t["instrument"], opened)
            t["real_fill_confirmed"] = matched is not None
            t["real_fill_checked_at"] = now.replace(microsecond=0).isoformat()
            changed = True
            if matched is not None:
                confirmed.append(open_confirmed_trade(t, matched, now))
    if changed:
        save(trades)
    closed, warned = [], []
    for ct in confirmed:
        if ct["status"] != "OPEN":
            continue
        obars = _option_bars(client, ct, now)                     # tracked for the record, never for the exit decision
        if not obars.empty:
            ct["premium_high"] = float(obars["high"].max())
            ct["premium_low"] = float(obars["low"].min())
            ct["last_premium"] = float(obars["close"].iloc[-1])
            ct["max_favourable_pts"] = round(ct["premium_high"] - ct["entry_premium"], 2)
            ct["max_adverse_pts"] = round(ct["premium_low"] - ct["entry_premium"], 2)
        real = _real_close(client, ct)
        if real is not None:
            exit_time, exit_premium = real
            _close(ct, exit_time, None, "REAL_CLOSE", exit_premium)
            closed.append(ct)
            continue
        if not ct.get("risk_warned"):
            ubars = _underlying_bars(client, ct, now)
            if ubars is not None and not ubars.empty:
                t, level, reason = _exit(client, ct, ubars, now)
                if t is not None:
                    ct["risk_warned"] = True
                    ct["risk_warned_reason"] = reason
                    ct["risk_warned_at"] = now.replace(microsecond=0).isoformat()
                    warned.append(ct)
    save_confirmed(confirmed)
    return trades, confirmed, closed, warned


# ---------------------------------------------------------------- blocked-signal watches
# A blocked signal buys nothing, so there is no premium to track - but the strategy still took the
# trade on the underlying, and the trader wants to know how it ended. A watch follows the same
# stop/target on the same series the signal was computed on, and is priced in POINTS only. Watches
# are kept apart from shadow trades so they can never reach the month-end verdict.
WATCH_STORE = "blocked_watch.json"
MAX_WATCH_DAYS = 10                      # a watch that never resolves is closed at the last price


def watch_path():
    return data_dir() / WATCH_STORE


def load_watches():
    p = watch_path()
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else []


def save_watches(watches):
    _atomic_write_json(watch_path(), watches)


def open_watches(watches=None):
    return [w for w in (watches if watches is not None else load_watches()) if w["status"] == "OPEN"]


def open_watch(signal, blocks, now=None):
    """Start following a blocked signal on the underlying."""
    now = now or datetime.now()
    return dict(
        id=f"{signal.instrument}-{signal.bar_time}-{signal.side}-watch",
        signal_key=signal.key, strategy=signal.strategy, instrument=signal.instrument,
        side=signal.side, bar_time=signal.bar_time,
        opened_at=now.replace(microsecond=0).isoformat(),
        blocked_by="; ".join(blocks),
        signal_entry=signal.entry_hint, entry_fill=None,
        sl=signal.sl, target=signal.target, risk_pts=signal.risk_pts, rr=signal.rr,
        signal_instrument=getattr(signal, "signal_instrument", "") or signal.instrument,
        signal_security_id=getattr(signal, "signal_security_id", ""),
        signal_segment=getattr(signal, "signal_segment", ""),
        signal_series_type=getattr(signal, "signal_series_type", ""),
        signal_label=getattr(signal, "signal_label", ""),
        flat_at=getattr(signal, "flat_at", ""),
        status="OPEN", exit_at=None, exit_level=None, exit_reason=None, pts=None, r_multiple=None,
    )


def record_watch(watch):
    watches = load_watches()
    if any(w["id"] == watch["id"] for w in watches):
        return watches
    watches.append(watch)
    save_watches(watches)
    return watches


def _close_watch(watch, when, level, reason):
    when = when.to_pydatetime() if hasattr(when, "to_pydatetime") else when
    watch["status"] = "CLOSED"
    watch["exit_at"] = when.replace(microsecond=0).isoformat()
    watch["exit_level"], watch["exit_reason"] = level, reason
    if watch.get("entry_fill") is not None and level is not None:
        sign = 1 if watch["side"] == "LONG" else -1
        watch["pts"] = round((level - watch["entry_fill"]) * sign, 2)
        watch["r_multiple"] = round(watch["pts"] / watch["risk_pts"], 2) if watch.get("risk_pts") else None
        watch["hold_min"] = round((datetime.fromisoformat(watch["exit_at"])
                                   - datetime.fromisoformat(watch["opened_at"])).total_seconds() / 60, 1)
    return watch


def mark_watch(client, watch, now=None):
    """Fill the watch at the bar after the signal, then close it on the first stop/target touch."""
    now = now or datetime.now()
    bars = _underlying_bars(client, watch, now)
    if bars is None or bars.empty:
        return watch
    if watch.get("entry_fill") is None:
        watch["entry_fill"] = float(bars["open"].iloc[0])     # the Pine fills at the next bar's open
    t, level, reason = _exit(client, watch, bars, now)
    if t is not None:
        _close_watch(watch, t, level, reason)
    elif (now - datetime.fromisoformat(watch["opened_at"])).days >= MAX_WATCH_DAYS:
        last = bars.iloc[-1]
        _close_watch(watch, last["time"], float(last["close"]), "STALE")
    return watch


def mark_watches(client, now=None):
    """Mark every open watch. Returns (all_watches, newly_closed)."""
    watches = load_watches()
    closed = []
    for w in watches:
        if w["status"] != "OPEN":
            continue
        mark_watch(client, w, now)
        if w["status"] == "CLOSED":
            closed.append(w)
    save_watches(watches)
    return watches, closed
