from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from app.process_bootstrap import configure_process_logging, install_process_guards
from config.settings import settings
from data.execution import execution_broker
from engines.index_reaction.gamma_regime import (
    describe_gamma_snapshot_source,
    refresh_gamma_snapshot_from_uw,
)
from engines.index_reaction.runtime import IndexReactionRuntime
from services.uw_alert_artifact import index_flow_artifact_symbols, summarize_index_flow_artifact

logger = logging.getLogger(__name__)
PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _build_status_payload() -> dict[str, object]:
    gamma_status = describe_gamma_snapshot_source(config=settings.index_reaction)
    return {
        "mode": settings.mode,
        "broker": settings.broker,
        "trade_mode": settings.trade_mode,
        "alpaca_base_url": settings.alpaca.base_url,
        "index_reaction": {
            "enabled": settings.index_reaction.enabled,
            "runtime_enabled": settings.index_reaction.runtime_enabled,
            "dry_run": settings.index_reaction.dry_run,
            "symbols": list(settings.index_reaction.symbols),
            "spy_context_symbols": list(settings.index_reaction.spy_context_symbols),
            "artifact_symbols": list(index_flow_artifact_symbols(settings.index_reaction)),
            "premarket_snapshot_times": list(settings.index_reaction.premarket_snapshot_times),
            "gamma_provider": settings.index_reaction.gamma_provider,
            "gamma_snapshot_path": gamma_status["path"],
            "gamma_snapshot_exists": gamma_status["exists"],
            "gamma_snapshot_generated_at": gamma_status["generated_at"],
            "gamma_snapshot_age_hours": gamma_status["age_hours"],
            "gamma_snapshot_warn_stale": gamma_status["warn_stale"],
            "gamma_snapshot_expired": gamma_status["expired"],
        },
        "shared_uw_flow_artifact": summarize_index_flow_artifact(
            config=settings.index_reaction,
            symbols=index_flow_artifact_symbols(settings.index_reaction),
        ),
    }


async def _run(args: argparse.Namespace) -> int:
    if not settings.index_reaction.enabled or not settings.index_reaction.runtime_enabled:
        logger.error("index_reaction.enabled and runtime_enabled must both be true")
        return 2

    logger.info(
        "[index_reaction] Startup mode=%s broker=%s alpaca_base=%s dry_run=%s gamma_provider=%s premarket=%s shared_flow=%s",
        settings.mode,
        settings.broker,
        settings.alpaca.base_url,
        settings.index_reaction.dry_run if not args.dry_run else True,
        settings.index_reaction.gamma_provider,
        list(settings.index_reaction.premarket_snapshot_times),
        summarize_index_flow_artifact(
            config=settings.index_reaction,
            symbols=index_flow_artifact_symbols(settings.index_reaction),
        ),
    )

    if not await execution_broker.connect():
        logger.error("Failed to connect execution broker")
        return 1

    runtime: IndexReactionRuntime | None = None
    try:
        runtime = IndexReactionRuntime()
        if args.refresh_gamma:
            refreshed = await refresh_gamma_snapshot_from_uw(
                uw_client=runtime._uw_client,
                symbols=runtime.symbols,
                config=settings.index_reaction,
            )
            logger.info(
                "[index_reaction] Manual gamma refresh path=%s generated_at=%s symbols=%s",
                refreshed["path"],
                refreshed["generated_at"],
                list(refreshed["snapshots"].keys()),
            )
            return 0
        if args.build_snapshots_only:
            await runtime.build_and_persist_snapshots()
            return 0
        if args.once:
            if args.refresh_snapshots:
                await runtime.build_and_persist_snapshots()
            await runtime.run_cycle(dry_run=args.dry_run)
            return 0
        await runtime.run_forever(dry_run=args.dry_run)
        return 0
    finally:
        if runtime is not None:
            await runtime.close()
        await execution_broker.disconnect()


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the standalone SPY/QQQ index reaction engine")
    parser.add_argument(
        "--status",
        action="store_true",
        help="Print a readiness/status summary and exit",
    )
    parser.add_argument("--once", action="store_true", help="Run one trading cycle and exit")
    parser.add_argument(
        "--build-snapshots-only",
        action="store_true",
        help="Build/persist session snapshots and exit",
    )
    parser.add_argument(
        "--refresh-snapshots",
        action="store_true",
        help="Refresh snapshots before a --once run",
    )
    parser.add_argument(
        "--refresh-gamma",
        action="store_true",
        help="Refresh the file-backed gamma snapshot from UW and exit",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Log decisions without sending orders",
    )
    args = parser.parse_args()

    if args.status:
        print(json.dumps(_build_status_payload(), indent=2, sort_keys=True))
        return 0

    configure_process_logging(PROJECT_ROOT / "logs" / "index_reaction.log")
    install_process_guards()
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
