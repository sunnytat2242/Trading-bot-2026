from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from db.connection import db
from services.zero_dte.persistence import zero_dte_persistence

logger = logging.getLogger(__name__)


async def init_zero_dte_schema() -> None:
    await db.init()
    try:
        await zero_dte_persistence.ensure_schema()
        count = await db.fetchval(
            """
            SELECT COUNT(*)
            FROM pg_tables
            WHERE schemaname = 'public'
              AND tablename LIKE 'zero_dte_%'
            """
        )
        logger.info("Zero-DTE schema ready: %s tables", count)
    finally:
        await db.close()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    asyncio.run(init_zero_dte_schema())
