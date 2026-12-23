import { apiRequest, apiStreamSSE } from "@/lib/api"
import { createFileRoute, Link } from "@tanstack/react-router"
import { useEffect, useRef, useState } from "react"
import type { FormEvent } from "react"
import {
  BarChart3,
  CheckCircle2,
  Database,
  LoaderCircle,
  MessageSquarePlus,
  Send,
  Sparkles,
  Square,
  XCircle,
} from "lucide-react"
import { QueryHistory } from "@/components/analysis/QueryHistory"
import { AgentRunHistory } from "@/components/analysis/AgentRunHistory"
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
  truncated?: boolean
}

type AnalysisMode = "workflow" | "agent"

type AgentTrace = {
  step: number
  action: string
  success: boolean
  duration_ms: number
  error_code: string | null
}

// 本次 Agent 运行期间每次成功的 SQL 及其结果预览
// 由后端 query_history 返回；与持久化的 QueryExecution 无关。
type AgentQueryRecord = {
  sql?: string | null
  row_count?: number | null
  rows?: Record<string, unknown>[]
  truncated?: boolean
}

type AgentBudget = {
  prompt_tokens: number
  completion_tokens: number
  total_tokens: number
  llm_calls: number
  estimated_cost_usd: number
  elapsed_ms: number
}

type AgentAskResponse = {
  agent_run_id?: string
  session_id?: string | null
  dataset_id: string
  question: string
  status: "success" | "failed"
  answer: string | null
  error: string | null
  query_result: {
    executed_sql: string | null
    row_count: number
    rows: Record<string, unknown>[]
    truncated?: boolean
  } | null
  elapsed_ms: number
  traces: AgentTrace[]
  query_history?: AgentQueryRecord[]
  chart?: ChartConfig | null
  memory_turns?: number
  budget?: AgentBudget | null
}

type AgentRunSummary = Pick<
  AgentAskResponse,
  "status" | "error" | "elapsed_ms" | "traces" | "query_history" | "budget" | "memory_turns"
>

function createSessionId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID()
  }
  return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0
    const v = c === "x" ? r : (r & 0x3) | 0x8
    return v.toString(16)
  })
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
  const [mode, setMode] = useState<AnalysisMode>("workflow")
  const [result, setResult] = useState<AskResult | null>(null)
  const [agentRun, setAgentRun] = useState<AgentRunSummary | null>(null)

  const [tab, setTab] = useState<ResultTab>("chart")
  const [loading, setLoading] = useState(false)
  const [historyRefreshKey, setHistoryRefreshKey] = useState(0)
  const [loadingDatasets, setLoadingDatasets] = useState(true)
  const [error, setError] = useState("")
  const [sessionId, setSessionId] = useState<string>(() => createSessionId())
  const [sessionTurns, setSessionTurns] = useState(0)
  const [liveTraces, setLiveTraces] = useState<AgentTrace[]>([])
  const [livePhase, setLivePhase] = useState("")
  const [liveBudget, setLiveBudget] = useState<AgentBudget | null>(null)
  const abortControllerRef = useRef<AbortController | null>(null)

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
    setAgentRun(null)
    setLiveTraces([])
    setLiveBudget(null)
    setSessionId(createSessionId())
    setSessionTurns(0)
    setError("")
  }

  function resetSession() {
    if (loading) return
    setSessionId(createSessionId())
    setSessionTurns(0)
    setQuestion("")
    setResult(null)
    setAgentRun(null)
    setLiveTraces([])
    setLiveBudget(null)
    setError("")
  }

  function cancelStream() {
    abortControllerRef.current?.abort()
    abortControllerRef.current = null
  }

  function changeMode(nextMode: AnalysisMode) {
    if (loading || mode === nextMode) return
    setMode(nextMode)
    setResult(null)
    setAgentRun(null)
    setLiveTraces([])
    setLiveBudget(null)
    setError("")
    setTab(nextMode === "agent" ? "table" : "chart")
  }

  async function handleAsk(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()

    if (!datasetId || !question.trim() || loading) return

    const requestedMode = mode
    const userQuestion = question.trim()

    setLoading(true)
    setError("")
    setResult(null)
    setAgentRun(null)
    setLiveTraces([])
    setLiveBudget(null)
    setLivePhase("")

    try {
      if (requestedMode === "agent") {
        const controller = new AbortController()
        abortControllerRef.current = controller
        let finalData: AgentAskResponse | null = null

        await apiStreamSSE(
          `/datasets/${datasetId}/agent/ask/stream`,
          {
            question: userQuestion,
            session_id: sessionId,
          },
          (msg) => {
            if (msg.event === "run_started") {
              setLivePhase("已初始化 Agent 任务，准备规划...")
            } else if (msg.event === "step_started") {
              const payload = msg.data as { step?: number }
              setLivePhase(`第 ${payload.step ?? "?"} 步：模型规划中...`)
            } else if (msg.event === "step_completed") {
              const step = msg.data as AgentTrace
              setLiveTraces((prev) => [...prev, step])
              setLivePhase(`已完成第 ${step.step} 步：${step.action}`)
            } else if (msg.event === "budget_update") {
              setLiveBudget(msg.data as AgentBudget)
            } else if (msg.event === "run_completed") {
              finalData = msg.data as AgentAskResponse
            } else if (msg.event === "error") {
              const payload = msg.data as { message?: string }
              setError(payload.message ?? "流式执行失败")
            }
          },
          controller.signal,
        )

        if (finalData) {
          const data: AgentAskResponse = finalData
          setAgentRun({
            status: data.status,
            error: data.error,
            elapsed_ms: data.elapsed_ms,
            traces: data.traces,
            query_history: data.query_history,
            budget: data.budget,
            memory_turns: data.memory_turns,
          })

          if (data.status !== "success") {
            setError(`Agent 未完成任务：${data.error ?? "未知错误"}`)
          } else {
            setSessionTurns((prev) => prev + 1)
            setQuestion("")
            if (!data.query_result) {
              setError("Agent 返回成功状态，但缺少数据库查询结果")
            } else {
              const query = data.query_result
              setResult({
                question: data.question,
                answer: data.answer ?? "",
                generated_sql: query.executed_sql ?? "",
                executed_sql: query.executed_sql ?? "",
                row_count: query.row_count,
                rows: query.rows,
                chart: data.chart ?? null,
                truncated: query.truncated ?? false,
              })
              setTab(data.chart ? "chart" : "table")
            }
          }
        }
      } else {
        // 原有固定工作流完全保留
        const data = await apiRequest<AskResult>(
          `/datasets/${datasetId}/ask`,
          {
            method: "POST",
            body: JSON.stringify({ question: userQuestion }),
          },
        )
        setResult(data)
        setQuestion("")
        setTab(data.chart ? "chart" : "table")
      }
    } catch (err) {
      if (err instanceof DOMException && err.name === "AbortError") {
        setError("已取消本次分析请求")
      } else {
        setError(err instanceof Error ? err.message : "AI 分析失败")
      }
    } finally {
      abortControllerRef.current = null
      setLoading(false)
      setLivePhase("")
      setHistoryRefreshKey((value) => value + 1)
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

            {/* 分析模式 */}
            <div className="space-y-2">
              <p className="text-sm font-medium">分析模式</p>
              <div className="grid grid-cols-2 gap-2" role="group" aria-label="分析模式">
                <button
                  type="button"
                  disabled={loading}
                  aria-pressed={mode === "workflow"}
                  onClick={() => changeMode("workflow")}
                  className={`rounded-lg border px-3 py-2 text-sm disabled:opacity-50 ${
                    mode === "workflow"
                      ? "border-primary bg-primary/10 font-medium text-primary"
                      : "hover:bg-accent"
                  }`}
                >
                  普通分析
                </button>
                <button
                  type="button"
                  disabled={loading}
                  aria-pressed={mode === "agent"}
                  onClick={() => changeMode("agent")}
                  className={`rounded-lg border px-3 py-2 text-sm disabled:opacity-50 ${
                    mode === "agent"
                      ? "border-primary bg-primary/10 font-medium text-primary"
                      : "hover:bg-accent"
                  }`}
                >
                  Agent 分析
                </button>
              </div>
              <p className="text-xs text-muted-foreground">
                {mode === "agent"
                  ? "支持 SSE 实时轨迹、多轮会话记忆与在线预算护栏。"
                  : "使用原有固定流程生成 SQL、查询并生成图表。"}
              </p>
              {mode === "agent" && (
                <div className="flex items-center justify-between gap-2 rounded-lg bg-muted/50 px-3 py-2 text-xs">
                  <span className="text-muted-foreground">
                    多轮会话：已记住 {sessionTurns} 轮
                  </span>
                  <button
                    type="button"
                    disabled={loading}
                    onClick={resetSession}
                    className="inline-flex items-center gap-1 font-medium text-primary hover:underline disabled:opacity-50"
                  >
                    <MessageSquarePlus className="h-3.5 w-3.5" />
                    新对话
                  </button>
                </div>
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

            <div className="flex gap-2">
              <button
                type="submit"
                disabled={
                  loading ||
                  !datasetId ||
                  !question.trim()
                }
                className="flex flex-1 items-center justify-center gap-2 rounded-lg bg-primary px-4 py-3 text-sm font-medium text-primary-foreground disabled:opacity-50"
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
              {loading && mode === "agent" && (
                <button
                  type="button"
                  onClick={cancelStream}
                  className="inline-flex items-center justify-center gap-1.5 rounded-lg border border-destructive/40 px-3 py-3 text-sm font-medium text-destructive hover:bg-destructive/10"
                >
                  <Square className="h-3.5 w-3.5" />
                  取消
                </button>
              )}
            </div>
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

          {!loading && agentRun && (
            <section className="mb-6 space-y-3 rounded-xl border p-4">
              <div className="flex flex-wrap items-center justify-between gap-3">
                <h3 className="font-semibold">Agent 执行轨迹</h3>
                <div className="flex flex-wrap items-center gap-3 text-xs text-muted-foreground">
                  {typeof agentRun.memory_turns === "number" && agentRun.memory_turns > 0 && (
                    <span>已引用 {agentRun.memory_turns} 轮记忆</span>
                  )}
                  {agentRun.budget && (
                    <span>
                      {formatValue(agentRun.budget.total_tokens)} tokens · $
                      {agentRun.budget.estimated_cost_usd.toFixed(5)}
                    </span>
                  )}
                  <span>总耗时 {formatValue(agentRun.elapsed_ms)} ms</span>
                </div>
              </div>

              <p className="text-xs text-muted-foreground">
                本次成功执行 {agentRun.traces.filter(
                  (step) => step.action === "execute_sql" && step.success,
                ).length} 条 SQL。点击成功的 SQL 步骤，可查看语句及结果预览。
              </p>

              {agentRun.traces.length === 0 ? (
                <p className="text-sm text-muted-foreground">
                  本次运行未产生工具执行轨迹。
                </p>
              ) : (
                <ol className="space-y-2">
                  {agentRun.traces.map((trace, index) => {
                    // query_history 只保存成功的 execute_sql，按成功顺序与轨迹对应。
                    const priorSuccessfulQueries = agentRun.traces
                      .slice(0, index)
                      .filter((step) =>
                        step.action === "execute_sql" && step.success,
                      ).length
                    const query = trace.action === "execute_sql" && trace.success
                      ? agentRun.query_history?.[priorSuccessfulQueries]
                      : undefined
                    const previewRows = query?.rows ?? []
                    const previewColumns = Object.keys(previewRows[0] ?? {})

                    return (
                      <li
                        key={trace.step}
                        className="space-y-3 rounded-lg bg-muted/50 p-3 text-sm"
                      >
                        <div className="flex flex-wrap items-center gap-2">
                          {trace.success ? (
                            <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-600" />
                          ) : (
                            <XCircle className="h-4 w-4 shrink-0 text-destructive" />
                          )}
                          <span className="font-medium">
                            {trace.step}. {trace.action}
                          </span>
                          <span className="ml-auto tabular-nums text-muted-foreground">
                            {trace.duration_ms} ms
                          </span>
                        </div>

                        {trace.error_code && (
                          <p className="text-xs text-destructive">
                            错误类型：{trace.error_code}
                          </p>
                        )}

                        {query && (
                          <details className="rounded-lg border bg-background p-3">
                            <summary className="cursor-pointer font-medium">
                              查看本次 SQL 与查询结果
                            </summary>
                            <div className="mt-3 space-y-3">
                              <div>
                                <p className="mb-1 text-xs text-muted-foreground">
                                  实际执行的 SQL
                                </p>
                                <pre className="overflow-x-auto whitespace-pre-wrap break-words rounded-md bg-muted p-3 text-xs leading-6">
                                  {query.sql || "未记录 SQL"}
                                </pre>
                              </div>
                              <p className="text-xs text-muted-foreground">
                                SQL 返回 {query.row_count ?? "未知"} 行；下面最多显示 10 行预览
                                {query.truncated ? "（结果已截断）" : ""}。
                              </p>
                              {previewRows.length === 0 ? (
                                <p className="text-xs text-muted-foreground">没有可显示的结果行。</p>
                              ) : (
                                <div className="overflow-x-auto rounded-md border">
                                  <table className="w-full text-xs">
                                    <thead>
                                      <tr className="border-b bg-muted/40">
                                        {previewColumns.map((col) => (
                                          <th key={col} className="whitespace-nowrap px-3 py-2 text-left font-medium">
                                            {col}
                                          </th>
                                        ))}
                                      </tr>
                                    </thead>
                                    <tbody>
                                      {previewRows.map((row, rowIndex) => (
                                        <tr key={rowIndex} className="border-b last:border-b-0">
                                          {previewColumns.map((col) => (
                                            <td key={col} className="px-3 py-2">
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

              {!agentRun.query_history && (
                <p className="text-xs text-amber-700 dark:text-amber-400">
                  后端尚未返回 query_history，目前只能查看动作和耗时。
                  请在 Agent API 的返回字典中加入 query_history 字段。
                </p>
              )}
              <p className="text-xs text-muted-foreground">
                步骤耗时仅统计工具调用，不包含模型决策；总耗时包含模型请求。
                以上结果仅存在于本次页面请求中，尚未存入查询历史表。
              </p>
            </section>
          )}

          {loading && (
            <div className="space-y-4">
              <div className="flex items-center gap-3 rounded-xl border bg-muted/40 p-4">
                <LoaderCircle className="h-5 w-5 shrink-0 animate-spin text-primary" />
                <div className="min-w-0 flex-1">
                  <h2 className="text-sm font-semibold">
                    {mode === "agent"
                      ? livePhase || "Agent 正在决策、检查 SQL 并查询数据库"
                      : "正在生成 SQL、查询数据库并整理结论"}
                  </h2>
                  {liveBudget && (
                    <p className="mt-1 text-xs text-muted-foreground">
                      实时消耗：{formatValue(liveBudget.total_tokens)} tokens · 估算 $
                      {liveBudget.estimated_cost_usd.toFixed(5)}
                    </p>
                  )}
                </div>
              </div>

              {mode === "agent" && liveTraces.length > 0 && (
                <ol className="space-y-2">
                  {liveTraces.map((trace) => (
                    <li
                      key={`${trace.step}-${trace.action}`}
                      className="flex items-center gap-2 rounded-lg bg-muted/50 p-3 text-sm"
                    >
                      {trace.success ? (
                        <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-600" />
                      ) : (
                        <XCircle className="h-4 w-4 shrink-0 text-destructive" />
                      )}
                      <span className="font-medium">
                        {trace.step}. {trace.action}
                      </span>
                      {trace.error_code && (
                        <span className="text-xs text-destructive">
                          ({trace.error_code})
                        </span>
                      )}
                      <span className="ml-auto tabular-nums text-muted-foreground">
                        {trace.duration_ms} ms
                      </span>
                    </li>
                  ))}
                </ol>
              )}
            </div>
          )}

          {!loading && !result && !error && (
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
                    {result.truncated ? "（仅展示部分数据）" : ""}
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
      {mode === "workflow" ? (
        <QueryHistory
          datasetId={datasetId}
          refreshKey={historyRefreshKey}
        />
      ) : (
        <AgentRunHistory
          datasetId={datasetId}
          refreshKey={historyRefreshKey}
        />
      )}
    </div>
  )
  
}
