# 周期契约单一事实来源：规范周期、MT5 timeframe 常量名与周期秒数同表声明，能力与请求都从它派生。

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class PeriodSpec:
    """一条周期映射记录：规范周期对应 MT5 timeframe 常量名与秒数。"""

    canonical: str
    timeframe: str
    seconds: int


# 唯一周期事实来源，按规范周期由细到粗排列；禁止在协议、路由或聚合器里另写周期清单。
_PERIOD_SPECS: tuple[PeriodSpec, ...] = (
    PeriodSpec("1", "TIMEFRAME_M1", 60),
    PeriodSpec("5", "TIMEFRAME_M5", 300),
    PeriodSpec("15", "TIMEFRAME_M15", 900),
    PeriodSpec("30", "TIMEFRAME_M30", 1800),
    PeriodSpec("60", "TIMEFRAME_H1", 3600),
    PeriodSpec("240", "TIMEFRAME_H4", 14400),
    PeriodSpec("D", "TIMEFRAME_D1", 86400),
    PeriodSpec("W", "TIMEFRAME_W1", 604800),
    PeriodSpec("M", "TIMEFRAME_MN1", 2592000),
)

# 能力声明顺序直接继承唯一表的顺序。
SUPPORTED_PERIODS: tuple[str, ...] = tuple(spec.canonical for spec in _PERIOD_SPECS)

# 周期到 MT5 timeframe 常量名的请求翻译索引。
MT5_TIMEFRAMES: dict[str, str] = {spec.canonical: spec.timeframe for spec in _PERIOD_SPECS}

# 周期秒数索引；仅由同一张表派生，避免路由和聚合器各写一份。
PERIOD_SECONDS: dict[str, int] = {spec.canonical: spec.seconds for spec in _PERIOD_SPECS}
