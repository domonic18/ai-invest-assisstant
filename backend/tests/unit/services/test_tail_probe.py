"""尾盘试探进场的 gate 与候选筛选测试。

覆盖：指数状态计算（数据不足 / 尾盘创新低 / 回升幅度）、市场 gate 的四条拒绝
路径（缺指数分时、指数未企稳、尾盘创新低、跌停家数超限、广度过弱）、
候选过滤（ST / 北交所 / 涨跌停封板 / 近涨跌停 / 流动性不足 / 量能基线缺失）。
"""

from app.services.trading import tail_probe as tp


def _bars(closes: list[tuple[str, float]]) -> list[list[object]]:
    return [[t, c, 1000.0] for t, c in closes]


def _row(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "code": "600000",
        "exchange": "sh",
        "name": "浦发银行",
        "price": 10.2,
        "prev_close": 10.0,
        "open": 10.0,
        "high": 10.3,
        "low": 9.9,
        "change_pct": 2.0,
        "volume": 10_000_000.0,
        "amount": 100_000_000.0,
        "limit_pct": 10.0,
        "is_st": False,
        "sealed_limit_up": False,
        "sealed_limit_down": False,
    }
    base.update(overrides)
    return base


def _states() -> dict[str, tp.IndexState]:
    """两只均已企稳的指数状态。"""
    return {
        code: tp.IndexState(
            code=code,
            last_time="14:50",
            last_close=100.0,
            day_low=99.0,
            window_low=99.5,
            rebound_pct=1.0,
            bars=240,
        )
        for code in tp.INDEX_CODES
    }


def test_index_state_requires_coverage_to_probe_time() -> None:
    assert tp.index_state("sz399006", []) is None
    assert tp.index_state("sz399006", _bars([("14:30", 100.0)])) is None


def test_index_state_computes_rebound_and_window_low() -> None:
    bars = _bars([("13:00", 101.0), ("14:10", 99.0), ("14:40", 99.5), ("14:50", 100.0)])
    state = tp.index_state("sz399006", bars)
    assert state is not None
    assert state.day_low == 99.0
    assert state.window_low == 99.0  # 14:10 的 99.0 落在尾盘窗口内
    assert state.rebound_pct == 1.01


def test_market_gate_rejects_missing_index() -> None:
    gate = tp.evaluate_market_gate({"sz399006": _states()["sz399006"]}, {"up_count": 10})
    assert not gate.passed
    assert gate.reason == "index_data_missing"


def test_market_gate_rejects_index_not_stabilized() -> None:
    states = _states()
    weak = states["sz399006"]
    states["sz399006"] = tp.IndexState(
        code=weak.code,
        last_time=weak.last_time,
        last_close=weak.last_close,
        day_low=weak.day_low,
        window_low=weak.window_low,
        rebound_pct=0.1,
        bars=weak.bars,
    )
    gate = tp.evaluate_market_gate(states, {"up_count": 10, "down_count": 10})
    assert not gate.passed
    assert gate.reason == "index_not_stabilized"


def test_market_gate_rejects_new_low_in_tail_window() -> None:
    states = _states()
    broken = states["sh000001"]
    states["sh000001"] = tp.IndexState(
        code=broken.code,
        last_time=broken.last_time,
        last_close=99.0,
        day_low=99.0,
        window_low=99.5,
        rebound_pct=1.0,
        bars=broken.bars,
    )
    gate = tp.evaluate_market_gate(states, {"up_count": 10, "down_count": 10})
    assert not gate.passed
    assert gate.reason == "index_new_low_in_window"


def test_market_gate_rejects_crash_and_weak_breadth() -> None:
    gate = tp.evaluate_market_gate(
        _states(), {"up_count": 561, "down_count": 4379, "limit_down_count": 43}
    )
    assert not gate.passed
    assert gate.reason == "market_crash"

    gate = tp.evaluate_market_gate(
        _states(), {"up_count": 100, "down_count": 1000, "limit_down_count": 3}
    )
    assert not gate.passed
    assert gate.reason == "breadth_weak"


def test_market_gate_passes_on_stabilized_market() -> None:
    gate = tp.evaluate_market_gate(
        _states(), {"up_count": 1766, "down_count": 3641, "limit_down_count": 5}
    )
    assert gate.passed
    assert gate.reason == "passed"


def test_select_candidates_filters_untradable() -> None:
    rows = [
        _row(code="600001", name="ST 安通", is_st=True),
        _row(code="920001", exchange="bj"),
        _row(code="600002", sealed_limit_up=True),
        _row(code="600003", change_pct=9.8),
        _row(code="600004", amount=1_000.0),
        _row(code="600005", low=10.1, price=10.2),  # 回升不足 1%
        _row(code="600099"),  # 无量能基线
        _row(code="600007"),
    ]
    prev = {f"60000{i}": 100_000_000.0 for i in range(1, 8)}
    result = tp.select_candidates(rows, prev)
    assert [c.stock_code for c in result] == ["600007"]


def test_select_candidates_orders_by_rebound_and_caps_top_n() -> None:
    rows = [
        _row(code="600010", price=10.5, low=10.0),
        _row(code="600011", price=11.0, low=10.0),
    ]
    prev = {"600010": 100_000_000.0, "600011": 100_000_000.0}
    result = tp.select_candidates(rows, prev, top_n=1)
    assert [c.stock_code for c in result] == ["600011"]
    assert result[0].rebound_pct == 10.0


def test_select_candidates_records_amount_ratio() -> None:
    result = tp.select_candidates([_row(amount=150_000_000.0)], {"600000": 100_000_000.0})
    assert len(result) == 1
    assert result[0].amount_ratio == 1.5
    assert result[0].detail["vwap"] == 15.0  # 1.5 亿 / 1000 万股
