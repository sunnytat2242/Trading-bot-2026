"""
Streamlit dashboard — live monitoring for the AI Trading Bot.

Displays: system health, data collection stats, trade P&L,
risk state, connection history, and feature pipeline status.

Usage:
    streamlit run monitoring/dashboard.py

Requirements:
    pip install streamlit psycopg2-binary plotly
"""

import sys
from pathlib import Path

# Ensure project root is on path
sys.path.insert(0, str(Path(__file__).parent.parent))

from datetime import date, datetime
from zoneinfo import ZoneInfo

import plotly.graph_objects as go
import psycopg2
import psycopg2.extras
import streamlit as st

from monitoring.dashboard_position_truth import load_dashboard_resolved_positions

ET = ZoneInfo("US/Eastern")

# ── Page config ───────────────────────────────────────────────

st.set_page_config(
    page_title="Trading Bot Dashboard",
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="expanded",
)

# ── Database connection (sync — Streamlit can't use asyncpg) ──


@st.cache_resource
def get_db_connection():
    """Create a psycopg2 connection using settings from config."""
    try:
        # Read settings from secrets.env
        secrets = {}
        secrets_path = Path(__file__).parent.parent / "config" / "secrets.env"
        if secrets_path.exists():
            for line in secrets_path.read_text().splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    secrets[k.strip()] = v.strip()

        import os

        db_password = secrets.get("DB_PASSWORD") or os.environ.get("DB_PASSWORD", "")
        if not db_password:
            st.error("DB_PASSWORD not found in config/secrets.env or environment")
            return None

        return psycopg2.connect(
            host="127.0.0.1",
            port=5432,
            dbname="trading_bot",
            user="bot",
            password=db_password,
            cursor_factory=psycopg2.extras.RealDictCursor,
        )
    except Exception as e:
        st.error(f"Database connection failed: {e}")
        return None


def query(sql: str, params=None) -> list[dict]:
    """Execute a query and return list of dicts."""
    conn = get_db_connection()
    if not conn:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()
    except Exception as e:
        conn.rollback()
        st.error(f"Query failed: {e}")
        return []


def query_one(sql: str, params=None) -> dict | None:
    """Execute a query and return one row."""
    rows = query(sql, params)
    return rows[0] if rows else None


# ── Sidebar ───────────────────────────────────────────────────

st.sidebar.title("📈 Trading Bot")
st.sidebar.markdown("---")

page = st.sidebar.radio(
    "Navigation",
    ["🏠 System Status", "📊 Data Quality", "💰 Trades & P&L", "📈 Historical Trends"],
)

# Auto-refresh toggle
auto_refresh = st.sidebar.toggle("Auto-refresh (30s)", value=False)
if auto_refresh:
    st.sidebar.info("Refreshing every 30 seconds")
    import time

    # Streamlit will re-run the script on each interaction
    # For auto-refresh, we use st.rerun with a timer
    if "last_refresh" not in st.session_state:
        st.session_state.last_refresh = time.time()
    elif time.time() - st.session_state.last_refresh > 30:
        st.session_state.last_refresh = time.time()
        st.rerun()

st.sidebar.markdown("---")
now_et = datetime.now(ET)
st.sidebar.caption(f"Last updated: {now_et.strftime('%H:%M:%S ET')}")


# ================================================================
# Page 1: System Status
# ================================================================


def page_system_status():
    st.title("🏠 System Status")
    resolved_positions_view = load_dashboard_resolved_positions(query)

    # Top row: key metrics
    col1, col2, col3, col4 = st.columns(4)

    # DB health
    db_ok = query_one("SELECT 1 AS ok")
    col1.metric("Database", "Online" if db_ok else "Offline")

    # Today's bars
    bars = query_one("SELECT count(*) AS cnt FROM bars WHERE bar_time >= CURRENT_DATE")
    col2.metric("Bars Today", f"{bars['cnt']:,}" if bars else "0")

    # Today's snapshots
    snaps = query_one(
        "SELECT count(*) AS cnt FROM option_snapshots WHERE snapshot_time >= CURRENT_DATE"
    )
    col3.metric("Snapshots Today", f"{snaps['cnt']:,}" if snaps else "0")

    # Active tickers
    tickers = query_one(
        "SELECT count(DISTINCT instrument_id) AS cnt FROM bars WHERE bar_time >= CURRENT_DATE"
    )
    col4.metric("Active Tickers", tickers["cnt"] if tickers else 0)

    st.markdown("---")

    # Daily state
    st.subheader("Daily State")
    state = query_one("SELECT * FROM daily_state WHERE state_date = CURRENT_DATE")
    if state:
        c1, c2, c3, c4 = st.columns(4)
        realized = state.get("realized_pnl", 0) or 0
        if resolved_positions_view["available"]:
            unrealized = sum(
                float(position.get("unrealized_pl") or 0)
                for position in resolved_positions_view["positions"]
                if position.get("unrealized_pl") is not None
            )
            unrealized_source = "broker-truth"
        else:
            unrealized = state.get("unrealized_pnl", 0) or 0
            unrealized_source = f"daily_state fallback ({resolved_positions_view['reason']})"
        total = realized + unrealized
        c1.metric("Realized P&L", f"${realized:,.2f}")
        c2.metric("Unrealized P&L", f"${unrealized:,.2f}")
        c3.metric("Total P&L", f"${total:,.2f}", delta=f"${total:,.2f}")
        c4.metric("Day Trades", state.get("day_trade_count", 0))
        st.caption(f"Unrealized source: {unrealized_source}")

        flags = []
        if state.get("kill_switch_triggered"):
            flags.append("🔴 Kill Switch TRIGGERED")
        if state.get("protect_mode"):
            flags.append("🟡 Protect Mode ACTIVE")
        if state.get("swing_only_mode"):
            flags.append("🟡 Swing-Only Mode")
        if flags:
            st.warning(" | ".join(flags))
        else:
            st.success("All systems normal")
    else:
        st.info("No daily state yet — bot may not have started today")

    st.markdown("---")

    # Recent system events
    st.subheader("Recent System Events")
    events = query("""
        SELECT log_time, level, module, event_type, message
        FROM system_log
        WHERE log_time >= CURRENT_DATE
        ORDER BY log_time DESC
        LIMIT 25
    """)
    if events:
        import pandas as pd

        df = pd.DataFrame(events)
        df["log_time"] = df["log_time"].apply(lambda x: x.strftime("%H:%M:%S") if x else "")
        st.dataframe(df, use_container_width=True, hide_index=True)
    else:
        st.info("No events logged today")

    # Connection health
    st.subheader("Connection History (7 Days)")
    conn_events = query("""
        SELECT log_time::date AS day,
               count(*) FILTER (WHERE event_type = 'CONNECTION_LOST') AS drops,
               count(*) FILTER (WHERE event_type = 'CONNECTION_RESTORED') AS restores
        FROM system_log
        WHERE log_time >= CURRENT_DATE - 7
        AND event_type IN ('CONNECTION_LOST', 'CONNECTION_RESTORED')
        GROUP BY log_time::date
        ORDER BY day
    """)
    if conn_events:
        import pandas as pd

        df = pd.DataFrame(conn_events)
        fig = go.Figure()
        fig.add_trace(go.Bar(x=df["day"], y=df["drops"], name="Drops", marker_color="red"))
        fig.add_trace(go.Bar(x=df["day"], y=df["restores"], name="Restores", marker_color="green"))
        fig.update_layout(barmode="group", height=300, margin=dict(t=20, b=20))
        st.plotly_chart(fig, use_container_width=True)
    else:
        st.info("No connection events in the last 7 days")


# ================================================================
# Page 2: Data Quality
# ================================================================


def page_data_quality():
    st.title("📊 Data Quality")

    # Bars per day chart
    st.subheader("Bars Collected Per Day")
    bars_daily = query("""
        SELECT bar_time::date AS day, count(*) AS bar_count,
               count(DISTINCT instrument_id) AS tickers
        FROM bars
        WHERE bar_time >= CURRENT_DATE - 14
        GROUP BY bar_time::date
        ORDER BY day
    """)
    if bars_daily:
        import pandas as pd

        df = pd.DataFrame(bars_daily)
        fig = go.Figure()
        fig.add_trace(go.Bar(x=df["day"], y=df["bar_count"], name="Bars", marker_color="#1f77b4"))
        fig.add_trace(
            go.Scatter(
                x=df["day"], y=df["tickers"], name="Tickers", yaxis="y2", marker_color="orange"
            )
        )
        fig.update_layout(
            yaxis=dict(title="Bar Count"),
            yaxis2=dict(title="Tickers", overlaying="y", side="right"),
            height=350,
            margin=dict(t=20, b=20),
        )
        st.plotly_chart(fig, use_container_width=True)
    else:
        st.info("No bar data yet — will populate once the bot runs during market hours")

    st.markdown("---")

    # Option snapshots per day
    st.subheader("Option Snapshots Per Day")
    snaps_daily = query("""
        SELECT snapshot_time::date AS day, count(*) AS snap_count,
               count(DISTINCT instrument_id) AS tickers
        FROM option_snapshots
        WHERE snapshot_time >= CURRENT_DATE - 14
        GROUP BY snapshot_time::date
        ORDER BY day
    """)
    if snaps_daily:
        import pandas as pd

        df = pd.DataFrame(snaps_daily)
        fig = go.Figure()
        fig.add_trace(
            go.Bar(x=df["day"], y=df["snap_count"], name="Snapshots", marker_color="#2ca02c")
        )
        fig.update_layout(height=300, margin=dict(t=20, b=20))
        st.plotly_chart(fig, use_container_width=True)
    else:
        st.info("No snapshot data yet")

    st.markdown("---")

    # Feature computation status
    st.subheader("Feature Pipeline")
    features_daily = query("""
        SELECT created_at::date AS day, count(*) AS feature_count,
               count(DISTINCT instrument_id) AS tickers
        FROM features
        WHERE created_at >= CURRENT_DATE - 14
        GROUP BY created_at::date
        ORDER BY day
    """)
    if features_daily:
        import pandas as pd

        df = pd.DataFrame(features_daily)
        fig = go.Figure()
        fig.add_trace(
            go.Bar(x=df["day"], y=df["feature_count"], name="Features", marker_color="#9467bd")
        )
        fig.update_layout(height=300, margin=dict(t=20, b=20))
        st.plotly_chart(fig, use_container_width=True)
    else:
        st.info("No feature data yet — requires 200+ bars per ticker")

    st.markdown("---")

    # Data gaps
    st.subheader("Potential Data Gaps")
    gaps = query("""
        SELECT i.ticker,
               max(b.bar_time) AS last_bar,
               count(*) AS total_bars
        FROM instruments i
        LEFT JOIN bars b ON i.instrument_id = b.instrument_id
        WHERE i.in_watchlist = true
        GROUP BY i.ticker
        ORDER BY last_bar NULLS FIRST
        LIMIT 20
    """)
    if gaps:
        import pandas as pd

        df = pd.DataFrame(gaps)
        df["last_bar"] = df["last_bar"].apply(
            lambda x: x.strftime("%Y-%m-%d %H:%M") if x else "Never"
        )
        st.dataframe(df, use_container_width=True, hide_index=True)


# ================================================================
# Page 3: Trades & P&L
# ================================================================


def page_trades_pnl():
    st.title("💰 Trades & P&L")
    resolved_positions_view = load_dashboard_resolved_positions(query)

    # Date selector
    selected_date = st.date_input("Select date", value=date.today())

    # Trades for selected date
    trades = query(
        """
        SELECT t.trade_id, i.ticker, t.direction, t.option_type, t.strike,
               t.expiry, t.entry_price, t.exit_price, t.contracts,
               t.actual_pnl, t.status, t.entry_time, t.exit_time,
               t.regime, t.ml_confidence
        FROM trades t
        JOIN instruments i ON t.instrument_id = i.instrument_id
        WHERE t.entry_time::date = %s
        ORDER BY t.entry_time DESC
    """,
        (selected_date,),
    )

    if trades:
        import pandas as pd

        # Summary metrics
        closed = [t for t in trades if t["status"] == "closed"]
        open_trades = [t for t in trades if t["status"] == "open"]
        winners = [t for t in closed if (t["actual_pnl"] or 0) > 0]

        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Total Trades", len(trades))
        c2.metric("Open", len(open_trades))

        total_pnl = sum(t["actual_pnl"] or 0 for t in closed)
        c3.metric("Realized P&L", f"${total_pnl:,.2f}")

        win_rate = len(winners) / len(closed) * 100 if closed else 0
        c4.metric("Win Rate", f"{win_rate:.0f}%")

        st.markdown("---")

        # Trade table
        st.subheader("Trade Details")
        df = pd.DataFrame(trades)
        display_cols = [
            "ticker",
            "direction",
            "option_type",
            "structure_family",
            "strike",
            "entry_price",
            "exit_price",
            "contracts",
            "actual_pnl",
            "status",
            "regime",
            "ml_confidence",
        ]
        available = [c for c in display_cols if c in df.columns]
        st.dataframe(df[available], use_container_width=True, hide_index=True)

        # P&L by trade chart
        if closed:
            st.subheader("P&L by Trade")
            df_closed = pd.DataFrame(closed)
            colors = ["green" if (p or 0) > 0 else "red" for p in df_closed["actual_pnl"]]
            fig = go.Figure(
                go.Bar(
                    x=[f"{t['ticker']} {t.get('option_type', '')}" for t in closed],
                    y=[t["actual_pnl"] or 0 for t in closed],
                    marker_color=colors,
                )
            )
            fig.update_layout(height=300, margin=dict(t=20, b=20), yaxis_title="P&L ($)")
            st.plotly_chart(fig, use_container_width=True)

    else:
        st.info(f"No trades on {selected_date}")

    st.markdown("---")

    # Open positions
    st.subheader("Open Positions")
    positions = resolved_positions_view["positions"]
    if positions:
        import pandas as pd

        df = pd.DataFrame(positions)
        display_cols = [
            "ticker",
            "direction",
            "option_type",
            "structure_family",
            "strike",
            "entry_price",
            "contracts",
            "resolution_status",
            "broker_qty",
            "db_qty",
            "safe_for_automation",
            "source",
        ]
        available = [c for c in display_cols if c in df.columns]
        st.dataframe(df[available], use_container_width=True, hide_index=True)
        if not resolved_positions_view["available"]:
            st.warning(
                f"Broker truth unavailable ({resolved_positions_view['reason']}); "
                "rows are DB fallback only."
            )
        elif any(p.get("resolution_status") != "matched" for p in positions):
            st.warning(
                "Open-position drift detected. Review non-matched rows before trusting live inventory."
            )
    else:
        st.info("No open positions")


# ================================================================
# Page 4: Historical Trends
# ================================================================


def page_historical_trends():
    st.title("📈 Historical Trends")

    # Cumulative P&L
    st.subheader("Cumulative P&L")
    pnl_daily = query("""
        SELECT state_date, realized_pnl, unrealized_pnl,
               kill_switch_pnl, day_trade_count
        FROM daily_state
        ORDER BY state_date
    """)
    if pnl_daily:
        import pandas as pd

        df = pd.DataFrame(pnl_daily)
        df["total_pnl"] = df["realized_pnl"].fillna(0) + df["unrealized_pnl"].fillna(0)
        df["cumulative_pnl"] = df["total_pnl"].cumsum()

        fig = go.Figure()
        fig.add_trace(
            go.Scatter(
                x=df["state_date"],
                y=df["cumulative_pnl"],
                name="Cumulative P&L",
                fill="tozeroy",
                line=dict(color="#1f77b4"),
            )
        )
        fig.add_trace(
            go.Bar(
                x=df["state_date"],
                y=df["total_pnl"],
                name="Daily P&L",
                marker_color=["green" if v >= 0 else "red" for v in df["total_pnl"]],
                opacity=0.5,
            )
        )
        fig.update_layout(height=400, margin=dict(t=20, b=20), yaxis_title="P&L ($)")
        st.plotly_chart(fig, use_container_width=True)

        # Stats table
        st.subheader("Daily Stats")
        st.dataframe(
            df[
                ["state_date", "realized_pnl", "unrealized_pnl", "total_pnl", "day_trade_count"]
            ].sort_values("state_date", ascending=False),
            use_container_width=True,
            hide_index=True,
        )
    else:
        st.info("No historical data yet — will populate after trading days")

    st.markdown("---")

    # Error trend
    st.subheader("Error Frequency (14 Days)")
    errors = query("""
        SELECT log_time::date AS day,
               count(*) FILTER (WHERE level = 'ERROR') AS errors,
               count(*) FILTER (WHERE level = 'WARNING') AS warnings
        FROM system_log
        WHERE log_time >= CURRENT_DATE - 14
        GROUP BY log_time::date
        ORDER BY day
    """)
    if errors:
        import pandas as pd

        df = pd.DataFrame(errors)
        fig = go.Figure()
        fig.add_trace(go.Bar(x=df["day"], y=df["errors"], name="Errors", marker_color="red"))
        fig.add_trace(go.Bar(x=df["day"], y=df["warnings"], name="Warnings", marker_color="orange"))
        fig.update_layout(barmode="stack", height=300, margin=dict(t=20, b=20))
        st.plotly_chart(fig, use_container_width=True)
    else:
        st.info("No system log entries in the last 14 days")

    st.markdown("---")

    # Trade performance by regime
    st.subheader("Performance by Market Regime")
    regime_perf = query("""
        SELECT regime,
               count(*) AS trades,
               count(*) FILTER (WHERE actual_pnl > 0) AS wins,
               sum(actual_pnl) AS total_pnl,
               avg(actual_pnl) AS avg_pnl
        FROM trades
        WHERE status = 'closed'
        GROUP BY regime
        ORDER BY total_pnl DESC
    """)
    if regime_perf:
        import pandas as pd

        df = pd.DataFrame(regime_perf)
        df["win_rate"] = (df["wins"] / df["trades"] * 100).round(1)
        st.dataframe(
            df[["regime", "trades", "wins", "win_rate", "total_pnl", "avg_pnl"]],
            use_container_width=True,
            hide_index=True,
        )
    else:
        st.info("No closed trades yet")


# ── Page routing ──────────────────────────────────────────────

if page == "🏠 System Status":
    page_system_status()
elif page == "📊 Data Quality":
    page_data_quality()
elif page == "💰 Trades & P&L":
    page_trades_pnl()
elif page == "📈 Historical Trends":
    page_historical_trends()
