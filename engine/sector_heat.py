from __future__ import annotations

from dataclasses import dataclass
from statistics import mean


@dataclass(frozen=True, slots=True)
class SectorBasket:
    name: str
    etf: str
    members: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SectorMemberSnapshot:
    ticker: str
    intraday_return: float
    volume_ratio: float
    above_vwap: bool
    is_green: bool
    catalyst_score: float = 0.0
    flow_alignment: float = 0.0


@dataclass(frozen=True, slots=True)
class SectorHeatResult:
    basket_name: str
    etf: str
    heat_score: float
    rank: int
    is_hot: bool
    etf_return: float
    vs_qqq: float
    vs_spy: float
    breadth_green_pct: float
    breadth_above_vwap_pct: float
    volume_ratio: float
    catalyst_score: float
    flow_alignment: float
    reason_codes: tuple[str, ...]


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def _score_relative_strength(relative_return: float) -> float:
    # Full credit near +2% relative outperformance; zero when lagging.
    return _clamp((relative_return / 0.02) * 100.0)


def _score_volume(volume_ratio: float) -> float:
    # 1.0x is neutral; 3.0x+ gets full credit.
    return _clamp(((volume_ratio - 1.0) / 2.0) * 100.0)


def _score_unit_interval(value: float) -> float:
    return _clamp(value * 100.0)


def score_sector_heat(
    *,
    basket: SectorBasket,
    snapshots: dict[str, SectorMemberSnapshot],
    qqq_return: float,
    spy_return: float,
    min_heat_score: float = 70.0,
    min_breadth_green_pct: float = 0.60,
) -> SectorHeatResult:
    etf_symbol = basket.etf.upper()
    etf_snapshot = snapshots.get(etf_symbol)
    if etf_snapshot is None:
        return SectorHeatResult(
            basket_name=basket.name,
            etf=etf_symbol,
            heat_score=0.0,
            rank=0,
            is_hot=False,
            etf_return=0.0,
            vs_qqq=0.0,
            vs_spy=0.0,
            breadth_green_pct=0.0,
            breadth_above_vwap_pct=0.0,
            volume_ratio=0.0,
            catalyst_score=0.0,
            flow_alignment=0.0,
            reason_codes=("missing_sector_etf_snapshot",),
        )

    members = [
        snapshots[symbol.upper()] for symbol in basket.members if symbol.upper() in snapshots
    ]
    if not members:
        members = [etf_snapshot]

    breadth_green_pct = sum(1 for item in members if item.is_green) / len(members)
    breadth_above_vwap_pct = sum(1 for item in members if item.above_vwap) / len(members)
    volume_ratio = mean(max(0.0, item.volume_ratio) for item in members)
    catalyst_score = mean(_clamp(item.catalyst_score, 0.0, 1.0) for item in members)
    flow_alignment = mean(_clamp(item.flow_alignment, 0.0, 1.0) for item in members)
    vs_qqq = etf_snapshot.intraday_return - qqq_return
    vs_spy = etf_snapshot.intraday_return - spy_return

    score = (
        _score_relative_strength(vs_qqq) * 0.30
        + _score_relative_strength(vs_spy) * 0.20
        + _score_unit_interval(breadth_green_pct) * 0.20
        + _score_volume(volume_ratio) * 0.15
        + _score_unit_interval(catalyst_score) * 0.10
        + _score_unit_interval(flow_alignment) * 0.05
    )
    score = round(_clamp(score), 4)

    reason_codes: list[str] = []
    if score < min_heat_score:
        reason_codes.append("sector_heat_below_threshold")
    if not etf_snapshot.is_green or etf_snapshot.intraday_return <= 0:
        reason_codes.append("sector_etf_not_green")
    if vs_qqq <= 0 and vs_spy <= 0:
        reason_codes.append("sector_not_outperforming_benchmark")
    if breadth_green_pct < min_breadth_green_pct:
        reason_codes.append("sector_breadth_below_threshold")
    if not reason_codes:
        reason_codes.append("sector_hot")

    return SectorHeatResult(
        basket_name=basket.name,
        etf=etf_symbol,
        heat_score=score,
        rank=0,
        is_hot=reason_codes == ["sector_hot"],
        etf_return=etf_snapshot.intraday_return,
        vs_qqq=vs_qqq,
        vs_spy=vs_spy,
        breadth_green_pct=breadth_green_pct,
        breadth_above_vwap_pct=breadth_above_vwap_pct,
        volume_ratio=volume_ratio,
        catalyst_score=catalyst_score,
        flow_alignment=flow_alignment,
        reason_codes=tuple(reason_codes),
    )


def rank_hot_sectors(
    *,
    baskets: tuple[SectorBasket, ...],
    snapshots: dict[str, SectorMemberSnapshot],
    qqq_return: float,
    spy_return: float,
    min_heat_score: float = 70.0,
) -> list[SectorHeatResult]:
    scored = [
        score_sector_heat(
            basket=basket,
            snapshots={key.upper(): value for key, value in snapshots.items()},
            qqq_return=qqq_return,
            spy_return=spy_return,
            min_heat_score=min_heat_score,
        )
        for basket in baskets
    ]
    ranked = sorted(scored, key=lambda item: item.heat_score, reverse=True)
    return [
        SectorHeatResult(
            basket_name=item.basket_name,
            etf=item.etf,
            heat_score=item.heat_score,
            rank=idx,
            is_hot=item.is_hot,
            etf_return=item.etf_return,
            vs_qqq=item.vs_qqq,
            vs_spy=item.vs_spy,
            breadth_green_pct=item.breadth_green_pct,
            breadth_above_vwap_pct=item.breadth_above_vwap_pct,
            volume_ratio=item.volume_ratio,
            catalyst_score=item.catalyst_score,
            flow_alignment=item.flow_alignment,
            reason_codes=item.reason_codes,
        )
        for idx, item in enumerate(ranked, start=1)
    ]
