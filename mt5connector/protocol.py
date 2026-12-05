# v2 协议常量：版本、周期、复权与单页上限的单一事实来源。

from __future__ import annotations

PROTOCOL_VERSION = "2"

SUPPORTED_PERIODS = ("1", "5", "15", "30", "60", "240", "D", "W", "M")
SUPPORTED_ADJUSTMENTS = ("none",)

# 单次请求的根数上限；探测与市场模型都从这里取值，避免两处写死。
MAX_BAR_LIMIT = 1000
