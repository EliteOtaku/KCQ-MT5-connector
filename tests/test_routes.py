# V1 路由测试：probe/搜索/bars 的 envelope 形状、对齐重采样映射、错误码与 SSE 首帧。

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

from mt5connector.config import Settings
from mt5connector.frames import Bar, SnapshotFrame
from mt5connector.main import create_app
from mt5connector.quotes import QuoteProjection
from conftest import FakeGateway
from fastapi.testclient import TestClient

UTC = timezone.utc


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _h1(start: datetime, hours: int) -> list[Bar]:
    return [
        Bar(_ms(start + timedelta(hours=i)), 1.0 + i, 2.0 + i, 0.5, 1.5 + i, 100, 0.0)
        for i in range(hours)
    ]



def _weekday_h1(start: datetime, end: datetime) -> list[Bar]:
    """生成 [start, end) 内的工作日整点 H1：模拟经纪商周末闭市（无周六周日 bar）。"""
    bars: list[Bar] = []
    cursor = start
    while cursor < end:
        if cursor.weekday() < 5:
            bars.append(Bar(_ms(cursor), 1.0, 2.0, 0.5, 1.5, 100, 0.0))
        cursor += timedelta(hours=1)
    return bars


def _flat_h1(start: datetime, close: float, hours: int = 24) -> list[Bar]:
    """定收盘价的连续 H1；用于按交易日边界压成日线时断言确定值。"""
    return [
        Bar(_ms(start + timedelta(hours=i)), 1.0, 2.0, 0.5, close, 100, 0.0)
        for i in range(hours)
    ]
def test_probe_reports_online_with_alignment(client: TestClient):
    resp = client.get("/api/v2/market-data/sources/mt5/probe")

    assert resp.status_code == 200
    body = resp.json()
    assert body["data"]["protocolVersion"] == "2"
    assert body["data"]["status"] == "online"
    assert body["data"]["alignment"]["enabled"] is True  # 默认对齐开启（UTC）
    assert body["data"]["alignment"]["anchor"] == "utc"
    assert [model["id"] for model in body["data"]["marketModels"]] == ["MT5-FX", "MT5-CRYPTO"]
    assert body["data"]["capabilities"]["bars"]["periods"][0] == "1"
    assert body["data"]["capabilities"]["liveBars"] is True
    assert "requestId" in body


def test_probe_offline_when_terminal_unavailable(fake_gateway: FakeGateway):
    fake_gateway.connected = False
    app = create_app(settings=Settings(), gateway=fake_gateway)
    with TestClient(app) as offline_client:
        resp = offline_client.get("/api/v2/market-data/sources/mt5/probe")

    assert resp.status_code == 200
    body = resp.json()
    assert body["data"]["status"] == "offline"
    assert body["data"]["alignment"]["enabled"] is False


def test_search_returns_instrument_descriptors(client: TestClient):
    resp = client.post(
        "/api/v2/market-data/instruments/search",
        json={"sourceId": "mt5", "keyword": "gold", "limit": 10},
    )

    assert resp.status_code == 200
    items = resp.json()["data"]["items"]
    assert len(items) == 1
    item = items[0]
    assert item["symbol"] == "XAUUSD"
    assert item["sourceId"] == "mt5"
    assert item["marketModelId"] == "MT5-FX"
    assert item["instrumentType"] == "forex"
    assert item["providerRef"] == {"symbol": "XAUUSD"}
    assert "240" in item["capabilities"]["bars"]["periods"]


def test_search_rejects_unknown_instrument_type(client: TestClient):
    resp = client.post(
        "/api/v2/market-data/instruments/search",
        json={"sourceId": "mt5", "keyword": "x", "limit": 5, "instrumentTypes": ["commodity"]},
    )

    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "INVALID_REQUEST"


def test_bars_native_period_applies_measured_offset(fake_gateway: FakeGateway):
    # 服务器领先 UTC 2h：报价 tick 时间 = now-2h → 实测偏移 +120min
    fake_gateway.quote_tick_offset_seconds = 7200
    start = datetime(2026, 8, 17, 0, 0, tzinfo=UTC)
    fake_gateway.rates[("EURUSD", "60")] = _h1(start, 5)
    app = create_app(settings=Settings(), gateway=fake_gateway)
    with TestClient(app) as offset_client:
        resp = offset_client.post(
            "/api/v2/market-data/bars",
            json={
                "sourceId": "mt5",
                "instrument": {"id": "mt5:EURUSD", "symbol": "EURUSD", "exchange": "MT5"},
                "period": "60",
                "adjustment": "none",
                "aggregation": "original",
                "limit": 10,
            },
        )

    assert resp.status_code == 200
    items = resp.json()["data"]["items"]
    # 服务器 00:00 → UTC 前日 22:00
    assert items[0]["timestamp"] == _ms(datetime(2026, 8, 16, 22, 0, tzinfo=UTC))
    assert resp.json()["data"]["timezone"] == "UTC"
    assert resp.json()["data"]["olderData"] == "exhausted"


def test_bars_daily_aligned_resamples_on_utc_boundary(fake_gateway: FakeGateway):
    # 对齐开启：daily 自 H1 按 UTC 自然日重采样
    start = datetime(2026, 8, 16, 0, 0, tzinfo=UTC)
    fake_gateway.rates[("XAUUSD", "60")] = _h1(start, 72)
    app = create_app(settings=Settings(), gateway=fake_gateway)
    with TestClient(app) as daily_client:
        resp = daily_client.post(
            "/api/v2/market-data/bars",
            json={
                "sourceId": "mt5",
                "instrument": {"id": "mt5:XAUUSD", "symbol": "XAUUSD", "exchange": "MT5"},
                "period": "D",
                "adjustment": "none",
                "aggregation": "utc",
                "limit": 10,
            },
        )

    assert resp.status_code == 200
    items = resp.json()["data"]["items"]
    assert [item["timestamp"] for item in items] == [
        _ms(start + timedelta(days=d)) for d in range(3)
    ]
    assert items[0]["volume"] == 24 * 100


def test_bars_europe_traditional_daily_uses_ny_close_day(client, fake_gateway: FakeGateway):
    """ny-close 日线：非加密品种按纽约 17:00 日界自 H1 聚合。

    周开盘（周日 22:00 UTC = 周日 17:00 EST）落在日界上，这 2 小时属于当天完整的交易日，
    因此不再出现「周日短棒」自成一根日线。
    """
    start = datetime(2026, 1, 4, 22, 0, tzinfo=UTC)
    fake_gateway.rates[("XAUUSD", "60")] = _h1(start, 6)

    resp = client.post(
        "/api/v2/market-data/bars",
        json={
            "sourceId": "mt5",
            "instrument": {"id": "mt5:XAUUSD", "symbol": "XAUUSD", "exchange": "MT5"},
            "period": "D",
            "adjustment": "none",
            "aggregation": "ny-close",
            "limit": 10,
        },
    )

    assert resp.status_code == 200
    body = resp.json()["data"]
    assert body["aggregation"] == "ny-close"
    assert len(body["items"]) == 1
    day = body["items"][0]
    assert day["timestamp"] == _ms(start)
    assert day["open"] == 1.0
    assert day["high"] == 7.0
    assert day["low"] == 0.5
    assert day["close"] == 6.5
    assert day["volume"] == 600.0


def test_bars_ny_close_rejects_crypto(client, fake_gateway: FakeGateway):
    """加密 24/7 是独立市场模型；ny-close 不在其支持列表，必须显式拒绝而不是静默透传。"""
    sunday = datetime(2026, 3, 8, 0, 0, tzinfo=UTC)
    monday = datetime(2026, 3, 9, 0, 0, tzinfo=UTC)
    fake_gateway.rates[("BTCUSD", "D")] = [
        Bar(_ms(sunday), 10.0, 10.6, 9.8, 10.4, 260.0, 0.0),
        Bar(_ms(monday), 10.5, 11.2, 10.2, 11.0, 300.0, 0.0),
    ]

    resp = client.post(
        "/api/v2/market-data/bars",
        json={
            "sourceId": "mt5",
            "instrument": {"id": "mt5:BTCUSD", "symbol": "BTCUSD", "exchange": "MT5"},
            "period": "D",
            "adjustment": "none",
            "aggregation": "ny-close",
            "limit": 10,
        },
    )

    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "UNSUPPORTED_CAPABILITY"


def test_probe_capabilities_report_bar_aggregations(client: TestClient):
    resp = client.get("/api/v2/market-data/sources/mt5/probe")

    aggregations = resp.json()["data"]["capabilities"]["aggregations"]
    assert aggregations == ["original", "utc", "ny-close"]


def test_bars_rejects_aligned_when_alignment_disabled(fake_gateway: FakeGateway):
    app = create_app(settings=Settings(align_mode="off"), gateway=fake_gateway)
    with TestClient(app) as off_client:
        resp = off_client.post(
            "/api/v2/market-data/bars",
            json={
                "sourceId": "mt5",
                "instrument": {"id": "mt5:XAUUSD", "symbol": "XAUUSD", "exchange": "MT5"},
                "period": "D",
                "adjustment": "none",
                "aggregation": "utc",
                "limit": 10,
            },
        )
        probe = off_client.get("/api/v2/market-data/sources/mt5/probe")

    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "UNSUPPORTED_CAPABILITY"
    assert probe.json()["data"]["alignment"]["anchor"] == "off"


def test_bars_rejects_unsupported_period_and_adjustment(client: TestClient):
    base = {
        "sourceId": "mt5",
        "instrument": {"id": "mt5:XAUUSD", "symbol": "XAUUSD", "exchange": "MT5"},
        "adjustment": "none",
        "aggregation": "original",
        "limit": 10,
    }
    resp_period = client.post(
        "/api/v2/market-data/bars", json={**base, "period": "quarterly"}
    )
    assert resp_period.status_code == 400
    assert resp_period.json()["error"]["code"] == "UNSUPPORTED_CAPABILITY"

    resp_adj = client.post(
        "/api/v2/market-data/bars", json={**base, "period": "D", "adjustment": "qfq"}
    )
    assert resp_adj.status_code == 400
    assert resp_adj.json()["error"]["code"] == "UNSUPPORTED_CAPABILITY"


def test_bars_before_timestamp_pagination(fake_gateway: FakeGateway):
    start = datetime(2026, 8, 10, 0, 0, tzinfo=UTC)
    fake_gateway.rates[("EURUSD", "60")] = _h1(start, 48)
    app = create_app(settings=Settings(align_mode="off"), gateway=fake_gateway)
    with TestClient(app) as page_client:
        resp = page_client.post(
            "/api/v2/market-data/bars",
            json={
                "sourceId": "mt5",
                "instrument": {"id": "mt5:EURUSD", "symbol": "EURUSD", "exchange": "MT5"},
                "period": "60",
                "adjustment": "none",
                "aggregation": "original",
                "limit": 2,
                "beforeTimestamp": _ms(datetime(2026, 8, 11, 6, 0, tzinfo=UTC)),
            },
        )

    assert resp.status_code == 200
    items = resp.json()["data"]["items"]
    # 排他上界：最后一根 open < 8/11 06:00，取 2 根
    assert [item["timestamp"] for item in items] == [
        _ms(datetime(2026, 8, 11, 4, 0, tzinfo=UTC)),
        _ms(datetime(2026, 8, 11, 5, 0, tzinfo=UTC)),
    ]


def test_stream_emits_snapshot_frame(fake_gateway: FakeGateway):
    start = datetime(2026, 8, 17, 0, 0, tzinfo=UTC)
    fake_gateway.rates[("XAUUSD", "60")] = _h1(start, 5)
    app = create_app(settings=Settings(), gateway=fake_gateway)
    start_msg, body = asyncio.run(_first_sse_chunk(app))

    headers = {k.decode().lower(): v.decode() for k, v in start_msg["headers"]}
    assert headers["x-accel-buffering"] == "no"
    assert headers["content-type"].startswith("text/event-stream")
    data_line = body.split("\n")[0]

    payload = json.loads(data_line[len("data: "):])
    assert payload["type"] == "snapshot"
    assert payload["instrumentId"] == "mt5:XAUUSD"
    assert len(payload["bars"]) == 2  # 快照含收线 + forming 尾部两根


def test_stream_preserves_symbol_case(fake_gateway: FakeGateway):
    # MT5 品种名大小写敏感：请求的品种名必须原样交给网关，大小写归一取不到数据
    start = datetime(2026, 8, 17, 0, 0, tzinfo=UTC)
    fake_gateway.rates[("XAUUSDm", "60")] = _h1(start, 5)
    app = create_app(settings=Settings(), gateway=fake_gateway)
    _, body = asyncio.run(_first_sse_chunk(app, symbol="XAUUSDm"))

    data_line = body.split("\n")[0]

    payload = json.loads(data_line[len("data: "):])
    assert payload["type"] == "snapshot"
    assert payload["instrumentId"] == "mt5:XAUUSDm"


async def _first_sse_chunk(app, symbol: str = "XAUUSD"):
    """裸 ASGI 调用消费 SSE 首个数据块后取消连接（TestClient/ASGITransport 不支持无限流）。"""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/v2/market-data/sources/mt5/stream",
        "raw_path": b"/api/v2/market-data/sources/mt5/stream",
        "query_string": f"instruments=mt5:{symbol}&period=60&aggregation=original".encode(),
        "root_path": "",
        "server": ("test", 80),
        "client": ("test", 1234),
        "headers": [(b"host", b"test")],
    }

    async def receive():
        # 真实服务器中 receive 会挂起直到断连；立即返回会让
        # listen_for_disconnect 忙转饿死事件循环（无挂起点）。
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    events: list[dict] = []
    first_body = asyncio.Event()

    async def send(message):
        if message["type"] == "http.response.start":
            events.append(message)
        elif message["type"] == "http.response.body" and message.get("body"):
            events.append(message)
            text = message["body"].decode()
            # 状态帧可能先于快照发出，读到 snapshot 数据行为止
            if '"type": "snapshot"' in text or '"type":"snapshot"' in text:
                first_body.set()

    async with app.router.lifespan_context(app):
        task = asyncio.create_task(app(scope, receive, send))
        await asyncio.wait_for(first_body.wait(), timeout=5)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    start_msg = next(m for m in events if m["type"] == "http.response.start")
    snapshot_msg = next(
        m
        for m in events
        if m["type"] == "http.response.body"
        and (b'"type": "snapshot"' in m.get("body", b"") or b'"type":"snapshot"' in m.get("body", b""))
    )
    return start_msg, snapshot_msg["body"].decode()


def test_stream_rejects_unsupported_period(client: TestClient):
    resp = client.get(
        "/api/v2/market-data/sources/mt5/stream",
        params={"instruments": "mt5:XAUUSD", "period": "yearly", "aggregation": "original"},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "UNSUPPORTED_CAPABILITY"


def test_bars_weekend_gaps_do_not_trigger_exhausted(fake_gateway: FakeGateway):
    """周末闭市使翻页窗口根数 < limit 时，按终端事实判定 olderData。

    复现 XAUUSD H1 线上问题：名义 1000 根窗口（span ≈ 43.7 天）内因周末闭市
    （每周 ~49h）+ 日内缺口，实际只有 ~730 根。旧判定用覆盖占比推断，无法区分
    「周末缺口」与「历史到底」；现判定探测取数窗口左侧：窗口外仍有 bar 即继续翻页。
    """
    # 窗口起点 2026-06-29 14:00（beforeTimestamp 减 1048h）；循环在游标
    # 2026-08-12 06:00 处停止生成（FakeGateway 会按 to_server_ms 截掉晚于游标的部分）
    start = datetime(2026, 7, 2, 0, 0, tzinfo=UTC)
    cursor_deadline = datetime(2026, 8, 12, 6, 0, tzinfo=UTC)
    # 构造带周末洞的 H1：仅生成周一 00:00 至周六 00:00（模拟闭市缺口）
    bars: list[Bar] = []
    cursor = start
    while cursor < cursor_deadline and len(bars) < 730:
        if cursor.weekday() < 5:  # 周一至周五每小时一根
            bars.append(Bar(_ms(cursor), 1.0, 2.0, 0.5, 1.5, 100, 0.0))
        cursor += timedelta(hours=1)
    generated = len(bars)
    # 窗口左侧放一根更早的 H1，模拟终端仍有历史；它在取数窗口外，不影响本页条数。
    probe = Bar(_ms(datetime(2026, 6, 29, 13, 0, tzinfo=UTC)), 1.0, 2.0, 0.5, 1.5, 100, 0.0)
    fake_gateway.rates[("EURUSD", "60")] = [probe, *bars]
    app = create_app(settings=Settings(align_mode="off"), gateway=fake_gateway)
    with TestClient(app) as page_client:
        resp = page_client.post(
            "/api/v2/market-data/bars",
            json={
                "sourceId": "mt5",
                "instrument": {"id": "mt5:EURUSD", "symbol": "EURUSD", "exchange": "MT5"},
                "period": "60",
                "adjustment": "none",
                "aggregation": "original",
                "limit": 1000,
                "beforeTimestamp": _ms(datetime(2026, 8, 12, 6, 0, tzinfo=UTC)),
            },
        )

    assert resp.status_code == 200
    body = resp.json()["data"]
    assert len(body["items"]) == generated
    # 窗口外仍有 bar：周末洞是市场休市而非历史见底 → available
    assert body["olderData"] == "available"


def test_bars_low_period_window_probe(fake_gateway: FakeGateway):
    """1 分钟周期不满页时按窗口左侧探测判定，不因 48h 余量占比误判见底。

    复现 SVP 明细场景：1 分钟周期 1000 根只覆盖 16.7h，而含 48h 余量的阈值是
    32.3h，不满页必然 exhausted；现改为探测取数窗口左侧，终端仍有历史即继续。
    """
    friday = datetime(2026, 7, 31, 0, 0, tzinfo=UTC)
    friday_bars = [
        Bar(_ms(friday + timedelta(minutes=i)), 1.0, 2.0, 0.5, 1.5, 1, 0.0)
        for i in range(560)
    ]
    monday = datetime(2026, 8, 3, 0, 0, tzinfo=UTC)
    monday_bars = [
        Bar(_ms(monday + timedelta(minutes=i)), 1.0, 2.0, 0.5, 1.5, 1, 0.0)
        for i in range(120)
    ]
    fake_gateway.rates[("EURUSD", "1")] = [*friday_bars, *monday_bars]
    app = create_app(settings=Settings(align_mode="off"), gateway=fake_gateway)
    with TestClient(app) as page_client:
        resp = page_client.post(
            "/api/v2/market-data/bars",
            json={
                "sourceId": "mt5",
                "instrument": {"id": "mt5:EURUSD", "symbol": "EURUSD", "exchange": "MT5"},
                "period": "1",
                "adjustment": "none",
                "aggregation": "original",
                "limit": 1000,
                "beforeTimestamp": _ms(datetime(2026, 8, 3, 2, 0, tzinfo=UTC)),
            },
        )

    assert resp.status_code == 200
    body = resp.json()["data"]
    # 取数窗口起点为 07-31 09:20：窗口内只有周一 0-2h 的 120 根，周五数据全在窗口外
    assert len(body["items"]) == 120
    # 窗口左侧探测命中周五 09:18-09:19 → 终端仍有更早历史
    assert body["olderData"] == "available"


def test_bars_sparse_history_still_exhausted(fake_gateway: FakeGateway):
    """窗口覆盖占比 <= 阈值（数据真的稀疏/见底）时维持 exhausted 语义。"""
    # 100 根紧贴游标左侧（窗口内），覆盖占比 ~9.5%（< 0.5）——历史确实见底
    start = datetime(2026, 8, 1, 0, 0, tzinfo=UTC)
    fake_gateway.rates[("EURUSD", "60")] = _h1(start, 100)
    app = create_app(settings=Settings(align_mode="off"), gateway=fake_gateway)
    with TestClient(app) as page_client:
        resp = page_client.post(
            "/api/v2/market-data/bars",
            json={
                "sourceId": "mt5",
                "instrument": {"id": "mt5:EURUSD", "symbol": "EURUSD", "exchange": "MT5"},
                "period": "60",
                "adjustment": "none",
                "aggregation": "original",
                "limit": 1000,
                "beforeTimestamp": _ms(datetime(2026, 8, 12, 6, 0, tzinfo=UTC)),
            },
        )

    assert resp.status_code == 200
    body = resp.json()["data"]
    assert len(body["items"]) == 100
    # 100 根只覆盖 ~4 天，占名义窗口（1048h）约 0.4% → exhausted
    assert body["olderData"] == "exhausted"


def test_bars_cursor_on_weekend_still_available(fake_gateway: FakeGateway):
    """游标落在周日 21:00：探路窗口必须跨过周末休市，否则误判见底。

    线上实测（DXY H1）：before=2026-07-12T21:00Z 只返回 720 根（limit 1000）。取数
    窗口左端落在周六 05:00，其前 2 小时全在休市——旧实现只探这一小段，探空即判
    exhausted。72 小时探路窗口跨过周末休市，命中周三至周五的 bar，判定 available。
    """
    before = datetime(2026, 7, 12, 21, 0, tzinfo=UTC)
    fake_gateway.rates[("EURUSD", "60")] = _weekday_h1(
        datetime(2026, 5, 1, 0, 0, tzinfo=UTC), before
    )
    app = create_app(settings=Settings(align_mode="off"), gateway=fake_gateway)
    with TestClient(app) as page_client:
        resp = page_client.post(
            "/api/v2/market-data/bars",
            json={
                "sourceId": "mt5",
                "instrument": {"id": "mt5:EURUSD", "symbol": "EURUSD", "exchange": "MT5"},
                "period": "60",
                "adjustment": "none",
                "aggregation": "original",
                "limit": 1000,
                "beforeTimestamp": _ms(before),
            },
        )

    assert resp.status_code == 200
    body = resp.json()["data"]
    # 窗口 05-30 05:00 起只剩 30 个工作日 → 720 根，不满页
    assert len(body["items"]) == 720
    # 72 小时探路窗口（05-27 05:00 起）命中更早的 bar → 休市不是见底
    assert body["olderData"] == "available"


def test_bars_long_closure_falls_back_to_14_day_probe(fake_gateway: FakeGateway):
    """72 小时探不到时用 14 天探路窗口兜底：节假日连休超过 3 天仍判 available。"""
    before = datetime(2026, 7, 12, 21, 0, tzinfo=UTC)
    # 05-16..05-27 有数据，05-27..06-01 是长休市（节假日连休），06-01 起恢复
    deep = _weekday_h1(
        datetime(2026, 5, 1, 0, 0, tzinfo=UTC), datetime(2026, 5, 27, 3, 0, tzinfo=UTC)
    )
    recent = _weekday_h1(datetime(2026, 6, 1, 0, 0, tzinfo=UTC), before)
    fake_gateway.rates[("EURUSD", "60")] = [*deep, *recent]
    app = create_app(settings=Settings(align_mode="off"), gateway=fake_gateway)
    with TestClient(app) as page_client:
        resp = page_client.post(
            "/api/v2/market-data/bars",
            json={
                "sourceId": "mt5",
                "instrument": {"id": "mt5:EURUSD", "symbol": "EURUSD", "exchange": "MT5"},
                "period": "60",
                "adjustment": "none",
                "aggregation": "original",
                "limit": 1000,
                "beforeTimestamp": _ms(before),
            },
        )

    assert resp.status_code == 200
    body = resp.json()["data"]
    assert len(body["items"]) == 720
    # 72 小时窗口（05-27 05:00 起）为空，14 天窗口（05-16 05:00 起）命中 → available
    assert body["olderData"] == "available"


def test_bars_both_probe_windows_empty_still_exhausted(fake_gateway: FakeGateway):
    """72 小时与 14 天两段探路窗口都为空时才判 exhausted。"""
    before = datetime(2026, 7, 12, 21, 0, tzinfo=UTC)
    # 历史起点 06-01，晚于取数窗口左端 05-30 05:00：两段探路窗口内都没有 bar
    fake_gateway.rates[("EURUSD", "60")] = _weekday_h1(
        datetime(2026, 6, 1, 0, 0, tzinfo=UTC), before
    )
    app = create_app(settings=Settings(align_mode="off"), gateway=fake_gateway)
    with TestClient(app) as page_client:
        resp = page_client.post(
            "/api/v2/market-data/bars",
            json={
                "sourceId": "mt5",
                "instrument": {"id": "mt5:EURUSD", "symbol": "EURUSD", "exchange": "MT5"},
                "period": "60",
                "adjustment": "none",
                "aggregation": "original",
                "limit": 1000,
                "beforeTimestamp": _ms(before),
            },
        )

    assert resp.status_code == 200
    body = resp.json()["data"]
    assert len(body["items"]) == 720
    assert body["olderData"] == "exhausted"


def test_bars_default_aggregation_follows_brand(fake_gateway: FakeGateway):
    """缺省 aggregation 按品牌解析：Exness 默认修正口径，非 Exness 默认原生；显式传值覆盖默认。"""
    sunday = datetime(2026, 3, 8, 0, 0, tzinfo=UTC)
    monday = datetime(2026, 3, 9, 0, 0, tzinfo=UTC)
    fake_gateway.rates[("XAUUSD", "D")] = [
        Bar(_ms(sunday), 10.0, 10.6, 9.8, 10.4, 5.0, 0.0),
        Bar(_ms(monday), 10.5, 11.2, 10.2, 11.0, 300.0, 0.0),
    ]
    # 修正口径的日线自 H1 按纽约 17:00 日界聚合：给一段周开盘起的连续 H1
    day_start = datetime(2026, 1, 4, 22, 0, tzinfo=UTC)
    fake_gateway.rates[("XAUUSD", "60")] = _h1(day_start, 6)

    def _request(**extra):
        payload = {
            "sourceId": "mt5",
            "instrument": {"id": "mt5:XAUUSD", "symbol": "XAUUSD", "exchange": "MT5"},
            "period": "D",
            "adjustment": "none",
            "limit": 10,
        }
        payload.update(extra)
        return payload

    # Exness 品牌：缺省 → ny-close，周日短棒并入周一
    with TestClient(create_app(settings=Settings(), gateway=fake_gateway)) as c:
        resp = c.post("/api/v2/market-data/bars", json=_request())
    assert resp.json()["data"]["aggregation"] == "ny-close"
    assert len(resp.json()["data"]["items"]) == 1
    # 周开盘那一根日线：时间戳 = 交易日界（周日 17:00 EST = 22:00 UTC），OHLC 来自 H1
    assert resp.json()["data"]["items"][0]["timestamp"] == _ms(day_start)
    assert resp.json()["data"]["items"][0]["close"] == 6.5

    # 非 Exness 品牌：缺省 → original，周日 bar 保留
    fake_gateway.is_exness = False
    with TestClient(create_app(settings=Settings(), gateway=fake_gateway)) as c:
        resp = c.post("/api/v2/market-data/bars", json=_request())
    body = resp.json()["data"]
    assert body["aggregation"] == "original"
    assert len(body["items"]) == 2

    # 显式传值覆盖品牌默认：Exness 下显式 original 拿原生序列
    fake_gateway.is_exness = True
    with TestClient(create_app(settings=Settings(), gateway=fake_gateway)) as c:
        resp = c.post("/api/v2/market-data/bars", json=_request(aggregation="original"))
    assert resp.json()["data"]["aggregation"] == "original"
    assert len(resp.json()["data"]["items"]) == 2


def test_bars_rejects_aligned_when_alignment_disabled(fake_gateway: FakeGateway):
    app = create_app(settings=Settings(align_mode="off"), gateway=fake_gateway)
    with TestClient(app) as off_client:
        resp = off_client.post(
            "/api/v2/market-data/bars",
            json={
                "sourceId": "mt5",
                "instrument": {"id": "mt5:XAUUSD", "symbol": "XAUUSD", "exchange": "MT5"},
                "period": "D",
                "adjustment": "none",
                "aggregation": "utc",
                "limit": 10,
            },
        )
        probe = off_client.get("/api/v2/market-data/sources/mt5/probe")

    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "UNSUPPORTED_CAPABILITY"
    assert probe.json()["data"]["alignment"]["anchor"] == "off"


def test_bars_rejects_unsupported_period_and_adjustment(client: TestClient):
    base = {
        "sourceId": "mt5",
        "instrument": {"id": "mt5:XAUUSD", "symbol": "XAUUSD", "exchange": "MT5"},
        "adjustment": "none",
        "aggregation": "original",
        "limit": 10,
    }
    resp_period = client.post(
        "/api/v2/market-data/bars", json={**base, "period": "quarterly"}
    )
    assert resp_period.status_code == 400
    assert resp_period.json()["error"]["code"] == "UNSUPPORTED_CAPABILITY"

    resp_adj = client.post(
        "/api/v2/market-data/bars", json={**base, "period": "D", "adjustment": "qfq"}
    )
    assert resp_adj.status_code == 400
    assert resp_adj.json()["error"]["code"] == "UNSUPPORTED_CAPABILITY"


def test_bars_before_timestamp_pagination(fake_gateway: FakeGateway):
    start = datetime(2026, 8, 10, 0, 0, tzinfo=UTC)
    fake_gateway.rates[("EURUSD", "60")] = _h1(start, 48)
    app = create_app(settings=Settings(align_mode="off"), gateway=fake_gateway)
    with TestClient(app) as page_client:
        resp = page_client.post(
            "/api/v2/market-data/bars",
            json={
                "sourceId": "mt5",
                "instrument": {"id": "mt5:EURUSD", "symbol": "EURUSD", "exchange": "MT5"},
                "period": "60",
                "adjustment": "none",
                "aggregation": "original",
                "limit": 2,
                "beforeTimestamp": _ms(datetime(2026, 8, 11, 6, 0, tzinfo=UTC)),
            },
        )

    assert resp.status_code == 200
    items = resp.json()["data"]["items"]
    # 排他上界：最后一根 open < 8/11 06:00，取 2 根
    assert [item["timestamp"] for item in items] == [
        _ms(datetime(2026, 8, 11, 4, 0, tzinfo=UTC)),
        _ms(datetime(2026, 8, 11, 5, 0, tzinfo=UTC)),
    ]


def test_stream_emits_snapshot_frame(fake_gateway: FakeGateway):
    start = datetime(2026, 8, 17, 0, 0, tzinfo=UTC)
    fake_gateway.rates[("XAUUSD", "60")] = _h1(start, 5)
    app = create_app(settings=Settings(), gateway=fake_gateway)
    start_msg, body = asyncio.run(_first_sse_chunk(app))

    headers = {k.decode().lower(): v.decode() for k, v in start_msg["headers"]}
    assert headers["x-accel-buffering"] == "no"
    assert headers["content-type"].startswith("text/event-stream")
    data_line = body.split("\n")[0]

    payload = json.loads(data_line[len("data: "):])
    assert payload["type"] == "snapshot"
    assert payload["instrumentId"] == "mt5:XAUUSD"
    assert len(payload["bars"]) == 2  # 快照含收线 + forming 尾部两根


def test_stream_preserves_symbol_case(fake_gateway: FakeGateway):
    # MT5 品种名大小写敏感：请求的品种名必须原样交给网关，大小写归一取不到数据
    start = datetime(2026, 8, 17, 0, 0, tzinfo=UTC)
    fake_gateway.rates[("XAUUSDm", "60")] = _h1(start, 5)
    app = create_app(settings=Settings(), gateway=fake_gateway)
    _, body = asyncio.run(_first_sse_chunk(app, symbol="XAUUSDm"))

    data_line = body.split("\n")[0]

    payload = json.loads(data_line[len("data: "):])
    assert payload["type"] == "snapshot"
    assert payload["instrumentId"] == "mt5:XAUUSDm"


async def _first_sse_chunk(app, symbol: str = "XAUUSD"):
    """裸 ASGI 调用消费 SSE 首个数据块后取消连接（TestClient/ASGITransport 不支持无限流）。"""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/v2/market-data/sources/mt5/stream",
        "raw_path": b"/api/v2/market-data/sources/mt5/stream",
        "query_string": f"instruments=mt5:{symbol}&period=60&aggregation=original".encode(),
        "root_path": "",
        "server": ("test", 80),
        "client": ("test", 1234),
        "headers": [(b"host", b"test")],
    }

    async def receive():
        # 真实服务器中 receive 会挂起直到断连；立即返回会让
        # listen_for_disconnect 忙转饿死事件循环（无挂起点）。
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    events: list[dict] = []
    first_body = asyncio.Event()

    async def send(message):
        if message["type"] == "http.response.start":
            events.append(message)
        elif message["type"] == "http.response.body" and message.get("body"):
            events.append(message)
            text = message["body"].decode()
            # 状态帧可能先于快照发出，读到 snapshot 数据行为止
            if '"type": "snapshot"' in text or '"type":"snapshot"' in text:
                first_body.set()

    async with app.router.lifespan_context(app):
        task = asyncio.create_task(app(scope, receive, send))
        await asyncio.wait_for(first_body.wait(), timeout=5)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    start_msg = next(m for m in events if m["type"] == "http.response.start")
    snapshot_msg = next(
        m
        for m in events
        if m["type"] == "http.response.body"
        and (b'"type": "snapshot"' in m.get("body", b"") or b'"type":"snapshot"' in m.get("body", b""))
    )
    return start_msg, snapshot_msg["body"].decode()


def test_stream_rejects_unsupported_period(client: TestClient):
    resp = client.get(
        "/api/v2/market-data/sources/mt5/stream",
        params={"instruments": "mt5:XAUUSD", "period": "yearly", "aggregation": "original"},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "UNSUPPORTED_CAPABILITY"




def test_bars_europe_traditional_4h_resamples_on_ny_close_boundary(client, fake_gateway: FakeGateway):
    """ny-close 4h：自 H1 按 NY-close 日界（EST 22:00 UTC）聚合，非 UTC 0/4 边界。"""
    # 冬令时（1 月）：NY 日界 17:00 EST = 22:00 UTC；从 22:00 UTC 起 7 根 H1 跨两个 4h 桶
    start = datetime(2026, 1, 5, 22, 0, tzinfo=UTC)
    fake_gateway.rates[("XAUUSD", "60")] = _h1(start, 7)

    resp = client.post(
        "/api/v2/market-data/bars",
        json={
            "sourceId": "mt5",
            "instrument": {"id": "mt5:XAUUSD", "symbol": "XAUUSD", "exchange": "MT5"},
            "period": "240",
            "adjustment": "none",
            "aggregation": "ny-close",
            "limit": 10,
        },
    )

    assert resp.status_code == 200
    body = resp.json()["data"]
    assert body["aggregation"] == "ny-close"
    assert [item["timestamp"] for item in body["items"]] == [
        _ms(datetime(2026, 1, 5, 22, 0, tzinfo=UTC)),
        _ms(datetime(2026, 1, 6, 2, 0, tzinfo=UTC)),
    ]
    # 首桶含 22:00/23:00/00:00/01:00 四根 H1；次桶 02:00 起当前 3 根
    assert body["items"][0]["volume"] == 400
    assert body["items"][1]["volume"] == 300


def test_bars_europe_traditional_intraday_keeps_sunday_bars(client, fake_gateway: FakeGateway):
    """ny-close 日内周期（60min）：周日/周一交界棒保留原样，不做日线式合并。"""
    fake_gateway.rates[("XAUUSD", "60")] = [
        Bar(_ms(datetime(2026, 3, 8, 23, 0, tzinfo=UTC)), 10.0, 10.5, 9.9, 10.2, 30.0, 0.0),
        Bar(_ms(datetime(2026, 3, 9, 0, 0, tzinfo=UTC)), 10.2, 10.8, 10.1, 10.6, 200.0, 0.0),
    ]

    resp = client.post(
        "/api/v2/market-data/bars",
        json={
            "sourceId": "mt5",
            "instrument": {"id": "mt5:XAUUSD", "symbol": "XAUUSD", "exchange": "MT5"},
            "period": "60",
            "adjustment": "none",
            "aggregation": "ny-close",
            "limit": 10,
        },
    )

    assert resp.status_code == 200
    items = resp.json()["data"]["items"]
    assert len(items) == 2
    assert items[0]["timestamp"] == _ms(datetime(2026, 3, 8, 23, 0, tzinfo=UTC))
    assert items[1]["timestamp"] == _ms(datetime(2026, 3, 9, 0, 0, tzinfo=UTC))


# ── trading-calendar ──


def _cal_body(symbol: str, anchor: int, count: int) -> dict:
    return {
        "sourceId": "mt5",
        "instrument": {"id": f"mt5:{symbol}", "symbol": symbol, "exchange": "MT5"},
        "period": "60",
        "adjustment": "none",
        "anchorTimestamp": anchor,
        "count": count,
    }


def test_trading_calendar_crypto_is_linear(client: TestClient):
    """BTCUSD 24/7：未来槽位按周期步长线性外推，无周末缺口。"""
    anchor = _ms(datetime(2026, 9, 25, 12, 0, tzinfo=UTC))  # 周五
    resp = client.post(
        "/api/v2/market-data/trading-calendar",
        json=_cal_body("BTCUSD", anchor, 48),
    )

    assert resp.status_code == 200
    body = resp.json()["data"]
    assert body["anchorTimestamp"] == anchor
    ts = body["futureTimestamps"]
    assert len(ts) == 48
    assert ts[0] == anchor + 3_600_000
    # 周六槽位照常存在（24/7 不跳周末）：anchor+24h 落在周六 12:00
    assert anchor + 24 * 3_600_000 in ts


def test_trading_calendar_forex_skips_weekend(client: TestClient):
    """XAUUSD 24/5：从周五 anchor 外推 120 槽（≈2.5 天数据量）跨周末，
    周六/周日槽位全部缺席，周一恢复。"""
    anchor = _ms(datetime(2026, 9, 25, 12, 0, tzinfo=UTC))  # 周五 12:00 UTC
    resp = client.post(
        "/api/v2/market-data/trading-calendar",
        json=_cal_body("XAUUSD", anchor, 120),
    )

    assert resp.status_code == 200
    ts = resp.json()["data"]["futureTimestamps"]
    assert len(ts) == 120
    weekdays = {datetime.fromtimestamp(t / 1000, tz=UTC).weekday() for t in ts}
    assert 5 not in weekdays  # 周六
    assert 6 not in weekdays  # 周日
    # 末尾已推进到下周（跨过周末）
    assert max(ts) > anchor + 3 * 86_400_000


def test_trading_calendar_caps_at_count(client: TestClient):
    """响应槽数恒 ≤ count（引擎对超长响应整包丢弃）。"""
    anchor = _ms(datetime(2026, 9, 25, 12, 0, tzinfo=UTC))
    resp = client.post(
        "/api/v2/market-data/trading-calendar",
        json=_cal_body("XAUUSD", anchor, 24),
    )

    body = resp.json()["data"]
    assert len(body["futureTimestamps"]) <= 24


def test_trading_calendar_rejects_bad_source_and_period(client: TestClient):
    anchor = _ms(datetime(2026, 9, 25, 12, 0, tzinfo=UTC))

    resp = client.post(
        "/api/v2/market-data/trading-calendar", json=_cal_body("BTCUSD", anchor, 10)
    | {"sourceId": "other"}
    )
    assert resp.status_code == 400

    body = _cal_body("BTCUSD", anchor, 10)
    body["period"] = "2h"
    resp = client.post("/api/v2/market-data/trading-calendar", json=body)
    assert resp.status_code == 400


def test_probe_and_descriptor_declare_trading_calendar(client: TestClient):
    """引擎三重 capability 门（source/instrument/provider）需要两端都声明。"""
    probe = client.get("/api/v2/market-data/sources/mt5/probe").json()["data"]
    assert probe["capabilities"]["tradingCalendar"] is True

    search = client.post(
        "/api/v2/market-data/instruments/search",
        json={"sourceId": "mt5", "keyword": "gold", "limit": 5},
    ).json()["data"]
    assert search["items"][0]["capabilities"]["tradingCalendar"] is True

async def _collect_sse(app, path: str, query: str, complete, timeout: float = 5.0) -> str:
    """裸 ASGI 调用收集 SSE 输出直到 complete(全文) 为真；TestClient 不支持无限流。"""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "root_path": "",
        "server": ("test", 80),
        "client": ("test", 1234),
        "headers": [(b"host", b"test")],
    }
    chunks: list[str] = []
    reached = asyncio.Event()

    async def receive():
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            chunks.append(message["body"].decode())
            if complete("".join(chunks)):
                reached.set()

    async with app.router.lifespan_context(app):
        task = asyncio.create_task(app(scope, receive, send))
        await asyncio.wait_for(reached.wait(), timeout=timeout)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    return "".join(chunks)


def test_stream_serves_multiple_instruments(fake_gateway: FakeGateway):
    start = datetime(2026, 8, 17, 0, 0, tzinfo=UTC)
    fake_gateway.rates[("XAUUSD", "60")] = _h1(start, 5)
    fake_gateway.rates[("EURUSD", "60")] = _h1(start, 5)
    app = create_app(settings=Settings(), gateway=fake_gateway)

    body = asyncio.run(
        _collect_sse(
            app,
            "/api/v2/market-data/sources/mt5/stream",
            "instruments=mt5:XAUUSD,mt5:EURUSD&period=60&aggregation=original",
            lambda text: text.count('"type": "snapshot"') == 2,
        )
    )

    assert '"instrumentId": "mt5:XAUUSD"' in body
    assert '"instrumentId": "mt5:EURUSD"' in body


def test_stream_hello_is_client_compatible(fake_gateway: FakeGateway):
    """首帧 hello 必须能被客户端解析：seq 非负、身份是 instrumentId、ts 是毫秒整数。"""
    start = datetime(2026, 8, 17, 0, 0, tzinfo=UTC)
    fake_gateway.rates[("XAUUSD", "60")] = _h1(start, 5)
    app = create_app(settings=Settings(), gateway=fake_gateway)

    body = asyncio.run(
        _collect_sse(
            app,
            "/api/v2/market-data/sources/mt5/stream",
            "instruments=mt5:XAUUSD&period=60&aggregation=original",
            lambda text: '"type": "hello"' in text,
        )
    )

    line = next(line for line in body.splitlines() if '"type": "hello"' in line)
    payload = json.loads(line[len("data: "):])
    assert payload["seq"] == 0
    assert isinstance(payload["ts"], int)
    assert payload["instruments"] == ["mt5:XAUUSD"]
    assert payload["snapshotSize"] == 2


def test_quotes_project_latest_and_previous_close(fake_gateway: FakeGateway):
    # 日线按 NY-close 日界自 H1 聚合：两段连续 H1 各自压成一根日线（收盘 10 与 11）
    day = datetime(2026, 8, 16, 21, 0, tzinfo=UTC)  # 周日 17:00 EDT，周开盘
    fake_gateway.rates[("XAUUSD", "60")] = _flat_h1(day, 10.0) + _flat_h1(
        day + timedelta(days=1), 11.0
    )
    app = create_app(settings=Settings(), gateway=fake_gateway)

    body = asyncio.run(
        _collect_sse(
            app,
            "/api/v2/market-data/sources/mt5/quotes",
            "instruments=mt5:XAUUSD",
            lambda text: '"type": "quote"' in text,
        )
    )

    line = next(line for line in body.splitlines() if '"type": "quote"' in line)
    payload = json.loads(line[len("data: "):])
    assert payload["instrumentId"] == "mt5:XAUUSD"
    assert payload["quote"]["last"] == 11
    assert payload["quote"]["prevClose"] == 10


def test_quotes_seed_baseline_when_aligned_snapshot_has_single_bar(fake_gateway: FakeGateway):
    """周日短棒并入周一后快照只剩一根，仍靠历史基准推送报价。

    Exness 默认口径 ny-close 会压缩尾部：快照只含周一，投影凑不出
    「最新价 + 昨收」。建连时必须用历史日线补齐前一根。
    """
    # 周五收盘到周开盘之间没有数据；快照只剩最后一天，靠历史补出前一根
    friday = datetime(2026, 8, 14, 21, 0, tzinfo=UTC)
    week_open = datetime(2026, 8, 16, 21, 0, tzinfo=UTC)
    fake_gateway.rates[("XAUUSD", "60")] = _flat_h1(friday, 10.0) + _flat_h1(week_open, 11.0)
    app = create_app(settings=Settings(), gateway=fake_gateway)

    body = asyncio.run(
        _collect_sse(
            app,
            "/api/v2/market-data/sources/mt5/quotes",
            "instruments=mt5:XAUUSD",
            lambda text: '"type": "quote"' in text,
        )
    )

    line = next(line for line in body.splitlines() if '"type": "quote"' in line)
    payload = json.loads(line[len("data: "):])
    assert payload["quote"]["last"] == 11
    assert payload["quote"]["prevClose"] == 10


def test_quote_projection_seed_completes_baseline():
    """注入历史后，仅一根实时快照也能算出最新价与昨收。"""
    day0 = 1_790_000_000_000
    day1 = day0 + 86_400_000
    projection = QuoteProjection()
    projection.seed("mt5:XAUUSD", (Bar(day0, 1, 2, 0.5, 10, 100, 0),))

    quote = projection.push(
        SnapshotFrame("mt5:XAUUSD", (Bar(day1, 1, 2, 0.5, 11, 100, 0),)), 0
    )

    assert quote is not None
    assert quote["quote"]["last"] == 11
    assert quote["quote"]["prevClose"] == 10


def test_quote_projection_without_baseline_returns_none():
    """基准不足两根时返回空且不抛错，等后续帧补足。"""
    projection = QuoteProjection()

    quote = projection.push(
        SnapshotFrame("mt5:XAUUSD", (Bar(1_790_000_000_000, 1, 2, 0.5, 11, 100, 0),)), 0
    )

    assert quote is None


def test_private_network_access_preflight(client: TestClient):
    """公开页面直连本机时 Chrome 的 PNA 预检需要允许头。"""
    resp = client.options(
        "/api/v2/market-data/bars",
        headers={
            "Origin": "https://363045841.github.io",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Private-Network": "true",
        },
    )

    assert resp.status_code == 200
    assert resp.headers.get("access-control-allow-private-network") == "true"
