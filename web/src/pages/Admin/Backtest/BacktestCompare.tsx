import { useQuery } from '@tanstack/react-query'
import { Card, Select, Spin, Table, Typography } from 'antd'
import { useState } from 'react'

import {
  fetchBacktestExperimentDetail,
  fetchBacktestExperiments,
  type BacktestExperimentDetail,
  type BacktestScoreSummary,
} from '../../../api/backtest'

function fmtRate(v?: number | null): string {
  return v == null ? '-' : `${(v * 100).toFixed(0)}%`
}

function anchorPass(summary?: BacktestScoreSummary | null): string {
  const a = summary?.anchors ?? []
  if (!a.length) return '-'
  return `${a.filter((x) => x.passed === true).length}/${a.length}`
}

/** 与基线对比面板：选其他已完成实验 → 六项指标双列 diff。 */
export function BacktestCompare({ current }: { current: BacktestExperimentDetail }) {
  const [baselineId, setBaselineId] = useState<number | null>(null)
  const list = useQuery({
    queryKey: ['backtest-experiments-all'],
    queryFn: () => fetchBacktestExperiments({ page: 1, pageSize: 100 }),
  })
  const baseline = useQuery({
    queryKey: ['backtest-experiment', String(baselineId ?? '')],
    queryFn: () => fetchBacktestExperimentDetail(Number(baselineId)),
    enabled: baselineId != null,
  })

  return (
    <Card
      size="small"
      title="与基线对比"
      extra={
        <Select
          size="small"
          allowClear
          placeholder="选择对比基线实验"
          style={{ minWidth: 220 }}
          value={baselineId}
          onChange={setBaselineId}
          options={(list.data?.items ?? [])
            .filter((i) => i.id !== current.id && i.status === 'done')
            .map((i) => ({ value: i.id, label: `#${i.id} ${i.name}` }))}
        />
      }
    >
      {baselineId == null ? (
        <Typography.Text type="secondary">选择基线后显示指标 diff</Typography.Text>
      ) : baseline.isLoading ? (
        <Spin />
      ) : !baseline.data?.scoreSummary ? (
        <Typography.Text type="secondary">基线无评分数据</Typography.Text>
      ) : (
        <DiffTable current={current} baseline={baseline.data} />
      )}
    </Card>
  )
}

function DiffTable({
  current,
  baseline,
}: {
  current: BacktestExperimentDetail
  baseline: BacktestExperimentDetail
}) {
  const rows = [
    ['预测命中', fmtRate(current.scoreSummary?.predictions?.hitRate), fmtRate(baseline.scoreSummary?.predictions?.hitRate)],
    ['unverifiable', String(current.scoreSummary?.predictions?.unverifiable ?? '-'), String(baseline.scoreSummary?.predictions?.unverifiable ?? '-')],
    ['计划等权pnl%', String(current.scoreSummary?.plans?.pnlEqualWeighted ?? '-'), String(baseline.scoreSummary?.plans?.pnlEqualWeighted ?? '-')],
    ['regime 转移', String(current.scoreSummary?.regime?.transfers ?? '-'), String(baseline.scoreSummary?.regime?.transfers ?? '-')],
    ['下降期开仓日', current.scoreSummary?.consistency?.downtrendDaysWithBuys ?? '-', baseline.scoreSummary?.consistency?.downtrendDaysWithBuys ?? '-'],
    ['锚点通过', anchorPass(current.scoreSummary), anchorPass(baseline.scoreSummary)],
  ]
  return (
    <Table
      size="small"
      pagination={false}
      rowKey={(r: { metric: string }) => r.metric}
      dataSource={rows.map((r) => ({ metric: r[0], cur: r[1], base: r[2] }))}
      columns={[
        { title: '指标', dataIndex: 'metric', width: 140 },
        { title: `本实验 #${current.id}`, dataIndex: 'cur' },
        { title: `基线 #${baseline.id}`, dataIndex: 'base' },
      ]}
    />
  )
}
