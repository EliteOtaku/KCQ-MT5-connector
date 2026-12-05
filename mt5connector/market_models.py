# 市场模型：日界、默认口径、页上限的单一事实来源。
#
# 同一份定义同时驱动：
# - K 线聚合（align.resample 的锚）
# - 探测响应里的 marketModels
# - 品种描述里的 marketModelId
# 下游只消费这份声明，不再自己判断品类与口径。

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .bar_aggregation import (
    NY_CLOSE_BAR_AGGREGATION,
    ORIGINAL_BAR_AGGREGATION,
    UTC_BAR_AGGREGATION,
    BarAggregation,
)
from .protocol import MAX_BAR_LIMIT

MarketModelId = Literal["MT5-FX", "MT5-CRYPTO"]
MARKET_MODEL_FX: MarketModelId = "MT5-FX"
MARKET_MODEL_CRYPTO: MarketModelId = "MT5-CRYPTO"


@dataclass(frozen=True)
class DayBoundary:
    """交易日换日时刻：指定时区的墙钟时刻。"""

    time: str
    zone: str

    def to_wire(self) -> dict[str, str]:
        """转成协议字段。"""
        return {"time": self.time, "zone": self.zone}


@dataclass(frozen=True)
class MarketModel:
    """一个市场的完整声明；聚合、日界与页上限不可分割。"""

    id: MarketModelId
    time_zone: str
    day_boundary: DayBoundary
    sessions: tuple[tuple[int, int], ...]
    slot_minutes: int
    default_aggregation: BarAggregation
    supported_aggregations: tuple[BarAggregation, ...]
    page_limit: int
    trading_days: tuple[int, ...]

    def to_wire(self) -> dict:
        """转成探测响应里的 marketModels 条目。"""
        return {
            "id": self.id,
            "timeZone": self.time_zone,
            "dayBoundary": self.day_boundary.to_wire(),
            "sessions": [
                {"open": open_minute, "close": close_minute}
                for open_minute, close_minute in self.sessions
            ],
            "slotMinutes": self.slot_minutes,
            "defaultAggregation": self.default_aggregation,
            "supportedAggregations": list(self.supported_aggregations),
            "pageLimit": self.page_limit,
            "tradingDays": list(self.trading_days),
        }


def build_market_models(
    *, is_exness: bool, utc_alignment_enabled: bool
) -> dict[MarketModelId, MarketModel]:
    """按终端品牌与对齐开关构造市场模型。

    默认口径随品牌变化：Exness 默认 ny-close，其余 original；
    支持列表随对齐开关变化：关闭后 utc 不再可用。

    @param is_exness 终端是否为 Exness
    @param utc_alignment_enabled 是否开启 UTC 自然边界重采样
    @returns 以市场模型 ID 为键的只读声明
    """
    fx_aggregations: list[BarAggregation] = [ORIGINAL_BAR_AGGREGATION]
    if utc_alignment_enabled:
        fx_aggregations.append(UTC_BAR_AGGREGATION)
    fx_aggregations.append(NY_CLOSE_BAR_AGGREGATION)

    crypto_aggregations: list[BarAggregation] = [ORIGINAL_BAR_AGGREGATION]
    if utc_alignment_enabled:
        crypto_aggregations.append(UTC_BAR_AGGREGATION)

    return {
        MARKET_MODEL_FX: MarketModel(
            id=MARKET_MODEL_FX,
            time_zone="UTC",
            day_boundary=DayBoundary(time="17:00", zone="America/New_York"),
            sessions=((0, 1440),),
            slot_minutes=1440,
            default_aggregation=(
                NY_CLOSE_BAR_AGGREGATION if is_exness else ORIGINAL_BAR_AGGREGATION
            ),
            supported_aggregations=tuple(fx_aggregations),
            page_limit=MAX_BAR_LIMIT,
            trading_days=(1, 2, 3, 4, 5),
        ),
        MARKET_MODEL_CRYPTO: MarketModel(
            id=MARKET_MODEL_CRYPTO,
            time_zone="UTC",
            day_boundary=DayBoundary(time="00:00", zone="UTC"),
            sessions=((0, 1440),),
            slot_minutes=1440,
            default_aggregation=ORIGINAL_BAR_AGGREGATION,
            supported_aggregations=tuple(crypto_aggregations),
            page_limit=MAX_BAR_LIMIT,
            trading_days=(0, 1, 2, 3, 4, 5, 6),
        ),
    }


def resolve_aggregation(
    model: MarketModel, requested: BarAggregation | None
) -> BarAggregation:
    """解析请求口径：省略用模型默认，显式值必须在支持列表内。

    @param model 品种所属市场模型
    @param requested 请求显式口径；None 表示使用默认
    @returns 实际使用的口径
    @raises ValueError 请求口径不被该市场模型支持
    """
    if requested is None:
        return model.default_aggregation
    if requested not in model.supported_aggregations:
        raise ValueError(
            f"aggregation {requested!r} is not supported by market model {model.id}"
        )
    return requested
