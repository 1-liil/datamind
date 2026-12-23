
import { useEffect, useState } from "react"
import { RefreshCw } from "lucide-react"
import { apiRequest } from "@/lib/api"

type AgentRunSummary = {
  id: string
  question: string
  status: string
  answer: string | null
  error_message: string | null
  elapsed_ms: number | null
  prompt_tokens: number | null
  completion_tokens: number | null
  total_tokens: number | null
  model_name: string | null
  trace_count: number
  sql_call_count: number
  created_at: string
}

type AgentTrace = {
  step: number
  action: string
  success: boolean
  duration_ms: number
  planner_duration_ms?: number | null
  prompt_tokens?: number | null
  completion_tokens?: number | null
  total_tokens?: number | null
  error_code: string | null
}

type AgentQueryRecord = {
  sql?: string | null
  rows?: Record<string, unknown>[]
  row_count?: number | null
  truncated?: boolean
}

type AgentRunDetail = AgentRunSummary & {
  dataset_id: string
  traces: AgentTrace[]
  query_history: AgentQueryRecord[]
}

type HistoryResponse = {
  dataset_id: string
  total: number
  limit: number
  offset: number
  items: AgentRunSummary[]
}

type Props = {
  datasetId: string
  refreshKey: number
}

const PAGE_SIZE = 10

function formatDate(value: string) {
  const date = new Date(value)
  return Number.isNaN(date.getTime())
    ? value
    : date.toLocaleString("zh-CN")
}

function formatValue(value: unknown): string {
  if (value == null) return "—"
  if (typeof value === "object") {
    return JSON.stringify(value) ?? String(value)
  }
  return String(value)
}

function statusText(status: string) {
  switch (status) {
    case "success":
      return "运行成功"
    case "running":
      return "运行中"
    case "failed":
      return "运行失败"
    default:
      return status
  }
}

export function AgentRunHistory({
  datasetId,
  refreshKey,
}: Props) {
  const [items, setItems] = useState<AgentRunSummary[]>([])
  const [total, setTotal] = useState(0)
  const [page, setPage] = useState(0)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState("")
  const [manualRefreshKey, setManualRefreshKey] = useState(0)

  const [selectedRunId, setSelectedRunId] = useState<string | null>(null)
  const [detail, setDetail] = useState<AgentRunDetail | null>(null)
  const [detailLoading, setDetailLoading] = useState(false)
  const [detailError, setDetailError] = useState("")

  // 切换数据集后重置分页和详情
  useEffect(() => {
    setPage(0)
    setItems([])
    setTotal(0)
    setSelectedRunId(null)
    setDetail(null)
  }, [datasetId])

  // 加载 Agent 历史记录列表
  useEffect(() => {
    if (!datasetId) {
      setLoading(false)
      return
    }

    let active = true

    async function loadHistory() {
      setLoading(true)
      setError("")

      try {
        const result = await apiRequest<HistoryResponse>(
          `/datasets/${datasetId}/agent/runs` +
            `?limit=${PAGE_SIZE}&offset=${page * PAGE_SIZE}`,
        )

        if (!active) return

        setItems(result.items)
        setTotal(result.total)
      } catch (err) {
        if (!active) return

        setItems([])
        setError(
          err instanceof Error
            ? err.message
            : "获取 Agent 历史记录失败",
        )
      } finally {
        if (active) setLoading(false)
      }
    }

    void loadHistory()

    return () => {
      active = false
    }
  }, [datasetId, page, refreshKey, manualRefreshKey])

  // 点击某条历史记录后，加载完整执行详情
  useEffect(() => {
    if (!datasetId || !selectedRunId) {
      setDetail(null)
      setDetailLoading(false)
      return
    }

    let active = true

    async function loadDetail() {
      setDetailLoading(true)
      setDetailError("")
      setDetail(null)

      try {
        const result = await apiRequest<AgentRunDetail>(
          `/datasets/${datasetId}/agent/runs/${selectedRunId}`,
        )

        if (active) setDetail(result)
      } catch (err) {
        if (!active) return

        setDetailError(
          err instanceof Error
            ? err.message
            : "获取运行详情失败",
        )
      } finally {
        if (active) setDetailLoading(false)
      }
    }

    void loadDetail()

    return () => {
      active = false
    }
  }, [datasetId, selectedRunId])

  if (!datasetId) {
    return (
      <section className="rounded-xl border bg-card p-5">
        请先选择数据集。
      </section>
    )
  }

  const totalPages = Math.max(
    1,
    Math.ceil(total / PAGE_SIZE),
  )

  return (
    <section className="space-y-4 rounded-xl border bg-card p-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-lg font-semibold">
            Agent 运行历史
          </h2>
          <p className="mt-1 text-sm text-muted-foreground">
            共 {total} 条运行记录
          </p>
        </div>

        <button
          type="button"
          disabled={loading}
          onClick={() =>
            setManualRefreshKey((value) => value + 1)
          }
          className="inline-flex items-center gap-2 rounded-lg border px-3 py-2 text-sm hover:bg-accent disabled:opacity-50"
        >
          <RefreshCw className="h-4 w-4" />
          刷新记录
        </button>
      </div>

      {error && (
        <p className="rounded-lg border p-3 text-sm text-red-600">
          {error}
        </p>
      )}

      {loading && (
        <p className="py-5 text-center text-sm text-muted-foreground">
          正在加载 Agent 历史记录...
        </p>
      )}

      {!loading && !error && items.length === 0 && (
        <p className="py-6 text-center text-sm text-muted-foreground">
          暂无 Agent 运行记录，请先进行一次 Agent 分析。
        </p>
      )}

      {!loading && items.length > 0 && (
        <div className="space-y-3">
          {items.map((item) => {
            const expanded = selectedRunId === item.id

            return (
              <article
                key={item.id}
                className="space-y-3 rounded-lg border p-4"
              >
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <p className="min-w-0 flex-1 font-medium">
                    {item.question}
                  </p>

                  <span
                    className={`rounded-full border px-2.5 py-1 text-xs ${
                      item.status === "success"
                        ? "text-emerald-600"
                        : item.status === "running"
                          ? "text-muted-foreground"
                          : "text-red-600"
                    }`}
                  >
                    {statusText(item.status)}
                  </span>
                </div>

                <div className="flex flex-wrap gap-x-5 gap-y-2 text-xs text-muted-foreground">
                  <span>时间：{formatDate(item.created_at)}</span>
                  <span>
                    耗时：{item.elapsed_ms ?? "—"} ms
                  </span>
                  <span>
                    Tokens：{item.total_tokens ?? "—"}
                  </span>
                  <span>
                    SQL 调用：{item.sql_call_count}
                  </span>
                  <span>
                    执行步骤：{item.trace_count}
                  </span>
                  <span>
                    模型：{item.model_name ?? "—"}
                  </span>
                </div>

                {item.answer && (
                  <p className="rounded-lg bg-muted/50 p-3 text-sm leading-6">
                    {item.answer}
                  </p>
                )}

                {item.error_message && (
                  <p className="rounded-lg border border-red-200 p-3 text-sm text-red-600">
                    {item.error_message}
                  </p>
                )}

                <button
                  type="button"
                  onClick={() =>
                    setSelectedRunId(
                      expanded ? null : item.id,
                    )
                  }
                  className="text-sm font-medium text-primary hover:underline"
                >
                  {expanded ? "收起执行详情 ↑" : "查看完整执行详情 →"}
                </button>

                {expanded && (
                  <div className="space-y-4 border-t pt-4">
                    {detailLoading && (
                      <p className="text-sm text-muted-foreground">
                        正在加载执行详情...
                      </p>
                    )}

                    {detailError && (
                      <p className="text-sm text-red-600">
                        {detailError}
                      </p>
                    )}

                    {detail && (
                      <>
                        <div>
                          <h3 className="mb-2 text-sm font-semibold">
                            AI 分析结论
                          </h3>
                          <p className="whitespace-pre-wrap rounded-lg bg-muted/50 p-3 text-sm leading-7">
                            {detail.answer ?? "暂无回答"}
                          </p>
                        </div>

                        <div>
                          <h3 className="mb-3 text-sm font-semibold">
                            Agent 执行轨迹
                          </h3>

                          {detail.traces.length === 0 ? (
                            <p className="text-sm text-muted-foreground">
                              暂无执行轨迹
                            </p>
                          ) : (
                            <ol className="space-y-3">
                              {detail.traces.map((trace, index) => {
                                const queryIndex = detail.traces
                                  .slice(0, index)
                                  .filter(
                                    (step) =>
                                      step.action === "execute_sql" &&
                                      step.success,
                                  ).length

                                const query =
                                  trace.action === "execute_sql" &&
                                  trace.success
                                    ? detail.query_history?.[queryIndex]
                                    : undefined

                                const rows = query?.rows ?? []
                                const columns = Object.keys(
                                  rows[0] ?? {},
                                )

                                return (
                                  <li
                                    key={trace.step}
                                    className="space-y-3 rounded-lg bg-muted/50 p-3"
                                  >
                                    <div className="flex flex-wrap items-center gap-2 text-sm">
                                      <span>
                                        {trace.success ? "✓" : "✗"}
                                      </span>
                                      <span className="font-medium">
                                        {trace.step}. {trace.action}
                                      </span>
                                      <span className="ml-auto text-xs text-muted-foreground">
                                        {trace.duration_ms} ms
                                      </span>
                                    </div>

                                    {trace.planner_duration_ms != null && (
                                      <p className="text-xs text-muted-foreground">
                                        模型决策耗时：
                                        {trace.planner_duration_ms} ms
                                      </p>
                                    )}

                                    {trace.total_tokens != null && (
                                      <p className="text-xs text-muted-foreground">
                                        本步骤 Tokens：
                                        {trace.total_tokens}
                                      </p>
                                    )}

                                    {trace.error_code && (
                                      <p className="text-xs text-red-600">
                                        错误类型：{trace.error_code}
                                      </p>
                                    )}

                                    {query && (
                                      <details className="rounded-lg border bg-background p-3">
                                        <summary className="cursor-pointer text-sm font-medium">
                                          查看 SQL 和查询结果
                                        </summary>

                                        <div className="mt-3 space-y-3">
                                          <pre className="overflow-x-auto whitespace-pre-wrap break-words rounded-md bg-muted p-3 text-xs">
                                            {query.sql ?? "未记录 SQL"}
                                          </pre>

                                          <p className="text-xs text-muted-foreground">
                                            返回 {query.row_count ?? "未知"} 行
                                            {query.truncated
                                              ? "（结果已截断）"
                                              : ""}
                                          </p>

                                          {rows.length > 0 && (
                                            <div className="overflow-x-auto rounded-md border">
                                              <table className="w-full text-xs">
                                                <thead>
                                                  <tr className="border-b bg-muted/40">
                                                    {columns.map((col) => (
                                                      <th
                                                        key={col}
                                                        className="px-3 py-2 text-left"
                                                      >
                                                        {col}
                                                      </th>
                                                    ))}
                                                  </tr>
                                                </thead>
                                                <tbody>
                                                  {rows.map((row, rowIndex) => (
                                                    <tr
                                                      key={rowIndex}
                                                      className="border-b"
                                                    >
                                                      {columns.map((col) => (
                                                        <td
                                                          key={col}
                                                          className="px-3 py-2"
                                                        >
                                                          {formatValue(row[col])}
                                                        </td>
                                                      ))}
                                                    </tr>
                                                  ))}
                                                </tbody>
                                              </table>
                                            </div>
                                          )}
                                        </div>
                                      </details>
                                    )}
                                  </li>
                                )
                              })}
                            </ol>
                          )}
                        </div>

                        <div className="grid gap-3 sm:grid-cols-3">
                          <div className="rounded-lg bg-muted/50 p-3">
                            <p className="text-xs text-muted-foreground">
                              Prompt Tokens
                            </p>
                            <p className="text-lg font-semibold">
                              {detail.prompt_tokens ?? "—"}
                            </p>
                          </div>

                          <div className="rounded-lg bg-muted/50 p-3">
                            <p className="text-xs text-muted-foreground">
                              Completion Tokens
                            </p>
                            <p className="text-lg font-semibold">
                              {detail.completion_tokens ?? "—"}
                            </p>
                          </div>

                          <div className="rounded-lg bg-muted/50 p-3">
                            <p className="text-xs text-muted-foreground">
                              Total Tokens
                            </p>
                            <p className="text-lg font-semibold">
                              {detail.total_tokens ?? "—"}
                            </p>
                          </div>
                        </div>
                      </>
                    )}
                  </div>
                )}
              </article>
            )
          })}
        </div>
      )}

      {total > PAGE_SIZE && (
        <div className="flex items-center justify-between border-t pt-4">
          <button
            type="button"
            disabled={loading || page === 0}
            onClick={() => setPage((p) => Math.max(0, p - 1))}
            className="rounded-lg border px-3 py-2 text-sm disabled:opacity-40"
          >
            上一页
          </button>

          <span className="text-xs text-muted-foreground">
            第 {page + 1} / {totalPages} 页
          </span>

          <button
            type="button"
            disabled={loading || page + 1 >= totalPages}
            onClick={() => setPage((p) => p + 1)}
            className="rounded-lg border px-3 py-2 text-sm disabled:opacity-40"
          >
            下一页
          </button>
        </div>
      )}
    </section>
  )
}
