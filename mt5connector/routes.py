# V2 行情协议路由：probe / instruments/search / bars + SSE 实时帧端点。
# 响应统一 {data, requestId} envelope；错误统一 {error:{code,message}, requestId}。
# 市场模型（日界、默认口径、页上限）只在 market_models.py 定义一次，本文件只消费。

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import align
from .aggregator import Aggregator
from .bar_aggregation import (
    BAR_AGGREGATIONS,
    NY_CLOSE_BAR_AGGREGATION,
    UTC_BAR_AGGREGATION,
    BarAggregation,
)
from .clock import ServerClock
from .config import Settings
from .frames import Bar, frame_payload, hello_payload, ping_payload
from .gateway import Mt5Gateway
from .hub import RingEntry, StreamHub
from .market_models import (
    MARKET_MODEL_CRYPTO,
    MarketModel,
    MarketModelId,
    build_market_models,
    resolve_aggregation,
)
from .protocol import (
    MAX_BAR_LIMIT,
    PROTOCOL_VERSION,
    SUPPORTED_ADJUSTMENTS,
    SUPPORTED_PERIODS,
)
from .quotes import QuoteProjection
from .symbols import (
    INSTRUMENT_TYPES,
    SOURCE_ID,
    guess_instrument_type,
    instrument_id,
    market_model_id_for,
    search_symbols,
    symbol_from_instrument_id,
)
from .ticks import TickAggregator, tick_stream_key

# 报价基准预取根数：对齐口径合并周日短棒后会少一根，取 5 根保证尾部仍有 ≥2 根。
QUOTE_SEED_BARS = 5
# 请求窗口在服务器时间轴上的前置余量（毫秒）：覆盖周末缺口与重采样桶跨度
RANGE_MARGIN_MS = 48 * 3600 * 1000
# olderData 探路跨度（毫秒，按顺序尝试）：72 小时跨过周末休市（约 49 小时），
# 仍为空再探 14 天跨过节假日连休；两段都为空才判终端历史到这里为止。
_OLDER_PROBE_SPANS_MS = (72 * 3600 * 1000, 14 * 24 * 3600 * 1000)

_PERIOD_SECONDS = {
    "1": 60, "5": 300, "15": 900, "30": 1800,
    "60": 3600, "240": 14400, "D": 86400, "W": 604800, "M": 2592000,
}

logger = logging.getLogger("mt5.routes")
router = APIRouter(prefix="/api/v2/market-data")


def _request_id() -> str:
    """生成短请求追踪 ID。"""
    return uuid.uuid4().hex[:12]


def _ok(data: dict) -> dict:
    """成功 envelope。"""
    return {"data": data, "requestId": _request_id()}


def _error(code: str, message: str, status_code: int) -> JSONResponse:
    """错误 envelope（HTTP 状态码与协议错误码对齐 V2 约定）。"""
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message}, "requestId": _request_id()},
    )


def _alignment_enabled(settings: Settings) -> bool:
    """对齐开关（与 aggregator 同一规则）：off 关，其余对齐到 UTC。"""
    return settings.align_mode != "off"


def _market_models(state) -> dict[MarketModelId, MarketModel]:
    """按当前终端品牌与对齐开关构造市场模型；每次探测/请求都读同一份定义。"""
    settings: Settings = state.settings
    gateway: Mt5Gateway = state.gateway
    return build_market_models(
        is_exness=bool(getattr(gateway, "is_exness", False)),
        utc_alignment_enabled=_alignment_enabled(settings),
    )


def _resolve_model_aggregation(
    models: dict[MarketModelId, MarketModel],
    symbol: str,
    requested: BarAggregation | None,
) -> tuple[MarketModel, BarAggregation]:
    """按品种所属市场模型解析实际口径；不支持时抛 ValueError。"""
    model = models[market_model_id_for(symbol)]
    return model, resolve_aggregation(model, requested)


# ── 请求模型 ──


class SearchRequest(BaseModel):
    """品种搜索请求体。"""

    sourceId: str
    keyword: str = Field(min_length=1, max_length=128)
    limit: int = Field(ge=1, le=100)
    instrumentTypes: list[str] | None = None


class InstrumentReference(BaseModel):
    """品种身份引用（客户端原样带回）。"""

    id: str
    symbol: str
    exchange: str | None = None
    providerRef: dict[str, str | float | bool] | None = None


class BarRequest(BaseModel):
    """K 线请求体（游标分页）。"""

    sourceId: str
    instrument: InstrumentReference
    period: str
    adjustment: str = "none"
    limit: int = Field(default=300, ge=1, le=MAX_BAR_LIMIT)
    beforeTimestamp: int | None = None
    aggregation: BarAggregation | None = None


class TradingCalendarRequest(BaseModel):
    """未来交易日历请求体（V2 协议：未来槽位时间戳的唯一权威来源）。"""

    sourceId: str
    instrument: InstrumentReference
    period: str
    adjustment: str = "none"
    anchorTimestamp: int = Field(ge=0)
    count: int = Field(ge=1, le=1000)


# ── probe ──


@router.get("/sources/mt5/probe")
async def probe(request: Request) -> dict:
    """探测数据源：终端连接状态 + 对齐状态 + 市场模型 + 源级能力。"""
    state = request.app.state
    gateway: Mt5Gateway = state.gateway
    clock: ServerClock = state.clock
    settings: Settings = state.settings
    started = time.monotonic()

    try:
        summary = await gateway.terminal_summary()
        status = "online" if summary.get("connected") else "degraded"
        message = ""
    except Exception as exc:  # noqa: BLE001 — probe 失败即离线，不抛 500
        summary = {}
        status = "offline"
        message = str(exc)

    aligned = _alignment_enabled(settings) if status != "offline" else False

    # 状态补充说明：离线时是诊断原因，在线时是对齐摘要（前端聚合源管理直接展示）
    if status == "offline":
        pass
    elif not aligned:
        message = "对齐关闭（原生周期）"
    else:
        offset = clock.offset_minutes()
        source_kind = "实测" if clock.is_measured() else "默认"
        if settings.server_utc_offset_override is not None:
            source_kind = "配置"
        offset_hours = offset / 60
        offset_text = f"{offset_hours:+g}h" if offset % 60 == 0 else f"{offset}min"
        message = f"对齐 utc · 偏移 {offset_text}（{source_kind}）"

    models = _market_models(state)
    supported_aggregations = {
        aggregation
        for model in models.values()
        for aggregation in model.supported_aggregations
    }

    return _ok(
        {
            "protocolVersion": PROTOCOL_VERSION,
            "status": status,
            "checkedAt": int(time.time() * 1000),
            "latencyMs": round((time.monotonic() - started) * 1000, 1),
            "message": message,
            "alignment": {
                "enabled": aligned,
                "anchor": "utc" if aligned else "off",
                "serverOffsetMinutes": clock.offset_minutes() if status != "offline" else None,
                "offsetMeasured": clock.is_measured() if status != "offline" else False,
            },
            "marketModels": [model.to_wire() for model in models.values()],
            # capabilities 是前端 SourceRouter 的流转筛选依据，必须随 probe 上报
            "capabilities": {
                "instrumentTypes": list(INSTRUMENT_TYPES),
                "bars": {
                    "periods": list(SUPPORTED_PERIODS),
                    "adjustments": list(SUPPORTED_ADJUSTMENTS),
                    "maxBarsPerRequest": MAX_BAR_LIMIT,
                },
                "aggregations": [
                    aggregation
                    for aggregation in BAR_AGGREGATIONS
                    if aggregation in supported_aggregations
                ],
                # 实时 K 线能力：/stream 对全部已声明周期提供 SSE 推送
                "liveBars": True,
                # 未来槽位时间戳：/trading-calendar 端点提供
                "tradingCalendar": True,
            },
        }
    )


# ── instruments/search ──


@router.post("/instruments/search")
async def search_instruments(body: SearchRequest, request: Request):
    """搜索终端品种目录：代码/描述子串匹配。"""
    gateway: Mt5Gateway = request.app.state.gateway
    if body.sourceId != SOURCE_ID:
        return _error("INVALID_REQUEST", f"unknown sourceId: {body.sourceId}", 400)
    invalid = [cls for cls in (body.instrumentTypes or []) if cls not in INSTRUMENT_TYPES]
    if invalid:
        return _error("INVALID_REQUEST", f"unknown instrumentTypes: {invalid}", 400)
    try:
        catalog = await gateway.symbols()
    except Exception as exc:  # noqa: BLE001 — 终端不可用统一 502
        return _error("UPSTREAM_UNAVAILABLE", str(exc), 502)

    matched = search_symbols(catalog, body.keyword, body.limit, body.instrumentTypes)
    items = [_descriptor(meta) for meta in matched]
    return _ok({"items": items})


def _descriptor(meta) -> dict:
    """SymbolMeta → V2 InstrumentDescriptor。"""
    item: dict = {
        "id": instrument_id(meta.name),
        "sourceId": SOURCE_ID,
        "symbol": meta.name,
        "name": meta.description or meta.name,
        "instrumentType": guess_instrument_type(meta.name),
        "exchange": "MT5",
        "marketModelId": market_model_id_for(meta.name),
        "providerRef": {"symbol": meta.name},
        "capabilities": {
            "bars": {"periods": list(SUPPORTED_PERIODS), "adjustments": list(SUPPORTED_ADJUSTMENTS)},
            "tradingCalendar": True,
        },
    }
    if meta.currency:
        item["currency"] = meta.currency
    if meta.point > 0:
        item["tickSize"] = meta.point
    if meta.volume_min > 0:
        item["lotSize"] = meta.volume_min
    return item


# ── trading-calendar ──


def _is_trading_slot(ts_ms: int, crypto: bool) -> bool:
    """槽位是否为交易时段：crypto 24/7 全周；传统资产跳周六/周日。"""
    if crypto:
        return True
    return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).weekday() < 5


@router.post("/trading-calendar")
async def trading_calendar(body: TradingCalendarRequest, request: Request):
    """未来槽位交易日历：从 anchor 起按周期步长外推 count 个未来时间戳。"""
    if body.sourceId != SOURCE_ID:
        return _error("INVALID_REQUEST", f"unknown sourceId: {body.sourceId}", 400)
    if body.period not in SUPPORTED_PERIODS:
        return _error("INVALID_REQUEST", f"unsupported period: {body.period}", 400)
    step_ms = _PERIOD_SECONDS[body.period] * 1000
    crypto = market_model_id_for(body.instrument.symbol) == MARKET_MODEL_CRYPTO

    future: list[int] = []
    cursor = body.anchorTimestamp
    # 步进上限兜底：传统资产周末密度下 4×count 步内必凑满（防死循环）
    max_steps = body.count * 4 + 7
    steps = 0
    while len(future) < body.count and steps < max_steps:
        cursor += step_ms
        steps += 1
        if _is_trading_slot(cursor, crypto):
            future.append(cursor)
    return _ok({"anchorTimestamp": body.anchorTimestamp, "futureTimestamps": future})


# ── bars ──


@router.post("/bars")
async def fetch_bars(body: BarRequest, request: Request):
    """拉取 K 线：原生周期 + 偏移校正；高周期按市场模型声明的口径重采样。"""
    state = request.app.state
    gateway: Mt5Gateway = state.gateway
    clock: ServerClock = state.clock
    settings: Settings = state.settings

    if body.sourceId != SOURCE_ID:
        return _error("INVALID_REQUEST", f"unknown sourceId: {body.sourceId}", 400)
    if body.period not in SUPPORTED_PERIODS:
        return _error("UNSUPPORTED_CAPABILITY", f"unsupported period: {body.period}", 400)
    if body.adjustment not in SUPPORTED_ADJUSTMENTS:
        return _error("UNSUPPORTED_CAPABILITY", f"unsupported adjustment: {body.adjustment}", 400)

    try:
        _, aggregation = _resolve_model_aggregation(
            _market_models(state), _symbol_of(body), body.aggregation
        )
    except ValueError as exc:
        return _error("UNSUPPORTED_CAPABILITY", str(exc), 400)

    try:
        offset = await clock.ensure_fresh()
        bars = await _load_by_aggregation(gateway, body, aggregation, offset)
        older = await _resolve_older_status(gateway, bars, body, offset)
    except Exception as exc:  # noqa: BLE001 — 终端/品种错误统一 502
        return _error("UPSTREAM_UNAVAILABLE", str(exc), 502)
    return _ok(
        {
            "instrumentId": body.instrument.id,
            "period": body.period,
            "adjustment": body.adjustment,
            "aggregation": aggregation,
            "timezone": "UTC",
            "volumeUnit": "tickVolume",
            "items": [
                {
                    "timestamp": bar.time_ms,
                    "open": bar.open,
                    "high": bar.high,
                    "low": bar.low,
                    "close": bar.close,
                    "volume": bar.volume,
                    "turnover": bar.turnover,
                }
                for bar in bars
            ],
            "olderData": older,
        }
    )


def _symbol_of(body: BarRequest) -> str:
    """取终端品种名：providerRef.symbol 优先，缺省用 instrument.symbol。"""
    ref = body.instrument.providerRef
    return ref.get("symbol", body.instrument.symbol) if ref else body.instrument.symbol


async def _resolve_older_status(
    gateway: Mt5Gateway, bars: list[Bar], body: BarRequest, offset: int
) -> str:
    """判定向前翻页是否还有更多数据（olderData 协议字段）。

    满页（>= limit）必然还有；不满页向终端探测取数窗口左侧的若干段，
    任一段非空即 available、全部为空才 exhausted。判定基于终端事实而非阈值。
    """
    if len(bars) >= body.limit:
        return "available"
    if body.beforeTimestamp is None or not bars:
        return "exhausted"

    period_ms = _PERIOD_SECONDS[body.period] * 1000
    # 取数窗口左端（服务器时间轴，与 _load_series 一致）：窗口内不满页既可能是休市
    # 缺口也可能是历史到底，只有窗口之外还有 bar 才说明终端仍有更早数据。
    window_start_server_ms = (
        body.beforeTimestamp + offset * 60_000 - (body.limit * period_ms + RANGE_MARGIN_MS)
    )
    for span_ms in _OLDER_PROBE_SPANS_MS:
        try:
            probe = await gateway.copy_rates_range(
                _symbol_of(body),
                body.period,
                window_start_server_ms - span_ms,
                window_start_server_ms - 1,
            )
        except Exception as exc:  # noqa: BLE001 — 探测失败保守判见底，不影响本页数据返回
            logger.warning(
                "olderData probe failed for %s %s: %s", _symbol_of(body), body.period, exc
            )
            return "exhausted"
        if probe:
            return "available"
    return "exhausted"


def _utc_bars(raw: list[Bar], offset_minutes: int) -> list[Bar]:
    """服务器时间 Bar → 真 UTC Bar（原生周期仅做偏移平移）。"""
    return [
        Bar(
            time_ms=align.server_to_utc_ms(bar.time_ms, offset_minutes),
            open=bar.open, high=bar.high, low=bar.low,
            close=bar.close, volume=bar.volume, turnover=bar.turnover,
        )
        for bar in raw
    ]


async def _load_by_aggregation(
    gateway: Mt5Gateway,
    body: BarRequest,
    aggregation: str,
    offset: int,
) -> list[Bar]:
    """按聚合口径取一段序列；REST 与报价基准共用，两处必须看到同一套边界。

    ny-close：4h 与日线自 H1 按纽约 17:00 日界聚合；其余周期保持原生。
    utc：高周期按 UTC 自然边界重采样。
    original：原生周期，仅做伪 UTC → 真 UTC 校正。
    """
    if aggregation == NY_CLOSE_BAR_AGGREGATION and body.period in ("240", "D"):
        return await _load_series(gateway, body, "ny_close", offset)
    mode = "utc" if aggregation == UTC_BAR_AGGREGATION else "none"
    return await _load_series(gateway, body, mode, offset)


async def _load_series(
    gateway: Mt5Gateway,
    body: BarRequest,
    resample_mode: str,
    offset: int,
) -> list[Bar]:
    """按重采样口径与游标组装最终序列（升序、末位为最新，最多 limit 根）。

    resample_mode："none"（原生周期透传）/"utc"（UTC 自然边界）/
    "ny_close"（纽约 17:00 日界自 H1 聚合）。
    """
    period = body.period
    limit = body.limit
    period_ms = _PERIOD_SECONDS[period] * 1000
    symbol = _symbol_of(body)

    needs_resample = resample_mode != "none" and (
        period in align.RESAMPLE_H1_TARGETS or period in align.RESAMPLE_D1_TARGETS
    )
    if needs_resample:
        source_period = "60" if period in align.RESAMPLE_H1_TARGETS else "D"
        source_ms = _PERIOD_SECONDS[source_period] * 1000
        if body.beforeTimestamp is not None:
            span_ms = limit * period_ms + RANGE_MARGIN_MS
            raw = await gateway.copy_rates_range(
                symbol,
                source_period,
                body.beforeTimestamp + offset * 60_000 - span_ms,
                body.beforeTimestamp + offset * 60_000 - 1,
            )
        else:
            count = min(math.ceil(limit * period_ms / source_ms) + 48, 20_000)
            raw = await gateway.copy_rates_from_pos(symbol, source_period, count)
        series = align.resample(raw, period, offset, anchor=resample_mode)
        if body.beforeTimestamp is not None:
            series = [bar for bar in series if bar.time_ms < body.beforeTimestamp]
    else:
        if body.beforeTimestamp is not None:
            to_server_ms = body.beforeTimestamp + offset * 60_000 - 1
            from_server_ms = to_server_ms - (limit * period_ms + RANGE_MARGIN_MS)
            raw = await gateway.copy_rates_range(symbol, period, from_server_ms, to_server_ms)
        else:
            raw = await gateway.copy_rates_from_pos(symbol, period, limit)
        series = _utc_bars(raw, offset)

    return series[-limit:]

# ── 批量实时订阅 ──

# SSE 响应头；所有实时端点共用
_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}


def _parse_instruments(raw: str) -> list[tuple[str, str]]:
    """解析 instruments 参数，返回 (instrumentId, 终端品种名) 并保持请求顺序。

    重复 ID 只保留首个；前缀不匹配视为协议错误，不做 symbol 猜测。
    """
    parsed: list[tuple[str, str]] = []
    seen: set[str] = set()
    for part in raw.split(","):
        value = part.strip()
        if not value or value in seen:
            continue
        symbol = symbol_from_instrument_id(value)
        if symbol is None:
            raise ValueError(f"unknown instrumentId: {value}")
        seen.add(value)
        parsed.append((value, symbol))
    if not parsed:
        raise ValueError("instruments is required")
    return parsed


async def _pump(source: asyncio.Queue[RingEntry], sink: asyncio.Queue[RingEntry]) -> None:
    """把一个流队列的帧转发到连接级队列，让一条 SSE 承载多个品种。"""
    while True:
        await sink.put(await source.get())


def _sse_data(payload: dict[str, object]) -> str:
    """帧 → 无 id 的 SSE 数据报文；批量连接每次（重）连都重新下发快照。"""
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _resolve_stream_keys(
    models: dict[MarketModelId, MarketModel],
    parsed: list[tuple[str, str]],
    period: str,
    aggregation: BarAggregation | None,
) -> list[tuple[tuple[str, str, str], str]]:
    """为每个品种解析市场模型口径；返回 (订阅键, instrumentId) 列表。"""
    keys: list[tuple[tuple[str, str, str], str]] = []
    for instrument_id_value, symbol in parsed:
        _, resolved = _resolve_model_aggregation(models, symbol, aggregation)
        keys.append(((symbol, period, resolved), instrument_id_value))
    return keys


@router.get("/sources/mt5/stream")
async def stream(
    instruments: str,
    period: str,
    request: Request,
    aggregation: BarAggregation | None = None,
):
    """一个连接承载一组品种的实时 K 线；周期与口径是连接参数，帧只带 instrumentId。"""
    state = request.app.state
    if period not in SUPPORTED_PERIODS:
        return _error("UNSUPPORTED_CAPABILITY", f"unsupported period: {period}", 400)
    try:
        parsed = _parse_instruments(instruments)
    except ValueError as exc:
        return _error("INVALID_REQUEST", str(exc), 400)

    try:
        resolved = _resolve_stream_keys(_market_models(state), parsed, period, aggregation)
    except ValueError as exc:
        return _error("UNSUPPORTED_CAPABILITY", str(exc), 400)

    hub: StreamHub = state.hub
    aggregator: Aggregator = state.aggregator
    settings: Settings = state.settings
    # MT5 品种名大小写敏感，直接使用请求里的品种名，不做大小写归一
    subscriptions = [
        (key, hub.register(key))
        for key, _ in resolved
    ]
    for key, _ in subscriptions:
        aggregator.ensure(key, resnapshot=True)

    async def event_stream():
        sink: asyncio.Queue[RingEntry] = asyncio.Queue()
        pumps = [asyncio.create_task(_pump(queue, sink)) for _, queue in subscriptions]
        # hello 固定占序号 0，其后数据帧从 1 递增。
        seq = 1
        try:
            yield _sse_data(
                hello_payload(
                    tuple(instrument_id_value for _, instrument_id_value in resolved),
                    settings.snapshot_bars,
                )
            )
            while True:
                try:
                    entry = await asyncio.wait_for(
                        sink.get(), timeout=settings.sse_keepalive_seconds
                    )
                except asyncio.TimeoutError:
                    yield _sse_data(ping_payload(seq))
                    seq += 1
                    continue
                yield _sse_data(frame_payload(entry.frame, seq))
                seq += 1
        finally:
            for pump in pumps:
                pump.cancel()
            for key, queue in subscriptions:
                hub.unregister(key, queue)
                aggregator.release(key)

    return StreamingResponse(event_stream(), media_type="text/event-stream", headers=_SSE_HEADERS)


@router.get("/sources/mt5/quotes")
async def quotes(instruments: str, request: Request):
    """报价是日线实时流的投影：最新价与昨收，不引入第二条上游查询路径。"""
    state = request.app.state
    gateway: Mt5Gateway = state.gateway
    try:
        parsed = _parse_instruments(instruments)
    except ValueError as exc:
        return _error("INVALID_REQUEST", str(exc), 400)

    models = _market_models(state)
    try:
        resolved = _resolve_stream_keys(models, parsed, "D", None)
    except ValueError as exc:
        return _error("UNSUPPORTED_CAPABILITY", str(exc), 400)

    hub: StreamHub = state.hub
    aggregator: Aggregator = state.aggregator
    settings: Settings = state.settings
    subscriptions = [(key, hub.register(key)) for key, _ in resolved]
    for key, _ in subscriptions:
        aggregator.ensure(key, resnapshot=True)

    projection = QuoteProjection()
    # 对齐口径会把尾部压到一根（Exness 的 ny-close 并入周日短棒），
    # 建连时先用历史日线补齐基准，否则投影永远凑不出「最新价 + 昨收」。
    try:
        offset = await state.clock.ensure_fresh()
    except Exception:  # noqa: BLE001 — 偏移取不到时按 0 兜底，不阻断连接建立
        offset = 0
    for (symbol, _, aggregation), instrument_id_value in resolved:
        body = BarRequest(
            sourceId=SOURCE_ID,
            instrument=InstrumentReference(id=instrument_id_value, symbol=symbol),
            period="D",
            limit=QUOTE_SEED_BARS,
            aggregation=aggregation,
        )
        try:
            seeded = await _load_by_aggregation(gateway, body, aggregation, offset)
        except Exception:  # noqa: BLE001 — 基准缺一根仍可由后续实时帧补足
            continue
        projection.seed(instrument_id_value, seeded)

    async def event_stream():
        sink: asyncio.Queue[RingEntry] = asyncio.Queue()
        pumps = [asyncio.create_task(_pump(queue, sink)) for _, queue in subscriptions]
        # hello 固定占序号 0，其后数据帧从 1 递增。
        seq = 1
        try:
            yield _sse_data(
                hello_payload(tuple(instrument_id_value for _, instrument_id_value in resolved), 0)
            )
            while True:
                try:
                    entry = await asyncio.wait_for(
                        sink.get(), timeout=settings.sse_keepalive_seconds
                    )
                except asyncio.TimeoutError:
                    yield _sse_data(ping_payload(seq))
                    seq += 1
                    continue
                quote = projection.push(entry.frame, seq)
                if quote is not None:
                    yield _sse_data(quote)
                    seq += 1
        finally:
            for pump in pumps:
                pump.cancel()
            for key, queue in subscriptions:
                hub.unregister(key, queue)
                aggregator.release(key)

    return StreamingResponse(event_stream(), media_type="text/event-stream", headers=_SSE_HEADERS)


@router.get("/sources/mt5/ticks/stream")
async def ticks_stream(symbol: str, request: Request):
    """单连接固定订阅一个 symbol 的逐笔 tick 流；tick 与 period / aggregation 无关。

    新订阅只推送建立之后的 tick；断线重连凭 Last-Event-ID 从环形缓冲补帧。
    """
    state = request.app.state
    if not symbol.strip():
        return _error("INVALID_REQUEST", "symbol is required", 400)

    hub: StreamHub = state.hub
    tick_aggregator: TickAggregator = state.tick_aggregator
    settings: Settings = state.settings
    # MT5 品种名大小写敏感，直接使用请求的品种名，不做大小写归一
    normalized = symbol.strip()
    key = tick_stream_key(normalized)

    last_id_raw = request.headers.get("last-event-id")
    last_id = int(last_id_raw) if last_id_raw and last_id_raw.isdigit() else None

    queue = hub.register(key)
    # 新订阅从当前位置开始（tick 无历史快照）；重连凭 Last-Event-ID 补帧
    base_seq = last_id if last_id is not None else hub.last_seq(key)
    tick_aggregator.ensure(normalized)

    async def event_stream():
        try:
            last_sent = base_seq
            for entry in hub.replay(key, last_sent):
                last_sent = entry.seq
                yield _sse_chunk(entry)
            while True:
                try:
                    entry = await asyncio.wait_for(
                        queue.get(), timeout=settings.sse_keepalive_seconds
                    )
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                if entry.seq <= last_sent:
                    continue  # 重放与队列重叠去重
                last_sent = entry.seq
                yield _sse_chunk(entry)
        finally:
            hub.unregister(key, queue)
            tick_aggregator.release(normalized)

    return StreamingResponse(event_stream(), media_type="text/event-stream", headers=_SSE_HEADERS)


def _sse_chunk(entry: RingEntry) -> str:
    """单流帧 → 带 id 的 SSE 报文（供 Last-Event-ID 重放）。"""
    payload = json.dumps(frame_payload(entry.frame, entry.seq), ensure_ascii=False)
    return f"id: {entry.seq}\ndata: {payload}\n\n"
