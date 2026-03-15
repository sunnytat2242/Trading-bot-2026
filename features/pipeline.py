"""
Feature pipeline orchestrator — transforms adjusted bars into feature vectors.

Runs feature computation across all 4 model groups and stores results
in both normalized and JSONB formats.

Usage:
    from features.pipeline import feature_pipeline

    vector = await feature_pipeline.generate(ticker, timeframe, timestamp)
    batch = await feature_pipeline.generate_historical(ticker, timeframe, start, end)
"""

from __future__ import annotations

import logging
from datetime import datetime

from config.settings import settings
from core.models import FeatureVector, Timeframe
from data.normalizer import normalizer
from db.connection import db
from features.technical import compute_technical_features
from features.options_features import compute_options_features
from features.regime_features import compute_regime_features

logger = logging.getLogger(__name__)

# Minimum bars needed before any feature is valid
MIN_WARMUP = settings.data.feature_warmup_bars


class FeaturePipeline:
    """
    Orchestrates feature generation across all model groups.

    Writes to both feature stores:
    - features table (normalized) — for IC monitoring
    - feature_vectors table (JSONB) — for bulk training reads
    """

    async def generate(
        self,
        ticker: str,
        timeframe: Timeframe,
        timestamp: datetime,
    ) -> FeatureVector | None:
        """Generate features for a single ticker at a single point in time."""
        # Fetch bars with enough warmup
        bars = await normalizer.get_latest_bars(ticker, timeframe, n=MIN_WARMUP)
        if len(bars) < MIN_WARMUP:
            logger.debug(f"Insufficient bars for {ticker} ({len(bars)}/{MIN_WARMUP})")
            return None

        # Compute features
        features = compute_technical_features(bars)
        if not features:
            return None

        # TODO: Add options features (requires option_snapshots query)
        # TODO: Add regime features (requires VIX + SPY bars)

        # Build vector
        instrument_id = bars[0].instrument_id
        vector = FeatureVector(
            instrument_id=instrument_id,
            ticker=ticker,
            feature_time=timestamp,
            timeframe=timeframe,
            features=features,
        )

        # Store
        await self._store_vector(vector)
        await self._store_normalized(vector)

        return vector

    async def generate_historical(
        self,
        ticker: str,
        timeframe: Timeframe,
        start: datetime,
        end: datetime,
    ) -> int:
        """Generate features for a historical range. Returns count generated."""
        bars = await normalizer.get_bars(ticker, timeframe, start, end)
        if len(bars) < MIN_WARMUP:
            return 0

        count = 0
        for i in range(MIN_WARMUP, len(bars)):
            window = bars[max(0, i - MIN_WARMUP):i + 1]
            features = compute_technical_features(window)
            if features:
                vector = FeatureVector(
                    instrument_id=window[0].instrument_id,
                    ticker=ticker,
                    feature_time=window[-1].bar_time,
                    timeframe=timeframe,
                    features=features,
                )
                await self._store_vector(vector)
                count += 1

        logger.info(f"Generated {count} feature vectors for {ticker}")
        return count

    async def _store_vector(self, vector: FeatureVector) -> None:
        """Store JSONB feature vector."""
        import json
        await db.execute(
            """
            INSERT INTO feature_vectors (instrument_id, feature_time, timeframe, features, adj_version)
            VALUES ($1, $2, $3, $4, $5)
            ON CONFLICT (instrument_id, timeframe, feature_time)
            DO UPDATE SET features = $4, adj_version = $5
            """,
            vector.instrument_id,
            vector.feature_time,
            vector.timeframe.value,
            json.dumps(vector.features),
            vector.adj_version,
        )

    async def _store_normalized(self, vector: FeatureVector) -> None:
        """Store individual features in normalized table (for IC monitoring)."""
        rows = [
            (vector.instrument_id, vector.feature_time, vector.timeframe.value,
             name, value, vector.adj_version)
            for name, value in vector.features.items()
        ]
        await db.executemany(
            """
            INSERT INTO features (instrument_id, feature_time, timeframe, feature_name, feature_value, adj_version)
            VALUES ($1, $2, $3, $4, $5, $6)
            ON CONFLICT DO NOTHING
            """,
            rows,
        )


# ---- Singleton ----
feature_pipeline = FeaturePipeline()
