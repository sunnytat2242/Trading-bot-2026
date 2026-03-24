"""
Trading Bot Design Comparison Simulation
Compares OLD design vs NEW design across NVDA + TSLA (2020-2024)
"""

import matplotlib
matplotlib.use('Agg')

import pandas as pd
import numpy as np
import matplotlib.pyplot as plt
import matplotlib.gridspec as gridspec
from matplotlib.patches import Patch
import warnings
warnings.filterwarnings('ignore')

# ─── CONFIG ───────────────────────────────────────────────────────────────────
OUTPUT_DIR = "/Users/sirichaparala/Desktop/Trading-bot-2026/data/simulation_output/"
NVDA_UND   = "/Users/sirichaparala/Desktop/Trading-bot-2026/data/nvda_underlying.parquet"
NVDA_OPT   = "/Users/sirichaparala/Desktop/Trading-bot-2026/data/nvda_options.parquet"
TSLA_UND   = "/Users/sirichaparala/Desktop/Trading-bot-2026/data/tsla_underlying.parquet"
TSLA_OPT   = "/Users/sirichaparala/Desktop/Trading-bot-2026/data/tsla_options.parquet"

STARTING_CAPITAL = 100_000
RISK_PER_TRADE   = 2_000   # 2% of $100k

START_DATE = pd.Timestamp("2020-01-01")
END_DATE   = pd.Timestamp("2024-12-31")

np.random.seed(42)

# ─── HELPERS ──────────────────────────────────────────────────────────────────

def load_underlying(path):
    df = pd.read_parquet(path)
    df['date'] = pd.to_datetime(df['date'])
    df = df[(df['date'] >= START_DATE) & (df['date'] <= END_DATE)].copy()
    df = df.sort_values('date').reset_index(drop=True)
    return df


def load_options(path):
    print(f"  Loading options from {path.split('/')[-1]} ...")
    df = pd.read_parquet(path, columns=[
        'contract_id','symbol','expiration','strike','type',
        'mark','bid','ask','date','implied_volatility','delta','theta','in_the_money'
    ])
    df['date']       = pd.to_datetime(df['date'])
    df['expiration'] = pd.to_datetime(df['expiration'])
    df = df[(df['date'] >= START_DATE) & (df['date'] <= END_DATE)].copy()
    df['delta'] = pd.to_numeric(df['delta'], errors='coerce')
    df['theta'] = pd.to_numeric(df['theta'], errors='coerce')
    df['implied_volatility'] = pd.to_numeric(df['implied_volatility'], errors='coerce')
    df['mark']  = pd.to_numeric(df['mark'],  errors='coerce')
    df['bid']   = pd.to_numeric(df['bid'],   errors='coerce')
    df['ask']   = pd.to_numeric(df['ask'],   errors='coerce')
    df = df.dropna(subset=['delta','mark'])
    df = df[df['mark'] > 0]
    print(f"    -> {len(df):,} option rows after filtering")
    return df


def compute_technicals(df):
    """Add SMA50, SMA200, 52wk high/low to underlying df."""
    df = df.copy()
    df['sma50']   = df['close'].rolling(50,  min_periods=10).mean()
    df['sma200']  = df['close'].rolling(200, min_periods=50).mean()
    df['hi52']    = df['close'].rolling(252, min_periods=100).max()
    df['lo52']    = df['close'].rolling(252, min_periods=100).min()
    # SMA200 slope proxy: close today vs 20 days ago
    df['close_20d_ago'] = df['close'].shift(20)
    return df


def compute_ivr(opt_df, trade_date, symbol):
    """Compute IVR for ATM call IV on trade_date, using a 252-day lookback."""
    cutoff_start = trade_date - pd.Timedelta(days=365)
    hist = opt_df[
        (opt_df['date'] >= cutoff_start) &
        (opt_df['date'] <= trade_date) &
        (opt_df['type'] == 'call')
    ].copy()
    if hist.empty:
        return np.nan

    # For each day, get IV of contract with delta closest to 0.50
    def atm_iv(g):
        g = g.dropna(subset=['delta','implied_volatility'])
        if g.empty:
            return np.nan
        idx = (g['delta'] - 0.50).abs().idxmin()
        return g.loc[idx, 'implied_volatility']

    daily_iv = hist.groupby('date').apply(atm_iv).dropna()
    if len(daily_iv) < 10:
        return np.nan

    current = daily_iv[daily_iv.index == trade_date]
    if current.empty:
        return np.nan

    iv_now = current.iloc[0]
    iv_min = daily_iv.min()
    iv_max = daily_iv.max()
    if iv_max == iv_min:
        return 50.0
    ivr = (iv_now - iv_min) / (iv_max - iv_min) * 100
    return float(ivr)


def first_tuesdays(start, end):
    """Return list of first Tuesdays of each month in [start, end]."""
    dates = []
    cur = start.replace(day=1)
    while cur <= end:
        # Find first Tuesday (weekday==1)
        d = cur
        while d.weekday() != 1:
            d += pd.Timedelta(days=1)
        if start <= d <= end:
            dates.append(d)
        # Move to next month
        if cur.month == 12:
            cur = cur.replace(year=cur.year+1, month=1)
        else:
            cur = cur.replace(month=cur.month+1)
    return dates


def simulate_trade(entry_date, entry_contract, und_df, opt_df, design):
    """
    Simulate a single trade from entry_date.
    Returns a dict with trade metrics, or None if trade can't be simulated.
    design: 'old' or 'new'
    """
    direction   = entry_contract['direction']
    entry_prem  = float(entry_contract['mark'])
    entry_delta = float(entry_contract['delta'])
    entry_theta = float(entry_contract['theta'])   # per-day theta (fraction of premium)
    entry_dte   = int(entry_contract['dte'])
    entry_ivr   = float(entry_contract['ivr'])
    expiration  = entry_contract['expiration']
    contract_id = entry_contract['contract_id']

    # Max hold: 45 days or expiry-5
    max_exit = min(
        entry_date + pd.Timedelta(days=45),
        expiration - pd.Timedelta(days=5)
    )

    # Get underlying prices from entry forward
    und_slice = und_df[und_df['date'] > entry_date].copy()
    und_entry_price = und_df.loc[und_df['date'] == entry_date, 'close']
    if und_entry_price.empty:
        return None
    und_entry_price = float(und_entry_price.iloc[0])

    # Try to get actual mark prices for this contract going forward
    opt_forward = opt_df[
        (opt_df['contract_id'] == contract_id) &
        (opt_df['date'] > entry_date) &
        (opt_df['date'] <= max_exit)
    ].sort_values('date')

    # Profit ladder state for NEW design
    ladder_sold = 0.0  # fraction already sold
    ladder_pnl  = 0.0  # locked-in ladder P&L (as fraction of initial)
    exit_reason = None
    exit_prem   = None
    exit_date   = None

    current_prem = entry_prem
    prev_und_price = und_entry_price

    # Iterate day-by-day
    sim_dates = und_slice[und_slice['date'] <= max_exit]['date'].tolist()
    if not sim_dates:
        return None

    for i, day in enumerate(sim_dates):
        holding_days = (day - entry_date).days

        # Get underlying price for this day
        row_und = und_df[und_df['date'] == day]
        if row_und.empty:
            continue
        und_price = float(row_und['close'].iloc[0])

        # Try to get actual mark from options data
        opt_row = opt_forward[opt_forward['date'] == day]
        if not opt_row.empty and not pd.isna(opt_row['mark'].iloc[0]) and opt_row['mark'].iloc[0] > 0:
            current_prem = float(opt_row['mark'].iloc[0])
        else:
            # Black-Scholes approximation
            und_chg = und_price - prev_und_price
            delta_sign = 1 if direction == 'call' else -1
            delta_pnl = delta_sign * entry_delta * (und_chg / und_entry_price) * entry_prem
            # theta decay (entry_theta is negative for long options, use abs)
            theta_pnl = -abs(entry_theta) * entry_prem * 0.02  # daily fraction
            current_prem = max(0.0, current_prem + delta_pnl + theta_pnl)

        prev_und_price = und_price
        pnl_pct = (current_prem / entry_prem) - 1.0

        # ── OLD DESIGN EXIT LOGIC ──
        if design == 'old':
            # Profit target: +15%
            if pnl_pct >= 0.15:
                exit_reason = 'strategy_c_15pct'
                exit_prem   = current_prem
                exit_date   = day
                break
            # Decay stop: -40%
            if pnl_pct <= -0.40:
                exit_reason = 'decay_stop'
                exit_prem   = current_prem
                exit_date   = day
                break
            # Max hold
            if day >= max_exit or i == len(sim_dates)-1:
                exit_reason = 'expiry_exit'
                exit_prem   = current_prem
                exit_date   = day
                break

        # ── NEW DESIGN EXIT LOGIC ──
        else:
            dte_remaining = (expiration - day).days

            # DTE-tiered decay stop
            if dte_remaining <= 14:
                decay_thresh = -0.25
            elif dte_remaining <= 30:
                decay_thresh = -0.35
            else:
                decay_thresh = -0.45

            if pnl_pct <= decay_thresh:
                exit_reason = 'decay_stop'
                exit_prem   = current_prem
                exit_date   = day
                break

            # Time stop: if NOT up 10% after 7 calendar days
            if holding_days >= 7 and ladder_sold == 0.0 and pnl_pct < 0.10:
                exit_reason = 'time_stop'
                exit_prem   = current_prem
                exit_date   = day
                break

            # Profit ladder
            if pnl_pct >= 1.00 and ladder_sold < 1.0:
                # Exit remaining 50%
                remaining = 1.0 - ladder_sold
                ladder_pnl += remaining * pnl_pct
                ladder_sold = 1.0
                exit_reason = 'ladder_100pct'
                exit_prem   = current_prem
                exit_date   = day
                break
            elif pnl_pct >= 0.60 and ladder_sold < 0.50:
                # Exit another 25%
                fraction = 0.25
                ladder_pnl += fraction * pnl_pct
                ladder_sold += fraction
            elif pnl_pct >= 0.30 and ladder_sold < 0.25:
                # Exit first 25%
                fraction = 0.25
                ladder_pnl += fraction * pnl_pct
                ladder_sold += fraction

            # Max hold
            if day >= max_exit or i == len(sim_dates)-1:
                exit_reason = 'expiry_exit'
                exit_prem   = current_prem
                exit_date   = day
                break

    if exit_date is None:
        return None

    # Compute final P&L
    if design == 'new' and ladder_sold > 0 and exit_reason != 'ladder_100pct':
        # Partial exits locked in + remaining portion at exit
        remaining = 1.0 - ladder_sold
        final_pnl_pct = ladder_pnl + remaining * ((exit_prem / entry_prem) - 1.0)
    else:
        final_pnl_pct = (exit_prem / entry_prem) - 1.0

    holding_days = (exit_date - entry_date).days

    return {
        'entry_date':    entry_date,
        'exit_date':     exit_date,
        'ticker':        entry_contract['symbol'],
        'direction':     direction,
        'entry_premium': entry_prem,
        'exit_premium':  exit_prem,
        'entry_dte':     entry_dte,
        'entry_delta':   entry_delta,
        'entry_ivr':     entry_ivr,
        'pnl_pct':       final_pnl_pct,
        'holding_days':  holding_days,
        'exit_reason':   exit_reason,
        'was_ivr_filtered': entry_ivr > 50 if not np.isnan(entry_ivr) else False,
    }


# ─── MAIN SIMULATION ──────────────────────────────────────────────────────────

def run_simulation():
    print("=" * 65)
    print("TRADING BOT DESIGN COMPARISON SIMULATION (2020-2024)")
    print("=" * 65)

    all_old_trades = []
    all_new_trades = []
    all_raw_entries = []  # for IVR / DTE analysis (unfiltered)

    for ticker, und_path, opt_path in [
        ('NVDA', NVDA_UND, NVDA_OPT),
        ('TSLA', TSLA_UND, TSLA_OPT),
    ]:
        print(f"\nProcessing {ticker}...")

        # Load data
        und_df = load_underlying(und_path)
        und_df = compute_technicals(und_df)
        opt_df = load_options(opt_path)

        # Pre-build date -> options lookup for speed
        print("  Building options date index...")
        opt_by_date = {d: grp for d, grp in opt_df.groupby('date')}

        entry_dates = first_tuesdays(START_DATE, END_DATE)
        print(f"  Entry dates to check: {len(entry_dates)}")

        entries_found = 0
        for entry_date in entry_dates:
            # Check if this date exists in underlying
            row = und_df[und_df['date'] == entry_date]
            if row.empty:
                # Try next trading day
                candidates = und_df[und_df['date'] > entry_date]
                if candidates.empty:
                    continue
                entry_date = candidates['date'].iloc[0]
                row = und_df[und_df['date'] == entry_date]
                if row.empty:
                    continue

            row = row.iloc[0]

            # Need valid technicals
            if pd.isna(row['sma50']) or pd.isna(row['sma200']) or pd.isna(row['hi52']) or pd.isna(row['lo52']):
                continue
            if pd.isna(row['close_20d_ago']):
                continue

            close  = row['close']
            sma50  = row['sma50']
            sma200 = row['sma200']
            hi52   = row['hi52']
            lo52   = row['lo52']

            # Stage 2 (call entry)
            stage2 = (
                close > sma50 > sma200 and
                row['close_20d_ago'] > 0 and
                close > row['close_20d_ago'] * 1.02 and
                close >= hi52 * 0.75
            )
            # Stage 4 (put entry)
            stage4 = (
                close < sma50 < sma200 and
                row['close_20d_ago'] > 0 and
                close < row['close_20d_ago'] * 0.98 and
                close <= lo52 * 1.25
            )

            if not stage2 and not stage4:
                continue

            direction = 'call' if stage2 else 'put'

            # Get options for this date
            if entry_date not in opt_by_date:
                continue
            opts = opt_by_date[entry_date]

            # Filter by direction
            opts = opts[opts['type'] == direction].copy()
            if opts.empty:
                continue

            # Compute DTE
            opts['dte'] = (opts['expiration'] - entry_date).dt.days

            # Compute IVR (using a fast approximation with pre-built data)
            ivr = compute_ivr(opt_df, entry_date, ticker)
            if np.isnan(ivr):
                ivr = 50.0  # neutral fallback

            opts['ivr'] = ivr

            # Spread filter
            opts = opts[opts['ask'] > 0].copy()
            opts['spread_pct'] = (opts['ask'] - opts['bid']) / opts['ask']
            opts = opts[opts['spread_pct'] <= 0.10]
            if opts.empty:
                continue

            # Target delta
            target_delta = 0.45 if direction == 'call' else -0.45
            delta_col = 'delta'

            # OLD design entry
            old_opts = opts[(opts['dte'] >= 5) & (opts['dte'] <= 45)].copy()
            old_opts = old_opts[(old_opts[delta_col].abs() >= 0.25) & (old_opts[delta_col].abs() <= 0.70)]
            if not old_opts.empty:
                old_opts['delta_dist'] = (old_opts[delta_col] - target_delta).abs()
                best_old = old_opts.nsmallest(1, 'delta_dist').iloc[0]

                entry_contract = {
                    'symbol':     ticker,
                    'direction':  direction,
                    'mark':       best_old['mark'],
                    'delta':      best_old['delta'],
                    'theta':      best_old['theta'] if not pd.isna(best_old['theta']) else -0.01,
                    'dte':        int(best_old['dte']),
                    'ivr':        ivr,
                    'expiration': best_old['expiration'],
                    'contract_id': best_old['contract_id'],
                }

                # Store raw entry for IVR/DTE analysis
                all_raw_entries.append({**entry_contract, 'entry_date': entry_date})

                # OLD design always trades (no IVR filter)
                trade = simulate_trade(entry_date, entry_contract, und_df, opt_df, 'old')
                if trade:
                    all_old_trades.append(trade)

                # NEW design: skip if IVR > 50
                new_opts = opts[(opts['dte'] >= 14) & (opts['dte'] <= 45)].copy()
                new_opts = new_opts[(new_opts[delta_col].abs() >= 0.35) & (new_opts[delta_col].abs() <= 0.60)]
                if not new_opts.empty:
                    new_opts['delta_dist'] = (new_opts[delta_col] - target_delta).abs()
                    best_new = new_opts.nsmallest(1, 'delta_dist').iloc[0]

                    entry_contract_new = {
                        'symbol':     ticker,
                        'direction':  direction,
                        'mark':       best_new['mark'],
                        'delta':      best_new['delta'],
                        'theta':      best_new['theta'] if not pd.isna(best_new['theta']) else -0.01,
                        'dte':        int(best_new['dte']),
                        'ivr':        ivr,
                        'expiration': best_new['expiration'],
                        'contract_id': best_new['contract_id'],
                    }

                    if ivr <= 50:
                        trade_new = simulate_trade(entry_date, entry_contract_new, und_df, opt_df, 'new')
                        if trade_new:
                            all_new_trades.append(trade_new)

                entries_found += 1

        print(f"  {ticker}: {entries_found} valid entry dates found")
        print(f"  OLD trades executed: {len(all_old_trades)}")
        print(f"  NEW trades executed: {len(all_new_trades)}")

    print(f"\nTotal OLD trades: {len(all_old_trades)}")
    print(f"Total NEW trades: {len(all_new_trades)}")

    if not all_old_trades or not all_new_trades:
        print("ERROR: No trades simulated. Check data availability.")
        return None, None, None

    old_df = pd.DataFrame(all_old_trades)
    new_df = pd.DataFrame(all_new_trades)
    raw_df = pd.DataFrame(all_raw_entries) if all_raw_entries else pd.DataFrame()

    return old_df, new_df, raw_df


# ─── P&L EQUITY CURVE ─────────────────────────────────────────────────────────

def build_equity_curve(trades_df, start_cap=100_000, risk=2_000):
    """Build daily equity curve from trades."""
    if trades_df.empty:
        return pd.Series([start_cap])

    trades_df = trades_df.sort_values('entry_date').copy()
    trades_df['dollar_pnl'] = trades_df['pnl_pct'] * risk

    # Create a date range
    all_dates = pd.date_range(
        trades_df['entry_date'].min(),
        trades_df['exit_date'].max(),
        freq='B'
    )

    equity = pd.Series(index=all_dates, dtype=float)
    equity.iloc[0] = start_cap

    # Accumulate P&L at exit dates
    exit_pnl = trades_df.groupby('exit_date')['dollar_pnl'].sum()

    capital = start_cap
    cap_series = {}
    for d in all_dates:
        if d in exit_pnl.index:
            capital += exit_pnl[d]
        cap_series[d] = capital

    return pd.Series(cap_series)


def compute_drawdown(equity_series):
    """Compute drawdown series (%) from equity curve."""
    peak = equity_series.cummax()
    dd   = (equity_series - peak) / peak * 100
    return dd


def compute_sharpe(trades_df, risk=2_000):
    if trades_df.empty or len(trades_df) < 2:
        return 0.0
    returns = trades_df['pnl_pct'] * risk
    if returns.std() == 0:
        return 0.0
    # annualize assuming ~12 trades per year
    n_trades = len(trades_df)
    years = max((trades_df['exit_date'].max() - trades_df['entry_date'].min()).days / 365, 0.5)
    trades_per_year = n_trades / years
    sharpe = (returns.mean() / returns.std()) * np.sqrt(trades_per_year)
    return float(sharpe)


# ─── CHARTING ─────────────────────────────────────────────────────────────────

COLORS = {
    'old': '#e74c3c',   # red
    'new': '#27ae60',   # green
    'neutral': '#3498db',
    'orange': '#e67e22',
    'purple': '#9b59b6',
    'grey': '#95a5a6',
}


def chart_01_cumulative_pnl(old_df, new_df):
    print("  Generating chart_01_cumulative_pnl.png ...")
    old_eq = build_equity_curve(old_df)
    new_eq = build_equity_curve(new_df)

    fig, ax = plt.subplots(figsize=(14, 6))
    ax.plot(old_eq.index, old_eq.values, color=COLORS['old'], linewidth=2.0, label='OLD Design')
    ax.plot(new_eq.index, new_eq.values, color=COLORS['new'], linewidth=2.0, label='NEW Design')
    ax.axhline(100_000, color='grey', linestyle='--', linewidth=0.8, alpha=0.7, label='Starting Capital')
    ax.fill_between(old_eq.index, 100_000, old_eq.values, alpha=0.08, color=COLORS['old'])
    ax.fill_between(new_eq.index, 100_000, new_eq.values, alpha=0.08, color=COLORS['new'])

    old_final = old_eq.iloc[-1]
    new_final = new_eq.iloc[-1]
    ax.annotate(f"${old_final:,.0f}", xy=(old_eq.index[-1], old_final),
                xytext=(10, 0), textcoords='offset points', color=COLORS['old'], fontweight='bold')
    ax.annotate(f"${new_final:,.0f}", xy=(new_eq.index[-1], new_final),
                xytext=(10, 0), textcoords='offset points', color=COLORS['new'], fontweight='bold')

    ax.set_title("Cumulative P&L: Old Design vs New Design", fontsize=15, fontweight='bold')
    ax.set_xlabel("Date")
    ax.set_ylabel("Portfolio Value ($)")
    ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda x, _: f'${x:,.0f}'))
    ax.legend(fontsize=12)
    ax.grid(True, alpha=0.3)
    fig.tight_layout()
    fig.savefig(f"{OUTPUT_DIR}chart_01_cumulative_pnl.png", dpi=150)
    plt.close(fig)


def chart_02_win_rate_comparison(old_df, new_df):
    print("  Generating chart_02_win_rate_comparison.png ...")

    def stats(df):
        wins  = df[df['pnl_pct'] > 0]
        losses= df[df['pnl_pct'] <= 0]
        wr    = len(wins) / len(df) * 100
        avg_w = wins['pnl_pct'].mean() * 100 if len(wins) > 0 else 0
        avg_l = losses['pnl_pct'].mean() * 100 if len(losses) > 0 else 0
        ev    = df['pnl_pct'].mean() * RISK_PER_TRADE
        return wr, avg_w, avg_l, ev

    old_wr, old_aw, old_al, old_ev = stats(old_df)
    new_wr, new_aw, new_al, new_ev = stats(new_df)

    metrics = ['Win Rate (%)', 'Avg Win (%)', 'Avg Loss (%)', 'EV per Trade ($)']
    old_vals = [old_wr, old_aw, abs(old_al), old_ev]
    new_vals = [new_wr, new_aw, abs(new_al), new_ev]

    x = np.arange(len(metrics))
    width = 0.35

    fig, ax = plt.subplots(figsize=(12, 6))
    bars_old = ax.bar(x - width/2, old_vals, width, label='OLD Design', color=COLORS['old'], alpha=0.85)
    bars_new = ax.bar(x + width/2, new_vals, width, label='NEW Design', color=COLORS['new'], alpha=0.85)

    def autolabel(bars, vals):
        for bar, v in zip(bars, vals):
            ax.annotate(f'{v:.1f}',
                        xy=(bar.get_x() + bar.get_width()/2, bar.get_height()),
                        xytext=(0, 4), textcoords='offset points',
                        ha='center', fontsize=10, fontweight='bold')

    autolabel(bars_old, old_vals)
    autolabel(bars_new, new_vals)

    ax.set_xticks(x)
    ax.set_xticklabels(metrics, fontsize=11)
    ax.set_title("Trade Statistics: Old vs New Design", fontsize=15, fontweight='bold')
    ax.legend(fontsize=12)
    ax.grid(True, axis='y', alpha=0.3)
    fig.tight_layout()
    fig.savefig(f"{OUTPUT_DIR}chart_02_win_rate_comparison.png", dpi=150)
    plt.close(fig)

    print(f"    OLD: WR={old_wr:.1f}%, AvgW={old_aw:.1f}%, AvgL={old_al:.1f}%, EV=${old_ev:.0f}")
    print(f"    NEW: WR={new_wr:.1f}%, AvgW={new_aw:.1f}%, AvgL={new_al:.1f}%, EV=${new_ev:.0f}")


def chart_03_exit_reason_breakdown(old_df, new_df):
    print("  Generating chart_03_exit_reason_breakdown.png ...")
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(14, 6))

    def pie_data(df):
        counts = df['exit_reason'].value_counts()
        return counts

    color_map = {
        'strategy_c_15pct': '#27ae60',
        'profit_ladder':     '#2980b9',
        'ladder_100pct':     '#2980b9',
        'time_stop':         '#e67e22',
        'decay_stop':        '#e74c3c',
        'expiry_exit':       '#95a5a6',
    }

    for ax, df, title in [(ax1, old_df, 'OLD Design'), (ax2, new_df, 'NEW Design')]:
        counts = pie_data(df)
        colors = [color_map.get(r, '#bdc3c7') for r in counts.index]
        wedges, texts, autotexts = ax.pie(
            counts.values,
            labels=counts.index,
            autopct='%1.1f%%',
            colors=colors,
            startangle=140,
            pctdistance=0.8,
        )
        for t in autotexts:
            t.set_fontsize(9)
        ax.set_title(title, fontsize=13, fontweight='bold')

    fig.suptitle("How Trades Exit: Old vs New", fontsize=15, fontweight='bold')
    fig.tight_layout()
    fig.savefig(f"{OUTPUT_DIR}chart_03_exit_reason_breakdown.png", dpi=150)
    plt.close(fig)


def chart_04_ivr_impact(old_df, new_df):
    print("  Generating chart_04_ivr_impact.png ...")
    # Show ALL trades (from old_df which has no IVR filter)
    df = old_df.dropna(subset=['entry_ivr']).copy()
    if df.empty:
        print("    Skipping: no IVR data")
        return

    df['pnl_pct_pct'] = df['pnl_pct'] * 100
    colors = [COLORS['new'] if p > 0 else COLORS['old'] for p in df['pnl_pct_pct']]

    fig, ax = plt.subplots(figsize=(12, 6))
    ax.scatter(df['entry_ivr'], df['pnl_pct_pct'], c=colors, alpha=0.65, s=60, edgecolors='white', linewidth=0.5)
    ax.axvline(50, color='navy', linestyle='--', linewidth=1.5, label='IVR=50 (NEW design filter)')
    ax.axhline(0,  color='black', linestyle='-', linewidth=0.8, alpha=0.5)

    # Average lines
    low_ivr  = df[df['entry_ivr'] <= 50]['pnl_pct_pct'].mean()
    high_ivr = df[df['entry_ivr'] > 50]['pnl_pct_pct'].mean()
    ax.axhline(low_ivr,  xmax=0.5, color=COLORS['new'], linestyle=':', linewidth=2,
               label=f'Avg P&L (IVR≤50): {low_ivr:.1f}%')
    ax.axhline(high_ivr, xmin=0.5, color=COLORS['old'], linestyle=':', linewidth=2,
               label=f'Avg P&L (IVR>50): {high_ivr:.1f}%')

    n_filtered = (df['entry_ivr'] > 50).sum()
    ax.annotate(f'NEW design\nfilters these\n({n_filtered} trades)',
                xy=(75, df['pnl_pct_pct'].min() * 0.7),
                fontsize=10, color='navy', ha='center',
                bbox=dict(boxstyle='round,pad=0.3', facecolor='lightyellow', alpha=0.8))

    ax.set_xlabel("IVR at Entry (0-100)", fontsize=12)
    ax.set_ylabel("Trade P&L (%)", fontsize=12)
    ax.set_title("IVR at Entry vs Trade Outcome (all trades, unfiltered)", fontsize=14, fontweight='bold')
    ax.legend(fontsize=10)
    ax.grid(True, alpha=0.3)
    fig.tight_layout()
    fig.savefig(f"{OUTPUT_DIR}chart_04_ivr_impact.png", dpi=150)
    plt.close(fig)


def chart_05_dte_impact(old_df, new_df):
    print("  Generating chart_05_dte_impact.png ...")
    df = old_df.copy()
    df['pnl_pct_pct'] = df['pnl_pct'] * 100

    reason_colors = {
        'strategy_c_15pct': '#27ae60',
        'decay_stop':        '#e74c3c',
        'expiry_exit':       '#95a5a6',
        'time_stop':         '#e67e22',
        'ladder_100pct':     '#2980b9',
        'profit_ladder':     '#2980b9',
    }

    fig, ax = plt.subplots(figsize=(12, 6))
    for reason, grp in df.groupby('exit_reason'):
        c = reason_colors.get(reason, '#bdc3c7')
        ax.scatter(grp['entry_dte'], grp['pnl_pct_pct'], c=c, alpha=0.7, s=60,
                   label=reason, edgecolors='white', linewidth=0.5)

    ax.axvline(14, color='navy', linestyle='--', linewidth=1.5, label='DTE=14 (NEW minimum)')
    ax.axhline(0,  color='black', linestyle='-', linewidth=0.8, alpha=0.5)

    ax.set_xlabel("DTE at Entry", fontsize=12)
    ax.set_ylabel("Trade P&L (%)", fontsize=12)
    ax.set_title("DTE at Entry vs Trade Outcome", fontsize=14, fontweight='bold')
    ax.legend(fontsize=9, loc='upper right')
    ax.grid(True, alpha=0.3)
    fig.tight_layout()
    fig.savefig(f"{OUTPUT_DIR}chart_05_dte_impact.png", dpi=150)
    plt.close(fig)


def chart_06_time_stop_impact(new_df):
    print("  Generating chart_06_time_stop_impact.png ...")
    df = new_df.copy()
    df['pnl_pct_pct'] = df['pnl_pct'] * 100

    time_stopped = df[df['exit_reason'] == 'time_stop']
    ran_longer   = df[df['exit_reason'] != 'time_stop']

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(14, 6))

    # Left: scatter of holding days vs P&L, colored by time stop
    ax1.scatter(ran_longer['holding_days'],   ran_longer['pnl_pct_pct'],
                c=COLORS['new'], alpha=0.7, s=60, label='Ran Longer', edgecolors='white')
    ax1.scatter(time_stopped['holding_days'], time_stopped['pnl_pct_pct'],
                c=COLORS['old'], alpha=0.85, s=80, marker='X', label='Time Stopped (day 7)', edgecolors='white')
    ax1.axvline(7, color='navy', linestyle='--', linewidth=1.5, label='Day 7 threshold')
    ax1.axhline(0, color='black', linewidth=0.8, alpha=0.5)
    ax1.set_xlabel("Days Held", fontsize=12)
    ax1.set_ylabel("Final P&L (%)", fontsize=12)
    ax1.set_title("Holding Period vs Final P&L", fontsize=13, fontweight='bold')
    ax1.legend(fontsize=10)
    ax1.grid(True, alpha=0.3)

    # Right: distribution histogram
    ax2.hist(ran_longer['pnl_pct_pct'],   bins=15, color=COLORS['new'], alpha=0.7,
             label=f'Ran Longer (n={len(ran_longer)})', density=True)
    ax2.hist(time_stopped['pnl_pct_pct'], bins=10, color=COLORS['old'], alpha=0.7,
             label=f'Time Stopped (n={len(time_stopped)})', density=True)
    ax2.axvline(0, color='black', linewidth=1.0)
    ax2.set_xlabel("P&L (%)", fontsize=12)
    ax2.set_ylabel("Density", fontsize=12)
    ax2.set_title("P&L Distribution: Time-Stopped vs Ran", fontsize=13, fontweight='bold')
    ax2.legend(fontsize=10)
    ax2.grid(True, alpha=0.3)

    avg_ts  = time_stopped['pnl_pct_pct'].mean() if len(time_stopped) > 0 else 0
    avg_ran = ran_longer['pnl_pct_pct'].mean()   if len(ran_longer) > 0 else 0
    fig.suptitle(
        f"Time Stop Effectiveness  |  Avg P&L if time-stopped: {avg_ts:.1f}%  |  Avg P&L if ran: {avg_ran:.1f}%",
        fontsize=12
    )
    fig.tight_layout()
    fig.savefig(f"{OUTPUT_DIR}chart_06_time_stop_impact.png", dpi=150)
    plt.close(fig)


def chart_07_monthly_pnl(old_df, new_df):
    print("  Generating chart_07_monthly_pnl.png ...")

    def monthly_pnl(df):
        df2 = df.copy()
        df2['dollar_pnl'] = df2['pnl_pct'] * RISK_PER_TRADE
        df2['month'] = df2['exit_date'].dt.to_period('M')
        return df2.groupby('month')['dollar_pnl'].sum()

    old_m = monthly_pnl(old_df)
    new_m = monthly_pnl(new_df)

    all_months = sorted(set(old_m.index) | set(new_m.index))
    old_vals = [old_m.get(m, 0) for m in all_months]
    new_vals = [new_m.get(m, 0) for m in all_months]

    x = np.arange(len(all_months))
    width = 0.40

    fig, ax = plt.subplots(figsize=(18, 6))
    ax.bar(x - width/2, old_vals, width, label='OLD Design',
           color=[COLORS['old'] if v >= 0 else '#c0392b' for v in old_vals], alpha=0.85)
    ax.bar(x + width/2, new_vals, width, label='NEW Design',
           color=[COLORS['new'] if v >= 0 else '#1e8449' for v in new_vals], alpha=0.85)

    ax.axhline(0, color='black', linewidth=0.8)
    step = max(1, len(all_months) // 24)
    ax.set_xticks(x[::step])
    ax.set_xticklabels([str(m) for m in all_months[::step]], rotation=45, ha='right', fontsize=8)
    ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: f'${v:,.0f}'))
    ax.set_title("Monthly P&L Comparison", fontsize=14, fontweight='bold')
    ax.set_xlabel("Month")
    ax.set_ylabel("Monthly P&L ($)")
    ax.legend(fontsize=11)
    ax.grid(True, axis='y', alpha=0.3)
    fig.tight_layout()
    fig.savefig(f"{OUTPUT_DIR}chart_07_monthly_pnl.png", dpi=150)
    plt.close(fig)


def chart_08_drawdown(old_df, new_df):
    print("  Generating chart_08_drawdown.png ...")
    old_eq = build_equity_curve(old_df)
    new_eq = build_equity_curve(new_df)
    old_dd = compute_drawdown(old_eq)
    new_dd = compute_drawdown(new_eq)

    fig, ax = plt.subplots(figsize=(14, 6))
    ax.fill_between(old_dd.index, old_dd.values, 0, alpha=0.25, color=COLORS['old'])
    ax.fill_between(new_dd.index, new_dd.values, 0, alpha=0.25, color=COLORS['new'])
    ax.plot(old_dd.index, old_dd.values, color=COLORS['old'], linewidth=1.8, label='OLD Design')
    ax.plot(new_dd.index, new_dd.values, color=COLORS['new'], linewidth=1.8, label='NEW Design')

    ax.set_title("Drawdown Profile: Old vs New", fontsize=14, fontweight='bold')
    ax.set_xlabel("Date")
    ax.set_ylabel("Drawdown (%)")
    ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: f'{v:.1f}%'))
    ax.legend(fontsize=12)
    ax.grid(True, alpha=0.3)
    fig.tight_layout()
    fig.savefig(f"{OUTPUT_DIR}chart_08_drawdown.png", dpi=150)
    plt.close(fig)


def chart_09_theta_decay_analysis(new_df):
    print("  Generating chart_09_theta_decay_analysis.png ...")
    df = new_df.copy()
    df['pnl_pct_pct'] = df['pnl_pct'] * 100
    df['dollar_pnl']  = df['pnl_pct'] * RISK_PER_TRADE

    ts_df   = df[df['exit_reason'] == 'time_stop'].reset_index(drop=True)
    rest_df = df[df['exit_reason'] != 'time_stop'].reset_index(drop=True)

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(14, 6))

    # Left: Bar per trade for time-stopped vs rest (P&L $)
    if len(ts_df) > 0:
        ax1.bar(range(len(ts_df)),   ts_df['dollar_pnl'],   color=COLORS['old'], alpha=0.85,
                label=f'Time-Stopped (n={len(ts_df)})')
    if len(rest_df) > 0:
        ax1.bar(range(len(ts_df), len(ts_df)+len(rest_df)), rest_df['dollar_pnl'],
                color=COLORS['new'], alpha=0.85, label=f'Ran Past Day 7 (n={len(rest_df)})')
    ax1.axhline(0, color='black', linewidth=0.8)
    ax1.set_xlabel("Trade Index", fontsize=11)
    ax1.set_ylabel("P&L ($)", fontsize=11)
    ax1.set_title("P&L per Trade: Time-Stopped vs Ran", fontsize=12, fontweight='bold')
    ax1.legend(fontsize=10)
    ax1.grid(True, axis='y', alpha=0.3)

    # Right: Box plot comparison
    data_to_plot = []
    labels = []
    if len(ts_df) > 0:
        data_to_plot.append(ts_df['pnl_pct_pct'].values)
        labels.append(f'Time-Stopped\n(n={len(ts_df)})')
    if len(rest_df) > 0:
        data_to_plot.append(rest_df['pnl_pct_pct'].values)
        labels.append(f'Ran Past Day 7\n(n={len(rest_df)})')

    if data_to_plot:
        bp = ax2.boxplot(data_to_plot, labels=labels, patch_artist=True,
                         medianprops=dict(color='black', linewidth=2))
        box_colors = [COLORS['old'], COLORS['new']]
        for patch, color in zip(bp['boxes'], box_colors[:len(bp['boxes'])]):
            patch.set_facecolor(color)
            patch.set_alpha(0.7)
    ax2.axhline(0, color='black', linewidth=0.8, linestyle='--', alpha=0.6)
    ax2.set_ylabel("P&L (%)", fontsize=11)
    ax2.set_title("P&L Distribution Comparison", fontsize=12, fontweight='bold')
    ax2.grid(True, axis='y', alpha=0.3)

    theta_saved = ts_df['pnl_pct_pct'].mean() if len(ts_df) > 0 else 0
    fig.suptitle(
        f"Theta Decay: Trades Time-Stopped vs Trades That Ran  |  "
        f"Avg exit on time stop: {theta_saved:.1f}%  (saves further theta bleed)",
        fontsize=11
    )
    fig.tight_layout()
    fig.savefig(f"{OUTPUT_DIR}chart_09_theta_decay_analysis.png", dpi=150)
    plt.close(fig)


def chart_10_summary_dashboard(old_df, new_df):
    print("  Generating chart_10_summary_dashboard.png ...")

    old_eq = build_equity_curve(old_df)
    new_eq = build_equity_curve(new_df)
    old_dd = compute_drawdown(old_eq)
    new_dd = compute_drawdown(new_eq)

    def summary(df, eq, dd):
        total_ret = (eq.iloc[-1] - STARTING_CAPITAL) / STARTING_CAPITAL * 100
        wins = df[df['pnl_pct'] > 0]
        wr   = len(wins) / len(df) * 100
        mdd  = dd.min()
        avg_hold = df['holding_days'].mean()
        sharpe = compute_sharpe(df)
        ev = df['pnl_pct'].mean() * RISK_PER_TRADE
        return total_ret, wr, mdd, avg_hold, sharpe, ev

    old_stats = summary(old_df, old_eq, old_dd)
    new_stats = summary(new_df, new_eq, new_dd)

    metric_labels = [
        'Total Return (%)',
        'Win Rate (%)',
        'Max Drawdown (%)',
        'Avg Holding (days)',
        'Sharpe Ratio',
        'EV per Trade ($)',
    ]
    metric_fmts = [
        '{:.1f}%',
        '{:.1f}%',
        '{:.1f}%',
        '{:.1f}',
        '{:.2f}',
        '${:.0f}',
    ]
    better_higher = [True, True, False, False, True, True]  # Is higher better?

    fig = plt.figure(figsize=(14, 9))
    fig.suptitle("Design Comparison Summary Dashboard", fontsize=18, fontweight='bold', y=0.98)

    gs = gridspec.GridSpec(2, 3, figure=fig, hspace=0.45, wspace=0.35)

    for i, (label, fmt, hi_better) in enumerate(zip(metric_labels, metric_fmts, better_higher)):
        row, col = divmod(i, 3)
        ax = fig.add_subplot(gs[row, col])
        ax.axis('off')

        old_val = old_stats[i]
        new_val = new_stats[i]

        old_str = fmt.format(old_val)
        new_str = fmt.format(new_val)

        # Determine which is "better"
        if hi_better:
            old_better = old_val >= new_val
        else:
            old_better = old_val <= new_val

        old_color = '#27ae60' if old_better else '#e74c3c'
        new_color = '#27ae60' if not old_better else '#e74c3c'

        ax.text(0.5, 0.92, label, ha='center', va='top', fontsize=12, fontweight='bold',
                transform=ax.transAxes)

        ax.text(0.25, 0.55, 'OLD', ha='center', va='center', fontsize=11, color=COLORS['old'],
                transform=ax.transAxes, fontweight='bold')
        ax.text(0.25, 0.28, old_str, ha='center', va='center', fontsize=15, color=old_color,
                transform=ax.transAxes, fontweight='bold')

        ax.text(0.75, 0.55, 'NEW', ha='center', va='center', fontsize=11, color=COLORS['new'],
                transform=ax.transAxes, fontweight='bold')
        ax.text(0.75, 0.28, new_str, ha='center', va='center', fontsize=15, color=new_color,
                transform=ax.transAxes, fontweight='bold')

        # Draw divider lines using plot (transAxes-compatible)
        ax.plot([0.05, 0.95], [0.72, 0.72], color='lightgrey', linewidth=1.0,
                transform=ax.transAxes)
        ax.plot([0.50, 0.50], [0.10, 0.70], color='lightgrey', linewidth=1.0,
                transform=ax.transAxes)
        ax.set_xlim(0, 1)
        ax.set_ylim(0, 1)

        # border box
        for spine in ['top','bottom','left','right']:
            ax.spines[spine].set_visible(True)
            ax.spines[spine].set_color('lightgrey')
            ax.spines[spine].set_linewidth(1.5)
        ax.set_frame_on(True)

    fig.savefig(f"{OUTPUT_DIR}chart_10_summary_dashboard.png", dpi=150, bbox_inches='tight')
    plt.close(fig)

    # Print summary
    print("\n" + "=" * 65)
    print("FINAL SUMMARY")
    print("=" * 65)
    for label, old_val, new_val, fmt in zip(metric_labels, old_stats, new_stats, metric_fmts):
        print(f"  {label:28s}  OLD: {fmt.format(old_val):>12s}   NEW: {fmt.format(new_val):>12s}")
    print("=" * 65)


# ─── ENTRY POINT ──────────────────────────────────────────────────────────────

if __name__ == '__main__':
    import time
    t0 = time.time()

    old_df, new_df, raw_df = run_simulation()

    if old_df is None:
        print("Simulation failed — no trades found.")
        exit(1)

    print(f"\nGenerating {10} charts ...")

    chart_01_cumulative_pnl(old_df, new_df)
    chart_02_win_rate_comparison(old_df, new_df)
    chart_03_exit_reason_breakdown(old_df, new_df)
    chart_04_ivr_impact(old_df, new_df)
    chart_05_dte_impact(old_df, new_df)
    chart_06_time_stop_impact(new_df)
    chart_07_monthly_pnl(old_df, new_df)
    chart_08_drawdown(old_df, new_df)
    chart_09_theta_decay_analysis(new_df)
    chart_10_summary_dashboard(old_df, new_df)

    elapsed = time.time() - t0
    print(f"\nAll charts saved to {OUTPUT_DIR}")
    print(f"Total runtime: {elapsed:.1f}s")

    # Detailed trade breakdown
    print("\n--- OLD Design Exit Breakdown ---")
    print(old_df['exit_reason'].value_counts().to_string())
    print("\n--- NEW Design Exit Breakdown ---")
    print(new_df['exit_reason'].value_counts().to_string())
    print(f"\nOLD trades: {len(old_df)}, NEW trades: {len(new_df)}")
