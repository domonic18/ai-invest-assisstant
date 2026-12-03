import { useQuery } from '@tanstack/react-query'
import { Empty, Spin } from 'antd'
import ReactECharts from 'echarts-for-react/lib/core'

import { fetchBacktestKline, type BacktestPlanItem } from '../../../api/backtest'
import { echarts } from '../../../components/charts/echarts'

/** 计划叠加图：个股日 K（计划日 ±15 交易日）+ 买区/止损标记线。 */
export function PlanKlineChart({ plan }: { plan: BacktestPlanItem }) {
  const kline = useQuery({
    queryKey: ['backtest-kline', plan.stockCode, plan.planDate],
    queryFn: () =>
      fetchBacktestKline({ stockCode: plan.stockCode, centerDate: plan.planDate, span: 15 }),
    staleTime: 5 * 60_000,
  })

  if (kline.isLoading) return <Spin />
  const bars = kline.data ?? []
  if (!bars.length) return <Empty description="无 K 线数据" />

  const zoneLow = plan.buyZoneLow ?? null
  const zoneHigh = plan.buyZoneHigh ?? null
  const stop = plan.stopLoss ?? null
  const markLines: object[] = []
  if (zoneHigh != null)
    markLines.push({ yAxis: zoneHigh, name: '买区上沿', lineStyle: { color: '#faad14' } })
  if (zoneLow != null)
    markLines.push({ yAxis: zoneLow, name: '买区下沿', lineStyle: { color: '#faad14' } })
  if (stop != null)
    markLines.push({ yAxis: stop, name: '止损', lineStyle: { color: '#cf1322', type: 'dashed' } })

  const option = {
    grid: { left: 56, right: 16, top: 24, bottom: 40 },
    tooltip: { trigger: 'axis' as const },
    xAxis: {
      type: 'category' as const,
      data: bars.map((b) => b.tradeDate.slice(5)),
      axisLabel: { fontSize: 10 },
    },
    yAxis: { scale: true, axisLabel: { fontSize: 10 } },
    dataZoom: [{ type: 'inside' as const }],
    series: [
      {
        type: 'candlestick' as const,
        data: bars.map((b) => [b.open, b.close, b.low, b.high]),
        itemStyle: { color: '#ef232a', color0: '#14b143' },
        markLine: {
          symbol: 'none',
          label: { fontSize: 10, position: 'insideEndTop' as const },
          data: markLines,
        },
      },
    ],
  }

  return (
    <ReactECharts
      echarts={echarts}
      option={option}
      style={{ height: 300 }}
      notMerge
    />
  )
}
