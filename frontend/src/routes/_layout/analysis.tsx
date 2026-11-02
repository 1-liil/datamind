import { apiRequest } from "@/lib/api"
import { createFileRoute, Link } from "@tanstack/react-router"
import { useEffect, useState } from "react"
import type { FormEvent } from "react"
import {
  BarChart3,
  Database,
  LoaderCircle,
  Send,
  Sparkles,
} from "lucide-react"

export const Route = createFileRoute("/_layout/analysis")({
  component: AnalysisPage,
})

type Dataset = {
  id: string
  name: string
  status: string
}

type ChartConfig = {
  type: string
  title: string
  x_key: string
  y_key: string
  data: Record<string, string | number>[]
}

type AskResult = {
  question: string
  answer?: string
  generated_sql: string
  executed_sql: string
  row_count: number
  rows: Record<string, unknown>[]
  chart?: ChartConfig | null
}

type ResultTab = "chart" | "table" | "sql"

const EXAMPLES = [
  "统计各个商品的销售总额，并按销售额降序排列",
  "分析每个月的销售额变化趋势",
  "这份数据一共有多少条记录？",
]



// 数值和普通数据的展示格式
function formatValue(value: unknown): string {
  if (value == null) return "—"
  if (typeof value === "number") {
    return value.toLocaleString("zh-CN")
  }
  if (typeof value === "object") {
    return JSON.stringify(value)
  }
  return String(value)
}

// 根据后端返回的图表配置渲染图表
function ResultChart({ chart }: { chart: ChartConfig }) {
  const values = chart.data.map((row) =>
    Number(row[chart.y_key]),
  )

  if (
    values.length < 2 ||
    values.some((value) => !Number.isFinite(value))
  ) {
    return (
      <p className="text-sm text-muted-foreground">
        当前数据不适合生成图表，请查看数据表。
      </p>
    )
  }

  // 柱状图：适合商品、类别等分组统计
  if (chart.type === "bar") {
    const max = Math.max(...values)

    if (max <= 0 || values.some((value) => value < 0)) {
      return (
        <p className="text-sm text-muted-foreground">
          当前数值不适合基础柱状图，请查看数据表。
        </p>
      )
    }

    return (
      <div className="space-y-4">
        <h3 className="text-sm font-medium">{chart.title}</h3>

        {chart.data.map((row, index) => {
          const value = values[index]

          return (
            <div key={index} className="space-y-1.5">
              <div className="flex justify-between gap-3 text-sm">
                <span className="truncate">
                  {String(row[chart.x_key])}
                </span>
                <span className="shrink-0 tabular-nums">
                  {formatValue(value)}
                </span>
              </div>

              <div className="h-4 overflow-hidden rounded-full bg-muted">
                <div
                  className="h-full rounded-full bg-primary transition-all"
                  style={{
                    width: `${(value / max) * 100}%`,
                  }}
                />
              </div>
            </div>
          )
        })}
      </div>
    )
  }

  // 折线图：适合时间序列
  if (chart.type === "line") {
    const low = Math.min(0, ...values)
    const high = Math.max(...values)
    const range = high - low || 1

    const points = values.map((value, index) => {
      const x = 24 + (index / (values.length - 1)) * 652
      const y = 206 - ((value - low) / range) * 176

      return { x, y, value }
    })

    const labels = [
      0,
      Math.floor((chart.data.length - 1) / 2),
      chart.data.length - 1,
    ]

    return (
      <div className="space-y-3">
        <h3 className="text-sm font-medium">{chart.title}</h3>

        <div className="rounded-lg border p-3">
          <svg
            viewBox="0 0 700 230"
            className="h-56 w-full text-primary"
            role="img"
            aria-label={chart.title}
          >
            <line
              x1="24"
              y1="206"
              x2="676"
              y2="206"
              stroke="currentColor"
              opacity="0.2"
            />

            <polyline
              points={points
                .map((point) => `${point.x},${point.y}`)
                .join(" ")}
              fill="none"
              stroke="currentColor"
              strokeWidth="3"
              strokeLinejoin="round"
              strokeLinecap="round"
            />

            {points.map((point, index) => (
              <circle
                key={index}
                cx={point.x}
                cy={point.y}
                r="4"
                fill="currentColor"
              >
                <title>
                  {`${chart.data[index][chart.x_key]}: ${formatValue(point.value)}`}
                </title>
              </circle>
            ))}
          </svg>

          <div className="flex justify-between gap-2 text-xs text-muted-foreground">
            {labels.map((index) => (
              <span key={index}>
                {String(chart.data[index][chart.x_key])}
              </span>
            ))}
          </div>
        </div>
      </div>
    )
  }

  return (
    <p className="text-sm text-muted-foreground">
      暂不支持 {chart.type} 类型图表，请查看数据表。
    </p>
  )
}

function AnalysisPage() {
  const [datasets, setDatasets] = useState<Dataset[]>([])
  const [datasetId, setDatasetId] = useState("")
  const [question, setQuestion] = useState("")
  const [result, setResult] = useState<AskResult | null>(null)

  const [tab, setTab] = useState<ResultTab>("chart")
  const [loading, setLoading] = useState(false)
  const [loadingDatasets, setLoadingDatasets] = useState(true)
  const [error, setError] = useState("")

  // 加载已经导入完成的数据集
  useEffect(() => {
    let active = true

    apiRequest<Dataset[]>("/datasets/")
      .then((data) => {
        if (!active) return

        const ready = data.filter(
          (dataset) => dataset.status === "ready",
        )

        setDatasets(ready)
        setDatasetId(ready[0]?.id ?? "")
      })
      .catch((err) => {
        if (active) {
          setError(
            err instanceof Error ? err.message : "加载失败",
          )
        }
      })
      .finally(() => {
        if (active) setLoadingDatasets(false)
      })

    return () => {
      active = false
    }
  }, [])

  function selectDataset(id: string) {
    setDatasetId(id)
    setResult(null)
    setError("")
  }

  async function handleAsk(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()

    if (!datasetId || !question.trim() || loading) return

    setLoading(true)
    setError("")
    setResult(null)

    try {
      const data = await apiRequest<AskResult>(
        `/datasets/${datasetId}/ask`,
        {
          method: "POST",
          body: JSON.stringify({
            question: question.trim(),
          }),
        },
      )

      setResult(data)
      setTab(data.chart ? "chart" : "table")
    } catch (err) {
      setError(
        err instanceof Error ? err.message : "AI 分析失败",
      )
    } finally {
      setLoading(false)
    }
  }

  const columns = result
    ? Object.keys(result.rows[0] ?? {})
    : []

  const tabs: { id: ResultTab; label: string }[] = [
    { id: "chart", label: "图表" },
    { id: "table", label: "数据表" },
    { id: "sql", label: "执行 SQL" },
  ]

  return (
    <div className="mx-auto max-w-7xl space-y-6 p-6">
      {/* 顶部标题 */}
      <header className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <div className="flex items-center gap-2">
            <Sparkles className="h-6 w-6 text-primary" />
            <h1 className="text-2xl font-semibold">
              AI 数据分析
            </h1>
          </div>

          <p className="mt-2 text-sm text-muted-foreground">
            用自然语言提问，让 AI 帮你探索真实数据
          </p>
        </div>

        <Link
          to="/datasets"
          className="rounded-lg border px-4 py-2 text-sm hover:bg-accent"
        >
          管理数据集
        </Link>
      </header>

      {/* 左侧提问 / 右侧结果 */}
      <div className="grid items-start gap-5 lg:grid-cols-[300px_minmax(0,1fr)]">
        <aside className="space-y-5 rounded-xl border bg-card p-5">
          <form onSubmit={handleAsk} className="space-y-5">
            <div className="space-y-2">
              <label
                htmlFor="dataset"
                className="flex items-center gap-2 text-sm font-medium"
              >
                <Database className="h-4 w-4" />
                选择数据集
              </label>

              <select
                id="dataset"
                value={datasetId}
                onChange={(e) => selectDataset(e.target.value)}
                disabled={loading || loadingDatasets}
                className="w-full rounded-lg border bg-background px-3 py-2.5 text-sm"
              >
                {datasets.length === 0 && (
                  <option value="">
                    {loadingDatasets ? "加载中..." : "暂无可分析数据集"}
                  </option>
                )}

                {datasets.map((dataset) => (
                  <option key={dataset.id} value={dataset.id}>
                    {dataset.name}
                  </option>
                ))}
              </select>

              {!loadingDatasets && datasets.length === 0 && (
                <Link
                  to="/datasets"
                  className="inline-block text-xs text-primary underline"
                >
                  去创建并导入数据集
                </Link>
              )}
            </div>

            <div className="space-y-2">
              <label
                htmlFor="question"
                className="text-sm font-medium"
              >
                你想了解什么？
              </label>

              <textarea
                id="question"
                value={question}
                onChange={(e) => setQuestion(e.target.value)}
                maxLength={500}
                rows={5}
                placeholder="例如：哪个商品的销售总额最高？"
                className="w-full resize-y rounded-lg border bg-background p-3 text-sm outline-none focus:ring-2 focus:ring-ring"
              />
            </div>

            <button
              type="submit"
              disabled={
                loading ||
                !datasetId ||
                !question.trim()
              }
              className="flex w-full items-center justify-center gap-2 rounded-lg bg-primary px-4 py-3 text-sm font-medium text-primary-foreground disabled:opacity-50"
            >
              {loading ? (
                <>
                  <LoaderCircle className="h-4 w-4 animate-spin" />
                  正在分析...
                </>
              ) : (
                <>
                  <Send className="h-4 w-4" />
                  开始 AI 分析
                </>
              )}
            </button>
          </form>

          <div className="border-t pt-5">
            <p className="mb-3 text-sm font-medium">
              试试这些问题
            </p>

            <div className="space-y-2">
              {EXAMPLES.map((example) => (
                <button
                  key={example}
                  type="button"
                  onClick={() => setQuestion(example)}
                  className="w-full rounded-lg border p-3 text-left text-xs leading-relaxed transition-colors hover:bg-accent"
                >
                  {example}
                </button>
              ))}
            </div>
          </div>
        </aside>

        {/* 分析结果工作区 */}
        <main className="min-w-0 rounded-xl border bg-card p-6">
          {error && (
            <div
              role="alert"
              className="mb-5 rounded-lg border border-destructive/40 p-4 text-sm text-destructive"
            >
              {error}
            </div>
          )}

          {loading && (
            <div className="flex min-h-80 flex-col items-center justify-center gap-4 text-center">
              <LoaderCircle className="h-9 w-9 animate-spin text-primary" />

              <div>
                <h2 className="font-semibold">
                  正在分析你的数据
                </h2>
                <p className="mt-2 text-sm text-muted-foreground">
                  正在生成 SQL、查询数据库并整理结论
                </p>
              </div>
            </div>
          )}

          {!loading && !result && (
            <div className="flex min-h-80 flex-col items-center justify-center gap-4 text-center">
              <div className="rounded-2xl bg-muted p-4">
                <BarChart3 className="h-9 w-9 text-muted-foreground" />
              </div>

              <div>
                <h2 className="font-semibold">
                  从一个问题开始探索数据
                </h2>
                <p className="mt-2 max-w-sm text-sm text-muted-foreground">
                  选择数据集并提出问题，
                  AI 将根据真实查询结果生成结论和图表。
                </p>
              </div>
            </div>
          )}

          {!loading && result && (
            <div className="space-y-6">
              {/* 本次提问 */}
              <div>
                <p className="mb-2 text-xs text-muted-foreground">
                  你的问题
                </p>
                <h2 className="text-lg font-semibold">
                  {result.question}
                </h2>
              </div>

              {/* AI 结论 */}
              <section className="rounded-xl bg-muted/60 p-5">
                <div className="mb-3 flex items-center gap-2">
                  <Sparkles className="h-4 w-4 text-primary" />
                  <h3 className="font-semibold">AI 分析结论</h3>
                </div>

                <p className="whitespace-pre-wrap text-sm leading-7">
                  {result.answer || "本次查询未生成文字结论。"}
                </p>
              </section>

              {/* 结果切换 */}
              <section>
                <div className="flex flex-wrap items-center justify-between gap-3 border-b pb-3">
                  <div className="flex gap-1">
                    {tabs.map((item) => (
                      <button
                        key={item.id}
                        type="button"
                        onClick={() => setTab(item.id)}
                        className={`rounded-lg px-4 py-2 text-sm ${
                          tab === item.id
                            ? "bg-accent font-semibold text-foreground"
                            : "text-muted-foreground hover:bg-accent/50"
                        }`}
                      >
                        {item.label}
                      </button>
                    ))}
                  </div>

                  <span className="text-xs text-muted-foreground">
                    返回 {result.row_count} 行
                  </span>
                </div>

                <div className="min-h-48 pt-5">
                  {tab === "chart" && (
                    result.chart ? (
                      <ResultChart chart={result.chart} />
                    ) : (
                      <p className="text-sm text-muted-foreground">
                        本次查询结果不适合生成图表，
                        可以切换到数据表查看。
                      </p>
                    )
                  )}

                  {tab === "table" && (
                    <div className="overflow-x-auto">
                      {result.rows.length === 0 ? (
                        <p className="text-sm text-muted-foreground">
                          本次没有查询到数据。
                        </p>
                      ) : (
                        <table className="w-full text-sm">
                          <thead>
                            <tr className="border-b bg-muted/40">
                              {columns.map((column) => (
                                <th
                                  key={column}
                                  className="px-4 py-3 text-left font-medium"
                                >
                                  {column}
                                </th>
                              ))}
                            </tr>
                          </thead>

                          <tbody>
                            {result.rows.map((row, index) => (
                              <tr
                                key={index}
                                className="border-b"
                              >
                                {columns.map((column) => (
                                  <td
                                    key={column}
                                    className="px-4 py-3"
                                  >
                                    {formatValue(row[column])}
                                  </td>
                                ))}
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      )}
                    </div>
                  )}

                  {tab === "sql" && (
                    <div className="space-y-2">
                      <p className="text-xs text-muted-foreground">
                        经过安全校验后执行的 SQL
                      </p>

                      <pre className="overflow-x-auto rounded-lg bg-muted p-4 text-xs leading-6">
                        {result.executed_sql}
                      </pre>
                    </div>
                  )}
                </div>
              </section>
            </div>
          )}
        </main>
      </div>
    </div>
  )
}
