"""A 股实时行情批量拉取（盘中低延迟供数共享函数）。

消费者：盘中自主执行驻留进程（tick 行情）与盘中计划校准采集器（修正单
前置行情）。计划标的为个位数集合，直拉实时批量接口——落库快照对 60s
tick 太陈旧。主用腾讯源；新浪源曾封禁数据中心出口 IP（403），降级为兜底。
"""

import logging
from typing import Any

import httpx

from collector.spiders.sina_snapshot import fetch_sina_quotes

logger = logging.getLogger(__name__)

_TENCENT_BASE_URL = "https://qt.gtimg.cn"


def to_market_symbol(code: str) -> str:
    """6 位代码 → 沪深符号（6 开头沪市 sh，其余深市 sz）。"""
    return ("sh" if code.startswith("6") else "sz") + code


def fetch_tencent_quotes(codes: list[str]) -> dict[str, dict[str, Any]]:
    """批量拉取腾讯实时快照（阻塞 IO，经 run_in_thread 调用）。

    返回按 6 位代码键控的 ``{name, price, prev_close, change_pct}``；解析失败
    的条目跳过（tick 对缺行情标的不评判）。载荷形如
    ``v_sz002338="51~短名~002338~现价~昨收~今开~..."``，``~`` 分隔。
    """
    if not codes:
        return {}
    url = f"{_TENCENT_BASE_URL}/q={','.join(to_market_symbol(c) for c in codes)}"
    resp = httpx.get(url, timeout=10.0)
    resp.encoding = "GB18030"
    quotes: dict[str, dict[str, Any]] = {}
    for line in resp.text.splitlines():
        if "=" not in line or '"' not in line:
            continue
        var, payload = line.split("=", 1)
        code = var.strip().split("_")[-1].lstrip("shz")
        parts = payload.strip().strip(';').strip('"').split("~")
        if len(parts) < 5:
            continue
        try:
            price = float(parts[3])
            prev_close = float(parts[4])
        except ValueError:
            continue
        if price <= 0 or prev_close <= 0:
            continue
        quotes[code] = {
            "name": parts[1],
            "price": price,
            "prev_close": prev_close,
            "change_pct": round((price - prev_close) / prev_close * 100, 2),
        }
    return quotes


def fetch_realtime_quotes(codes: list[str]) -> dict[str, dict[str, Any]]:
    """实时行情统一入口：腾讯主源，异常或空结果时回退新浪。"""
    try:
        quotes = fetch_tencent_quotes(codes)
    except Exception as exc:  # noqa: BLE001
        logger.warning("腾讯行情拉取失败，回退新浪源: %s", exc)
        quotes = {}
    if quotes:
        return quotes
    fallback = fetch_sina_quotes(codes)
    if not fallback:
        # 双源皆空：驻留进程直调不经 celery，不留采集日志——这里必须喊一声，
        # 否则盘中评判整天静默缺行情（2026-12-09 教训）
        logger.warning("腾讯与新浪行情均无数据 codes=%s，盘中评判将缺行情", codes)
    return fallback
