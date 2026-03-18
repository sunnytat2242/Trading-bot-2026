"""
Database connection manager — single point of access for all DB operations.

Usage:
    from db.connection import db

    # Initialize pool (call once at startup)
    await db.init()

    # Use in modules
    async with db.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM instruments WHERE in_watchlist = true")

    # Shutdown
    await db.close()
"""

from __future__ import annotations

import logging
from typing import Optional

import asyncpg

from config.settings import settings

logger = logging.getLogger(__name__)


class Database:
    """Async PostgreSQL connection pool wrapper."""

    def __init__(self):
        self._pool: Optional[asyncpg.Pool] = None

    async def init(self) -> None:
        """Create the connection pool. Call once at startup."""
        if self._pool is not None:
            logger.warning("Database pool already initialized")
            return

        self._pool = await asyncpg.create_pool(
            host=settings.database.host,
            port=settings.database.port,
            database=settings.database.name,
            user=settings.database.user,
            password=settings.database.password,
            min_size=settings.database.pool_min,
            max_size=settings.database.pool_max,
            command_timeout=30,
        )
        logger.info(
            f"Database pool created: {settings.database.host}:{settings.database.port}"
            f"/{settings.database.name} (pool: {settings.database.pool_min}-{settings.database.pool_max})"
        )

    async def close(self) -> None:
        """Close the pool. Call at shutdown."""
        if self._pool:
            await self._pool.close()
            self._pool = None
            logger.info("Database pool closed")

    def acquire(self):
        """
        Acquire a connection from the pool.

        Usage:
            async with db.acquire() as conn:
                await conn.fetch(...)
        """
        if self._pool is None:
            raise RuntimeError("Database pool not initialized. Call await db.init() first.")
        return self._pool.acquire()

    async def execute(self, query: str, *args) -> str:
        """Execute a single query (INSERT, UPDATE, DELETE)."""
        async with self.acquire() as conn:
            return await conn.execute(query, *args)

    async def fetch(self, query: str, *args) -> list[asyncpg.Record]:
        """Fetch multiple rows."""
        async with self.acquire() as conn:
            return await conn.fetch(query, *args)

    async def fetchrow(self, query: str, *args) -> Optional[asyncpg.Record]:
        """Fetch a single row."""
        async with self.acquire() as conn:
            return await conn.fetchrow(query, *args)

    async def fetchval(self, query: str, *args):
        """Fetch a single value."""
        async with self.acquire() as conn:
            return await conn.fetchval(query, *args)

    async def executemany(self, query: str, args: list) -> None:
        """Execute a query with multiple parameter sets (bulk insert)."""
        async with self.acquire() as conn:
            await conn.executemany(query, args)

    async def health_check(self) -> bool:
        """Quick DB connectivity check."""
        try:
            result = await self.fetchval("SELECT 1")
            return result == 1
        except Exception as e:
            logger.error(f"Database health check failed: {e}")
            return False

    @property
    def pool_size(self) -> int:
        """Current pool size."""
        return self._pool.get_size() if self._pool else 0

    @property
    def is_initialized(self) -> bool:
        """Whether the connection pool has been created."""
        return self._pool is not None

    @property
    def pool_free(self) -> int:
        """Free connections in pool."""
        return self._pool.get_idle_size() if self._pool else 0


# ---- Singleton ----
db = Database()
