# 周期契约单一事实来源：规范周期、MT5 timeframe 常量名、周期秒数与对齐重采样配置同表声明。
# 能力声明、请求翻译、聚合重采样都从它派生。

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class PeriodSpec:
    """一条周期映射记录：规范周期对应 MT5 timeframe 常量名、秒数与对齐重采样配置。"""

    canonical: str
    timeframe: str
    seconds: int
    resample_source: str | None = None
    resample_fetch_count: int | None = None


# 唯一周期事实来源，按规范周期由细到粗排列；禁止在协议、路由或聚合器里另写周期清单。
# 重采样取根数覆盖快照尾部 2 根目标桶 + 边界余量。
_PERIOD_SPECS: tuple[PeriodSpec, ...] = (
    PeriodSpec("1", "TIMEFRAME_M1", 60),
    PeriodSpec("5", "TIMEFRAME_M5", 300),
    PeriodSpec("15", "TIMEFRAME_M15", 900),
    PeriodSpec("30", "TIMEFRAME_M30", 1800),
    PeriodSpec("60", "TIMEFRAME_H1", 3600),
    PeriodSpec("240", "TIMEFRAME_H4", 14400, resample_source="60", resample_fetch_count=10),
    PeriodSpec("D", "TIMEFRAME_D1", 86400, resample_source="60", resample_fetch_count=54),
    PeriodSpec("W", "TIMEFRAME_W1", 604800, resample_source="D", resample_fetch_count=14),
    PeriodSpec("M", "TIMEFRAME_MN1", 2592000, resample_source="D", resample_fetch_count=62),
)

# 能力声明顺序直接继承唯一表的顺序。
SUPPORTED_PERIODS: tuple[str, ...] = tuple(spec.canonical for spec in _PERIOD_SPECS)

# 周期到 MT5 timeframe 常量名的请求翻译索引。
MT5_TIMEFRAMES: dict[str, str] = {spec.canonical: spec.timeframe for spec in _PERIOD_SPECS}

# 周期秒数索引；仅由同一张表派生，避免路由和聚合器各写一份。
PERIOD_SECONDS: dict[str, int] = {spec.canonical: spec.seconds for spec in _PERIOD_SPECS}

# 对齐重采样：目标周期 → 取源周期与取根数（仅声明可重采样的目标）。
RESAMPLE_SOURCES: dict[str, str] = {
    spec.canonical: spec.resample_source
    for spec in _PERIOD_SPECS
    if spec.resample_source is not None
}
RESAMPLE_FETCH_COUNTS: dict[str, int] = {
    spec.canonical: spec.resample_fetch_count
    for spec in _PERIOD_SPECS
    if spec.resample_fetch_count is not None
}

# 自 H1 重采样的目标周期；NY-close 锚支持的目标与之相同（4h 与日线，日界 = 纽约 17:00，
# 跟随美国夏令时），共用同一集合避免两处漂移。
RESAMPLE_H1_TARGETS: frozenset[str] = frozenset(
    period for period, source in RESAMPLE_SOURCES.items() if source == "60"
)
RESAMPLE_D1_TARGETS: frozenset[str] = frozenset(
    period for period, source in RESAMPLE_SOURCES.items() if source == "D"
)
RESAMPLE_NY_CLOSE_TARGETS: frozenset[str] = RESAMPLE_H1_TARGETS
