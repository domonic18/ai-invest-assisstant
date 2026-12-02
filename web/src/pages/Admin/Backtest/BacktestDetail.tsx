import { useQuery } from '@tanstack/react-query'
import {
  Alert,
  Card,
  Col,
 Descriptions,
  Row,
  Space,
  Spin,
  Statistic,
  Tag,
  Timeline,
  Typography,
} from 'antd'
import { useParams } from 'react-router-dom'

import { fetchBacktestExperimentDetail } from '../../../api/backtest'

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

export function BacktestDetail() {
  const { id } = useParams<{ id: string }>()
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
