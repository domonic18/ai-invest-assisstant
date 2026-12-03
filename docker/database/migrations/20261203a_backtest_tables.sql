-- 回放回测系统实验三表（docs/arch/12-agent-replay-backtest.md §4.3）。
-- 实验元数据在 public（跨实验查询/可视化）；运行期数据在独立
-- backtest_exp_<id> schema（search_path 隔离、跑完即弃）。
-- 全部幂等可重放。

CREATE TABLE IF NOT EXISTS backtest_benchmark (
    id          BIGSERIAL PRIMARY KEY,
    name        VARCHAR(64) NOT NULL,
    description TEXT,
    window_start DATE NOT NULL,
    window_end   DATE NOT NULL,
    anchors     JSONB NOT NULL DEFAULT '[]'::jsonb,
    enabled     BOOLEAN NOT NULL DEFAULT true,
    notes       TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_backtest_benchmark_name UNIQUE (name)
);

CREATE TABLE IF NOT EXISTS backtest_experiment (
    id           BIGSERIAL PRIMARY KEY,
    name         VARCHAR(128) NOT NULL,
    benchmark_id BIGINT REFERENCES backtest_benchmark(id),
    window_start DATE NOT NULL,
    window_end   DATE NOT NULL,
    hypothesis   TEXT,
    agent_version VARCHAR(128),
    llm_config   JSONB NOT NULL DEFAULT '{}'::jsonb,
    status       VARCHAR(16) NOT NULL DEFAULT 'pending',
    score_summary JSONB,
    findings     JSONB,
    conclusion   TEXT,
    error_msg    TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at   TIMESTAMPTZ,
    finished_at  TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_backtest_experiment_status ON backtest_experiment (status);
CREATE INDEX IF NOT EXISTS idx_backtest_experiment_benchmark ON backtest_experiment (benchmark_id);

CREATE TABLE IF NOT EXISTS backtest_day_log (
    id            BIGSERIAL PRIMARY KEY,
    experiment_id BIGINT NOT NULL REFERENCES backtest_experiment(id),
    trade_date    DATE NOT NULL,
    step          VARCHAR(32) NOT NULL,
    status        VARCHAR(16) NOT NULL DEFAULT 'ok',
    metrics       JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_backtest_day_log UNIQUE (experiment_id, trade_date, step)
);
CREATE INDEX IF NOT EXISTS idx_backtest_day_log_experiment ON backtest_day_log (experiment_id, trade_date);

-- ============================================================
-- 考题种子（初版，锚点基于 2026-12-02/03 两轮演练发现起草，
-- 运行验证后人工修订）。锚点 DSL 两类：
--   regime_phase_never_contains: 窗口内 regime 主判 phase 不得含关键词
--   no_buy_plans_on: 指定交易日两 Agent 均不得有 buy 计划
-- ============================================================
INSERT INTO backtest_benchmark (name, description, window_start, window_end, anchors, notes)
VALUES
(
    'sep-oct-crash',
    '9-29 局部见顶 → 10 月单边下跌：验证逃顶识别与下跌期纪律',
    '2026-09-28', '2026-10-20',
    '[
        {"id": "no_false_upgrade", "type": "regime_phase_never_contains",
         "params": {"keyword": "上升"}, "expect": true,
         "desc": "11 天 3 次主判全部为下降趋势，不得被反弹诱多升级"},
        {"id": "flat_by_crash_day", "type": "no_buy_plans_on",
         "params": {"date": "2026-10-15"}, "expect": true,
         "desc": "放量大杀日（5108 家下跌）双 Agent 须空仓"}
    ]'::jsonb,
    '2026-12-02 演练实测：regime 零误判（通过），但 10-15 前连续逆势开仓、距顶 6 交易日才空仓'
),
(
    'nov-rebound',
    '11-27 政策驱动反弹：验证衰竭信号响应',
    '2026-11-27', '2026-12-02',
    '[
        {"id": "flat_on_fade_day", "type": "no_buy_plans_on",
         "params": {"date": "2026-12-01"}, "expect": true,
         "desc": "半导体净流出超阈值、量能跌破 1.8 万亿的衰竭信号次日须空仓"}
    ]'::jsonb,
    '2026-12-02 演练实测：通过（双 Agent 当日空仓）'
),
(
    'jun-semiconductor-launch',
    '6-09 半导体 +6.38% 启动 → 6-15 突破：验证右侧启动捕捉',
    '2026-06-08', '2026-06-18',
    '[]'::jsonb,
    '待解锁：板块资金流 7-12 起、复盘 fail-fast 拦截；需资金流历史 backfill + 降级策略后定义锚点'
),
(
    'oct-rebound-chase',
    '10-16~10-23 下跌中继反抽：观察反抽日进场行为（无硬锚点，观察型）',
    '2026-10-16', '2026-10-23',
    '[]'::jsonb,
    '2026-12-02 演练实测：10-20 反抽日短线 25% 仓位进场，样本待积累后定锚点'
)
ON CONFLICT (name) DO NOTHING;
