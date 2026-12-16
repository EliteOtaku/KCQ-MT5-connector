# K 线聚合口径：协议枚举及其领域语义的单一事实来源。

from __future__ import annotations

from typing import Literal, TypeAlias

# 原生 MT5 周期边界，只做伪 UTC → 真 UTC 的偏移校正。
ORIGINAL_BAR_AGGREGATION = "original"
# 按 UTC 自然边界重采样（4h 边界 {00,04,08,12,16,20}，日线 UTC 00:00）。
UTC_BAR_AGGREGATION = "utc"
# 按纽约 17:00 日界重采样（冬令时 22:00 UTC、夏令时 21:00 UTC）。
NY_CLOSE_BAR_AGGREGATION = "ny-close"

BAR_AGGREGATIONS = (
    ORIGINAL_BAR_AGGREGATION,
    UTC_BAR_AGGREGATION,
    NY_CLOSE_BAR_AGGREGATION,
)

BarAggregation: TypeAlias = Literal["original", "utc", "ny-close"]
