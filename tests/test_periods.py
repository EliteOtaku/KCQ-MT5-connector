# 周期契约守卫：能力声明、请求翻译、秒数与对齐重采样配置必须与预期表逐项一致。
from mt5connector.periods import (
    MT5_TIMEFRAMES,
    PERIOD_SECONDS,
    RESAMPLE_D1_TARGETS,
    RESAMPLE_FETCH_COUNTS,
    RESAMPLE_H1_TARGETS,
    RESAMPLE_NY_CLOSE_TARGETS,
    RESAMPLE_SOURCES,
    SUPPORTED_PERIODS,
)

# 独立于实现的预期表：每行是 (规范周期, MT5 常量名, 秒数, 重采样取源周期, 重采样取根数)。
_EXPECTED_PERIODS = (
    ("1", "TIMEFRAME_M1", 60, None, None),
    ("5", "TIMEFRAME_M5", 300, None, None),
    ("15", "TIMEFRAME_M15", 900, None, None),
    ("30", "TIMEFRAME_M30", 1800, None, None),
    ("60", "TIMEFRAME_H1", 3600, None, None),
    ("240", "TIMEFRAME_H4", 14400, "60", 10),
    ("D", "TIMEFRAME_D1", 86400, "60", 54),
    ("W", "TIMEFRAME_W1", 604800, "D", 14),
    ("M", "TIMEFRAME_MN1", 2592000, "D", 62),
)


def test_period_contract_matches_expected_table():
    """能力声明顺序、MT5 映射、秒数与重采样取源/取根数必须逐项等于硬编码预期。"""
    assert SUPPORTED_PERIODS == tuple(row[0] for row in _EXPECTED_PERIODS)
    assert MT5_TIMEFRAMES == {row[0]: row[1] for row in _EXPECTED_PERIODS}
    assert PERIOD_SECONDS == {row[0]: row[2] for row in _EXPECTED_PERIODS}
    assert RESAMPLE_SOURCES == {
        row[0]: row[3] for row in _EXPECTED_PERIODS if row[3] is not None
    }
    assert RESAMPLE_FETCH_COUNTS == {
        row[0]: row[4] for row in _EXPECTED_PERIODS if row[4] is not None
    }


def test_resample_target_sets_match_expected_sources():
    """重采样目标集合必须与取源周期一致，NY-close 锚只作用于自 H1 重采样的目标。"""
    assert RESAMPLE_H1_TARGETS == frozenset({"240", "D"})
    assert RESAMPLE_D1_TARGETS == frozenset({"W", "M"})
    assert RESAMPLE_NY_CLOSE_TARGETS == RESAMPLE_H1_TARGETS
