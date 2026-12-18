# 时区对齐纯函数：4h/日线自 H1、周/月自 D1 重采样（无 MT5 依赖，pytest 直接覆盖）。
#
# 锚规则（对齐决策）：
# - aligned 口径锚恒为 UTC，不随品种类别或环境配置变化。
#   券商服务器时区是发布渠道的私有约定，属于需要换算掉的噪声，不是对齐目标。
# - europe-traditional 口径的 4h 与日线使用 NY-close 锚（纽约 17:00 为日界，跟随美国 DST），
#   与主流外汇经纪商（New York close）的收线与交易日对齐：周开盘落在这个日界之后，
#   周日只有 2 小时的数据天然属于当天完整的交易日，不再需要单独合并短棒。
#   加密 24/7 不走这条锚，由调用方按品种类型分派为原生日界。

from __future__ import annotations

import datetime

from datetime import timezone
from zoneinfo import ZoneInfo

import pandas as pd

from .frames import Bar
from .periods import RESAMPLE_NY_CLOSE_TARGETS

# 周日短桩判据：周日日线成交量不超过前一日的这个比例，才视为周开盘的两小时残棒。
# 加密品种周日照常交易，成交量与平日同量级，因此整根保留。
STUB_SUNDAY_VOLUME_RATIO = 0.3
_NY_TZ = ZoneInfo("America/New_York")


def server_to_utc_ms(server_ms: int, offset_minutes: int) -> int:
    """服务器伪 UTC 毫秒 → 真 UTC 毫秒（offset 为服务器领先 UTC 的分钟数）。"""
    return int(server_ms) - offset_minutes * 60_000


def _bin_starts(index_utc: pd.DatetimeIndex, target: str) -> pd.DatetimeIndex:
    """计算每个 UTC 样本所属桶的起始时刻（naive UTC）。

    - daily：自然日 00:00；4h：自然日 + hour//4*4 时段
    - weekly：ISO 周锚（周一 00:00）；monthly：自然月 1 日 00:00
    """
    local = index_utc.tz_convert(timezone.utc).tz_localize(None)
    if target == "D":
        return local.normalize()
    if target == "240":
        return local.normalize() + pd.to_timedelta(local.hour // 4 * 4, unit="h")
    if target == "W":
        return local.normalize() - pd.to_timedelta(local.weekday, unit="D")
    if target == "M":
        return local.to_period("M").start_time
    raise ValueError(f"unsupported resample target: {target!r}")


def _ny_session_days(index_utc: pd.DatetimeIndex) -> pd.DatetimeIndex:
    """样本所属交易日的纽约 17:00 日界（tz-aware，纽约时区）。

    日归属按样本的纽约墙钟判定（17:00 前属前一交易日）；日界锚用**墙钟语义**
    构造——先取纽约当日的朴素 17:00 再本地化，美国夏令时切换日才不会算早 1 小时。
    """
    ny = index_utc.tz_convert(_NY_TZ)
    before_anchor = (ny.hour < 17).astype(int)
    # 日归属整天在**朴素纽约墙钟**域计算：tz-aware 下减 24h 是绝对时间减法，
    # 跨 DST 的午夜会落到 01:00，锚随之后移 1 小时（切换日出现 1h/3h 短桶）。
    session_day = ny.tz_localize(None).normalize() - pd.to_timedelta(before_anchor, unit="D")
    return (session_day + pd.Timedelta(hours=17)).tz_localize(_NY_TZ)


def _ny_close_bin_starts(index_utc: pd.DatetimeIndex, target: str) -> pd.DatetimeIndex:
    """NY-close 口径分桶：纽约 17:00 为日界。

    - `D`：桶起点就是日界本身（做出的日线时间戳 = 该交易日的纽约 17:00，冬令时 22:00 UTC、夏令时 21:00 UTC）
    - `240`：自日界起每 4 小时一槽；槽序在绝对时间域累加，切换日后自动落到新的 UTC 边界
    """
    anchor = _ny_session_days(index_utc)
    if target == "D":
        return anchor.tz_convert(timezone.utc).tz_localize(None)
    if target != "240":
        raise ValueError(f"ny_close anchor unsupported target: {target!r}")
    ny = index_utc.tz_convert(_NY_TZ)
    slot = anchor + pd.to_timedelta(
        ((ny - anchor) // pd.Timedelta(hours=4)).astype(int) * 4, unit="h"
    )
    return slot.tz_convert(timezone.utc).tz_localize(None)


def resample(
    bars: list[Bar], target: str, offset_minutes: int, anchor: str = "utc"
) -> list[Bar]:
    """把服务器时间 H1/D1 序列重采样为 4h/daily/weekly/monthly，输出真 UTC Bar。

    输入必须升序；输出时间戳为桶边界毫秒（naive UTC 墙钟），OHLCV 按桶聚合。
    anchor="utc"（默认）按 UTC 自然边界；anchor="ny_close" 按纽约 17:00 日界
    （4h 与日线，europe-traditional 口径对齐主流经纪商的收线与交易日）。
    """
    if not bars:
        return []
    if anchor == "ny_close":
        if target not in RESAMPLE_NY_CLOSE_TARGETS:
            raise ValueError(f"ny_close anchor unsupported target: {target!r}")
        bin_starts = lambda idx: _ny_close_bin_starts(idx, target)  # noqa: E731 — 目标周期分派
    elif anchor == "utc":
        bin_starts = lambda idx: _bin_starts(idx, target)  # noqa: E731 — 逐锚点分派
    else:
        raise ValueError(f"unsupported resample anchor: {anchor!r}")

    index_utc = pd.DatetimeIndex(
        pd.to_datetime(
            [server_to_utc_ms(b.time_ms, offset_minutes) for b in bars], unit="ms", utc=True
        )
    )
    frame = pd.DataFrame(
        {
            "open": [b.open for b in bars],
            "high": [b.high for b in bars],
            "low": [b.low for b in bars],
            "close": [b.close for b in bars],
            "volume": [b.volume for b in bars],
            "turnover": [b.turnover for b in bars],
        },
        index=index_utc,
    ).sort_index()

    grouped = frame.groupby(bin_starts(index_utc)).agg(
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", "sum"),
        turnover=("turnover", "sum"),
    )
    # 桶起始已是 UTC 墙钟（naive）；UTC 无 DST，不存在边界落在切换窗的问题。
    # pandas 2.x：tz-aware 索引不能直接 astype 数值/naive，先去 tz 再统一 ns 精度取整。
    starts_utc_ns = (
        grouped.index.tz_localize("UTC").tz_convert("UTC").tz_localize(None)
    ).astype("datetime64[ns]").astype("int64")
    out_ms = starts_utc_ns // 10**6
    return [
        Bar(
            time_ms=int(out_ms[i]),
            open=float(row["open"]),
            high=float(row["high"]),
            low=float(row["low"]),
            close=float(row["close"]),
            volume=float(row["volume"]),
            turnover=float(row["turnover"]),
        )
        for i, (_, row) in enumerate(grouped.iterrows())
    ]


def _is_stub_sunday(bar: Bar, monday: Bar) -> bool:
    """周日棒是否只是周开盘的短桩：成交量远低于紧随其后的周一。

    24×7 的加密品种周日是完整交易日，成交量与周一同一量级，不能被并入周一；
    传统外汇与金属的周日只有开盘两小时，成交量通常是周一的很小一部分。
    用相对成交量的判据，避免依赖品种命名与类别猜测。

    @param bar 周日日线
    @param monday 紧随其后的周一日线
    @returns 是否属于短桩
    """
    if monday.volume <= 0:
        return False
    return bar.volume <= monday.volume * STUB_SUNDAY_VOLUME_RATIO


def merge_sunday_bars(bars: list[Bar]) -> list[Bar]:
    """把 UTC 周日的日线短桩并入下一根周一（传统欧洲券商口径），其余序列原样。

    Exness 服务器时间恰为 UTC 时，周开盘（周日 22:00 UTC）之后的 2 小时数据
    会形成一根独立的周日日线（成交量仅为正常日线的约 5%），凭空占据一个 K 线位。
    传统欧洲券商口径下这 2 小时并入周一日线。

    只有「短桩」才合并：加密品种周日照常交易，成交量与平日同量级，整根保留，
    否则会把完整的一天并进周一、并让时间轴少一格。非周日 bar 与序列末尾的孤立
    周日 bar 保持原样；对不含周日 bar 的序列是 no-op。
    """
    if not bars:
        return []
    out: list[Bar] = []
    i = 0
    while i < len(bars):
        bar = bars[i]
        dt = datetime.datetime.fromtimestamp(bar.time_ms / 1000, tz=datetime.timezone.utc)
        if dt.weekday() == 6 and i + 1 < len(bars) and _is_stub_sunday(bar, bars[i + 1]):
            nxt = bars[i + 1]
            ndt = datetime.datetime.fromtimestamp(nxt.time_ms / 1000, tz=datetime.timezone.utc)
            if ndt.weekday() == 0:
                out.append(
                    Bar(
                        time_ms=nxt.time_ms,
                        open=bar.open,
                        high=max(bar.high, nxt.high),
                        low=min(bar.low, nxt.low),
                        close=nxt.close,
                        volume=bar.volume + nxt.volume,
                        turnover=bar.turnover + nxt.turnover,
                    )
                )
                i += 2
                continue
        out.append(bar)
        i += 1
    return out
