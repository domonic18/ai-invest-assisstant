import { useMutation, useQuery } from '@tanstack/react-query'
import {
  Alert,
  Button,
  Card,
  Col,
  Collapse,
  Descriptions,
  Row,
  Select,
  Space,
  Spin,
  Statistic,
  Table,
  Tag,
  Timeline,
  Typography,
  message,
} from 'antd'
import type { ColumnsType } from 'antd/es/table'
import { useState } from 'react'
import { useParams } from 'react-router-dom'

import {
  analyzeBacktestExperiment,
  fetchBacktestExperimentDetail,
  fetchBacktestExperiments,
  type BacktestExperimentDetail,
  type BacktestPlanItem,
} from '../../../api/backtest'
import { PlanKlineChart } from './PlanKlineChart'

const STEP_LABEL: Record<string, string> = {
  review: '复盘',
  weekly_force: '周度重判（强制）',
  weekly_auto: '周度重判（周期末）',
  plan_short_line: '短线计划',
  plan_long_line: '长线计划',
}

function planBrief(metrics: Record<string, unknown>): string {
  const plans = (metrics['plans'] as Array<Record<string, unknown>>) ?? []
  const stand = metrics['stand_aside'] as string | null
  const regime = metrics['regime_check'] as { stance?: string } | null
  const regimeTxt = regime ? `regime:${regime.stance}` : ''
  if (!plans.length) {
    return `空仓${stand ? `（${stand.slice(0, 60)}…）` : ''} ${regimeTxt}`
  }
  const brief = plans
    .map((p) => `${p['code']} [${(p['zone'] as number[] | null)?.join('~')}] 止损${p['stop']}`)
    .join('；')
  return `${plans.length} 笔：${brief} ${regimeTxt}`
}

const planColumns: ColumnsType<BacktestPlanItem> = [
  { title: '日期', dataIndex: 'planDate', width: 100 },
  { title: 'Agent', dataIndex: 'agentKey', width: 90 },
  { title: '代码', dataIndex: 'stockCode', width: 80 },
  {
    title: '买区',
    width: 120,
    render: (_, r) => (r.buyZoneLow != null ? `${r.buyZoneLow}~${r.buyZoneHigh}` : '-'),
  },
  { title: '止损', dataIndex: 'stopLoss', width: 70 },
  { title: '仓位%', dataIndex: 'positionPct', width: 70 },
  {
    title: '执行',
    width: 110,
    render: (_, r) => r.execDay ?? r.actual ?? '-',
  },
  {
    title: '结果',
    width: 130,
    render: (_, r) => {
      if (r.suspicious) return <Tag color="default">可疑剔除</Tag>
      if (r.actual === 'no_bar') return <Tag>无K线</Tag>
      if (r.entryTouched == null) return '-'
      if (!r.entryTouched) return <Tag color="default">未触及</Tag>
      const v = r.pnlPct
      const num = typeof v === 'number' ? v : null
      return (
        <Tag color={num == null ? 'warning' : num >= 0 ? 'success' : 'error'}>
          {num == null ? String(v) : `${num}%`}
        </Tag>
      )
    },
  },
]

function BaselineSelect({
  current,
  baselineId,
  onChange,
}: {
  current: BacktestExperimentDetail
  baselineId: number | null
  onChange: (v: number | null) => void
}) {
  const list = useQuery({
    queryKey: ['backtest-experiments-all'],
    queryFn: () => fetchBacktestExperiments({ page: 1, pageSize: 100 }),
  })
  return (
    <Select
      size="small"
      allowClear
      placeholder="选择对比基线实验"
      style={{ minWidth: 220 }}
      value={baselineId}
      onChange={onChange}
      options={(list.data?.items ?? [])
        .filter((i) => i.id !== current.id && i.status === 'done')
        .map((i) => ({ value: i.id, label: `#${i.id} ${i.name}` }))}
    />
  )
}

function CompareView({
  current,
  baselineId,
}: {
  current: BacktestExperimentDetail
  baselineId: number | null
}) {
  const baseline = useQuery({
    queryKey: ['backtest-experiment', String(baselineId ?? '')],
    queryFn: () => fetchBacktestExperimentDetail(Number(baselineId)),
    enabled: baselineId != null,
  })
  if (baselineId == null)
    return <Typography.Text type="secondary">选择基线后显示指标 diff</Typography.Text>
  if (baseline.isLoading) return <Spin />
  const b = baseline.data
  if (!b?.scoreSummary) return <Typography.Text type="secondary">基线无评分数据</Typography.Text>

  const rows = [
    ['预测命中', fmtRate(current.scoreSummary?.predictions?.hitRate), fmtRate(b.scoreSummary?.predictions?.hitRate)],
    ['unverifiable', String(current.scoreSummary?.predictions?.unverifiable ?? '-'), String(b.scoreSummary?.predictions?.unverifiable ?? '-')],
    ['计划等权pnl%', String(current.scoreSummary?.plans?.pnlEqualWeighted ?? '-'), String(b.scoreSummary?.plans?.pnlEqualWeighted ?? '-')],
    ['regime 转移', String(current.scoreSummary?.regime?.transfers ?? '-'), String(b.scoreSummary?.regime?.transfers ?? '-')],
    ['下降期开仓日', current.scoreSummary?.consistency?.downtrendDaysWithBuys ?? '-', b.scoreSummary?.consistency?.downtrendDaysWithBuys ?? '-'],
    ['锚点通过', anchorPass(current.scoreSummary), anchorPass(b.scoreSummary)],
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
        { title: `基线 #${b.id}`, dataIndex: 'base' },
      ]}
    />
  )
}

function fmtRate(v?: number | null): string {
  return v == null ? '-' : `${(v * 100).toFixed(0)}%`
}

function anchorPass(summary?: { anchors?: Array<{ passed: boolean | null }> } | null): string {
  const a = summary?.anchors ?? []
  if (!a.length) return '-'
  return `${a.filter((x) => x.passed === true).length}/${a.length}`
}

export function BacktestDetail() {
  const { id } = useParams<{ id: string }>()
  const [selectedPlan, setSelectedPlan] = useState<number | null>(null)
  const [baselineId, setBaselineId] = useState<number | null>(null)
  const analyze = useMutation({
    mutationFn: () => analyzeBacktestExperiment(Number(id)),
  })
  const detail = useQuery({
    queryKey: ['backtest-experiment', id],
    queryFn: () => fetchBacktestExperimentDetail(Number(id)),
    refetchInterval: (q) =>
      q.state.data?.status === 'running' || q.state.data?.status === 'pending' ? 15_000 : false,
  })

  if (detail.isLoading) return <Spin />
  if (detail.isError)
    return <Alert type="error" message={`加载失败：${(detail.error as Error).message}`} />
  const d = detail.data
  if (!d) return null

  const s = d.scoreSummary
  const selectedPlanItem: BacktestPlanItem | undefined = s?.planItems?.find(
    (x) => x.id === selectedPlan,
  )
  const byDate = new Map<string, typeof d.dayLogs>()
  for (const log of d.dayLogs) {
    const arr = byDate.get(log.tradeDate) ?? []
    arr.push(log)
    byDate.set(log.tradeDate, arr)
  }

  return (
    <Space direction="vertical" style={{ width: '100%' }} size="middle">
      <Typography.Title level={4} style={{ margin: 0 }}>
        实验 #{d.id} · {d.name}
      </Typography.Title>
      <Card>
        <Descriptions size="small" column={3}>
          <Descriptions.Item label="窗口">
            {d.windowStart} ~ {d.windowEnd}
          </Descriptions.Item>
          <Descriptions.Item label="状态">
            <Tag color={d.status === 'done' ? 'success' : d.status === 'failed' ? 'error' : 'processing'}>
              {d.status}
            </Tag>
          </Descriptions.Item>
          <Descriptions.Item label="Agent 版本">{d.agentVersion ?? '-'}</Descriptions.Item>
          <Descriptions.Item label="假设" span={3}>
            {d.hypothesis ?? '-'}
          </Descriptions.Item>
          {d.errorMsg && (
            <Descriptions.Item label="错误" span={3}>
              <Typography.Text type="danger">{d.errorMsg.slice(0, 500)}</Typography.Text>
            </Descriptions.Item>
          )}
        </Descriptions>
      </Card>

      {s && (
        <Row gutter={12}>
          <Col span={4}>
            <Card size="small">
              <Statistic
                title="预测命中"
                value={s.predictions?.hitRate != null ? s.predictions.hitRate * 100 : 0}
                suffix={
                  s.predictions?.settled
                    ? `%（${s.predictions.hit}/${s.predictions.settled}）`
                    : ''
                }
                precision={0}
              />
            </Card>
          </Col>
          <Col span={4}>
            <Card size="small">
              <Statistic title="unverifiable" value={s.predictions?.unverifiable ?? 0} />
            </Card>
          </Col>
          <Col span={4}>
            <Card size="small">
              <Statistic
                title="计划等权pnl"
                value={s.plans?.pnlEqualWeighted ?? 0}
                suffix="%"
                precision={2}
                valueStyle={{
                  color: (s.plans?.pnlEqualWeighted ?? 0) >= 0 ? '#3f8600' : '#cf1322',
                }}
              />
            </Card>
          </Col>
          <Col span={4}>
            <Card size="small">
              <Statistic title="regime 转移次数" value={s.regime?.transfers ?? 0} />
            </Card>
          </Col>
          <Col span={4}>
            <Card size="small">
              <Statistic
                title="下降期开仓日"
                value={s.consistency?.downtrendDaysWithBuys ?? '-'}
              />
            </Card>
          </Col>
          <Col span={4}>
            <Card size="small">
              <div style={{ fontSize: 12, color: '#888' }}>锚点</div>
              {(s.anchors ?? []).map((a) => (
                <Tag key={a.id} color={a.passed === true ? 'success' : a.passed === false ? 'error' : 'default'}>
                  {a.id}: {a.passed === null ? 'N/A' : a.passed ? '通过' : '未过'}
                </Tag>
              ))}
              {!s.anchors?.length && '-'}
            </Card>
          </Col>
        </Row>
      )}

      <Card size="small" title="洞察（离线分析）"
        extra={
          <Button
            size="small"
            disabled={d.status !== 'done'}
            onClick={() =>
              analyze.mutate(undefined, {
                onSuccess: () => {
                  message.success('洞察分析已派发')
                  setTimeout(() => detail.refetch(), 8000)
                },
                onError: (e: Error) => message.error(e.message),
              })
            }
          >
            生成洞察
          </Button>
        }
      >
        {(d.findings ?? []).length ? (
          <Collapse
            size="small"
            items={(d.findings ?? []).map((f, i) => ({
              key: i,
              label: (
                <Space>
                  <Tag color={f.severity === 'high' ? 'error' : f.severity === 'medium' ? 'warning' : 'default'}>
                    {f.severity}
                  </Tag>
                  {f.phenomenon}
                </Space>
              ),
              children: (
                <Descriptions size="small" column={1}>
                  <Descriptions.Item label="证据">{f.evidence}</Descriptions.Item>
                  <Descriptions.Item label="根因假设">{f.rootCauseHypothesis}</Descriptions.Item>
                  <Descriptions.Item label="方法论候选">{f.methodologyCandidate}</Descriptions.Item>
                </Descriptions>
              ),
            }))}
          />
        ) : (
          <Typography.Text type="secondary">暂无（点「生成洞察」派发离线分析）</Typography.Text>
        )}
      </Card>

      {s?.planItems?.length ? (
        <Card size="small" title="计划与行情（点击行查看 K 线叠加）">
          <Table
            rowKey="id"
            size="small"
            pagination={false}
            dataSource={s.planItems}
            columns={planColumns}
            onRow={(record) => ({
              onClick: () => setSelectedPlan(record.id === selectedPlan ? null : record.id),
              style: { cursor: 'pointer', background: record.id === selectedPlan ? '#e6f4ff' : undefined },
            })}
          />
          {selectedPlanItem && <PlanKlineChart plan={selectedPlanItem} />}
        </Card>
      ) : null}

      <Card
        size="small"
        title="与基线对比"
        extra={<BaselineSelect current={d} baselineId={baselineId} onChange={setBaselineId} />}
      >
        <CompareView current={d} baselineId={baselineId} />
      </Card>

      <Card title="逐日时间线" size="small">
        <Timeline
          items={[...byDate.entries()].map(([date, logs]) => ({
            children: (
              <div>
                <Typography.Text strong>{date}</Typography.Text>
                {logs.map((log) => (
                  <div key={log.id} style={{ fontSize: 12, color: '#555' }}>
                    <Tag style={{ fontSize: 11 }}>
                      {STEP_LABEL[log.step] ?? log.step}
                    </Tag>
                    {log.step.startsWith('plan') ? planBrief(log.metrics) : JSON.stringify(log.metrics).slice(0, 200)}
                  </div>
                ))}
              </div>
            ),
          }))}
        />
      </Card>
    </Space>
  )
}
