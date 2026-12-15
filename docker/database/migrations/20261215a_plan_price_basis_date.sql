-- 计划价位的 raw 基准日（P4-b：盘中止损跨除权误判修复）
--
-- 背景：P4 起计划价位（买区/止盈/止损）锚在前复权日 K 上，生成当晚 qfq
-- 序列归一化到当日 → qfq(D)=raw(D)，故价位实际落在「生成日 D 的 raw 基准」。
-- 盘中执行链拿实时 raw 现价去比，跨除权除息日 raw 基准整体下移 f 倍 →
-- 假止损卖出 / 假死单（invalid 终态不可逆）/ 买点永远触发不了。
--
-- 本列记录「本行价位所属的 raw 基准日」，供盘中按折算系数 k 折算到当日
-- 基准后比价（k = qfq_close(B)/raw_close(B)，B = 本列）。
--
-- 语义：NULL → 回退 plan_date（存量行兼容，无需回填）。
--
-- 幂等：ADD COLUMN IF NOT EXISTS；重放无副作用。

ALTER TABLE agent_trade_plan ADD COLUMN IF NOT EXISTS price_basis_date DATE;

COMMENT ON COLUMN agent_trade_plan.price_basis_date IS
    '计划价位的 raw 基准日（跨除权按 k 折算到当日基准；NULL 回退 plan_date）';
