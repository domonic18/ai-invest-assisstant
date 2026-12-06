-- Agent 记忆与自进化 Phase 2（docs/arch/11-agent-memory-evolution.md §5/§6；
-- docs/plan/2026-12-02-agent-memory-evolution.md 迭代 30 W1）。
-- Market Regime 状态机 + Thesis 战略意图两张新表；agent_trade_plan 扩列
-- （thesis_id / valid_until / max_wait_days，expand-only，存量行 NULL=日内计划
-- 行为不变）；周度行情复盘与开盘前预检两个定时任务种子。全部幂等可重放。

-- ============================================================
-- 1. 市场阶段状态机（感知层，方案 §5.1）
--    全局单例：partial unique 保证任意时刻至多一行 active。
--    周度行情复盘重判（主判）；日度只增量核对不改状态。
-- ============================================================
CREATE TABLE IF NOT EXISTS agent_market_regime (
    id                 BIGSERIAL PRIMARY KEY,
    phase              VARCHAR(32)  NOT NULL,
    phase_label        TEXT         NOT NULL,
    started_at         DATE         NOT NULL,
    status             VARCHAR(16)  NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'superseded', 'invalidated')),
    evidence           JSONB,
    transfer_conditions JSONB,
    confidence         NUMERIC(4,3),
    source_review_id   BIGINT,
    prev_regime_id     BIGINT,
    created_at         TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ  NOT NULL DEFAULT now()
);

COMMENT ON TABLE agent_market_regime IS
    '市场阶段状态机（感知层）：周度行情复盘重判为主，日度复盘与计划生成只增量核对/复核';
COMMENT ON COLUMN agent_market_regime.phase IS '结构化大类（downtrend/bounce/range/uptrend 等，词汇表由技能提示词约定）';
COMMENT ON COLUMN agent_market_regime.phase_label IS 'LLM 自由表述（如「下降通道中的政策驱动放量反弹期」）';
COMMENT ON COLUMN agent_market_regime.transfer_conditions IS '转移/证伪条件（如「量能连续 2 日萎缩至 1.5 万亿以下 → 退回下降通道」）';
COMMENT ON COLUMN agent_market_regime.prev_regime_id IS '演化链表：被替代（superseded）的前任 regime';

CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_market_regime_active
    ON agent_market_regime (status) WHERE (status = 'active');
CREATE INDEX IF NOT EXISTS idx_agent_market_regime_started
    ON agent_market_regime (started_at);

-- ============================================================
-- 2. 交易主张 Thesis（决策层战略意图，方案 §6.2）
--    一行 = 一个带依据与失效条件的中期观点；战术计划挂 thesis_id 继承意图。
-- ============================================================
CREATE TABLE IF NOT EXISTS agent_thesis (
    id                 BIGSERIAL PRIMARY KEY,
    agent_key          VARCHAR(32)  NOT NULL,
    direction          VARCHAR(8)   NOT NULL
        CHECK (direction IN ('long', 'short', 'neutral')),
    scope              VARCHAR(16)  NOT NULL
        CHECK (scope IN ('market', 'sector', 'stock')),
    target             VARCHAR(64),
    thesis             TEXT         NOT NULL,
    rationale          JSONB,
    invalidation_conditions JSONB,
    valid_until        DATE,
    status             VARCHAR(16)  NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'superseded', 'invalidated', 'expired')),
    invalidated_reason TEXT,
    source             VARCHAR(32)  NOT NULL DEFAULT 'daily-plan',
    source_result_id   BIGINT,
    created_at         TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ  NOT NULL DEFAULT now()
);

COMMENT ON TABLE agent_thesis IS
    '交易主张（战略意图层）：为什么、依据、失效条件、有效期；战术计划挂 thesis_id 延续意图';
COMMENT ON COLUMN agent_thesis.direction IS '多 long / 空 short / 观望 neutral';
COMMENT ON COLUMN agent_thesis.scope IS '作用对象层级：market 市场 / sector 板块 / stock 个股';
COMMENT ON COLUMN agent_thesis.invalidation_conditions IS '失效条件（结构化数组，盘前预检与三步流程逐条对照）';
COMMENT ON COLUMN agent_thesis.invalidated_reason IS '作废/替代必须显式写理由（复盘验证其是否事后成立）';

CREATE INDEX IF NOT EXISTS idx_agent_thesis_agent_status
    ON agent_thesis (agent_key, status);
CREATE INDEX IF NOT EXISTS idx_agent_thesis_expire
    ON agent_thesis (status, valid_until);

-- ============================================================
-- 3. agent_trade_plan 扩列（方案 §6.2；expand-only，存量行 NULL=日内计划）
-- ============================================================
ALTER TABLE agent_trade_plan
    ADD COLUMN IF NOT EXISTS thesis_id BIGINT;
ALTER TABLE agent_trade_plan
    ADD COLUMN IF NOT EXISTS valid_until DATE;
ALTER TABLE agent_trade_plan
    ADD COLUMN IF NOT EXISTS max_wait_days INTEGER;

COMMENT ON COLUMN agent_trade_plan.thesis_id IS '意图挂载：所属 thesis（NULL=无意图支撑的日内计划，行为与历史一致）';
COMMENT ON COLUMN agent_trade_plan.valid_until IS '跨日等待截止日（pending 计划超此日未触发 → expired）';
COMMENT ON COLUMN agent_trade_plan.max_wait_days IS '最长等待交易日数（服务层换算 valid_until）';

CREATE INDEX IF NOT EXISTS idx_agent_trade_plan_valid_until
    ON agent_trade_plan (status, valid_until);

-- ============================================================
-- 4. 定时任务种子（方案 §11 调度时序）
--    周五 20:10 周度行情复盘（regime 重判）；交易日 09:26 开盘前挂起计划预检
-- ============================================================
INSERT INTO collector_task (task_name, task_type, source, schedule, is_active, remark)
VALUES
    (
        'market_weekly_review_fri',
        'market-weekly-review',
        'internal',
        '10 20 * * 5',
        true,
        '周度行情复盘：逐日复盘结论串联 + 周 K + 板块轮动 + 竞价序列 → regime 重判与走势结构叙事（周期末日历门控）'
    ),
    (
        'agent_plan_preopen',
        'agent-plan-preopen',
        'internal',
        '26 9 * * 1-5',
        true,
        '开盘前挂起计划预检：超 valid_until / 关联 thesis 已失效的 pending 计划 → expired（防结构性脱锚死单跨日残留）'
    )
ON CONFLICT (task_name) DO NOTHING;
