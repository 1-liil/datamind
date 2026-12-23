
import { useEffect, useState } from "react"
import { RefreshCw } from "lucide-react"
import { apiRequest } from "@/lib/api"

type Execution = {
  id: string
  question: string
  generated_sql: string | null
  status: string
  total_duration_ms: number | null
  row_count: number | null
  error_message: string | null
  created_at: string
  generation_duration_ms: number | null
  validation_duration_ms: number | null
  execution_duration_ms: number | null
  answer_duration_ms: number | null
}

type HistoryResponse = {
  dataset_id: string
  total: number
  limit: number
  offset: number
  items: Execution[]
}

type Props = {
  datasetId: string
  refreshKey: number
}
const PAGE_SIZE = 10

function statusText(status: string) {
  switch (status) {
    case "success":
      return "执行成功"
    case "started":
      return "执行中"
    case "generation_failed":
      return "SQL 生成失败"
    case "query_failed":
      return "SQL 查询失败"
    case "answer_failed":
      return "AI 解释失败"
    case "chart_failed":
      return "图表生成失败"
    default:
      return status
  }
}

function formatDate(value: string) {
  const date = new Date(value)

  if (Number.isNaN(date.getTime())) {
    return value
  }

  return date.toLocaleString("zh-CN")
}

export function QueryHistory({ datasetId ,refreshKey,}: Props) {
  const [items, setItems] = useState<Execution[]>([])
  const [total, setTotal] = useState(0)
  const [page, setPage] = useState(0)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState("")
  const [manualRefreshKey, setManualRefreshKey] = useState(0)
  // 切换数据集后回到第一页
  useEffect(() => {
    setPage(0)
    setItems([])
    setTotal(0)
  }, [datasetId])

  // 获取指定数据集的查询历史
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
          `/datasets/${datasetId}/executions` +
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
            : "获取查询历史失败",
        )
      } finally {
        if (active) {
          setLoading(false)
        }
      }
    }

    void loadHistory()

    // 防止快速切换数据集时旧请求覆盖新结果
    return () => {
      active = false
    }
  }, [datasetId, page, refreshKey,manualRefreshKey])

  if (!datasetId) {
    return (
      <section className="rounded-xl border bg-card p-5">
        <h2 className="text-lg font-semibold">
          查询历史
        </h2>
        <p className="mt-2 text-sm text-muted-foreground">
          请先选择数据集。
        </p>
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
            查询历史
          </h2>

          <p className="mt-1 text-sm text-muted-foreground">
            共 {total} 条记录
          </p>
        </div>

        <button
          type="button"
          disabled={loading}
          onClick={() => {
            setManualRefreshKey((value) => value + 1)
          }}
          className="inline-flex items-center gap-2 rounded-lg border px-3 py-2 text-sm hover:bg-accent disabled:opacity-50"
        >
          <RefreshCw className="h-4 w-4" />
          刷新记录
        </button>
      </div>

      {error && (
        <p
          role="alert"
          className="rounded-lg border p-3 text-sm text-red-600"
        >
          {error}
        </p>
      )}

      {loading && (
        <p className="py-5 text-center text-sm text-muted-foreground">
          正在加载查询历史...
        </p>
      )}

      {!loading && !error && items.length === 0 && (
        <p className="py-6 text-center text-sm text-muted-foreground">
          暂无查询记录，先尝试提出一个数据分析问题。
        </p>
      )}

      {!loading && items.length > 0 && (
        <div className="space-y-3">
          {items.map((item) => (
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
                      : item.status === "started"
                        ? "text-muted-foreground"
                        : "text-red-600"
                  }`}
                >
                  {statusText(item.status)}
                </span>
              </div>

              <div className="flex flex-wrap gap-x-5 gap-y-2 text-xs text-muted-foreground">
                <span>
                  时间：{formatDate(item.created_at)}
                </span>

                <span>
                  返回行数：{item.row_count ?? "—"}
                </span>

                <span>
                  耗时：
                  {item.total_duration_ms == null
                    ? "—"
                    : `${item.total_duration_ms} ms`}
                </span>

                {/* 分阶段执行耗时 */}
                {[
                item.generation_duration_ms,
                item.validation_duration_ms,
                item.execution_duration_ms,
                item.answer_duration_ms,
                ].some((value) => value !== null) && (
                <details className="rounded-lg border p-3">
                    <summary className="cursor-pointer text-sm font-medium">
                    查看性能分析
                    </summary>

                    <div className="mt-3 grid gap-3 sm:grid-cols-2">
                    {[
                        {
                        label: "DeepSeek 生成 SQL",
                        value: item.generation_duration_ms,
                        },
                        {
                        label: "SQLGlot 安全校验",
                        value: item.validation_duration_ms,
                        },
                        {
                        label: "PostgreSQL 查询及取数",
                        value: item.execution_duration_ms,
                        },
                        {
                        label: "AI 中文分析",
                        value: item.answer_duration_ms,
                        },
                    ].map((stage) => (
                        <div
                        key={stage.label}
                        className="rounded-lg bg-muted/50 p-3"
                        >
                        <p className="text-xs text-muted-foreground">
                            {stage.label}
                        </p>

                        <p className="mt-1 text-lg font-semibold tabular-nums">
                            {stage.value === null
                            ? "未执行"
                            : `${stage.value} ms`}
                        </p>
                        </div>
                    ))}
                    </div>
                </details>
                )}

              </div>

              {item.generated_sql && (
                <details className="rounded-lg bg-muted/50 p-3">
                  <summary className="cursor-pointer text-sm font-medium">
                    查看生成的 SQL
                  </summary>

                  <pre className="mt-3 overflow-x-auto whitespace-pre-wrap break-words text-xs">
                    <code>{item.generated_sql}</code>
                  </pre>
                </details>
              )}

              {item.error_message && (
                <div className="rounded-lg border border-red-200 p-3">
                  <p className="text-xs font-medium text-red-600">
                    失败信息
                  </p>

                  <p className="mt-1 break-words text-xs">
                    {item.error_message}
                  </p>
                </div>
              )}
            </article>
          ))}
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
