-- 采集源韧性（issue #203 需求二）：连败计数落库 + 腾讯备用渠道注册
--
-- 背景：2026-12-09 新浪封禁生产机出口 IP，quote / index-spot / index-minute /
-- market-breadth / hk-quote 五个实时任务全为 sina 单源，一损俱损。
-- 本迁移做两件事：
--   1. collector_task 增加连败计数与最近成功时间——健康快照 problems[] 告警
--      的数据基础（源连续失败 ≥2 warning / ≥3 critical）；
--   2. quote / index-spot / index-minute 注册腾讯备用渠道（priority=2，
--      sina 仍为主渠道；registry fallback 按 FAILED 落下一候选）。
--
-- 幂等：ADD COLUMN IF NOT EXISTS；INSERT ON CONFLICT DO NOTHING；
--       UPDATE 为确定性覆写，重放无副作用。

ALTER TABLE collector_task
    ADD COLUMN IF NOT EXISTS last_success_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS consecutive_failures INTEGER NOT NULL DEFAULT 0;

-- 腾讯渠道元数据：supported_data_types 扩到三个新备用类型
UPDATE collector_channel_config
SET supported_data_types = '["stock-minute", "quote", "index_spot", "index_minute"]'::jsonb
WHERE source = 'tencent';

-- 备用渠道关联（sina 主渠道 priority=1 保持不变）
INSERT INTO collector_channel_data_type (channel_id, data_type, priority)
SELECT id, d.data_type, 2
FROM collector_channel_config c
CROSS JOIN (VALUES ('quote'), ('index_spot'), ('index_minute')) AS d(data_type)
WHERE c.source = 'tencent'
ON CONFLICT (channel_id, data_type) DO NOTHING;
