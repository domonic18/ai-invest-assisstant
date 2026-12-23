"""跨模块共享常量。"""

# 大盘指数代码（新浪格式） -> 名称；collector 指数 K 线采集与
# market 服务共用此清单，新增指数只改这一处
INDEX_CODES: dict[str, str] = {
    "sh000001": "上证指数",
    "sz399001": "深证成指",
    "sz399006": "创业板指",
    "sh000688": "科创50",
}

# 复盘基准指数（多周期复盘超额收益的对比基准）：只纳入指数日 K 采集与新鲜度
# 校验（quote_kline_stock_daily），不进大盘实时快照/指数卡 —— INDEX_CODES
# 保持「大盘四大指数」语义（docs/requirement/09 §4.5/§5）
BENCHMARK_INDEX_CODE = "sh000300"
BENCHMARK_INDEX_NAME = "沪深300"

# 模拟盘盘后同步时刻：仅用于用户文案引导（实际调度在 collector_task seed，
# 任务名 paper_trade_sync_1600 与之对应），改档期时文案与 seed 需一并调整
PAPER_TRADE_SYNC_CUTOFF = "16:00"

# 指数日 K 默认采集集：大盘四大指数 + 复盘基准
INDEX_KLINE_CODES: tuple[str, ...] = (*INDEX_CODES, BENCHMARK_INDEX_CODE)

# 指数/全球指标趋势缩略图取近 N 个收盘点（A 股与全球两路口径一致）
INDEX_TREND_DAYS = 30

# 两市量能对比标的（诊大盘「市场成交额」口径）：上证指数≈沪市全额 +
# 深证综指≈深市全额，分钟累计与交易所官方总额误差 <0.1%（实测 2026-10-15：
# 7744/7755.87 亿、8586/8594 亿）；深证成指只覆盖 500 成分股不可作深市全量。
# 深证综指仅进分钟线采集与对比接口，不进实时快照/前端指数卡。
TURNOVER_COMPARE_CODES: dict[str, str] = {
    "sh000001": "上证指数",
    "sz399106": "深证综指",
}

# K 线周期词汇单一真相源：A 股 time_bucket 聚合（kline_repository.PERIOD_BUCKET，
# daily 直读不聚合）与全球指标 Python 聚合、API 路由校验共用，新增周期只改这一处
KLINE_PERIODS: tuple[str, ...] = (
    "daily",
    "weekly",
    "monthly",
    "quarterly",
    "yearly",
)

# 指数 K 线图扩展标的（K 线展示、AI 技术分析与顶部行情卡；无分钟线，
# 行情卡报价由最近日 K 合成）。
# sh510300 = 沪深300ETF（新浪 ETF 日 K）；CN00Y = 富时A50期指当月连续（东财日 K）
KLINE_CHART_EXTRA_CODES: dict[str, str] = {
    "sh510300": "沪深300ETF",
    "CN00Y": "富时A50",
}

# 全球跟踪指标清单（quote_global_index_daily 的 index_code 域）。
# eastmoney：push2delay ulist 实时快照（secid）；tushare：us_tycr 列名（date/y1..y30）；
# mof：日本财务省日债 CSV（历史回补 spider 自行解析）；yahoo：历史回填专用（symbol 供 spider 映射）
GLOBAL_INDEX_CODES: dict[str, dict[str, str]] = {
    "GC00Y": {"name": "COMEX 黄金", "data_source": "eastmoney", "secid": "101.GC00Y"},
    "SI00Y": {"name": "COMEX 白银", "data_source": "eastmoney", "secid": "101.SI00Y"},
    "HG00Y": {"name": "COMEX 铜", "data_source": "eastmoney", "secid": "101.HG00Y"},
    "DXY": {"name": "美元指数", "data_source": "eastmoney", "secid": "100.UDI"},
    "US2Y": {"name": "美债 2Y 收益率", "data_source": "tushare", "field": "y2"},
    "US10Y": {"name": "美债 10Y 收益率", "data_source": "tushare", "field": "y10"},
    "HSI": {"name": "恒生指数", "data_source": "eastmoney", "secid": "100.HSI"},
    "HSTECH": {"name": "恒生科技", "data_source": "eastmoney", "secid": "124.HSTECH"},
    "HSCEI": {"name": "国企指数", "data_source": "eastmoney", "secid": "100.HSCEI"},
    "DJIA": {"name": "道琼斯", "data_source": "eastmoney", "secid": "100.DJIA"},
    "NDX": {"name": "纳斯达克", "data_source": "eastmoney", "secid": "100.NDX"},
    "SPX": {"name": "标普500", "data_source": "eastmoney", "secid": "100.SPX"},
    "N225": {"name": "日经225", "data_source": "eastmoney", "secid": "100.N225"},
    "KS11": {"name": "韩国综合指数", "data_source": "eastmoney", "secid": "100.KS11"},
    "JP10Y": {"name": "日本10Y国债", "data_source": "mof"},
    "US30Y": {"name": "美债 30Y 收益率", "data_source": "tushare", "field": "y30"},
    "USDCNY": {"name": "美元/人民币", "data_source": "yahoo"},
    "USDCNH": {"name": "美元/离岸人民币", "data_source": "eastmoney", "secid": "133.USDCNH"},
    "USDJPY": {"name": "美元/日元", "data_source": "eastmoney", "secid": "119.USDJPY"},
    "USDEUR": {"name": "美元/欧元", "data_source": "eastmoney", "secid": "119.USDEUR"},
    "B00Y": {"name": "布伦特原油", "data_source": "eastmoney", "secid": "112.B00Y"},
}

# ---- 资讯域共享标识 ----
# 电报源标识：news_ai_score.source 值、资讯渠道注册表 key、stream 驻留进程
# Redis 键的 <source> 段共用同一真相源；新增资讯源时在此登记标识
NEWS_SOURCE_TELEGRAPH = "cls_telegraph"
# 盘中自主执行驻留进程（批次 8）心跳键的 <source> 段（compose healthcheck 判活）
INTRADAY_EXEC_SOURCE = "intraday_exec"
# stream 驻留进程 Redis 键模板（collector/runtime/stream 写入，渠道监控读取）
STREAM_CURSOR_KEY_TEMPLATE = "collector:stream:{source}:last_time"
STREAM_HEARTBEAT_KEY_TEMPLATE = "collector:stream:{source}:heartbeat"

# ---- 采集健康监测 ----
# 任务类型 -> 数据域（9 域，采集健康页分组与健康分统计口径）。
# 键空间 = TASK_SPECS 键；maintenance/health-check 类内部任务不登记，
# 不参与健康统计（监测不监测自己）。覆盖完备性由单测对照 TASK_SPECS 钉死。
DOMAIN_KLINE = "kline"
DOMAIN_QUOTE = "quote"
DOMAIN_POOL = "pool"
DOMAIN_FUND_FLOW = "fund-flow"
DOMAIN_NEWS = "news"
DOMAIN_FUNDAMENTAL = "fundamental"
DOMAIN_AI = "ai"
DOMAIN_KB = "kb"
DOMAIN_TRADING = "trading"

TASK_TYPE_DOMAIN: dict[str, str] = {
    # K 线
    "kline": DOMAIN_KLINE,
    "watchlist-kline-daily": DOMAIN_KLINE,
    "index-kline": DOMAIN_KLINE,
    "etf-kline": DOMAIN_KLINE,
    "a50-kline": DOMAIN_KLINE,
    "sector-kline": DOMAIN_KLINE,
    "hk-kline": DOMAIN_KLINE,
    "kline-freshness": DOMAIN_KLINE,
    # 行情
    "quote": DOMAIN_QUOTE,
    "hk-quote": DOMAIN_QUOTE,
    "auction": DOMAIN_QUOTE,
    "index-spot": DOMAIN_QUOTE,
    "index-minute": DOMAIN_QUOTE,
    "index-auction": DOMAIN_QUOTE,
    "stock-minute": DOMAIN_QUOTE,
    "market-breadth": DOMAIN_QUOTE,
    "market-amount": DOMAIN_QUOTE,
    "sector-quote": DOMAIN_QUOTE,
    "global-index": DOMAIN_QUOTE,
    "global-index-history": DOMAIN_QUOTE,
    "fed-watch": DOMAIN_QUOTE,
    "macro": DOMAIN_QUOTE,
    # 股池
    "limit-up-pool": DOMAIN_POOL,
    "limit-down-pool": DOMAIN_POOL,
    "broken-pool": DOMAIN_POOL,
    "dragon-list": DOMAIN_POOL,
    # 资金流
    "fund-flow": DOMAIN_FUND_FLOW,
    "sector-fund-flow": DOMAIN_FUND_FLOW,
    # 资讯
    "news": DOMAIN_NEWS,
    "news-subscription-match": DOMAIN_NEWS,
    "cls-telegraph-backfill": DOMAIN_NEWS,
    "cls-investkalendar": DOMAIN_NEWS,
    "social-video": DOMAIN_NEWS,
    # 基本面
    "stock-list": DOMAIN_FUNDAMENTAL,
    "hk-stock-list": DOMAIN_FUNDAMENTAL,
    "stock-shares": DOMAIN_FUNDAMENTAL,
    "financial-statement": DOMAIN_FUNDAMENTAL,
    "concept-constituents": DOMAIN_FUNDAMENTAL,
    "company-profile": DOMAIN_FUNDAMENTAL,
    "disclosure": DOMAIN_FUNDAMENTAL,
    "financial-report": DOMAIN_FUNDAMENTAL,
    "ipo-info": DOMAIN_FUNDAMENTAL,
    "fund-holdings": DOMAIN_FUNDAMENTAL,
    "research-report": DOMAIN_FUNDAMENTAL,
    # AI
    "market-daily-review": DOMAIN_AI,
    "market-weekly-review": DOMAIN_AI,
    "limit-up-ai-review": DOMAIN_AI,
    "stock-daily-analysis": DOMAIN_AI,
    "chain-refresh": DOMAIN_AI,
    "news-score": DOMAIN_AI,
    "news-storyline": DOMAIN_AI,
    "news-topic": DOMAIN_AI,
    "sector-anomaly": DOMAIN_AI,
    "stock-anomaly": DOMAIN_AI,
    "social-sentiment": DOMAIN_AI,
    # 知识库
    "kb-transcribe": DOMAIN_KB,
    "kb-extract": DOMAIN_KB,
    "kb-vision": DOMAIN_KB,
    "kb-index": DOMAIN_KB,
    # 交易（模拟盘）
    "paper-trade-sync": DOMAIN_TRADING,
    "paper-trade-position-replay": DOMAIN_TRADING,
    "paper-trade-review": DOMAIN_TRADING,
    "agent-daily-plan": DOMAIN_TRADING,
    "agent-plan-calibration": DOMAIN_TRADING,
    "agent-plan-preopen": DOMAIN_TRADING,
    "memory-consolidation": DOMAIN_TRADING,
}

# MCP API Key 权限范围单一真相源：服务层校验、后台签发 schema 与 MCP 工具
# 三处共用，新增能力只在此处加 scope（docs/requirement/10 §4.2）
API_KEY_SCOPE_MARKET_READ = "market:read"
API_KEY_SCOPE_TRADING_READ = "trading:read"
API_KEY_SCOPE_KB_READ = "kb:read"
API_KEY_SCOPE_WATCHLIST_READ = "watchlist:read"
API_KEY_SCOPE_WATCHLIST_WRITE = "watchlist:write"
API_KEY_SCOPE_REPORTS_READ = "reports:read"
API_KEY_SCOPE_REPORTS_COLLECT = "reports:collect"
API_KEY_SCOPE_HEALTH_READ = "health:read"

API_KEY_SCOPES: tuple[str, ...] = (
    API_KEY_SCOPE_MARKET_READ,
    API_KEY_SCOPE_TRADING_READ,
    API_KEY_SCOPE_KB_READ,
    API_KEY_SCOPE_WATCHLIST_READ,
    API_KEY_SCOPE_WATCHLIST_WRITE,
    API_KEY_SCOPE_REPORTS_READ,
    API_KEY_SCOPE_REPORTS_COLLECT,
    API_KEY_SCOPE_HEALTH_READ,
)

# 个人设置自助签发的默认 scope：只授已上线的 MCP 工具（含 P1 自选股读写与 #224 研报只读），
# 后续能力上线后再扩；已签发的旧 Key 需吊销重签才能获得新增 scope
API_KEY_SELF_SERVICE_SCOPES: tuple[str, ...] = (
    API_KEY_SCOPE_MARKET_READ,
    API_KEY_SCOPE_TRADING_READ,
    API_KEY_SCOPE_KB_READ,
    API_KEY_SCOPE_WATCHLIST_READ,
    API_KEY_SCOPE_WATCHLIST_WRITE,
    API_KEY_SCOPE_REPORTS_READ,
)
