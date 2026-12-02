import { ENDPOINTS } from '@ai-invest/shared'

import { apiClient } from './client'

export interface BacktestBenchmark {
  id: number
  name: string
  description: string | null
  windowStart: string
  windowEnd: string
  anchors: Array<{ id?: string; type?: string; desc?: string }>
  enabled: boolean
  notes: string | null
}

export interface BacktestExperiment {
  id: number
  name: string
  benchmarkId: number | null
  windowStart: string
  windowEnd: string
  hypothesis: string | null
  agentVersion: string | null
  status: string
  scoreSummary: BacktestScoreSummary | null
  conclusion: string | null
  errorMsg: string | null
  createdAt: string
  startedAt: string | null
  finishedAt: string | null
}

export interface BacktestScoreSummary {
  predictions?: {
    total?: number
    settled?: number
    hit?: number
    miss?: number
    unverifiable?: number
    hitRate?: number | null
  }
  regime?: { transfers?: number; rows?: Array<{ phase?: string; phaseLabel?: string }> }
  plans?: {
    total?: number
    scoredPnl?: number
    noBar?: number
    suspicious?: number
    touched?: number
    pnlEqualWeighted?: number | null
  }
  consistency?: { downtrendDaysWithBuys?: string; downtrendBuyPlans?: number }
  anchors?: Array<{ id?: string; desc?: string; passed: boolean | null }>
}

export interface BacktestDayLog {
  id: number
  tradeDate: string
  step: string
  status: string
  metrics: Record<string, unknown>
}

export interface BacktestExperimentDetail extends BacktestExperiment {
  dayLogs: BacktestDayLog[]
}

export interface BacktestExperimentListResponse {
  total: number
  page: number
  pageSize: number
  items: BacktestExperiment[]
}

export async function fetchBacktestExperiments(params: {
  page?: number
  pageSize?: number
  status?: string | null
}): Promise<BacktestExperimentListResponse> {
  const { data } = await apiClient.get<BacktestExperimentListResponse>(
    ENDPOINTS.admin.backtestExperiments,
    { params: { page: params.page ?? 1, page_size: params.pageSize ?? 20, status: params.status || undefined } },
  )
  return data
}

export async function fetchBacktestExperimentDetail(
  id: number,
): Promise<BacktestExperimentDetail> {
  const { data } = await apiClient.get<BacktestExperimentDetail>(
    ENDPOINTS.admin.backtestExperiment(id),
  )
  return data
}

export async function fetchBacktestBenchmarks(): Promise<BacktestBenchmark[]> {
  const { data } = await apiClient.get<BacktestBenchmark[]>(ENDPOINTS.admin.backtestBenchmarks)
  return data
}

export async function createBacktestExperiment(body: {
  name: string
  benchmark?: string | null
  windowStart?: string | null
  windowEnd?: string | null
  hypothesis?: string | null
}): Promise<{ experimentId: number; status: string; celeryTaskId: string | null }> {
  const { data } = await apiClient.post(ENDPOINTS.admin.backtestExperiments, body)
  return data
}
