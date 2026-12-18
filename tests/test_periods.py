# 周期契约守卫：能力声明、请求翻译与秒数必须来自同一张周期表。
from mt5connector.periods import MT5_TIMEFRAMES, PERIOD_SECONDS, SUPPORTED_PERIODS


def test_period_tables_derive_from_single_source():
    """能力声明与翻译表、秒数表的键集合必须完全一致。"""
    assert SUPPORTED_PERIODS == tuple(MT5_TIMEFRAMES)
    assert SUPPORTED_PERIODS == tuple(PERIOD_SECONDS)
    assert len(SUPPORTED_PERIODS) == len(set(SUPPORTED_PERIODS))
