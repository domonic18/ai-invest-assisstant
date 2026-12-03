import { useMutation } from '@tanstack/react-query'
import { Button, Card, Collapse, Descriptions, Space, Tag, Typography, message } from 'antd'

import { analyzeBacktestExperiment, type BacktestFinding } from '../../../api/backtest'

/** 洞察面板：findings 折叠列表 + 生成按钮（离线分析派发）。 */
export function BacktestInsights({
  experimentId,
  status,
  findings,
  onAnalyzed,
}: {
  experimentId: number
  status: string
  findings?: BacktestFinding[] | null
  onAnalyzed: () => void
}) {
  const analyze = useMutation({
    mutationFn: () => analyzeBacktestExperiment(experimentId),
  })

  return (
    <Card
      size="small"
      title="洞察（离线分析）"
      extra={
        <Button
          size="small"
          disabled={status !== 'done'}
          loading={analyze.isPending}
          onClick={() =>
            analyze.mutate(undefined, {
              onSuccess: () => {
                message.success('洞察分析已派发')
                setTimeout(onAnalyzed, 8000)
              },
              onError: (e: Error) => message.error(e.message),
            })
          }
        >
          生成洞察
        </Button>
      }
    >
      {(findings ?? []).length ? (
        <Collapse
          size="small"
          items={(findings ?? []).map((f, i) => ({
            key: i,
            label: (
              <Space>
                <Tag
                  color={f.severity === 'high' ? 'error' : f.severity === 'medium' ? 'warning' : 'default'}
                >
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
  )
}
