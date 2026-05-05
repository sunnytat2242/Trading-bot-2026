from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from app.process_bootstrap import configure_process_logging, install_process_guards
from app.runtime_state import append_bootstrap_log, clear_runtime_state, write_runtime_state
from app.service_lock import acquire_instance_lock, release_instance_lock
from config.settings import settings
from core.clock import market_clock
from data.execution import execution_broker
from db.connection import db
from engines.index_reaction.gamma_regime import (
    describe_gamma_snapshot_source,
    refresh_gamma_snapshot_from_uw,
)
from engines.index_reaction.runtime import IndexReactionRuntime
from monitoring.service_health import MonitoringStateService
from monitoring.telegram_alerts import telegram_alerter
from services.uw_alert_artifact import index_flow_artifact_symbols, summarize_index_flow_artifact

logger = logging.getLogger(__name__)
PROJECT_ROOT = Path(__file__).resolve().parent.parent
SERVICE_NAME = "index_reaction"
index_monitoring_state = MonitoringStateService(service_name=SERVICE_NAME)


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


def _effective_dry_run(args: argparse.Namespace) -> bool:
    return True if args.dry_run else bool(settings.index_reaction.dry_run)


def _build_health_details(
    *,
    dry_run: bool,
    extra: dict[str, object] | None = None,
) -> dict[str, object]:
    gamma_status = describe_gamma_snapshot_source(config=settings.index_reaction)
    payload: dict[str, object] = {
        "mode": settings.mode,
        "broker": settings.broker,
        "trade_mode": settings.trade_mode,
        "dry_run": dry_run,
        "market_open": market_clock.is_market_open(),
        "pre_market": market_clock.is_pre_market(),
        "symbols": list(settings.index_reaction.symbols),
        "poll_interval_sec": settings.index_reaction.poll_interval_sec,
        "gamma_provider": settings.index_reaction.gamma_provider,
        "gamma_snapshot_path": gamma_status["path"],
        "gamma_snapshot_exists": gamma_status["exists"],
        "gamma_snapshot_generated_at": gamma_status["generated_at"],
        "gamma_snapshot_age_hours": gamma_status["age_hours"],
        "gamma_snapshot_warn_stale": gamma_status["warn_stale"],
        "gamma_snapshot_expired": gamma_status["expired"],
        "shared_uw_flow_artifact": summarize_index_flow_artifact(
            config=settings.index_reaction,
            symbols=index_flow_artifact_symbols(settings.index_reaction),
        ),
    }
    if extra:
        payload.update(extra)
    return payload


async def _write_service_status(
    status: str,
    *,
    dry_run: bool,
    extra: dict[str, object] | None = None,
) -> dict[str, object]:
    details = _build_health_details(dry_run=dry_run, extra=extra)
    write_runtime_state(status, service_name=SERVICE_NAME, **details)
    if db.is_initialized:
        await index_monitoring_state.write_heartbeat(status, details=details)
    return details


async def _record_service_event(
    severity: str,
    event_type: str,
    message: str,
    *,
    payload: dict[str, object] | None = None,
) -> None:
    if not db.is_initialized:
        return
    await index_monitoring_state.record_event(
        severity,
        event_type,
        message,
        payload=payload,
    )


async def _heartbeat_loop(
    *,
    dry_run: bool,
    static_details: dict[str, object],
    stop_event: asyncio.Event,
) -> None:
    interval_sec = max(30, min(int(settings.index_reaction.poll_interval_sec or 120), 300))
    while not stop_event.is_set():
        gamma_status = describe_gamma_snapshot_source(config=settings.index_reaction)
        status = (
            "degraded"
            if gamma_status.get("expired")
            and not settings.index_reaction.allow_trading_without_gamma
            else "running"
        )
        await _write_service_status(status, dry_run=dry_run, extra=static_details)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_sec)
        except TimeoutError:
            continue


def _build_index_broker():
    """Return a dedicated AlpacaBroker for the index account if configured, else None."""
    # Read from secrets.env first (same loader settings.py uses), then fall back to OS env.
    from config.settings import _load_secrets

    _secrets = _load_secrets()

    def _get(key: str) -> str:
        return _secrets.get(key, os.environ.get(key, "")).strip()

    idx_key = _get("ALPACA_INDEX_API_KEY")
    idx_secret = _get("ALPACA_INDEX_API_SECRET")
    idx_base = _get("ALPACA_INDEX_BASE_URL")
    if not (idx_key and idx_secret):
        return None
    from data.alpaca_connector import AlpacaConnector
    from data.brokers.alpaca import AlpacaBroker

    connector = AlpacaConnector(
        api_key=idx_key,
        api_secret=idx_secret,
        base_url=idx_base or settings.alpaca.base_url,
        data_url=settings.alpaca.data_url,
    )
    return AlpacaBroker(connector=connector)


async def _run(args: argparse.Namespace) -> int:
    # Refuse to start if another run_index_reaction.py instance already
    # holds the kernel flock on logs/index_reaction.lock. The dedicated
    # index Alpaca account does not tolerate two engines placing concurrent
    # corridor orders against the same source symbol.
    lock_acquired, lock_pid = acquire_instance_lock(SERVICE_NAME)
    if not lock_acquired:
        logger.critical(
            "Another run_index_reaction.py instance is already active "
            "(lock pid=%s). Refusing duplicate startup.",
            lock_pid,
        )
        return 2

    dry_run = _effective_dry_run(args)
    runtime_dry_run_arg = True if args.dry_run else None
    startup_details = {
        "dedicated_index_account_configured": bool(_build_index_broker()),
    }
    write_runtime_state(
        "starting",
        service_name=SERVICE_NAME,
        **_build_health_details(dry_run=dry_run, extra=startup_details),
    )
    append_bootstrap_log("startup: begin", service_name=SERVICE_NAME)
    if not settings.index_reaction.enabled or not settings.index_reaction.runtime_enabled:
        logger.error("index_reaction.enabled and runtime_enabled must both be true")
        write_runtime_state(
            "failed",
            service_name=SERVICE_NAME,
            **_build_health_details(
                dry_run=dry_run,
                extra={"reason": "runtime_disabled"},
            ),
        )
        return 2

    logger.info(
        "[index_reaction] Startup mode=%s broker=%s alpaca_base=%s dry_run=%s gamma_provider=%s premarket=%s shared_flow=%s",
        settings.mode,
        settings.broker,
        settings.alpaca.base_url,
        dry_run,
        settings.index_reaction.gamma_provider,
        list(settings.index_reaction.premarket_snapshot_times),
        summarize_index_flow_artifact(
            config=settings.index_reaction,
            symbols=index_flow_artifact_symbols(settings.index_reaction),
        ),
    )

    if not db.is_initialized:
        await db.init()
    await index_monitoring_state.ensure_schema()
    await _write_service_status("starting", dry_run=dry_run, extra=startup_details)

    # Build a dedicated broker for index-reaction trades when separate account
    # credentials are configured (ALPACA_INDEX_API_KEY / SECRET / BASE_URL).
    # Falls back to the shared execution_broker when env vars are absent/empty.
    index_broker = _build_index_broker()
    static_details = {
        "dedicated_index_account_configured": index_broker is not None,
    }
    if index_broker is not None:
        if not await index_broker.connect():
            logger.error("Failed to connect index reaction broker (ALPACA_INDEX_* account)")
            await _write_service_status(
                "failed",
                dry_run=dry_run,
                extra={**static_details, "reason": "dedicated_broker_connect_failed"},
            )
            await _record_service_event(
                "CRITICAL",
                "INDEX_BROKER_CONNECT_FAILED",
                "Failed to connect dedicated index reaction broker",
                payload={"broker": "dedicated_index"},
            )
            return 1
        logger.info("[index_reaction] Using dedicated index paper account for order routing")
        static_details["routing_account"] = "dedicated_index"
    else:
        if not await execution_broker.connect():
            logger.error("Failed to connect execution broker")
            await _write_service_status(
                "failed",
                dry_run=dry_run,
                extra={**static_details, "reason": "shared_broker_connect_failed"},
            )
            await _record_service_event(
                "CRITICAL",
                "EXECUTION_BROKER_CONNECT_FAILED",
                "Failed to connect shared execution broker for index reaction",
                payload={"broker": "shared_execution"},
            )
            return 1
        index_broker = execution_broker
        logger.info(
            "[index_reaction] No dedicated index account configured — sharing primary broker"
        )
        static_details["routing_account"] = "shared_execution"

    runtime: IndexReactionRuntime | None = None
    heartbeat_task: asyncio.Task | None = None
    heartbeat_stop = asyncio.Event()
    clear_state_on_exit = False
    telegram_started = False
    try:
        # Wire telegram alerts before runtime spins up. Without this the
        # _tg() helper in engines/index_reaction/runtime.py silently no-ops
        # because telegram_alerter._enabled stays False until start() runs.
        # Affects: corridor open/close alerts and strike-proximity warnings.
        telegram_started = await telegram_alerter.start()
        if telegram_started:
            logger.info("[index_reaction] Telegram alerter started")
        else:
            logger.warning(
                "[index_reaction] Telegram alerter did not start; corridor alerts will be suppressed"
            )

        runtime = IndexReactionRuntime(broker=index_broker)
        append_bootstrap_log("startup: runtime initialized", service_name=SERVICE_NAME)
        await _write_service_status("ready", dry_run=dry_run, extra=static_details)
        await _record_service_event(
            "INFO",
            "STARTUP_READY",
            "Index reaction runtime reached ready state",
            payload={"dry_run": dry_run, **static_details},
        )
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
            await _write_service_status(
                "ready",
                dry_run=dry_run,
                extra={**static_details, "manual_gamma_refresh": True},
            )
            clear_state_on_exit = True
            return 0
        if args.build_snapshots_only:
            await runtime.build_and_persist_snapshots()
            await _write_service_status(
                "ready",
                dry_run=dry_run,
                extra={**static_details, "build_snapshots_only": True},
            )
            clear_state_on_exit = True
            return 0
        if args.once:
            if args.refresh_snapshots:
                await runtime.build_and_persist_snapshots()
            await runtime.run_cycle(dry_run=runtime_dry_run_arg)
            await _write_service_status(
                "ready",
                dry_run=dry_run,
                extra={**static_details, "once_mode": True},
            )
            clear_state_on_exit = True
            return 0
        heartbeat_task = asyncio.create_task(
            _heartbeat_loop(
                dry_run=dry_run,
                static_details=static_details,
                stop_event=heartbeat_stop,
            )
        )
        await runtime.run_forever(dry_run=runtime_dry_run_arg)
        clear_state_on_exit = True
        return 0
    except Exception as exc:
        append_bootstrap_log(
            f"runtime: exception {exc!r}",
            service_name=SERVICE_NAME,
        )
        await _write_service_status(
            "failed",
            dry_run=dry_run,
            extra={**static_details, "reason": "runtime_exception", "error": str(exc)},
        )
        await _record_service_event(
            "CRITICAL",
            "RUNTIME_EXCEPTION",
            "Index reaction runtime raised an exception",
            payload={"error": str(exc)},
        )
        raise
    finally:
        heartbeat_stop.set()
        if heartbeat_task is not None:
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except asyncio.CancelledError:
                pass
        if runtime is not None:
            await runtime.close()
        if telegram_started:
            try:
                await telegram_alerter.stop()
            except Exception as exc:
                logger.debug("[index_reaction] Telegram alerter stop failed: %s", exc)
        await index_broker.disconnect()
        if db.is_initialized:
            if clear_state_on_exit:
                await _write_service_status(
                    "stopped",
                    dry_run=dry_run,
                    extra={**static_details, "shutdown_clean": True},
                )
                await _record_service_event(
                    "INFO",
                    "SHUTDOWN_COMPLETE",
                    "Index reaction runtime stopped cleanly",
                    payload={"dry_run": dry_run},
                )
            await db.close()
        if clear_state_on_exit:
            clear_runtime_state(service_name=SERVICE_NAME)
        release_instance_lock(SERVICE_NAME)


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
    install_process_guards(service_name=SERVICE_NAME)
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
