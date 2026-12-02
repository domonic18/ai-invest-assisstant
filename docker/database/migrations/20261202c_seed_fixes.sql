-- Agent 记忆与自进化 Phase 2 种子补齐（docs/arch/11-agent-memory-evolution.md；
-- staging 端到端验证暴露的缺口，2026-12-02）。全部幂等可重放：
-- 1) trading_agent 缺 market-review 人格行 → sediment_market_insights 以
--    agent_key='market-review' 落 agent_memory 时 FK 违例，整个进化内环
--    （预测结算/登记 + regime 日度核对）事务回滚；
-- 2) memory-consolidation / agent-plan-preopen / market-weekly-review 三个
--    internal 任务缺 collector_channel_data_type 关联 → 渠道解析为空，任务
--    静默 SKIPPED（周度重判缺关联会连周五自动调度一起跳过）。
-- 人格行用 disabled：满足 FK、不进 active 人格枚举（不参与交易计划/复盘链）。

-- ============================================================
-- 1. market-review 人格种子（FK 依赖，非交易人格）
-- ============================================================
INSERT INTO trading_agent (agent_key, name, tagline, prompt_id, status, sort_order)
VALUES ('market-review', '市场复盘', '大盘复盘 · regime 评估 · 预测台账', 'market-daily-review', 'disabled', 90)
ON CONFLICT (agent_key) DO NOTHING;

-- ============================================================
-- 2. internal 渠道 × Phase 2 任务数据类型关联
--    （market-weekly-review 缺关联会让周五 20:10 自动调度静默 SKIPPED）
--    （uq_collector_channel_data_type_channel_data_type 唯一约束去重）
-- ============================================================
INSERT INTO collector_channel_data_type (channel_id, data_type, priority)
SELECT c.id, t.data_type, 1
FROM collector_channel_config c
CROSS JOIN (
    VALUES ('memory-consolidation'), ('agent-plan-preopen'), ('market-weekly-review')
) AS t(data_type)
WHERE c.source = 'internal'
ON CONFLICT (channel_id, data_type) DO NOTHING;

-- ============================================================
-- 3. supported_data_types JSONB 镜像同步（管理端展示用）
-- ============================================================
UPDATE collector_channel_config
SET supported_data_types = supported_data_types
    || '["memory-consolidation", "agent-plan-preopen"]'::jsonb
WHERE source = 'internal'
  AND NOT supported_data_types @> '["memory-consolidation", "agent-plan-preopen"]'::jsonb;
