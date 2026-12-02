import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Alert,
  Button,
  DatePicker,
  Form,
  Input,
  Modal,
  Select,
  Space,
  Table,
  Tag,
  Typography,
  message,
} from 'antd'
import type { ColumnsType } from 'antd/es/table'
import { useState } from 'react'
import { Link } from 'react-router-dom'

import {
  createBacktestExperiment,
  fetchBacktestBenchmarks,
  fetchBacktestExperiments,
  type BacktestExperiment,
} from '../../../api/backtest'

const STATUS_COLOR: Record<string, string> = {
  pending: 'default',
  running: 'processing',
  done: 'success',
  failed: 'error',
  contaminated: 'warning',
}

const STATUS_REFRESH_MS = 15_000

export function BacktestExperiments() {
  const [page, setPage] = useState(1)
  const [createOpen, setCreateOpen] = useState(false)
  const [form] = Form.useForm()
  const queryClient = useQueryClient()

  const list = useQuery({
    queryKey: ['backtest-experiments', page],
    queryFn: () => fetchBacktestExperiments({ page, pageSize: 20 }),
    refetchInterval: (q) =>
      (q.state.data?.items ?? []).some((i) => i.status === 'running' || i.status === 'pending')
        ? STATUS_REFRESH_MS
        : false,
  })

  const benchmarks = useQuery({
    queryKey: ['backtest-benchmarks'],
    queryFn: fetchBacktestBenchmarks,
    enabled: createOpen,
  })

  const create = useMutation({
    mutationFn: createBacktestExperiment,
    onSuccess: (resp) => {
      message.success(`实验 #${resp.experimentId} 已派发（celery ${resp.celeryTaskId ?? '-'}）`)
      setCreateOpen(false)
      form.resetFields()
      queryClient.invalidateQueries({ queryKey: ['backtest-experiments'] })
    },
    onError: (err: Error) => message.error(`创建失败：${err.message}`),
  })

  const columns: ColumnsType<BacktestExperiment> = [
    { title: 'ID', dataIndex: 'id', width: 64 },
    { title: '名称', dataIndex: 'name', render: (v, r) => <Link to={`/admin/backtest/${r.id}`}>{v}</Link> },
    {
      title: '窗口',
      width: 200,
      render: (_, r) => `${r.windowStart} ~ ${r.windowEnd}`,
    },
    {
      title: '状态',
      dataIndex: 'status',
      width: 110,
      render: (v: string) => <Tag color={STATUS_COLOR[v] ?? 'default'}>{v}</Tag>,
    },
    {
      title: '预测命中',
      width: 120,
      render: (_, r) => {
        const p = r.scoreSummary?.predictions
        if (!p?.settled) return '-'
        const rate = p.hitRate != null ? `${(p.hitRate * 100).toFixed(0)}%` : '-'
        return `${p.hit}/${p.settled}（${rate}）`
      },
    },
    {
      title: '计划等权pnl',
      width: 120,
      render: (_, r) => {
        const v = r.scoreSummary?.plans?.pnlEqualWeighted
        if (v == null) return '-'
        return <span style={{ color: v >= 0 ? '#3f8600' : '#cf1322' }}>{v}%</span>
      },
    },
    {
      title: '锚点',
      width: 90,
      render: (_, r) => {
        const a = r.scoreSummary?.anchors ?? []
        if (!a.length) return '-'
        const passed = a.filter((x) => x.passed === true).length
        return `${passed}/${a.length}`
      },
    },
    { title: '版本', dataIndex: 'agentVersion', width: 110 },
    {
      title: '创建时间',
      dataIndex: 'createdAt',
      width: 170,
      render: (v: string) => new Date(v).toLocaleString('zh-CN', { hour12: false }),
    },
  ]

  return (
    <Space direction="vertical" style={{ width: '100%' }}>
      <Typography.Title level={4} style={{ margin: 0 }}>
        回放回测实验
      </Typography.Title>
      {list.isError && <Alert type="error" message={`加载失败：${(list.error as Error).message}`} />}
      <Button type="primary" onClick={() => setCreateOpen(true)}>
        跑新实验
      </Button>
      <Table
        rowKey="id"
        size="small"
        loading={list.isLoading}
        dataSource={list.data?.items ?? []}
        columns={columns}
        pagination={{
          current: page,
          pageSize: 20,
          total: list.data?.total ?? 0,
          showSizeChanger: false,
          onChange: setPage,
        }}
      />
      <Modal
        title="新建回放实验"
        open={createOpen}
        onCancel={() => setCreateOpen(false)}
        onOk={() => form.submit()}
        confirmLoading={create.isPending}
      >
        <Form
          form={form}
          layout="vertical"
          onFinish={(v) =>
            create.mutate({
              name: v.name,
              benchmark: v.benchmark ?? null,
              windowStart: v.range?.[0]?.format('YYYY-MM-DD') ?? null,
              windowEnd: v.range?.[1]?.format('YYYY-MM-DD') ?? null,
              hypothesis: v.hypothesis ?? null,
            })
          }
        >
          <Form.Item name="name" label="实验名称" rules={[{ required: true }]}>
            <Input placeholder="如：v2-prompt-crash-window" />
          </Form.Item>
          <Form.Item name="benchmark" label="考题（决定窗口与锚点）">
            <Select
              allowClear
              placeholder="可选；不选则用下方自定义窗口"
              options={(benchmarks.data ?? []).map((b) => ({
                value: b.name,
                label: `${b.name}（${b.windowStart}~${b.windowEnd}）`,
              }))}
            />
          </Form.Item>
          <Form.Item name="range" label="自定义窗口（覆盖考题窗口）">
            <DatePicker.RangePicker />
          </Form.Item>
          <Form.Item name="hypothesis" label="目的/假设">
            <Input.TextArea rows={2} placeholder="本轮要验证什么" />
          </Form.Item>
        </Form>
      </Modal>
    </Space>
  )
}
