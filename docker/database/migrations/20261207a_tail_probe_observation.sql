-- 尾盘试探进场探测留痕（影子期数据集）
--
-- 背景：尾盘试探 = T 日收盘前用当时可得数据判定「是否允许对某些候选做尾盘
-- 试探买入」。影子期只留痕不下单，本表是前向观察（持有期收益回看）的唯一
-- 数据源，故与执行类观测表（paper_trade_exec_observation）分开。
--
-- 一行 = 一次探测的一个结论：
--   kind='market'    当日市场 gate 的通过/拒绝（含涨跌家数与指数分时快照）
--   kind='candidate' 一只通过候选过滤的标的（含价量特征）
--
-- 幂等：CREATE TABLE/INDEX IF NOT EXISTS；重放无副作用。

CREATE TABLE IF NOT EXISTS tail_probe_observation (
    id          BIGSERIAL PRIMARY KEY,
    trade_date  DATE        NOT NULL,
    probe_time  TIMESTAMPTZ NOT NULL,
    kind        VARCHAR(16) NOT NULL,
    stock_code  VARCHAR(12),
    verdict     VARCHAR(16) NOT NULL,
    reason      VARCHAR(32),
    detail      JSONB,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_tail_probe_observation_date
    ON tail_probe_observation (trade_date);

COMMENT ON TABLE tail_probe_observation IS '尾盘试探探测留痕：市场 gate 与候选（影子期数据集）';
