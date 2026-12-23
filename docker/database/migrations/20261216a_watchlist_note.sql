-- 自选股备注（#225）：自由文本 note + 最近写入时间，供 Web 编辑与 MCP update_watchlist_note 共用。
--
-- 语义：NULL = 无备注；清空备注时两列同时置 NULL（应用层维护，无默认值、无回填）。
--
-- 幂等：ADD COLUMN IF NOT EXISTS；重放无副作用。

ALTER TABLE user_watchlist ADD COLUMN IF NOT EXISTS note TEXT;
ALTER TABLE user_watchlist ADD COLUMN IF NOT EXISTS note_updated_at TIMESTAMPTZ;

COMMENT ON COLUMN user_watchlist.note IS
    '自选股备注（自由文本，NULL=无备注；上限 2000 字符由应用层保证）';
COMMENT ON COLUMN user_watchlist.note_updated_at IS
    '备注最近写入时间，note 为 NULL 时同为 NULL';
