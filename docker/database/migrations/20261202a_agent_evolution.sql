-- Agent 记忆与自进化 Phase 1（docs/arch/11-agent-memory-evolution.md；
-- docs/plan/2026-12-02-agent-memory-evolution.md W1）。
-- 预测台账 + LLM 输入快照两张新表；agent_memory 双域扩展（expand-only，
-- 存量行回填默认域）；19:15 记忆整理定时任务种子。全部幂等可重放。

-- ============================================================
-- 1. 预测登记与回溯结算台账（进化内环，方案 §7.1）
--    一行 = 一次可验证预测：T 日复盘登记 → T+verify_window_days 规则结算。
--    结算不经 LLM（外部证据源，对冲自我强化偏见）。幂等键 (trade_date, input_hash)。
-- ============================================================
CREATE TABLE IF NOT EXISTS agent_prediction_ledger (
    id                 BIGSERIAL PRIMARY KEY,
    trade_date         DATE         NOT NULL,
    agent_key          VARCHAR(32)  NOT NULL DEFAULT 'market-review',
    category           VARCHAR(16)  NOT NULL,
    prediction         TEXT         NOT NULL,
    verify_date        DATE         NOT NULL,
    verify_window_days INTEGER      NOT NULL DEFAULT 1,
    criteria           JSONB,
    status             VARCHAR(16)  NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'settled', 'unverifiable')),
    verdict            VARCHAR(16)
        CHECK (verdict IN ('hit', 'miss', 'partial') OR verdict IS NULL),
    actual_outcome     TEXT,
    settled_at         TIMESTAMPTZ,
    review_ref         BIGINT,
    related_regime_id  BIGINT,
    input_hash         VARCHAR(64)  NOT NULL,
    created_at         TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT uq_agent_prediction_ledger_trade_hash UNIQUE (trade_date, input_hash)
);

COMMENT ON TABLE agent_prediction_ledger IS
    '预测登记与回溯结算台账（进化内环）：复盘登记 T 日预测，规则引擎按 verify_date 结算';
COMMENT ON COLUMN agent_prediction_ledger.category IS '预测类型：volume 量能 / turn 拐点 / price 点位 / breadth 涨跌家数等（命中率分类型分解）';
COMMENT ON COLUMN agent_prediction_ledger.criteria IS '机器可结算 DSL：{"metric","params","op","value"}；NULL=不可机器结算';
COMMENT ON COLUMN agent_prediction_ledger.status IS 'open 待结算 / settled 已结算 / unverifiable 不可机器结算（保留登记，不计入命中率）';
COMMENT ON COLUMN agent_prediction_ledger.verdict IS 'hit / miss / partial（仅 settled 行非空）';
COMMENT ON COLUMN agent_prediction_ledger.review_ref IS '产出该预测的复盘行 ai_analysis_result.id';
COMMENT ON COLUMN agent_prediction_ledger.related_regime_id IS '关联市场阶段（Phase 2 agent_market_regime 外键预留）';

CREATE INDEX IF NOT EXISTS idx_agent_prediction_ledger_settle
    ON agent_prediction_ledger (status, verify_date);
CREATE INDEX IF NOT EXISTS idx_agent_prediction_ledger_agent_date
    ON agent_prediction_ledger (agent_key, trade_date);

-- ============================================================
-- 2. LLM 决策输入快照（审计 / 可重放，方案 §9.2；90 天滚动由记忆整理任务清理）
-- ============================================================
CREATE TABLE IF NOT EXISTS agent_llm_input_snapshot (
    id            BIGSERIAL PRIMARY KEY,
    trade_date    DATE         NOT NULL,
    agent_key     VARCHAR(32)  NOT NULL,
    scene         VARCHAR(32)  NOT NULL,
    model         VARCHAR(128),
    system_prompt TEXT,
    prompt        TEXT         NOT NULL,
    output        JSONB,
    latency_ms    INTEGER,
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT now()
);

COMMENT ON TABLE agent_llm_input_snapshot IS
    'LLM 决策完整输入快照：复盘/计划生成的完整提示词与输出，排障与修订提案证据链（90 天滚动）';
COMMENT ON COLUMN agent_llm_input_snapshot.scene IS '调用场景：market-daily-review / agent-daily-plan / prediction-extract / memory-consolidation';

CREATE INDEX IF NOT EXISTS idx_agent_llm_input_snapshot_key
    ON agent_llm_input_snapshot (agent_key, scene, trade_date);
CREATE INDEX IF NOT EXISTS idx_agent_llm_input_snapshot_created
    ON agent_llm_input_snapshot (created_at);

-- ============================================================
-- 3. agent_memory 双域扩展（方案 §4.2；expand-only，存量行归交易纪律域）
-- ============================================================
ALTER TABLE agent_memory
    ADD COLUMN IF NOT EXISTS domain VARCHAR(24) NOT NULL DEFAULT 'trading_discipline';
ALTER TABLE agent_memory
    ADD COLUMN IF NOT EXISTS evidence_ref JSONB;
ALTER TABLE agent_memory
    ADD COLUMN IF NOT EXISTS archived_reason TEXT;

COMMENT ON COLUMN agent_memory.domain IS
    '记忆域：trading_discipline 交易纪律（存量默认）/ market_insight 市场洞察（随市场阶段可归档）';
COMMENT ON COLUMN agent_memory.evidence_ref IS
    '关联证据引用（预测台账 / 复盘 / regime），供记忆有效性统计';
COMMENT ON COLUMN agent_memory.archived_reason IS
    '停用原因（周度整理自动判定或人工填写，UI 展示）';

CREATE INDEX IF NOT EXISTS idx_agent_memory_domain
    ON agent_memory (agent_key, domain, status);

-- ============================================================
-- 4. 19:15 记忆整理（sleep-time）定时任务种子（方案 §4.3 / §11）
--    盘后链路：18:35 大盘复盘 → 19:00 交易复盘 → 19:15 记忆整理 → 19:30 计划生成
-- ============================================================
INSERT INTO collector_task (task_name, task_type, source, schedule, is_active, remark)
VALUES (
    'memory_consolidation_1915',
    'memory-consolidation',
    'internal',
    '15 19 * * 1-5',
    true,
    '盘后记忆整理：候选归档/去重合并/快照清理 + 盘后链路应跑 vs 实跑检查（缺项 FAILED 进采集健康监测）'
)
ON CONFLICT (task_name) DO NOTHING;
