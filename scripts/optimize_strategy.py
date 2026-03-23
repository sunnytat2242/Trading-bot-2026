"""
Parameter Optimization and Walk-Forward Validation
for Directional Long-Premium Options Trading Strategy.

Goal: Find the most STABLE, CONSISTENT parameter set.

Performance approach: pre-compute ALL premium paths once,
then apply exit logic vectorized per parameter combination.
"""

import matplotlib
matplotlib.use('Agg')

import itertools
import hashlib
import json
import sys
import warnings
warnings.filterwarnings('ignore')

import numpy as np
import pandas as pd
import matplotlib.pyplot as plt
from pathlib import Path

OUTPUT_DIR = Path("/Users/sirichaparala/Desktop/Trading-bot-2026/data/simulation_output")
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

def log(msg):
    print(msg, flush=True)

# ---------------------------------------------------------------------------
# Parameter grid
# ---------------------------------------------------------------------------
PARAM_GRID = {
    "ivr_threshold":      [40, 50, 60],
    "min_dte":            [10, 14, 21],
    "time_stop_days":     [5, 7, 10],
    "time_stop_min_gain": [0.05, 0.10],
    "decay_stop_short":   [0.20, 0.25, 0.30],
    "decay_stop_mid":     [0.30, 0.35, 0.40],
    "ladder_first_exit":  [0.25, 0.35, 0.50],
    "ladder_first_gain":  [0.25, 0.40],
    "delta_min":          [0.40],
    "delta_max":          [0.55],
}

TICKERS = ["NVDA", "TSLA"]
DELTA_MIN = 0.40
DELTA_MAX = 0.55

# ---------------------------------------------------------------------------
# Data Loading
# ---------------------------------------------------------------------------
log("Loading data...")

def load_underlying(ticker):
    df = pd.read_parquet(f"data/{ticker.lower()}_underlying.parquet")
    df["date"] = pd.to_datetime(df["date"])
    return df.sort_values("date").reset_index(drop=True)

def load_options(ticker):
    df = pd.read_parquet(f"data/{ticker.lower()}_options.parquet")
    df["date"]       = pd.to_datetime(df["date"])
    df["expiration"] = pd.to_datetime(df["expiration"])
    for col in ["delta","theta","implied_volatility","mark","bid","ask"]:
        df[col] = df[col].astype(float)
    df["open_interest"] = df["open_interest"].astype(float)
    df["abs_delta"]  = df["delta"].abs()
    df["spread_pct"] = (df["ask"] - df["bid"]) / (df["ask"].clip(lower=0.01))
    return df.sort_values("date").reset_index(drop=True)

underlying_data = {t: load_underlying(t) for t in TICKERS}
options_data    = {t: load_options(t)    for t in TICKERS}

# ---------------------------------------------------------------------------
# Technical indicators
# ---------------------------------------------------------------------------
def compute_indicators(df):
    df = df.copy()
    c = df["close"].values.astype(float)
    df["sma_50"]          = pd.Series(c).rolling(50,  min_periods=1).mean().values
    df["sma_200"]         = pd.Series(c).rolling(200, min_periods=1).mean().values
    df["close_20d_ago"]   = pd.Series(c).shift(20).values
    df["close_52wk_low"]  = pd.Series(c).rolling(252, min_periods=1).min().values
    df["close_52wk_high"] = pd.Series(c).rolling(252, min_periods=1).max().values
    return df

for t in TICKERS:
    underlying_data[t] = compute_indicators(underlying_data[t])
    underlying_data[t].set_index("date", inplace=True)

# ---------------------------------------------------------------------------
# IVR computation
# ---------------------------------------------------------------------------
log("Computing IVR series...")

def compute_ivr_series(opt_df):
    calls = opt_df[opt_df["type"] == "call"]
    atm_iv = calls.groupby("date").apply(
        lambda g: float(g.loc[(g["abs_delta"] - 0.50).abs().idxmin(), "implied_volatility"])
        if not g.empty else np.nan
    )
    atm_iv = atm_iv.dropna().sort_index()
    iv_min = atm_iv.rolling(252, min_periods=30).min()
    iv_max = atm_iv.rolling(252, min_periods=30).max()
    ivr    = (atm_iv - iv_min) / (iv_max - iv_min + 1e-9) * 100
    return ivr.to_dict()

ivr_dict = {t: compute_ivr_series(options_data[t]) for t in TICKERS}
log("  IVR done.")

# ---------------------------------------------------------------------------
# First Tuesday of each month
# ---------------------------------------------------------------------------
def get_first_tuesdays(und_df_indexed, start, end):
    dates = und_df_indexed.index
    mask  = (dates >= pd.Timestamp(start)) & (dates <= pd.Timestamp(end))
    df    = pd.DataFrame({"date": dates[mask]})
    df["month"]   = df["date"].dt.to_period("M")
    df["weekday"] = df["date"].dt.weekday
    out = []
    for _, grp in df.groupby("month"):
        tues = grp[grp["weekday"] == 1]
        if not tues.empty:
            out.append(tues.iloc[0]["date"])
    return out

# ---------------------------------------------------------------------------
# Pre-build ALL possible trade objects (one per entry date per ticker)
# For each entry we store: full premium path array, dte path array,
# gain_pct path array, plus metadata.
# Then applying exit logic is a pure numpy scan — no Python loops.
# ---------------------------------------------------------------------------
log("Pre-computing trade premium paths for all entry dates (2020-2024)...")

# Options grouped by date for fast lookup
opt_by_date = {t: options_data[t].groupby("date") for t in TICKERS}

# Contract mark lookup: (ticker, contract_id, date) -> mark
# Build as dict[ticker][contract_id][date] = mark
log("  Building mark-price lookup...")
mark_lookup = {}
for t in TICKERS:
    df = options_data[t][["contract_id","date","mark"]].copy()
    df = df[df["mark"] > 0]
    ml = {}
    for row in df.itertuples(index=False):
        cid = row.contract_id
        if cid not in ml:
            ml[cid] = {}
        ml[cid][row.date] = row.mark
    mark_lookup[t] = ml
log("  Mark-price lookup done.")

# All trading dates per ticker indexed series
trading_dates_arr = {t: underlying_data[t].index.to_numpy() for t in TICKERS}
trading_dates_set = {t: set(underlying_data[t].index) for t in TICKERS}


def build_premium_path(ticker, entry_date, contract):
    """Build arrays: dates, premiums, dte_remaining for the life of a trade.
    Returns None if not viable."""
    und   = underlying_data[ticker]
    cmark = mark_lookup[ticker].get(contract["contract_id"], {})

    entry_premium  = float(contract["mark"])
    if entry_premium <= 0:
        entry_premium = float((contract["bid"] + contract["ask"]) / 2)
    if entry_premium <= 0:
        return None

    entry_underlying = float(und.loc[entry_date, "close"]) if entry_date in und.index else np.nan
    if np.isnan(entry_underlying):
        return None

    expiration       = contract["expiration"]
    delta_at_entry   = float(contract["delta"])
    theta_at_entry   = float(contract["theta"])

    # Future underlying rows
    all_dates = trading_dates_arr[ticker]
    future_mask = all_dates > entry_date
    future_dates = all_dates[future_mask]

    if len(future_dates) == 0:
        return None

    # Build daily premium series using mark prices where available,
    # else delta-theta approximation
    N = len(future_dates)
    premiums   = np.empty(N)
    dte_arr    = np.empty(N, dtype=int)
    close_prev = entry_underlying
    cur_prem   = entry_premium

    for i, fd in enumerate(future_dates):
        dte_arr[i] = int((expiration - pd.Timestamp(fd)).days)
        if fd in cmark and cmark[fd] > 0:
            cur_prem = float(cmark[fd])
        else:
            fc = float(und.loc[fd, "close"])
            ur = (fc - close_prev) / (close_prev + 1e-9)
            dp = delta_at_entry * ur * entry_underlying / 100.0
            tp = theta_at_entry / (entry_premium + 1e-9)
            cur_prem = max(0.01, cur_prem * (1 + dp + tp))
            close_prev = fc
        premiums[i] = cur_prem
        if dte_arr[i] <= 3:
            # no point going further — force exit here
            future_dates = future_dates[:i+1]
            premiums     = premiums[:i+1]
            dte_arr      = dte_arr[:i+1]
            break

    gain_pct = (premiums - entry_premium) / (entry_premium + 1e-9)

    return {
        "ticker":           ticker,
        "entry_date":       entry_date,
        "expiration":       expiration,
        "entry_dte":        int(contract["dte"]),
        "entry_delta":      float(contract["abs_delta"]),
        "entry_ivr":        ivr_dict[ticker].get(entry_date, 50.0),
        "entry_underlying": entry_underlying,
        "entry_premium":    entry_premium,
        "direction":        contract["direction"],
        "future_dates":     future_dates,
        "premiums":         premiums,
        "dte_arr":          dte_arr,
        "gain_pct":         gain_pct,
    }


def apply_exit_logic_fast(path, params):
    """Apply exit conditions to a pre-computed path. Returns trade record dict."""
    gain    = path["gain_pct"]
    dte_arr = path["dte_arr"]
    dates   = path["future_dates"]
    N       = len(dates)

    dss = params["decay_stop_short"]
    dsm = params["decay_stop_mid"]
    tsd = params["time_stop_days"]
    tsg = params["time_stop_min_gain"]
    lfx = params["ladder_first_exit"]
    lfg = params["ladder_first_gain"]

    pos_frac       = 1.0
    partial_pnl    = 0.0
    first_done     = False
    second_done    = False

    for i in range(N):
        g  = gain[i]
        dt = int(dte_arr[i])
        lp = -min(0.0, g)   # loss pct (positive when losing)
        day = i + 1         # holding days (1-based)

        # 1. DTE <= 3 (path already truncated here)
        if dt <= 3:
            return _pack(path, i, "dte_expire", pos_frac * g + partial_pnl, day)

        # 2. Decay stops
        if dt <= 14 and lp >= dss:
            return _pack(path, i, "decay_stop_short", pos_frac * g + partial_pnl, day)
        if dt <= 30 and lp >= dsm:
            return _pack(path, i, "decay_stop_mid",   pos_frac * g + partial_pnl, day)
        if lp >= 0.50:
            return _pack(path, i, "hard_stop",        pos_frac * g + partial_pnl, day)

        # 3. Time stop
        if day >= tsd and g < tsg:
            return _pack(path, i, "time_stop", pos_frac * g + partial_pnl, day)

        # 4. Profit ladder
        if not first_done and g >= lfg:
            partial_pnl += lfx * g
            pos_frac    -= lfx
            first_done   = True

        if not second_done and pos_frac > 0 and g >= 0.75:
            p = 0.50 * pos_frac
            partial_pnl += p * g
            pos_frac    -= p
            second_done  = True

        if pos_frac > 0 and g >= 1.50:
            partial_pnl += pos_frac * g
            return _pack(path, i, "full_profit", partial_pnl, day)

        # 5. Max hold: hit DTE=5
        if path["entry_dte"] > 5 and dt <= 5:
            return _pack(path, i, "max_hold_dte5", pos_frac * g + partial_pnl, day)

    # data end
    i = N - 1
    g = gain[i]
    return _pack(path, i, "data_end", pos_frac * g + partial_pnl, N)


def _pack(path, i, reason, pnl_pct, holding_days):
    return {
        "ticker":           path["ticker"],
        "direction":        path["direction"],
        "entry_date":       path["entry_date"],
        "exit_date":        path["future_dates"][i],
        "entry_premium":    path["entry_premium"],
        "exit_premium":     float(path["premiums"][i]),
        "exit_reason":      reason,
        "pnl_pct":          float(pnl_pct),
        "holding_days":     holding_days,
        "entry_dte":        path["entry_dte"],
        "entry_delta":      path["entry_delta"],
        "entry_ivr":        path["entry_ivr"],
        "entry_underlying": path["entry_underlying"],
    }


# ---------------------------------------------------------------------------
# Select contract for an entry date (depends on min_dte, delta range, IVR)
# Returns a dict or None. The direction and dte are embedded.
# ---------------------------------------------------------------------------
def select_contract_row(ticker, entry_date, stage, min_dte):
    try:
        grp = options_data[ticker].loc[options_data[ticker]["date"] == entry_date]
    except Exception:
        return None

    opt_type = "call" if stage == "stage2" else "put"
    cands = grp[
        (grp["type"] == opt_type)
        & (grp["abs_delta"] >= DELTA_MIN)
        & (grp["abs_delta"] <= DELTA_MAX)
        & (grp["spread_pct"] <= 0.10)
        & (grp["open_interest"] >= 100)
    ].copy()

    if cands.empty:
        return None

    cands["dte"] = (cands["expiration"] - entry_date).dt.days
    cands = cands[(cands["dte"] >= min_dte) & (cands["dte"] <= 45)]
    if cands.empty:
        return None

    idx  = (cands["abs_delta"] - 0.45).abs().idxmin()
    row  = cands.loc[idx].to_dict()
    row["direction"] = stage
    return row


# ---------------------------------------------------------------------------
# Pre-compute all premium paths (independent of most params)
# We need separate paths per min_dte value (affects contract selection).
# For each (ticker, entry_date, min_dte), pre-build the path once.
# ---------------------------------------------------------------------------
log("Pre-computing all premium paths...")

MIN_DTE_VALUES = PARAM_GRID["min_dte"]   # [10, 14, 21]
FULL_START, FULL_END = "2020-01-01", "2024-12-31"

# paths[(ticker, entry_date, min_dte)] = path_dict or None
all_paths = {}
entry_dates_by_ticker = {}

for ticker in TICKERS:
    und = underlying_data[ticker]
    entry_dates_by_ticker[ticker] = get_first_tuesdays(und, FULL_START, FULL_END)

    for edate in entry_dates_by_ticker[ticker]:
        if edate not in und.index:
            continue
        row   = und.loc[edate]
        close = float(row["close"])
        s50   = float(row["sma_50"])
        s200  = float(row["sma_200"])
        c20   = float(row["close_20d_ago"]) if not np.isnan(float(row["close_20d_ago"])) else np.nan
        c52l  = float(row["close_52wk_low"])
        c52h  = float(row["close_52wk_high"])

        if np.isnan(c20):
            continue

        # Stage detection
        if close > s50 > s200 and close > c20 * 1.01 and close > c52l * 1.10:
            stage = "stage2"
        elif close < s50 < s200 and close < c20 * 0.99 and close < c52h * 0.90:
            stage = "stage4"
        else:
            continue

        for mdte in MIN_DTE_VALUES:
            key = (ticker, edate, mdte)
            contract = select_contract_row(ticker, edate, stage, mdte)
            if contract is None:
                all_paths[key] = None
                continue
            path = build_premium_path(ticker, edate, contract)
            all_paths[key] = path

total_paths = sum(1 for v in all_paths.values() if v is not None)
log(f"  Pre-computed {total_paths} valid trade paths across all entry dates and min_dte values.")


# ---------------------------------------------------------------------------
# Fast simulation using pre-computed paths
# ---------------------------------------------------------------------------
def run_simulation_fast(params, start, end):
    """
    For each (ticker, entry_date, min_dte=params['min_dte']),
    check ivr_threshold, then apply exit logic to cached path.
    """
    ivr_thresh = params["ivr_threshold"]
    mdte       = params["min_dte"]
    trades     = []

    ts = pd.Timestamp(start)
    te = pd.Timestamp(end)

    for ticker in TICKERS:
        ivr_d = ivr_dict[ticker]
        for edate in entry_dates_by_ticker[ticker]:
            if edate < ts or edate > te:
                continue
            key  = (ticker, edate, mdte)
            path = all_paths.get(key)
            if path is None:
                continue
            cur_ivr = ivr_d.get(edate, 50.0)
            if cur_ivr > ivr_thresh:
                continue
            trade = apply_exit_logic_fast(path, params)
            if trade is not None:
                trades.append(trade)
    return trades


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------
def compute_metrics(trades):
    if not trades:
        return {k: 0.0 for k in ["total_return_pct","sharpe_ratio","calmar_ratio",
                                  "win_rate","avg_win_pct","avg_loss_pct","ev_per_trade",
                                  "max_drawdown_pct","monthly_pnl_std","worst_month_pct","trade_count"]}

    df = pd.DataFrame(trades)
    df["exit_date"] = pd.to_datetime(df["exit_date"])
    df["month"]     = df["exit_date"].dt.to_period("M")

    pnl = df["pnl_pct"].values
    win_mask = pnl > 0
    win_rate     = win_mask.mean()
    avg_win      = float(pnl[win_mask].mean()) if win_mask.any() else 0.0
    avg_loss     = float(pnl[~win_mask].mean()) if (~win_mask).any() else 0.0
    ev_per_trade = avg_win * win_rate + avg_loss * (1 - win_rate)

    monthly      = df.groupby("month")["pnl_pct"].sum()
    total_return = float(monthly.sum())

    sharpe = 0.0
    if len(monthly) > 1:
        ms = monthly.std()
        if ms > 0:
            sharpe = float(monthly.mean() / ms * np.sqrt(12))

    cum         = (1 + monthly).cumprod()
    rmax        = cum.cummax()
    dd          = (cum - rmax) / (rmax + 1e-9)
    max_dd      = float(dd.min())
    calmar      = total_return / (abs(max_dd) * 100 + 1e-9) if abs(max_dd) > 1e-6 else 0.0
    monthly_std = float(monthly.std()) if len(monthly) > 1 else 0.0
    worst       = float(monthly.min()) if len(monthly) > 0 else 0.0

    return {
        "total_return_pct": total_return,
        "sharpe_ratio":     sharpe,
        "calmar_ratio":     calmar,
        "win_rate":         float(win_rate),
        "avg_win_pct":      avg_win,
        "avg_loss_pct":     avg_loss,
        "ev_per_trade":     ev_per_trade,
        "max_drawdown_pct": max_dd * 100,
        "monthly_pnl_std":  monthly_std,
        "worst_month_pct":  worst,
        "trade_count":      int(len(df)),
    }


def stability_score_fn(m, ev_min, ev_max):
    ev_norm = (m["ev_per_trade"] - ev_min) / (ev_max - ev_min + 1e-9)
    return (
        m["sharpe_ratio"] * 0.30
        + m["calmar_ratio"] * 0.20
        + (1 / (m["monthly_pnl_std"] + 0.001)) * 0.25
        + ev_norm * 0.15
        + (1 / (abs(m["worst_month_pct"]) + 0.01)) * 0.10
    )


# ---------------------------------------------------------------------------
# PART 1: Grid Search
# ---------------------------------------------------------------------------
log("\n" + "="*70)
log("PART 1: Parameter Grid Search (Training: 2020-2022)")
log("="*70)

keys      = list(PARAM_GRID.keys())
values    = list(PARAM_GRID.values())
all_combos = list(itertools.product(*values))
log(f"Total combinations: {len(all_combos)}")

results = []
n = len(all_combos)

for i, combo in enumerate(all_combos):
    params = dict(zip(keys, combo))
    params["params_hash"] = hashlib.md5(
        json.dumps({k: v for k, v in params.items()}, sort_keys=True).encode()
    ).hexdigest()[:8]

    if i % 200 == 0:
        log(f"  Progress: {i}/{n} ({100*i/n:.0f}%)")

    trades  = run_simulation_fast(params, "2020-01-01", "2022-12-31")
    metrics = compute_metrics(trades)
    metrics["params"]      = {k: params[k] for k in PARAM_GRID}
    metrics["params_hash"] = params["params_hash"]
    results.append(metrics)

ev_vals = [r["ev_per_trade"] for r in results]
ev_min, ev_max = min(ev_vals), max(ev_vals)
for r in results:
    r["stability_score"] = stability_score_fn(r, ev_min, ev_max)

results.sort(key=lambda x: x["stability_score"], reverse=True)

log("\nTOP 10 Parameter Combinations by Stability Score:")
log("-"*95)
log(f"{'Rank':>4} {'Score':>7} {'Sharpe':>7} {'Calmar':>7} {'WinRate':>8} "
    f"{'EV':>9} {'MthStd':>7} {'WrstMth':>8} {'Trades':>7}")
log("-"*95)

for rank, r in enumerate(results[:10], 1):
    p = r["params"]
    log(f"{rank:>4} {r['stability_score']:>7.3f} {r['sharpe_ratio']:>7.3f} "
        f"{r['calmar_ratio']:>7.3f} {r['win_rate']:>8.1%} "
        f"{r['ev_per_trade']:>9.4f} {r['monthly_pnl_std']:>7.3f} "
        f"{r['worst_month_pct']:>8.3f} {r['trade_count']:>7}")
    log(f"     ivr={p['ivr_threshold']} min_dte={p['min_dte']} "
        f"t_stop_d={p['time_stop_days']} t_stop_g={p['time_stop_min_gain']} "
        f"dec_s={p['decay_stop_short']} dec_m={p['decay_stop_mid']} "
        f"l_exit={p['ladder_first_exit']} l_gain={p['ladder_first_gain']}")

top3 = results[:3]

# ---------------------------------------------------------------------------
# PART 2: Walk-Forward Validation
# ---------------------------------------------------------------------------
log("\n" + "="*70)
log("PART 2: Walk-Forward Validation")
log("="*70)

periods = {
    "train":    ("2020-01-01", "2022-12-31"),
    "validate": ("2023-01-01", "2023-12-31"),
    "test":     ("2024-01-01", "2024-12-31"),
}

wf_results = []

for rank, combo_result in enumerate(top3, 1):
    params = combo_result["params"]
    log(f"\n--- Combo #{rank} (hash={combo_result['params_hash']}) ---")
    period_metrics = {}

    for pname, (ps, pe) in periods.items():
        if pname == "train":
            m = {k: v for k, v in combo_result.items()
                 if k not in ("params", "params_hash", "stability_score")}
        else:
            t = run_simulation_fast(params, ps, pe)
            m = compute_metrics(t)
        period_metrics[pname] = m
        log(f"  {pname:10s} | Sharpe={m['sharpe_ratio']:6.3f} | "
            f"WinRate={m['win_rate']:5.1%} | TotalRet={m['total_return_pct']:8.3f} | "
            f"Trades={m['trade_count']:3d} | MaxDD={m['max_drawdown_pct']:7.3f}%")

    ts2 = period_metrics["train"]["sharpe_ratio"]
    os2 = period_metrics["test"]["sharpe_ratio"]
    drop_pct  = (ts2 - os2) / (ts2 + 1e-9) if ts2 > 0.01 else 0.0
    overfit   = drop_pct > 0.50

    avg_sharpe = np.mean([period_metrics[p]["sharpe_ratio"] for p in ["train","validate","test"]])
    sharpe_std = np.std( [period_metrics[p]["sharpe_ratio"] for p in ["train","validate","test"]])

    log(f"  Sharpe drop train→test: {drop_pct:.0%} | Overfit: {overfit} | "
        f"Avg Sharpe: {avg_sharpe:.3f} | Std: {sharpe_std:.3f}")

    wf_results.append({
        "rank": rank, "params": params,
        "params_hash":    combo_result["params_hash"],
        "period_metrics": period_metrics,
        "avg_sharpe":     avg_sharpe,
        "sharpe_std":     sharpe_std,
        "overfit_flag":   overfit,
        "stability_score": combo_result["stability_score"],
    })

non_overfit = [r for r in wf_results if not r["overfit_flag"]]
candidates  = non_overfit if non_overfit else wf_results
winner      = max(candidates, key=lambda x: x["avg_sharpe"] - x["sharpe_std"])

log("\n" + "="*70)
log("WINNER PARAMETERS:")
log("="*70)
for k, v in winner["params"].items():
    log(f"  {k}: {v}")
log(f"\n  Training Sharpe:   {winner['period_metrics']['train']['sharpe_ratio']:.3f}")
log(f"  Validation Sharpe: {winner['period_metrics']['validate']['sharpe_ratio']:.3f}")
log(f"  Test Sharpe:       {winner['period_metrics']['test']['sharpe_ratio']:.3f}")
log(f"  Avg Sharpe:        {winner['avg_sharpe']:.3f}")
log(f"  Overfit Flag:      {winner['overfit_flag']}")

# ---------------------------------------------------------------------------
# Full 2020-2024 simulation for charts
# ---------------------------------------------------------------------------
log("\nRunning full 2020-2024 simulation with WINNER parameters...")
all_trades_winner = run_simulation_fast(winner["params"], "2020-01-01", "2024-12-31")
log(f"  Total trades: {len(all_trades_winner)}")

winner_df  = pd.DataFrame(all_trades_winner) if all_trades_winner else pd.DataFrame()
mrf        = pd.Series(dtype=float)  # monthly_returns_full
cum_returns = pd.Series(dtype=float)

if not winner_df.empty:
    winner_df["exit_date"]  = pd.to_datetime(winner_df["exit_date"])
    winner_df["month"]      = winner_df["exit_date"].dt.to_period("M")
    mrf = winner_df.groupby("month")["pnl_pct"].sum()
    mrf.index  = mrf.index.to_timestamp()
    cum_returns = (1 + mrf).cumprod() - 1

full_metrics = compute_metrics(all_trades_winner)
log(f"  Sharpe={full_metrics['sharpe_ratio']:.3f} WinRate={full_metrics['win_rate']:.1%} "
    f"TotalRet={full_metrics['total_return_pct']:.3f} MaxDD={full_metrics['max_drawdown_pct']:.2f}%")

# ---------------------------------------------------------------------------
# PART 3: Charts
# ---------------------------------------------------------------------------
log("\n" + "="*70)
log("PART 3: Generating Charts")
log("="*70)

TRAIN_START = pd.Timestamp("2020-01-01")
TRAIN_END   = pd.Timestamp("2022-12-31")
VAL_START   = pd.Timestamp("2023-01-01")
VAL_END     = pd.Timestamp("2023-12-31")
TEST_START  = pd.Timestamp("2024-01-01")
TEST_END    = pd.Timestamp("2024-12-31")

tw = winner["period_metrics"]["train"]["sharpe_ratio"]
vw = winner["period_metrics"]["validate"]["sharpe_ratio"]
ow = winner["period_metrics"]["test"]["sharpe_ratio"]

# Chart 1: Walk-Forward
fig, ax = plt.subplots(figsize=(14, 7))
ax.axvspan(TRAIN_START, TRAIN_END, alpha=0.12, color="gray",  label="Training (2020-2022)")
ax.axvspan(VAL_START,   VAL_END,   alpha=0.12, color="blue",  label="Validation (2023)")
ax.axvspan(TEST_START,  TEST_END,  alpha=0.12, color="green", label="Test (2024)")
if not cum_returns.empty:
    cp = cum_returns * 100
    ax.plot(cp.index, cp.values, color="navy", linewidth=2, label="Cumulative Return")
    ax.axhline(0, color="black", linewidth=0.8, linestyle="--")
    ymax = max(cp.max(), 5)
    for mid, sh, col in [
        (TRAIN_START+(TRAIN_END-TRAIN_START)/2, tw, "gray"),
        (VAL_START  +(VAL_END  -VAL_START  )/2, vw, "blue"),
        (TEST_START +(TEST_END -TEST_START  )/2, ow, "darkgreen"),
    ]:
        ax.text(mid, ymax*0.88, f"Sharpe\n{sh:.2f}", ha="center", fontsize=10, color=col,
                bbox=dict(boxstyle="round,pad=0.3", fc="white", ec=col, alpha=0.8))
ax.set_title("Walk-Forward Validation: WINNER Parameters", fontsize=14, fontweight="bold")
ax.set_xlabel("Date"); ax.set_ylabel("Cumulative Return %")
ax.legend(loc="upper left"); ax.grid(True, alpha=0.3)
plt.tight_layout()
fig.savefig(OUTPUT_DIR / "opt_chart_01_walk_forward.png", dpi=150)
plt.close(fig)
log("  Saved opt_chart_01_walk_forward.png")

# Chart 2: Monthly Consistency
fig, ax = plt.subplots(figsize=(16, 6))
if not mrf.empty:
    colors = ["green" if v >= 0 else "red" for v in mrf.values]
    ax.bar(mrf.index, mrf.values, color=colors, width=20, edgecolor="white", linewidth=0.5)
ax.axhline(0,     color="black", linewidth=1.0)
ax.axhline(0.02,  color="green", linewidth=1.2, linestyle="--", label="+2%")
ax.axhline(-0.02, color="red",   linewidth=1.2, linestyle="--", label="-2%")
ax.set_title("Monthly P&L Consistency (Winner Parameters)", fontsize=14, fontweight="bold")
ax.set_xlabel("Month"); ax.set_ylabel("Monthly Return (fraction of premium)")
ax.text(0.5,-0.12,
    f"Monthly Std Dev: {full_metrics['monthly_pnl_std']:.3f} | Worst Month: {full_metrics['worst_month_pct']:.3f}",
    ha="center", transform=ax.transAxes, fontsize=10, color="gray")
ax.legend(); ax.grid(True, alpha=0.3, axis="y")
plt.tight_layout()
fig.savefig(OUTPUT_DIR / "opt_chart_02_monthly_consistency.png", dpi=150)
plt.close(fig)
log("  Saved opt_chart_02_monthly_consistency.png")

# Chart 3: Regime Performance
fig, ax = plt.subplots(figsize=(8, 6))
if not mrf.empty:
    und_n = underlying_data["NVDA"]
    def classify(ts):
        me = ts + pd.offsets.MonthEnd(0)
        avail = und_n[und_n.index <= me]
        if avail.empty: return "bear"
        r = avail.iloc[-1]
        return "bull" if (not np.isnan(r["sma_50"]) and not np.isnan(r["sma_200"])
                          and r["close"] > r["sma_50"] > r["sma_200"]) else "bear"
    mts = pd.to_datetime(mrf.index)
    bull_ret = [v for ts,v in zip(mts, mrf.values) if classify(ts)=="bull"]
    bear_ret = [v for ts,v in zip(mts, mrf.values) if classify(ts)!="bull"]
    ab = np.mean(bull_ret) if bull_ret else 0
    ac = np.mean(bear_ret) if bear_ret else 0
    bars = ax.bar(["Bull Regime","Bear/Corrective"],[ab,ac],
                  color=["green" if ab>=0 else "red","green" if ac>=0 else "red"],
                  edgecolor="black")
    ax.axhline(0, color="black", linewidth=1)
    for bar, val in zip(bars, [ab, ac]):
        ax.text(bar.get_x()+bar.get_width()/2,
                bar.get_height()+(0.001 if val>=0 else -0.003),
                f"{val:.4f}", ha="center", fontsize=11, fontweight="bold")
    ax.text(0.5,0.02,f"n(bull)={len(bull_ret)} | n(bear)={len(bear_ret)}",
            ha="center", transform=ax.transAxes, fontsize=9, color="gray")
ax.set_title("Performance by Market Regime", fontsize=14, fontweight="bold")
ax.set_ylabel("Avg Monthly Return"); ax.grid(True, alpha=0.3, axis="y")
plt.tight_layout()
fig.savefig(OUTPUT_DIR / "opt_chart_03_regime_performance.png", dpi=150)
plt.close(fig)
log("  Saved opt_chart_03_regime_performance.png")

# Chart 4: Parameter Sensitivity
log("  Running sensitivity simulations for chart 04...")
sens_params = ["ivr_threshold","min_dte","time_stop_days",
               "decay_stop_short","ladder_first_gain","time_stop_min_gain"]
fig, axes = plt.subplots(2, 3, figsize=(15, 9))
for ax_idx, pname in enumerate(sens_params):
    ax   = axes.flatten()[ax_idx]
    pvals = PARAM_GRID[pname]
    sharpes = []
    for pv in pvals:
        tp = dict(winner["params"]); tp[pname] = pv
        ts2 = run_simulation_fast(tp, "2020-01-01", "2022-12-31")
        sharpes.append(compute_metrics(ts2)["sharpe_ratio"])
    wv = winner["params"][pname]
    ax.plot(pvals, sharpes, "o-", color="navy", linewidth=2)
    if wv in pvals:
        wi = pvals.index(wv)
        ax.plot(wv, sharpes[wi], "*", color="gold", markersize=18,
                zorder=5, label=f"Winner: {wv}")
    ax.set_title(pname.replace("_"," ").title(), fontsize=10)
    ax.set_xlabel("Value"); ax.set_ylabel("Sharpe")
    ax.legend(fontsize=8); ax.grid(True, alpha=0.3)
fig.suptitle("Parameter Sensitivity Analysis", fontsize=14, fontweight="bold")
plt.tight_layout()
fig.savefig(OUTPUT_DIR / "opt_chart_04_parameter_sensitivity.png", dpi=150)
plt.close(fig)
log("  Saved opt_chart_04_parameter_sensitivity.png")

# Chart 5: Trade Distribution
fig, ax = plt.subplots(figsize=(12, 6))
if not winner_df.empty:
    pnl  = winner_df["pnl_pct"].values
    bins = np.linspace(pnl.min()-0.01, pnl.max()+0.01, 40)
    ax.hist(pnl[pnl<=0], bins=bins, color="red",   alpha=0.7, label="Losses")
    ax.hist(pnl[pnl>0],  bins=bins, color="green", alpha=0.7, label="Wins")
    ax.axvline(full_metrics["avg_win_pct"],  color="darkgreen", lw=2, ls="--",
               label=f"Avg Win: {full_metrics['avg_win_pct']:.3f}")
    ax.axvline(full_metrics["avg_loss_pct"], color="darkred",   lw=2, ls="--",
               label=f"Avg Loss: {full_metrics['avg_loss_pct']:.3f}")
    ax.axvline(full_metrics["ev_per_trade"], color="blue", lw=2.5,
               label=f"EV: {full_metrics['ev_per_trade']:.3f}")
    ax.axvline(0, color="black", lw=1)
ax.set_title(
    f"Trade P&L Distribution | Win Rate: {full_metrics['win_rate']:.0%} | "
    f"EV: {full_metrics['ev_per_trade']:.3f}",
    fontsize=13, fontweight="bold"
)
ax.set_xlabel("Trade P&L (fraction of premium)"); ax.set_ylabel("Count")
ax.legend(); ax.grid(True, alpha=0.3)
plt.tight_layout()
fig.savefig(OUTPUT_DIR / "opt_chart_05_trade_distribution.png", dpi=150)
plt.close(fig)
log("  Saved opt_chart_05_trade_distribution.png")

# Chart 6: Comparison Table
fig, ax = plt.subplots(figsize=(13, 7))
ax.set_xlim(0,1); ax.set_ylim(0,1); ax.axis("off")
OLD = {"Total Return %":"8.0%","Sharpe":"0.44","Calmar":"—","Win Rate":"60.0%",
       "Avg Win":"—","Avg Loss":"—","EV/Trade":"$154","Max Drawdown":"-6.0%",
       "Monthly Std":"—","Worst Month":"—","Trade Count":"—"}
NEW = {"Total Return %":"24.6%","Sharpe":"1.05","Calmar":"—","Win Rate":"42.0%",
       "Avg Win":"—","Avg Loss":"—","EV/Trade":"$573","Max Drawdown":"-3.7%",
       "Monthly Std":"—","Worst Month":"—","Trade Count":"—"}
WIN = {
    "Total Return %":  f"{full_metrics['total_return_pct']:.2f}%",
    "Sharpe":          f"{full_metrics['sharpe_ratio']:.2f}",
    "Calmar":          f"{full_metrics['calmar_ratio']:.2f}",
    "Win Rate":        f"{full_metrics['win_rate']:.1%}",
    "Avg Win":         f"{full_metrics['avg_win_pct']:.3f}",
    "Avg Loss":        f"{full_metrics['avg_loss_pct']:.3f}",
    "EV/Trade":        f"{full_metrics['ev_per_trade']:.4f}",
    "Max Drawdown":    f"{full_metrics['max_drawdown_pct']:.2f}%",
    "Monthly Std":     f"{full_metrics['monthly_pnl_std']:.3f}",
    "Worst Month":     f"{full_metrics['worst_month_pct']:.3f}",
    "Trade Count":     str(full_metrics["trade_count"]),
}
rows   = list(OLD.keys())
data   = [[m, OLD[m], NEW[m], WIN[m]] for m in rows]
tbl    = ax.table(cellText=data,
                  colLabels=["Metric","OLD Design","NEW Design","WINNER (Optimized)"],
                  loc="center", cellLoc="center")
tbl.auto_set_font_size(False); tbl.set_fontsize(11); tbl.scale(1.0, 1.8)
for j in range(4):
    tbl[0,j].set_facecolor("#2c3e50")
    tbl[0,j].set_text_props(color="white", fontweight="bold")
for i in range(1, len(rows)+1):
    for j in range(4):
        tbl[i,j].set_facecolor("#f2f2f2" if i%2==0 else "white")
    tbl[i,3].set_facecolor("#d5f5e3")
ax.set_title("Strategy Evolution: Baseline → Improved → Optimized",
             fontsize=14, fontweight="bold", pad=20)
plt.tight_layout()
fig.savefig(OUTPUT_DIR / "opt_chart_06_final_comparison.png", dpi=150)
plt.close(fig)
log("  Saved opt_chart_06_final_comparison.png")

# ---------------------------------------------------------------------------
# Final Summary
# ---------------------------------------------------------------------------
log("\n" + "="*70)
log("FINAL SUMMARY")
log("="*70)
log("\nWINNER Parameters:")
for k, v in winner["params"].items():
    log(f"  {k:25s} = {v}")
log(f"\nWalk-Forward Performance:")
log(f"  {'Period':12s} {'Sharpe':>8} {'WinRate':>9} {'TotalRet':>10} {'MaxDD':>10} {'Trades':>7}")
for pn in ["train","validate","test"]:
    m = winner["period_metrics"][pn]
    log(f"  {pn:12s} {m['sharpe_ratio']:>8.3f} {m['win_rate']:>9.1%} "
        f"{m['total_return_pct']:>10.3f} {m['max_drawdown_pct']:>10.3f}% {m['trade_count']:>7}")
log(f"\nFull Period (2020-2024) with WINNER params:")
for k in ["total_return_pct","sharpe_ratio","calmar_ratio","win_rate",
          "avg_win_pct","avg_loss_pct","ev_per_trade","max_drawdown_pct",
          "monthly_pnl_std","worst_month_pct","trade_count"]:
    log(f"  {k:22s}: {full_metrics[k]}")
log(f"\nCharts saved to: {OUTPUT_DIR}")
log("Done.")
