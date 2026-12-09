"""全市场实时快照取数（新浪，akshare 源）。

``ak.stock_zh_a_spot`` 一次拉全市场快照（约 5.5k 只，70 页串行 20-40s），逐票
给出现价/涨跌幅/开高低/量额。盘中广度（涨跌家数、涨跌停家数）与尾盘试探的
候选扫描都从这一份快照派生，不再各拉一次。

本模块只做取数与结构化，不含业务判定（判定见 ``app.services.trading.tail_probe``）。
"""

from __future__ import annotations

import contextlib
import io
from typing import Any

from collector.core.async_helpers import run_in_thread

SPOT_FETCH_TIMEOUT = 120
"""全市场快照拉取上限（秒）：akshare 无请求超时，超时即放弃本轮。"""


def limit_threshold(code: str, name: str) -> float:
    """各板块涨跌幅限制阈值（含 0.5pp 容差）。"""
    if code.startswith("bj"):
        return 29.5
    if code.startswith(("sz30", "sh68")):
        return 19.5
    if "ST" in name:
        return 4.8
    return 9.5


async def fetch_spot_df(timeout: int = SPOT_FETCH_TIMEOUT) -> Any:
    """拉全市场快照 DataFrame（阻塞 IO，经 run_in_thread 调用）。

    Args:
        timeout: 拉取上限（秒）。

    Returns:
        akshare 快照 DataFrame；失败或超时抛异常由调用方降级处理。
    """
    import akshare as ak  # type: ignore[import-untyped]

    # 快照接口无历史：只能落最近交易日，其余日期拒绝以免张冠李戴
    with (
        contextlib.redirect_stdout(io.StringIO()),
        contextlib.redirect_stderr(io.StringIO()),
    ):
        return await run_in_thread(ak.stock_zh_a_spot, timeout=timeout)


def _to_float(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if result != result:  # NaN
        return None
    return result


def snapshot_rows(df: Any) -> list[dict[str, Any]]:
    """快照 DataFrame → 逐票字典（数值化 + 板块涨跌停标记）。

    每行字段：``code``（6 位）、``exchange``（sh/sz/bj）、``name``、``price``、
    ``prev_close``、``open``、``high``、``low``、``change_pct``、``volume``（股）、
    ``amount``（元）、``limit_pct``（板块限制阈值）、``is_st``、
    ``sealed_limit_up``、``sealed_limit_down``。
    """
    rows: list[dict[str, Any]] = []
    for record in df.to_dict("records"):
        raw_code = str(record.get("代码") or "")
        exchange = raw_code[:2] if raw_code[:2] in ("sh", "sz", "bj") else ""
        code = raw_code[2:] if exchange else raw_code
        name = str(record.get("名称") or "")
        price = _to_float(record.get("最新价"))
        prev_close = _to_float(record.get("昨收"))
        if not code or price is None or prev_close is None or price <= 0:
            continue
        high = _to_float(record.get("最高"))
        low = _to_float(record.get("最低"))
        change_pct = _to_float(record.get("涨跌幅"))
        is_st = "ST" in name.upper()
        threshold = limit_threshold(raw_code, name)
        sealed_up = (
            change_pct is not None
            and change_pct >= threshold
            and high is not None
            and abs(price - high) < 1e-6
        )
        sealed_down = (
            change_pct is not None
            and change_pct <= -threshold
            and low is not None
            and abs(price - low) < 1e-6
        )
        rows.append(
            {
                "code": code,
                "exchange": exchange,
                "name": name,
                "price": price,
                "prev_close": prev_close,
                "open": _to_float(record.get("今开")),
                "high": high,
                "low": low,
                "change_pct": change_pct,
                "volume": _to_float(record.get("成交量")),
                "amount": _to_float(record.get("成交额")),
                "limit_pct": threshold,
                "is_st": is_st,
                "sealed_limit_up": sealed_up,
                "sealed_limit_down": sealed_down,
            }
        )
    return rows


def breadth_from_rows(rows: list[dict[str, Any]]) -> dict[str, int]:
    """从快照行统计涨跌家数与涨跌停家数（封板口径同 ``count_breadth``）。"""
    up = down = flat = limit_up = limit_down = 0
    for row in rows:
        change_pct = row.get("change_pct")
        if change_pct is None:
            continue
        if change_pct > 0:
            up += 1
        elif change_pct < 0:
            down += 1
        else:
            flat += 1
        limit_up += int(bool(row.get("sealed_limit_up")))
        limit_down += int(bool(row.get("sealed_limit_down")))
    return {
        "up_count": up,
        "down_count": down,
        "flat_count": flat,
        "limit_up_count": limit_up,
        "limit_down_count": limit_down,
    }
