"""API v1 路由聚合。"""

from fastapi import APIRouter, Depends

from app.api.v1 import (
    account,
    anomaly,
    assistant,
    auction,
    auth,
    calendar,
    chain,
    drawings,
    financial,
    financial_report,
    fund_flow,
    hotspot,
    kb,
    kline,
    market,
    news,
    paper_trade,
    research,
    screening,
    sector_detail,
    skills,
    social,
    stocks,
    telegraph,
    user_api_keys,
    users,
    workbench,
)
from app.api.v1.admin import account as admin_account
from app.api.v1.admin import agent_runs as admin_agent_runs
from app.api.v1.admin import ai_results as admin_ai_results
from app.api.v1.admin import api_keys as admin_api_keys
from app.api.v1.admin import backtest as admin_backtest
from app.api.v1.admin import collector as admin_collector
from app.api.v1.admin import collector_channels as admin_collector_channels
from app.api.v1.admin import collector_data_types as admin_collector_data_types
from app.api.v1.admin import collector_health as admin_collector_health
from app.api.v1.admin import kb as admin_kb
from app.api.v1.admin import kb_settings as admin_kb_settings
from app.api.v1.admin import kb_usage as admin_kb_usage
from app.api.v1.admin import mcp_configs as admin_mcp_configs
from app.api.v1.admin import model_config as admin_model_configs
from app.api.v1.admin import news as admin_news
from app.api.v1.admin import paper_trade as admin_paper_trade
from app.api.v1.admin import proxy_configs as admin_proxy_configs
from app.api.v1.admin import reports as admin_reports
from app.api.v1.admin import social as admin_social
from app.api.v1.admin import stock_concepts as admin_stock_concepts
from app.api.v1.admin import stocks as admin_stocks
from app.api.v1.admin import system as admin_system
from app.api.v1.admin import tasks as admin_tasks
from app.api.v1.admin import telegraph as admin_telegraph
from app.api.v1.admin import tracked_index as admin_tracked_indexes
from app.api.v1.admin import trade_calendar as admin_trade_calendar
from app.api.v1.admin import trading_agent as admin_trading_agent
from app.api.v1.admin import user_groups as admin_user_groups
from app.api.v1.admin import users as admin_users
from app.dependencies import require_feature

api_router = APIRouter()

api_router.include_router(auth.router, prefix="/auth", tags=["auth"])
api_router.include_router(users.router, prefix="/users", tags=["users"])
api_router.include_router(account.router, prefix="/users", tags=["account"])
api_router.include_router(
    user_api_keys.router, prefix="/users/me/api-keys", tags=["api-keys"]
)
api_router.include_router(stocks.router, prefix="/stocks", tags=["stocks"])
api_router.include_router(kline.router, prefix="/kline", tags=["kline"])
api_router.include_router(
    chain.router,
    prefix="/chain",
    tags=["chain"],
    dependencies=[Depends(require_feature("chain"))],
)
api_router.include_router(
    research.router,
    prefix="/research",
    tags=["research"],
    dependencies=[Depends(require_feature("research"))],
)
api_router.include_router(
    skills.router,
    prefix="/skills",
    tags=["skills"],
    dependencies=[Depends(require_feature("skills"))],
)
api_router.include_router(
    financial_report.router,
    prefix="/financial-reports",
    tags=["financial-reports"],
    dependencies=[Depends(require_feature("financial-reports"))],
)
api_router.include_router(hotspot.router, prefix="/hotspot", tags=["hotspot"])
api_router.include_router(calendar.router, prefix="/calendar", tags=["calendar"])
api_router.include_router(financial.router, prefix="/financial", tags=["financial"])
api_router.include_router(
    auction.router,
    prefix="/auction",
    tags=["auction"],
    dependencies=[Depends(require_feature("auction"))],
)
api_router.include_router(
    fund_flow.router,
    prefix="/fund-flow",
    tags=["fund-flow"],
    dependencies=[Depends(require_feature("fund-flow"))],
)
api_router.include_router(market.router, prefix="/market", tags=["market"])
api_router.include_router(
    assistant.router,
    prefix="/assistant",
    tags=["assistant"],
    dependencies=[Depends(require_feature("assistant"))],
)
api_router.include_router(
    telegraph.router,
    prefix="/telegraph",
    tags=["telegraph"],
    dependencies=[Depends(require_feature("news"))],
)
api_router.include_router(
    news.router,
    prefix="/news",
    tags=["news"],
    dependencies=[Depends(require_feature("news"))],
)
api_router.include_router(
    anomaly.router,
    prefix="/anomaly",
    tags=["anomaly"],
    dependencies=[Depends(require_feature("anomaly"))],
)
api_router.include_router(
    sector_detail.router, prefix="/sectors", tags=["sector-detail"]
)
api_router.include_router(workbench.router, prefix="/workbench", tags=["workbench"])
api_router.include_router(drawings.router, prefix="/kline-drawings", tags=["drawings"])
api_router.include_router(
    screening.router,
    prefix="/screening",
    tags=["screening"],
    dependencies=[Depends(require_feature("screening"))],
)
api_router.include_router(social.router, prefix="/social", tags=["social"])
api_router.include_router(
    kb.router,
    prefix="/kb",
    tags=["kb"],
    dependencies=[Depends(require_feature("kb"))],
)
api_router.include_router(kb.public_router, prefix="/kb", tags=["kb"])
api_router.include_router(
    paper_trade.router,
    prefix="/paper-trade",
    tags=["paper-trade"],
    dependencies=[Depends(require_feature("paper-trade"))],
)

admin_router = APIRouter(prefix="/admin", tags=["admin"])
admin_router.include_router(admin_users.router, prefix="/users")
admin_router.include_router(admin_user_groups.router, prefix="/user-groups")
admin_router.include_router(admin_account.router)
admin_router.include_router(admin_api_keys.router, prefix="/api-keys")
admin_router.include_router(admin_stocks.router, prefix="/stocks")
admin_router.include_router(admin_stock_concepts.router, prefix="/stock-concepts")
admin_router.include_router(admin_reports.router, prefix="/reports")
admin_router.include_router(admin_news.router, prefix="/news")
admin_router.include_router(admin_paper_trade.router)
admin_router.include_router(admin_trading_agent.router)
admin_router.include_router(admin_agent_runs.router)
admin_router.include_router(admin_backtest.router, prefix="/backtest")
admin_router.include_router(admin_telegraph.router, prefix="/telegraph")
admin_router.include_router(admin_tasks.router, prefix="/tasks")
admin_router.include_router(admin_system.router, prefix="/system")
admin_router.include_router(admin_collector.router)
admin_router.include_router(admin_collector_health.router)
admin_router.include_router(admin_collector_data_types.router)
admin_router.include_router(admin_collector_channels.router)
admin_router.include_router(admin_model_configs.router)
admin_router.include_router(admin_kb.router)
admin_router.include_router(admin_kb_settings.router)
admin_router.include_router(admin_kb_usage.router)
admin_router.include_router(admin_mcp_configs.router, prefix="/mcp")
admin_router.include_router(admin_proxy_configs.router)
admin_router.include_router(admin_social.router, prefix="/social")
admin_router.include_router(admin_tracked_indexes.router)
admin_router.include_router(admin_trade_calendar.router)
admin_router.include_router(admin_ai_results.router, prefix="/ai-results")
api_router.include_router(admin_router)
