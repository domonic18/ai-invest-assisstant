"""尾盘试探进场的前兆 gate 与候选筛选（纯计算，无 IO）。

尾盘试探 = T 日收盘前，用**当时可得**的数据判定「是否允许对某些候选做尾盘
试探买入」。本模块只做判定，输入三件套：

- ``rows``：探测时点的全市场快照行（``collector.spiders.sina_market_snapshot``
  产出：现价/涨跌幅/开高低/量额/板块限制阈值/是否涨跌停封板）；
- ``index_bars``：指数分时（``quote_kline_stock_minute``，键为指数代码）；
- ``prev_amounts``：逐票前 N 日成交额均值（``quote_kline_stock_daily`` 聚合）。

判定分两级，任一级不过即不产生候选：

1. **市场 gate**：指数尾盘企稳（较当日低点回升、尾盘窗口未创新低）+ 市场未
   崩盘（跌停家数上限、下跌家数占比上限）——对应「恐慌延续日不试探」；
2. **候选过滤**：可交易（停牌/ST/北交所/涨跌停封板、近涨跌停一律排除）+
   流动性下限 + 尾盘较当日低点回升 + 前 N 日成交额基线可得。

数据不足（缺指数分时、快照为空、历史成交额不足）一律判为拒绝，不做兜底放行。
"""

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

# 探测时点（北京时间）：14:50 落在既有尾盘强检窗口内；14:30 过早，
# 11-26 的指数企稳在 14:30 之后才成立（14:30 时创业板指仍在当日低点附近）。
PROBE_TIME = "14:50"

# 参与市场 gate 的指数：创业板指（候选多在成长股）+ 上证指数（大盘基调）。
INDEX_CODES = ("sz399006", "sh000001")

# 尾盘窗口起点：窗口内创新低视为未企稳。
TAIL_WINDOW_START = "14:00"

# 指数较当日最低回升幅度下限（%）：低于此值说明仍在探底，判定为未企稳。
INDEX_REBOUND_MIN_PCT = 0.3

# 市场未崩盘：跌停家数上限（11-25 恐慌日 43 家、11-26 企稳日 5 家）。
MAX_LIMIT_DOWN_COUNT = 20

# 下跌家数占涨跌家数比例上限（%）：超过视为普跌，判定广度太弱。
DOWN_RATIO_MAX_PCT = 85.0

# 候选当日成交额下限（元）：低于此值尾盘买不进也卖不出。
CAND_MIN_AMOUNT = 50_000_000.0

# 候选较当日最低回升幅度下限（%）。
CAND_REBOUND_MIN_PCT = 1.0

# 单日最多记录候选数。
TOP_N = 50

# 量能基线取前 N 个交易日成交额均值。
PREV_AMOUNT_DAYS = 5


@dataclass(frozen=True)
class IndexState:
    """指数在探测时刻的分时状态。"""

    code: str
    last_time: str
    last_close: float
    day_low: float
    window_low: float
    rebound_pct: float
    bars: int


@dataclass(frozen=True)
class MarketGate:
    """市场 gate 结论（``reason`` 为通过或拒绝原因码）。"""

    passed: bool
    reason: str
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Candidate:
    """一只通过候选过滤的标的（含供后续复盘切片的原始特征）。"""

    stock_code: str
    name: str
    price: float
    change_pct: float
    rebound_pct: float
    amount_ratio: float | None
    detail: dict[str, Any] = field(default_factory=dict)


def index_state(
    code: str,
    bars: list[list[Any]],
    *,
    window_start: str = TAIL_WINDOW_START,
    min_last_time: str = "14:45",
) -> IndexState | None:
    """从当日分钟序列（``[[HH:MM, close, volume], ...]``）算指数的尾盘状态。

    Args:
        code: 指数代码（如 ``sz399006``）。
        bars: 当日分钟序列，按时间升序。
        window_start: 尾盘窗口起点（``HH:MM``），窗口内创新低视为未企稳。
        min_last_time: 序列必须至少覆盖到该时刻，否则判为数据不足返回 None。

    Returns:
        指数状态；数据不足时返回 ``None``。
    """
    if not bars:
        return None
    last_time = str(bars[-1][0])
    if last_time < min_last_time:
        return None
    closes = [float(bar[1]) for bar in bars]
    last_close = closes[-1]
    day_low = min(closes)
    window = [float(bar[1]) for bar in bars if str(bar[0]) >= window_start]
    window_low = min(window) if window else day_low
    rebound_pct = (last_close / day_low - 1) * 100 if day_low > 0 else 0.0
    return IndexState(
        code=code,
        last_time=last_time,
        last_close=last_close,
        day_low=day_low,
        window_low=window_low,
        rebound_pct=round(rebound_pct, 3),
        bars=len(bars),
    )


def evaluate_market_gate(
    states: dict[str, IndexState], breadth: dict[str, int]
) -> MarketGate:
    """市场 gate：指数尾盘企稳 + 市场未崩盘。

    Args:
        states: 指数代码 → 指数状态（缺失的指数判为数据不足）。
        breadth: 涨跌家数统计（``up_count``/``down_count``/``limit_down_count``）。

    Returns:
        gate 结论；``detail`` 保留原始数值供复盘切片。
    """
    detail: dict[str, Any] = {
        "index": {
            code: {
                "last_time": state.last_time,
                "last_close": state.last_close,
                "day_low": state.day_low,
                "window_low": state.window_low,
                "rebound_pct": state.rebound_pct,
                "bars": state.bars,
            }
            for code, state in states.items()
        },
        "breadth": dict(breadth),
    }
    missing = [code for code in INDEX_CODES if code not in states]
    if missing:
        detail["missing_index"] = missing
        return MarketGate(False, "index_data_missing", detail)
    for code, state in states.items():
        if state.rebound_pct < INDEX_REBOUND_MIN_PCT:
            detail["failed_index"] = code
            return MarketGate(False, "index_not_stabilized", detail)
        if state.last_close < state.window_low - 1e-9:
            detail["failed_index"] = code
            return MarketGate(False, "index_new_low_in_window", detail)
    limit_down = int(breadth.get("limit_down_count") or 0)
    if limit_down > MAX_LIMIT_DOWN_COUNT:
        return MarketGate(False, "market_crash", detail)
    up = int(breadth.get("up_count") or 0)
    down = int(breadth.get("down_count") or 0)
    total = up + down
    if total and down / total * 100 > DOWN_RATIO_MAX_PCT:
        return MarketGate(False, "breadth_weak", detail)
    return MarketGate(True, "passed", detail)


def select_candidates(
    rows: Iterable[dict[str, Any]],
    prev_amounts: dict[str, float],
    *,
    top_n: int = TOP_N,
) -> list[Candidate]:
    """从全市场快照行里挑出尾盘试探候选（按尾盘回升幅度降序）。

    过滤口径：可交易（非 ST / 非北交所 / 非涨跌停封板 / 非近涨跌停）、
    流动性达标、较当日低点回升达标、量能基线可得（否则数据不足剔除）。

    Args:
        rows: 快照行（见模块头 ``rows`` 字段说明）。
        prev_amounts: 逐票前 N 日成交额均值（元）。
        top_n: 最多返回多少只。

    Returns:
        候选列表。
    """
    candidates: list[Candidate] = []
    for row in rows:
        if not _tradable(row):
            continue
        price = float(row["price"])
        low = row.get("low")
        if not low or float(low) <= 0:
            continue
        rebound_pct = (price / float(low) - 1) * 100
        if rebound_pct < CAND_REBOUND_MIN_PCT:
            continue
        prev_amount = prev_amounts.get(str(row["code"]))
        if not prev_amount or prev_amount <= 0:
            # 量能基线缺失（新上市 / 日 K 未覆盖）→ 数据不足，不做候选
            continue
        amount = float(row.get("amount") or 0.0)
        if amount < CAND_MIN_AMOUNT:
            continue
        volume = float(row.get("volume") or 0.0)
        vwap = amount / volume if volume > 0 else None
        amount_ratio = round(amount / prev_amount, 3)
        high = row.get("high")
        detail = {
            "price": price,
            "change_pct": row.get("change_pct"),
            "high": float(high) if high else None,
            "low": float(low),
            "open": row.get("open"),
            "prev_close": row.get("prev_close"),
            "vwap": round(vwap, 3) if vwap else None,
            "rebound_pct": round(rebound_pct, 2),
            "amount": amount,
            "prev_amount_5d": round(prev_amount, 2),
            "amount_ratio_5d": amount_ratio,
            "distance_to_high_pct": (
                round((price / float(high) - 1) * 100, 2) if high else None
            ),
        }
        candidates.append(
            Candidate(
                stock_code=str(row["code"]),
                name=str(row.get("name") or ""),
                price=price,
                change_pct=float(row.get("change_pct") or 0.0),
                rebound_pct=round(rebound_pct, 2),
                amount_ratio=amount_ratio,
                detail=detail,
            )
        )
    candidates.sort(key=lambda c: (-c.rebound_pct, -c.change_pct))
    return candidates[:top_n]


def _tradable(row: dict[str, Any]) -> bool:
    """快照行是否可交易（停牌 / ST / 北交所 / 涨跌停封板 / 近涨跌停一律排除）。"""
    price = float(row.get("price") or 0.0)
    if price <= 0:
        return False
    if row.get("is_st"):
        return False
    if row.get("exchange") == "bj":
        return False
    if row.get("sealed_limit_up") or row.get("sealed_limit_down"):
        return False
    limit_pct = float(row.get("limit_pct") or 10.0)
    change_pct = float(row.get("change_pct") or 0.0)
    if abs(change_pct) >= limit_pct - 0.5:
        return False
    return True
