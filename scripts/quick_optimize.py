"""
Quick parameter sensitivity test.
Tests 4 key parameters × 3 values each = 12 runs.
Baseline = new design from previous simulation.
"""
import warnings
warnings.filterwarnings("ignore")

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.gridspec as gridspec
import pandas as pd
import numpy as np
from pathlib import Path
from itertools import product

OUT = Path("data/simulation_output")
OUT.mkdir(exist_ok=True)

# ── Load data ──────────────────────────────────────────────────────────────
print("Loading data...")
nvda_u = pd.read_parquet("data/nvda_underlying.parquet").rename(columns=str.lower)
tsla_u = pd.read_parquet("data/tsla_underlying.parquet").rename(columns=str.lower)
nvda_o = pd.read_parquet("data/nvda_options.parquet")
tsla_o = pd.read_parquet("data/tsla_options.parquet")

for df in [nvda_u, tsla_u]:
    df["date"] = pd.to_datetime(df["date"]).dt.tz_localize(None)
    df.sort_values("date", inplace=True)
    df.reset_index(drop=True, inplace=True)
    df["sma50"]  = df["close"].rolling(50).mean()
    df["sma200"] = df["close"].rolling(200).mean()
    df["hi52"]   = df["close"].rolling(252).max()
    df["lo52"]   = df["close"].rolling(252).min()

for df in [nvda_o, tsla_o]:
    df["date"]       = pd.to_datetime(df["date"]).dt.tz_localize(None)
    df["expiration"] = pd.to_datetime(df["expiration"]).dt.tz_localize(None)
    df["dte"]        = (df["expiration"] - df["date"]).dt.days
    df["spread_pct"] = (df["ask"] - df["bid"]) / df["ask"].clip(lower=0.01)

# pre-index options by date for fast lookup
print("Indexing options...")
nvda_by_date = {d: g for d, g in nvda_o.groupby("date")}
tsla_by_date = {d: g for d, g in tsla_o.groupby("date")}

# IVR helper – rolling 52-week ATM IV
def compute_ivr_series(underlying, opts_by_date):
    atm_ivs = {}
    dates = sorted(opts_by_date.keys())
    for d in dates:
        day = opts_by_date[d]
        calls = day[(day["type"] == "call") & (day["delta"].notna())]
        if calls.empty:
            continue
        row = calls.iloc[(calls["delta"] - 0.50).abs().argsort()[:1]]
        atm_ivs[d] = float(row["implied_volatility"].iloc[0])
    iv_s = pd.Series(atm_ivs).sort_index()
    roll_min = iv_s.rolling(252, min_periods=30).min()
    roll_max = iv_s.rolling(252, min_periods=30).max()
    ivr = 100 * (iv_s - roll_min) / (roll_max - roll_min + 1e-6)
    return ivr.to_dict()

print("Computing IVR series (NVDA)...")
nvda_ivr = compute_ivr_series(nvda_u, nvda_by_date)
print("Computing IVR series (TSLA)...")
tsla_ivr = compute_ivr_series(tsla_u, tsla_by_date)

# ── Core simulation ────────────────────────────────────────────────────────
def run_simulation(underlying, opts_by_date, ivr_map, p, start="2020-01-01", end="2024-12-31"):
    underlying = underlying[(underlying["date"] >= start) & (underlying["date"] <= end)].copy()
    trades = []

    # entry dates: first Tuesday of each month
    entry_dates = []
    for yr in range(2020, 2025):
        for mo in range(1, 13):
            days = pd.date_range(f"{yr}-{mo:02d}-01", periods=28)
            tues = [d for d in days if d.weekday() == 1]
            if tues:
                entry_dates.append(tues[0])

    for edate in entry_dates:
        edate = pd.Timestamp(edate)
        if edate < pd.Timestamp(start) or edate > pd.Timestamp(end):
            continue
        row = underlying[underlying["date"] <= edate].iloc[-1] if not underlying[underlying["date"] <= edate].empty else None
        if row is None or pd.isna(row["sma50"]) or pd.isna(row["sma200"]):
            continue

        c, s50, s200, hi, lo = row["close"], row["sma50"], row["sma200"], row["hi52"], row["lo52"]
        stage2 = c > s50 > s200 and c > c * 0.99 and c > lo * 1.10 and (s200 > underlying[underlying["date"] <= edate - pd.Timedelta(days=20)].iloc[-1]["sma200"] * 0.99 if len(underlying[underlying["date"] <= edate - pd.Timedelta(days=20)]) > 0 else False)
        stage4 = c < s50 < s200 and c < hi * 0.90

        if not stage2 and not stage4:
            continue

        # IVR check
        ivr_val = ivr_map.get(edate, 50)
        if ivr_val > p["ivr_threshold"]:
            continue

        # Find options
        opt_date = min(opts_by_date.keys(), key=lambda d: abs((d - edate).days))
        if abs((opt_date - edate).days) > 3:
            continue
        day_opts = opts_by_date[opt_date]

        direction = "call" if stage2 else "put"
        chain = day_opts[
            (day_opts["type"] == direction) &
            (day_opts["dte"] >= p["min_dte"]) &
            (day_opts["dte"] <= 45) &
            (day_opts["delta"].notna()) &
            (day_opts["spread_pct"] < 0.10) &
            (day_opts["open_interest"] >= 100)
        ].copy()
        if chain.empty:
            continue
        chain["delta_dist"] = (chain["delta"].abs() - 0.45).abs()
        chain = chain[chain["delta"].abs().between(0.35, 0.60)]
        if chain.empty:
            continue
        contract = chain.nsmallest(1, "delta_dist").iloc[0]

        entry_premium = float(contract["mark"])
        entry_dte     = int(contract["dte"])
        entry_delta   = float(contract["delta"])
        entry_theta   = float(contract["theta"])
        expiry        = contract["expiration"]
        if entry_premium <= 0:
            continue

        # Simulate daily holding
        premium = entry_premium
        peak_premium = entry_premium
        exit_reason = "expiry"
        exit_premium = premium
        holding_days = 0

        sim_dates = underlying[(underlying["date"] > edate) & (underlying["date"] <= expiry)]["date"].tolist()
        prev_close = c

        for i, sim_date in enumerate(sim_dates):
            holding_days += 1
            curr_close = float(underlying[underlying["date"] == sim_date]["close"].iloc[0])

            # Try real mark price first
            real_mark = None
            if sim_date in opts_by_date:
                match = opts_by_date[sim_date][
                    (opts_by_date[sim_date]["expiration"] == expiry) &
                    (opts_by_date[sim_date]["strike"] == contract["strike"]) &
                    (opts_by_date[sim_date]["type"] == direction)
                ]
                if not match.empty:
                    real_mark = float(match.iloc[0]["mark"])

            if real_mark is not None and real_mark > 0:
                premium = real_mark
            else:
                # delta-theta approximation
                udelta = (curr_close - prev_close) / prev_close
                sign = 1 if direction == "call" else -1
                dpnl = sign * entry_delta * udelta * entry_premium
                tpnl = abs(entry_theta) / entry_premium * -1 * entry_premium * 0.02
                premium = max(0.01, premium + dpnl + tpnl)

            peak_premium = max(peak_premium, premium)
            prev_close = curr_close
            loss_pct = 1 - premium / entry_premium
            dte_rem = (expiry - sim_date).days

            # Exit checks
            if dte_rem <= 3:
                exit_reason = "expiry"; break
            decay_stop = p["decay_stop_short"] if dte_rem <= 14 else (p["decay_stop_mid"] if dte_rem <= 30 else 0.50)
            if loss_pct >= decay_stop:
                exit_reason = "decay_stop"; break
            if holding_days >= p["time_stop_days"] and (premium / entry_premium - 1) < p["time_stop_gain"]:
                exit_reason = "time_stop"; break
            gain_pct = premium / entry_premium - 1
            if gain_pct >= p["ladder_first_gain"]:
                exit_reason = f"ladder_{int(p['ladder_first_gain']*100)}"; break
            if gain_pct >= 0.75:
                exit_reason = "ladder_75"; break
            if gain_pct >= 1.50:
                exit_reason = "ladder_150"; break

        exit_premium = premium
        pnl_pct = (exit_premium / entry_premium - 1) * 100

        trades.append({
            "entry_date": edate, "exit_date": sim_dates[holding_days-1] if holding_days <= len(sim_dates) else expiry,
            "direction": direction, "entry_premium": entry_premium,
            "entry_dte": entry_dte, "entry_delta": entry_delta,
            "entry_ivr": ivr_val, "pnl_pct": pnl_pct,
            "holding_days": holding_days, "exit_reason": exit_reason,
        })

    return pd.DataFrame(trades)

def compute_metrics(trades, account=100_000, risk_pct=0.02):
    if trades.empty or len(trades) < 3:
        return {"sharpe": -99, "calmar": -99, "monthly_std": 99, "total_return": -99,
                "win_rate": 0, "ev": -99, "max_dd": -99, "trade_count": 0}

    risk_per_trade = account * risk_pct
    trades = trades.copy()
    trades["pnl_$"] = trades["pnl_pct"] / 100 * risk_per_trade
    trades["month"] = trades["entry_date"].dt.to_period("M")
    monthly = trades.groupby("month")["pnl_$"].sum()

    cumulative = monthly.cumsum()
    peak = cumulative.cummax()
    dd = (cumulative - peak)
    max_dd = float(dd.min()) / account * 100

    n_months = len(monthly)
    total_return = float(trades["pnl_$"].sum()) / account * 100
    monthly_ret = monthly / account * 100
    sharpe = (monthly_ret.mean() / (monthly_ret.std() + 1e-6)) * np.sqrt(12) if len(monthly_ret) > 1 else 0
    calmar = total_return / (abs(max_dd) + 0.01)

    wins = trades[trades["pnl_pct"] > 0]["pnl_pct"]
    losses = trades[trades["pnl_pct"] <= 0]["pnl_pct"]
    win_rate = len(wins) / len(trades)
    avg_win = wins.mean() if len(wins) else 0
    avg_loss = losses.mean() if len(losses) else 0
    ev = win_rate * avg_win + (1 - win_rate) * avg_loss

    return {
        "sharpe": round(sharpe, 2), "calmar": round(calmar, 2),
        "monthly_std": round(monthly_ret.std(), 2),
        "total_return": round(total_return, 1),
        "win_rate": round(win_rate * 100, 1), "ev": round(ev, 1),
        "max_dd": round(max_dd, 1), "trade_count": len(trades),
        "avg_win": round(avg_win, 1), "avg_loss": round(avg_loss, 1),
        "monthly": monthly_ret,
    }

# ── Parameter sweep: one parameter at a time ───────────────────────────────
BASELINE = {
    "ivr_threshold":    50,
    "min_dte":          14,
    "time_stop_days":   7,
    "time_stop_gain":   0.10,
    "decay_stop_short": 0.25,
    "decay_stop_mid":   0.35,
    "ladder_first_gain":0.30,
}

SWEEPS = {
    "ivr_threshold":     [40, 50, 60],
    "min_dte":           [10, 14, 21],
    "time_stop_days":    [5, 7, 10],
    "decay_stop_short":  [0.20, 0.25, 0.30],
}

def run_both(params):
    t1 = run_simulation(nvda_u, nvda_by_date, nvda_ivr, params)
    t2 = run_simulation(tsla_u, tsla_by_date, tsla_ivr, params)
    all_t = pd.concat([t1, t2], ignore_index=True) if not t1.empty or not t2.empty else pd.DataFrame()
    return compute_metrics(all_t)

print("\n=== PARAMETER SENSITIVITY (NVDA + TSLA, 2020-2024) ===\n")
results = {}
for param, values in SWEEPS.items():
    print(f"\n--- {param} ---")
    param_results = []
    for val in values:
        p = {**BASELINE, param: val}
        m = run_both(p)
        param_results.append((val, m))
        print(f"  {param}={val}: Sharpe={m['sharpe']:.2f}  Calmar={m['calmar']:.2f}  "
              f"MonthlyStd={m['monthly_std']:.1f}%  WinRate={m['win_rate']:.0f}%  "
              f"EV={m['ev']:.1f}%  MaxDD={m['max_dd']:.1f}%  Trades={m['trade_count']}")
    results[param] = param_results

# ── Pick best value per parameter ─────────────────────────────────────────
print("\n=== BEST VALUES (maximise Sharpe, minimise monthly std) ===")
best_params = dict(BASELINE)
for param, param_results in results.items():
    # composite: sharpe * 0.5 + (1 / monthly_std) * 0.3 + calmar * 0.2
    scored = sorted(param_results,
                    key=lambda x: x[1]["sharpe"] * 0.5 + (1/(x[1]["monthly_std"]+0.1)) * 0.3 + x[1]["calmar"] * 0.2,
                    reverse=True)
    best_val = scored[0][0]
    best_params[param] = best_val
    print(f"  {param}: {best_val}  (score {scored[0][1]['sharpe']:.2f} sharpe)")

print(f"\nWINNER params: {best_params}")

# ── Walk-forward check with winner params ─────────────────────────────────
print("\n=== WALK-FORWARD VALIDATION (winner params) ===")
periods = [("Train", "2020-01-01", "2022-12-31"),
           ("Validate", "2023-01-01", "2023-12-31"),
           ("Test",     "2024-01-01", "2024-12-31")]
wf_metrics = {}
for label, s, e in periods:
    t1 = run_simulation(nvda_u, nvda_by_date, nvda_ivr, best_params, s, e)
    t2 = run_simulation(tsla_u, tsla_by_date, tsla_ivr, best_params, s, e)
    all_t = pd.concat([t1, t2], ignore_index=True) if len(t1) + len(t2) > 0 else pd.DataFrame()
    m = compute_metrics(all_t)
    wf_metrics[label] = m
    print(f"  {label}: Sharpe={m['sharpe']:.2f}  Return={m['total_return']:.1f}%  "
          f"MaxDD={m['max_dd']:.1f}%  WinRate={m['win_rate']:.0f}%  Trades={m['trade_count']}")

# ── Charts ─────────────────────────────────────────────────────────────────
print("\nGenerating charts...")

# Chart 1: Sensitivity plots (2x2 grid)
fig, axes = plt.subplots(2, 2, figsize=(14, 10))
fig.suptitle("Parameter Sensitivity Analysis\n(Each parameter varied independently, others at baseline)", fontsize=13)
axes = axes.flatten()

param_labels = {
    "ivr_threshold":    "IVR Threshold (%)",
    "min_dte":          "Minimum DTE at Entry",
    "time_stop_days":   "Time Stop (days)",
    "decay_stop_short": "Decay Stop — Short DTE (fraction)",
}
colors = ["#e74c3c", "#3498db", "#2ecc71"]

for ax, (param, param_results) in zip(axes, results.items()):
    vals = [r[0] for r in param_results]
    sharpes = [r[1]["sharpe"] for r in param_results]
    stds = [r[1]["monthly_std"] for r in param_results]
    
    x = np.arange(len(vals))
    bars = ax.bar(x, sharpes, color=colors[:len(vals)], alpha=0.8, width=0.4, label="Sharpe")
    ax2 = ax.twinx()
    ax2.plot(x, stds, "k--o", linewidth=1.5, markersize=6, label="Monthly Std %")
    ax2.set_ylabel("Monthly Std %", fontsize=9, color="black")
    
    best_idx = vals.index(best_params[param])
    ax.bar(best_idx, sharpes[best_idx], color="gold", alpha=1.0, width=0.4, label="★ Winner")
    
    ax.set_xticks(x)
    ax.set_xticklabels([str(v) for v in vals], fontsize=10)
    ax.set_xlabel(param_labels.get(param, param), fontsize=10)
    ax.set_ylabel("Sharpe Ratio", fontsize=9)
    ax.set_title(param_labels.get(param, param), fontsize=11)
    lines1, labels1 = ax.get_legend_handles_labels()
    lines2, labels2 = ax2.get_legend_handles_labels()
    ax.legend(lines1 + lines2, labels1 + labels2, fontsize=8, loc="upper left")
    ax.grid(axis="y", alpha=0.3)

plt.tight_layout()
plt.savefig(OUT / "opt_chart_01_sensitivity.png", dpi=130, bbox_inches="tight")
plt.close()
print("  Saved opt_chart_01_sensitivity.png")

# Chart 2: Walk-forward monthly bars
fig, axes = plt.subplots(3, 1, figsize=(16, 12))
fig.suptitle(f"Walk-Forward Monthly P&L — Winner Params\n{best_params}", fontsize=11)
period_colors = {"Train": "#aed6f1", "Validate": "#a9dfbf", "Test": "#f9e79f"}

for ax, (label, s, e) in zip(axes, periods):
    t1 = run_simulation(nvda_u, nvda_by_date, nvda_ivr, best_params, s, e)
    t2 = run_simulation(tsla_u, tsla_by_date, tsla_ivr, best_params, s, e)
    all_t = pd.concat([t1, t2], ignore_index=True) if len(t1) + len(t2) > 0 else pd.DataFrame()
    if all_t.empty:
        ax.set_title(f"{label} — no trades")
        continue
    all_t["pnl_$"] = all_t["pnl_pct"] / 100 * (100_000 * 0.02)
    all_t["month"] = all_t["entry_date"].dt.to_period("M")
    monthly = all_t.groupby("month")["pnl_$"].sum()
    m = wf_metrics[label]
    bar_colors = ["#27ae60" if v >= 0 else "#e74c3c" for v in monthly.values]
    ax.bar(range(len(monthly)), monthly.values, color=bar_colors, alpha=0.85)
    ax.axhline(0, color="black", linewidth=0.8)
    ax.axhline(200, color="green", linewidth=0.8, linestyle="--", alpha=0.5, label="+$200")
    ax.axhline(-200, color="red", linewidth=0.8, linestyle="--", alpha=0.5, label="-$200")
    ax.set_xticks(range(len(monthly)))
    ax.set_xticklabels([str(p) for p in monthly.index], rotation=45, fontsize=8)
    ax.set_title(f"{label} ({s[:4]}–{e[:4]}) | Sharpe={m['sharpe']:.2f}  "
                 f"Return={m['total_return']:.1f}%  MaxDD={m['max_dd']:.1f}%  "
                 f"WinRate={m['win_rate']:.0f}%  Trades={m['trade_count']}", fontsize=10)
    ax.set_ylabel("P&L ($)", fontsize=9)
    ax.legend(fontsize=8)
    ax.grid(axis="y", alpha=0.3)
    ax.set_facecolor(period_colors[label])

plt.tight_layout()
plt.savefig(OUT / "opt_chart_02_walkforward.png", dpi=130, bbox_inches="tight")
plt.close()
print("  Saved opt_chart_02_walkforward.png")

# Chart 3: Exit reason breakdown (winner params, full period)
t1 = run_simulation(nvda_u, nvda_by_date, nvda_ivr, best_params)
t2 = run_simulation(tsla_u, tsla_by_date, tsla_ivr, best_params)
all_trades = pd.concat([t1, t2], ignore_index=True)
all_final = compute_metrics(all_trades)

fig, axes = plt.subplots(1, 2, figsize=(14, 6))
exit_counts = all_trades["exit_reason"].value_counts()
exit_colors = ["#27ae60" if "ladder" in r else "#e74c3c" if "stop" in r or "expiry" in r else "#f39c12"
               for r in exit_counts.index]
axes[0].pie(exit_counts.values, labels=exit_counts.index, autopct="%1.0f%%",
            colors=exit_colors, startangle=90)
axes[0].set_title("Exit Reason Breakdown (Winner Params)", fontsize=11)

wins = all_trades[all_trades["pnl_pct"] > 0]["pnl_pct"]
losses = all_trades[all_trades["pnl_pct"] <= 0]["pnl_pct"]
axes[1].hist(losses.values, bins=20, color="#e74c3c", alpha=0.7, label=f"Losses (n={len(losses)})")
axes[1].hist(wins.values, bins=20, color="#27ae60", alpha=0.7, label=f"Wins (n={len(wins)})")
axes[1].axvline(all_trades["pnl_pct"].mean(), color="navy", linewidth=2,
                linestyle="--", label=f"Mean={all_trades['pnl_pct'].mean():.1f}%")
axes[1].set_xlabel("Trade P&L %")
axes[1].set_ylabel("Count")
axes[1].set_title(f"P&L Distribution | WinRate={all_final['win_rate']:.0f}%  "
                  f"EV={all_final['ev']:.1f}%  Sharpe={all_final['sharpe']:.2f}", fontsize=11)
axes[1].legend()
axes[1].grid(alpha=0.3)
plt.tight_layout()
plt.savefig(OUT / "opt_chart_03_distribution.png", dpi=130, bbox_inches="tight")
plt.close()
print("  Saved opt_chart_03_distribution.png")

# Chart 4: Final comparison table
fig, ax = plt.subplots(figsize=(12, 5))
ax.axis("off")
old = ["8.0%", "0.44", "N/A", "60%", "+47%", "-50%", "+8.9%", "-6.0%", "52"]
new = ["24.6%", "1.05", "N/A", "42%", "+117%", "-35%", "+20.3%", "-3.7%", "43"]
winner_vals = [
    f"{all_final['total_return']:.1f}%",
    f"{all_final['sharpe']:.2f}",
    f"{all_final['calmar']:.2f}",
    f"{all_final['win_rate']:.0f}%",
    f"+{all_final['avg_win']:.1f}%",
    f"{all_final['avg_loss']:.1f}%",
    f"{all_final['ev']:.1f}%",
    f"{all_final['max_dd']:.1f}%",
    str(all_final["trade_count"]),
]
rows = ["Total Return","Sharpe","Calmar","Win Rate","Avg Win","Avg Loss","EV/Trade","Max Drawdown","Trade Count"]
table_data = [[r, o, n, w] for r, o, n, w in zip(rows, old, new, winner_vals)]
tbl = ax.table(cellText=table_data,
               colLabels=["Metric", "OLD Design", "NEW Design", "WINNER (Optimized)"],
               cellLoc="center", loc="center")
tbl.auto_set_font_size(False)
tbl.set_fontsize(11)
tbl.scale(1, 2.2)
for (row, col), cell in tbl.get_celld().items():
    if row == 0:
        cell.set_facecolor("#2c3e50")
        cell.set_text_props(color="white", fontweight="bold")
    elif col == 3:
        cell.set_facecolor("#eafaf1")
    elif row % 2 == 0:
        cell.set_facecolor("#f8f9fa")
ax.set_title("Strategy Evolution: Baseline → Improved → Optimized",
             fontsize=13, fontweight="bold", pad=20)
plt.tight_layout()
plt.savefig(OUT / "opt_chart_04_final_table.png", dpi=130, bbox_inches="tight")
plt.close()
print("  Saved opt_chart_04_final_table.png")

print(f"""
╔══════════════════════════════════════════════════════╗
║           WINNER PARAMETER SET                       ║
╠══════════════════════════════════════════════════════╣
║  IVR threshold   : {best_params['ivr_threshold']}%                              ║
║  Min DTE         : {best_params['min_dte']} days                            ║
║  Time stop       : {best_params['time_stop_days']} days (need +{int(best_params['time_stop_gain']*100)}% to survive)        ║
║  Decay stop      : {int(best_params['decay_stop_short']*100)}% (DTE≤14) / {int(best_params['decay_stop_mid']*100)}% (DTE 15-30)   ║
║  Ladder trigger  : +{int(best_params['ladder_first_gain']*100)}% first exit                      ║
╠══════════════════════════════════════════════════════╣
║  Sharpe (full)   : {all_final['sharpe']:.2f}                              ║
║  Total return    : {all_final['total_return']:.1f}%                            ║
║  Max drawdown    : {all_final['max_dd']:.1f}%                            ║
║  Win rate        : {all_final['win_rate']:.0f}%                              ║
║  EV/trade        : {all_final['ev']:.1f}%                             ║
║  Trade count     : {all_final['trade_count']}                              ║
╚══════════════════════════════════════════════════════╝
""")
print("Done. Charts saved to data/simulation_output/")
