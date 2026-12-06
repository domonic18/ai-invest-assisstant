/**
 * 市场演化卡（方案 #11，复盘页右栏置于 AI 大盘综述上方，单卡紧凑）：
 * 1) 市场阶段评估：当前 regime（阶段/进入日/存续天数/置信度）+ 转移条件 +
 *    当日核对 stance + 历史阶段折叠（日度只预警；周五盘后 market-weekly-review
 *    周度重判是唯一主判入口）。
 * 2) 最近预测回看：最近已结算预测 ✓/✗/◐ 一览 + 近 30 日分类型命中率汇总。
 * 3) 预测台账：状态筛选 + 明细表（登记日/类别/预测/验证窗口/结果与归因）。
 * 预测由每日复盘「次日观察点」自动登记、纯规则机械验证，不构成投资建议。
 */
import { Collapse, Card, Empty, Segmented, Skeleton, Table, Tag, Typography } from 'antd'
import type { ColumnsType } from 'antd/es/table'
import { useState } from 'react'

import type {
  ApiMarketRegimeResponse,
  ApiPredictionLedgerItem,
  ApiRegimeItem,
} from '@ai-invest/shared'

import { SourceNote } from '@/components/common/SourceNote'
import { useMarketRegime, usePredictionLedger } from '@/hooks/useMarket'

const CATEGORY_META: Record<string, { label: string; color: string }> = {
  volume: { label: '量能', color: 'gold' },
  turn: { label: '拐点', color: 'purple' },
  price: { label: '价格', color: 'geekblue' },
  breadth: { label: '宽度', color: 'cyan' },
  other: { label: '其他', color: 'default' },
}

const STANCE_META: Record<string, { label: string; color: string }> = {
  maintain: { label: '维持', color: 'green' },
  warn: { label: '预警', color: 'orange' },
  suggest_transfer: { label: '建议转移', color: 'red' },
  suggest_entry: { label: '拐点前兆', color: 'purple' },
}

const VERDICT_META: Record<string, { label: string; color: string; icon: string }> = {
  hit: { label: '命中', color: 'success', icon: '✓' },
  miss: { label: '未命中', color: 'error', icon: '✗' },
  partial: { label: '部分命中', color: 'gold', icon: '◐' },
}

type LedgerFilter = 'all' | 'hit' | 'miss' | 'partial' | 'open'

const LEDGER_FILTERS: { label: string; value: LedgerFilter }[] = [
  { label: '全部', value: 'all' },
  { label: '✓ 命中', value: 'hit' },
  { label: '✗ 未命中', value: 'miss' },
  { label: '◐ 部分', value: 'partial' },
  { label: '⏳ 验证中', value: 'open' },
]

function fmtShort(date: string | null | undefined): string {
  return date ? date.slice(5) : '-'
}

function categoryMeta(category: string): { label: string; color: string } {
  return CATEGORY_META[category] ?? { label: category, color: 'default' }
}

function aggregateRate(summary: Record<string, Record<string, number>>) {
  let hit = 0
  let miss = 0
  let partial = 0
  for (const bucket of Object.values(summary)) {
    hit += bucket.hit ?? 0
    miss += bucket.miss ?? 0
    partial += bucket.partial ?? 0
  }
  const settled = hit + miss + partial
  return { hit, miss, partial, settled, rate: settled > 0 ? Math.round((hit / settled) * 100) : null }
}

function RegimeBlock({ regime }: { regime: ApiMarketRegimeResponse }) {
  const current = regime.current
  const dailyCheck = regime.dailyCheck
  if (!current) {
    return (
      <div className="text-gray-500 text-xs py-1">
        尚无阶段评估（每日复盘运行后自动生成；周五盘后周度重判）
      </div>
    )
  }
  const stance = dailyCheck
    ? (STANCE_META[dailyCheck.stance ?? ''] ?? { label: dailyCheck.stance ?? '-', color: 'default' })
    : null
  const conditions = current.transferConditions?.conditions ?? []

  const historyItems = regime.history.map((item: ApiRegimeItem) => ({
    key: String(item.id),
    label: (
      <span className="text-xs text-gray-400">
        {item.phaseLabel}（{fmtShort(item.startedAt)} 起 · {item.durationDays} 天 ·{' '}
        {item.status === 'superseded' ? '已切换' : item.status === 'active' ? '进行中' : item.status}）
      </span>
    ),
    children: (
      <div className="space-y-0.5 text-xs text-gray-500">
        {(item.transferConditions?.conditions ?? []).map((condition, index) => (
          <div key={index}>· {condition}</div>
        ))}
      </div>
    ),
  }))

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
        <Typography.Text strong className="text-sm">
          市场阶段：{current.phaseLabel}
        </Typography.Text>
        {current.confidence != null && (
          <Tag className="!mr-0">置信 {Math.round(current.confidence * 100)}%</Tag>
        )}
        <span className="text-xs text-gray-500">
          {fmtShort(current.startedAt)} 进入 · 存续 {current.durationDays} 天
        </span>
      </div>
      {stance && dailyCheck && (
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs">
          <Tag color={stance.color} className="!mr-0">
            当日核对 · {stance.label}
          </Tag>
          <span className="min-w-0 flex-1 text-gray-400">{dailyCheck.rationale}</span>
        </div>
      )}
      {conditions.length > 0 && (
        <div className="rounded-lg border border-white/10 bg-white/[0.03] px-3 py-2 text-xs">
          <div className="text-gray-400">阶段将变化，当：</div>
          {conditions.map((condition, index) => (
            <div key={index} className="mt-0.5 text-gray-300">
              · {condition}
            </div>
          ))}
        </div>
      )}
      {historyItems.length > 0 && (
        <Collapse
          ghost
          size="small"
          items={[
            {
              key: 'history',
              label: <span className="text-xs text-gray-500">历史阶段（{historyItems.length}）</span>,
              children: <Collapse ghost size="small" items={historyItems} />,
            },
          ]}
        />
      )}
    </div>
  )
}

function RecentStrip({ items, summary }: { items: ApiPredictionLedgerItem[]; summary: Record<string, Record<string, number>> }) {
  const totals = aggregateRate(summary)
  const settled = items.filter((item) => item.verdict != null).slice(0, 3)
  if (settled.length === 0) return null

  return (
    <div className="space-y-1">
      <div className="text-xs text-gray-400">最近预测回看</div>
      <div className="space-y-0.5">
        {settled.map((item) => {
          const verdict = VERDICT_META[item.verdict as string] ?? VERDICT_META.miss
          return (
            <div key={item.id} className="flex items-center gap-2 text-xs">
              <span className={item.verdict === 'hit' ? 'text-emerald-400' : item.verdict === 'miss' ? 'text-red-400' : 'text-amber-400'}>
                {verdict.icon}
              </span>
              <span className="min-w-0 flex-1 truncate text-gray-300">{item.prediction}</span>
              <span className="shrink-0 text-gray-500">{fmtShort(item.verifyDate)}</span>
            </div>
          )
        })}
      </div>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-0.5 text-xs text-gray-500">
        <span>
          命中 {totals.hit}/{totals.settled}
          {totals.rate != null && ` · 近 30 日 ${totals.rate}%`}
        </span>
        {Object.entries(summary).map(([category, bucket]) => {
          const meta = categoryMeta(category)
          const settledCount = (bucket.hit ?? 0) + (bucket.miss ?? 0) + (bucket.partial ?? 0)
          if (settledCount === 0) return null
          const rate = Math.round(((bucket.hit ?? 0) / settledCount) * 100)
          return (
            <span key={category}>
              <Tag color={meta.color} className="!mr-1 !text-[10px]">
                {meta.label}
              </Tag>
              {rate}%
            </span>
          )
        })}
      </div>
    </div>
  )
}

export function MarketEvolutionPanel() {
  const { data: regime, isLoading: regimeLoading } = useMarketRegime()
  const { data: ledger, isLoading: ledgerLoading } = usePredictionLedger()
  const [filter, setFilter] = useState<LedgerFilter>('all')

  const filteredItems = (ledger?.items ?? []).filter((item) => {
    if (filter === 'all') return true
    if (filter === 'open') return item.status !== 'settled'
    return item.verdict === filter
  })

  const columns: ColumnsType<ApiPredictionLedgerItem> = [
    {
      title: '登记日',
      dataIndex: 'tradeDate',
      width: 64,
      render: (value: string) => <span className="font-mono text-xs">{fmtShort(value)}</span>,
    },
    {
      title: '类别',
      dataIndex: 'category',
      width: 64,
      render: (value: string) => {
        const meta = categoryMeta(value)
        return (
          <Tag color={meta.color} className="!mr-0 !text-[10px]">
            {meta.label}
          </Tag>
        )
      },
    },
    {
      title: '预测',
      dataIndex: 'prediction',
      render: (value: string) => (
        <Typography.Paragraph className="!mb-0 text-xs" ellipsis={{ rows: 2, expandable: 'collapsible' }}>
          {value}
        </Typography.Paragraph>
      ),
    },
    {
      title: '验证窗口',
      dataIndex: 'verifyDate',
      width: 84,
      render: (value: string) => <span className="font-mono text-xs">{fmtShort(value)}</span>,
    },
    {
      title: '状态',
      dataIndex: 'status',
      width: 88,
      render: (value: string, record) => {
        if (value === 'settled' && record.verdict) {
          const verdict = VERDICT_META[record.verdict] ?? { label: record.verdict, color: 'default', icon: '' }
          return (
            <Tag color={verdict.color} className="!mr-0">
              {verdict.icon} {verdict.label}
            </Tag>
          )
        }
        if (value === 'open') {
          return (
            <Tag color="processing" className="!mr-0">
              验证中
            </Tag>
          )
        }
        return <Tag className="!mr-0">无法验证</Tag>
      },
    },
    {
      title: '结果与归因',
      dataIndex: 'actualOutcome',
      render: (value: string | null) =>
        value ? (
          <Typography.Paragraph type="secondary" className="!mb-0 text-xs" ellipsis={{ rows: 2, expandable: 'collapsible' }}>
            {value}
          </Typography.Paragraph>
        ) : (
          <span className="text-xs text-gray-600">—</span>
        ),
    },
  ]

  return (
    <Card
      variant="borderless"
      title="市场演化"
      extra={<span className="text-xs text-gray-500">{regime ? `截至 ${regime.anchorDate}` : ''}</span>}
    >
      {regimeLoading ? (
        <Skeleton active paragraph={{ rows: 2 }} />
      ) : regime ? (
        <RegimeBlock regime={regime} />
      ) : null}

      {ledger && ledger.items.length > 0 && (
        <div className="mt-4 space-y-3 border-t border-white/5 pt-3">
          <RecentStrip items={ledger.items} summary={ledger.hitRateSummary} />

          <div>
            <div className="mb-1 flex items-center justify-between">
              <span className="text-xs text-gray-400">预测台账（共 {ledger.total} 条）</span>
              <Segmented
                size="small"
                value={filter}
                onChange={(v) => setFilter(v as LedgerFilter)}
                options={LEDGER_FILTERS.map((f) => ({ label: f.label, value: f.value }))}
              />
            </div>
            <Table
              size="small"
              loading={ledgerLoading}
              columns={columns}
              dataSource={filteredItems}
              rowKey="id"
              pagination={{ pageSize: 8, hideOnSinglePage: true, showSizeChanger: false }}
            />
          </div>
        </div>
      )}
      {ledgerLoading && (
        <div className="mt-4 border-t border-white/5 pt-3">
          <Skeleton active paragraph={{ rows: 1 }} />
        </div>
      )}
      {!ledgerLoading && (!ledger || ledger.items.length === 0) && (
        <div className="mt-4 border-t border-white/5 pt-3">
          <Empty
            image={Empty.PRESENTED_IMAGE_SIMPLE}
            description={
              <span className="text-xs text-gray-500">
                暂无预测台账（每日复盘的「次日观察点」自动登记，到期机械验证）
              </span>
            }
          />
        </div>
      )}

      <SourceNote>
        阶段评估由每日复盘核对、周五盘后周度重判 · 预测为机械条件验证，
        不构成投资建议
      </SourceNote>
    </Card>
  )
}
