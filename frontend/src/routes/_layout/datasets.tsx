
import { createFileRoute, Link } from "@tanstack/react-router"
import { useEffect, useRef, useState } from "react"
import {
  ArrowRight,
  CheckCircle2,
  Database,
  FileSpreadsheet,
  Loader2,
  Plus,
  Upload,
} from "lucide-react"
import { apiRequest } from "@/lib/api"

export const Route = createFileRoute("/_layout/datasets")({
  component: DatasetsPage,
})

type Dataset = {
  id: string
  name: string
  description?: string | null
  status: string
  file_name?: string | null
}

type PreviewResult = {
  file_name: string
  row_count: number
  column_count: number
  columns: {
    name: string
    type: string
    dtype: string
    missing_count: number
  }[]
  preview: Record<string, unknown>[]
  preview_count: number
}

const MAX_FILE_SIZE = 5 * 1024 * 1024

const buttonClass =
  "inline-flex items-center justify-center gap-2 rounded-lg bg-primary px-4 py-2.5 text-sm font-medium text-primary-foreground disabled:cursor-not-allowed disabled:opacity-50"

const secondaryButtonClass =
  "inline-flex items-center justify-center rounded-lg border px-4 py-2.5 text-sm font-medium hover:bg-accent disabled:opacity-50"

function statusText(status: string) {
  if (status === "ready") return "可分析"
  if (status === "uploaded") return "待导入"
  return "待上传"
}

function validateFile(file: File): string | null {
  if (!/\.(csv|xlsx)$/i.test(file.name)) {
    return "仅支持 CSV 和 XLSX"
  }

  if (file.size === 0) {
    return "文件不能为空"
  }

  if (file.size > MAX_FILE_SIZE) {
    return "文件大小不能超过 5 MB"
  }

  return null
}

function cellText(value: unknown) {
  if (value == null) return "—"

  return typeof value === "object"
    ? JSON.stringify(value)
    : String(value)
}

// 上传前、上传后共用的预览组件
function PreviewPanel({
  data,
}: {
  data: PreviewResult
}) {
  return (
    <section className="space-y-5 rounded-xl border bg-background p-5">
      <div>
        <h3 className="font-semibold">数据预览</h3>

        <p className="mt-1 text-sm text-muted-foreground">
          {data.file_name || "已导入数据"} ·
          {" "}{data.row_count} 行 ·
          {" "}{data.column_count} 列 ·
          {" "}展示前 {data.preview_count} 行
        </p>
      </div>

      {/* 字段信息 */}
      <div>
        <h4 className="mb-2 text-sm font-medium">
          字段信息
        </h4>

        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b">
                <th className="p-2 text-left">字段名</th>
                <th className="p-2 text-left">类型</th>
                <th className="p-2 text-right">缺失值</th>
              </tr>
            </thead>

            <tbody>
              {data.columns.map((column) => (
                <tr
                  key={column.name}
                  className="border-b"
                >
                  <td className="p-2">
                    {column.name}
                  </td>

                  <td className="p-2">
                    {column.type}
                  </td>

                  <td className="p-2 text-right">
                    {column.missing_count}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>

      {/* 前五行数据 */}
      <div>
        <h4 className="mb-2 text-sm font-medium">
          数据样例
        </h4>

        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b">
                {data.columns.map((column) => (
                  <th
                    key={column.name}
                    className="p-2 text-left"
                  >
                    {column.name}
                  </th>
                ))}
              </tr>
            </thead>

            <tbody>
              {data.preview.map((row, index) => (
                <tr
                  key={index}
                  className="border-b"
                >
                  {data.columns.map((column) => (
                    <td
                      key={column.name}
                      className="p-2"
                    >
                      {cellText(row[column.name])}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>

          {data.preview.length === 0 && (
            <p className="p-3 text-sm text-muted-foreground">
              暂无数据行
            </p>
          )}
        </div>
      </div>
    </section>
  )
}

function DatasetsPage() {
  const [datasets, setDatasets] = useState<Dataset[]>([])
  const [selectedId, setSelectedId] = useState("")

  const [showCreate, setShowCreate] = useState(false)
  const [newName, setNewName] = useState("")

  const [file, setFile] = useState<File | null>(null)
  const [preview, setPreview] =
    useState<PreviewResult | null>(null)

  const [busy, setBusy] = useState(false)
  const [initializing, setInitializing] = useState(true)
  const [error, setError] = useState("")
  const [message, setMessage] = useState("")

  const fileInputRef = useRef<HTMLInputElement>(null)

  const selected = datasets.find(
    (dataset) => dataset.id === selectedId,
  )

  // 刷新数据集列表
  async function refreshDatasets(preferredId?: string) {
    const data = await apiRequest<Dataset[]>("/datasets/")

    setDatasets(data)

    setSelectedId((previous) => {
      if (
        preferredId &&
        data.some((d) => d.id === preferredId)
      ) {
        return preferredId
      }

      if (data.some((d) => d.id === previous)) {
        return previous
      }

      return data[0]?.id ?? ""
    })
  }

  // 页面加载时获取已有数据集
  useEffect(() => {
    let active = true

    apiRequest<Dataset[]>("/datasets/")
      .then((data) => {
        if (!active) return

        setDatasets(data)
        setSelectedId(data[0]?.id ?? "")
      })
      .catch((err: unknown) => {
        if (active) {
          setError(
            err instanceof Error
              ? err.message
              : "加载失败",
          )
        }
      })
      .finally(() => {
        if (active) {
          setInitializing(false)
        }
      })

    return () => {
      active = false
    }
  }, [])

  // 统一处理异步操作
  async function runAction(
    action: () => Promise<void>,
  ) {
    if (busy) return

    setBusy(true)
    setError("")
    setMessage("")

    try {
      await action()
    } catch (err) {
      setError(
        err instanceof Error
          ? err.message
          : "操作失败",
      )
    } finally {
      setBusy(false)
    }
  }

  // 清理文件输入和预览
  function resetFileInput() {
    setFile(null)
    setPreview(null)

    if (fileInputRef.current) {
      fileInputRef.current.value = ""
    }
  }

  // 切换数据集
  function changeDataset(id: string) {
    if (busy) return

    setSelectedId(id)
    resetFileInput()
    setError("")
    setMessage("")
  }

  // 创建数据集
  async function handleCreate() {
    if (!newName.trim()) return

    await runAction(async () => {
      const created = await apiRequest<Dataset>(
        "/datasets/",
        {
          method: "POST",
          body: JSON.stringify({
            name: newName.trim(),
            description: "通过 DataMind 创建",
          }),
        },
      )

      await refreshDatasets(created.id)

      setNewName("")
      setShowCreate(false)
      resetFileInput()

      setMessage("数据集创建成功，可以选择文件了。")
    })
  }

  // 上传前预览：从用户选择的本地文件读取
  async function handleLocalPreview() {
    if (!file) return

    const validationError = validateFile(file)

    if (validationError) {
      setError(validationError)
      return
    }

    await runAction(async () => {
      setPreview(null)

      const formData = new FormData()
      formData.append("file", file)

      const data = await apiRequest<PreviewResult>(
        "/datasets/preview",
        {
          method: "POST",
          body: formData,
        },
      )

      setPreview(data)
    })
  }

  // 上传后预览：通过 Dataset ID 查询已保存的数据
  async function handleSavedPreview() {
    if (
      !selected ||
      !["uploaded", "ready"].includes(selected.status)
    ) {
      return
    }

    const id = selected.id

    await runAction(async () => {
      setPreview(null)

      const data = await apiRequest<PreviewResult>(
        `/datasets/${id}/preview`,
      )

      setPreview(data)
    })
  }

  // 上传文件
  async function handleUpload() {
    if (!file || !selected || selected.file_name) {
      return
    }

    const validationError = validateFile(file)

    if (validationError) {
      setError(validationError)
      return
    }

    const id = selected.id

    await runAction(async () => {
      const formData = new FormData()
      formData.append("file", file)

      await apiRequest(
        `/datasets/${id}/file`,
        {
          method: "POST",
          body: formData,
        },
      )

      await refreshDatasets(id)
      resetFileInput()

      setMessage(
        "上传成功，可以预览已保存文件或导入数据库。",
      )
    })
  }

  // 导入 PostgreSQL
  async function handleImport() {
    if (!selected || selected.status !== "uploaded") {
      return
    }

    const id = selected.id

    await runAction(async () => {
      await apiRequest(
        `/datasets/${id}/import`,
        {
          method: "POST",
        },
      )

      await refreshDatasets(id)
      setPreview(null)

      setMessage(
        "导入成功，可以查看数据并开始 AI 分析。",
      )
    })
  }

  return (
    <div className="mx-auto max-w-6xl space-y-6 p-6">
      {/* 页面标题 */}
      <header className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-semibold">
            数据工作台
          </h1>

          <p className="mt-1 text-sm text-muted-foreground">
            管理数据集、预览数据并开始智能分析
          </p>
        </div>

        <button
          type="button"
          onClick={() => setShowCreate((value) => !value)}
          disabled={busy}
          className={buttonClass}
        >
          <Plus className="h-4 w-4" />
          新建数据集
        </button>
      </header>

      {/* 创建数据集 */}
      {showCreate && (
        <section className="rounded-xl border bg-card p-5">
          <h2 className="mb-3 font-semibold">
            创建新数据集
          </h2>

          <div className="flex flex-wrap gap-3">
            <input
              value={newName}
              onChange={(event) =>
                setNewName(event.target.value)
              }
              disabled={busy}
              maxLength={100}
              placeholder="例如：销售数据"
              className="min-w-0 flex-1 rounded-lg border bg-background px-3 py-2"
              aria-label="数据集名称"
            />

            <button
              type="button"
              onClick={handleCreate}
              disabled={busy || !newName.trim()}
              className={buttonClass}
            >
              确认创建
            </button>

            <button
              type="button"
              onClick={() => setShowCreate(false)}
              disabled={busy}
              className={secondaryButtonClass}
            >
              取消
            </button>
          </div>
        </section>
      )}

      {/* 提示信息 */}
      {error && (
        <div
          role="alert"
          className="rounded-lg border border-red-300 p-3 text-sm text-red-600"
        >
          {error}
        </div>
      )}

      {message && (
        <div
          role="status"
          className="rounded-lg border p-3 text-sm"
        >
          {message}
        </div>
      )}

      {/* 左侧数据集列表，右侧操作区 */}
      <div className="grid gap-5 md:grid-cols-[260px_minmax(0,1fr)]">
        <aside className="rounded-xl border bg-card p-4">
          <div className="mb-4 flex items-center justify-between">
            <h2 className="font-semibold">
              我的数据集
            </h2>

            <span className="text-xs text-muted-foreground">
              {datasets.length} 个
            </span>
          </div>

          {initializing && (
            <p className="text-sm text-muted-foreground">
              正在加载...
            </p>
          )}

          {!initializing && datasets.length === 0 && (
            <p className="text-sm text-muted-foreground">
              暂无数据集，点击右上角新建。
            </p>
          )}

          <div className="space-y-2">
            {datasets.map((dataset) => (
              <button
                key={dataset.id}
                type="button"
                onClick={() => changeDataset(dataset.id)}
                disabled={busy}
                className={`w-full rounded-lg border p-3 text-left disabled:opacity-60 ${
                  selectedId === dataset.id
                    ? "border-primary bg-accent"
                    : "hover:bg-accent/50"
                }`}
              >
                <div className="flex items-start gap-2">
                  <FileSpreadsheet className="mt-0.5 h-4 w-4 shrink-0" />

                  <div className="min-w-0">
                    <p className="truncate text-sm font-medium">
                      {dataset.name}
                    </p>

                    <p className="mt-1 text-xs text-muted-foreground">
                      {statusText(dataset.status)}
                    </p>
                  </div>
                </div>
              </button>
            ))}
          </div>
        </aside>

        <main className="min-w-0 rounded-xl border bg-card p-6">
          {!selected ? (
            <div className="flex min-h-64 flex-col items-center justify-center gap-3 text-center">
              <Database className="h-9 w-9 text-muted-foreground" />

              <h2 className="font-semibold">
                选择一个数据集
              </h2>

              <p className="text-sm text-muted-foreground">
                从左侧选择已有数据集，或新建一个。
              </p>
            </div>
          ) : (
            <div className="space-y-6">
              {/* 当前数据集信息 */}
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                  <h2 className="text-xl font-semibold">
                    {selected.name}
                  </h2>

                  <p className="mt-1 text-sm text-muted-foreground">
                    {selected.file_name || "尚未上传文件"}
                  </p>
                </div>

                <span className="rounded-full border px-3 py-1 text-xs">
                  {statusText(selected.status)}
                </span>
              </div>

              <div className="border-t" />

              {/* 状态一：待上传 */}
              {!selected.file_name &&
                selected.status !== "ready" && (
                <section className="space-y-4">
                  <h3 className="text-lg font-medium">
                    上传你的数据
                  </h3>

                  <p className="text-sm text-muted-foreground">
                    支持 Excel（.xlsx）和 CSV，最大 5 MB。
                    可以先预览再上传。
                  </p>

                  <label
                    htmlFor="dataset-file"
                    className="flex min-h-36 cursor-pointer flex-col items-center justify-center gap-3 rounded-xl border border-dashed p-6 text-center hover:bg-accent/40"
                  >
                    <Upload className="h-7 w-7 text-muted-foreground" />

                    <span className="break-all text-sm">
                      {file
                        ? file.name
                        : "点击选择 Excel 或 CSV 文件"}
                    </span>

                    <input
                      ref={fileInputRef}
                      id="dataset-file"
                      type="file"
                      accept=".csv,.xlsx"
                      disabled={busy}
                      className="sr-only"
                      onChange={(event) => {
                        setFile(
                          event.currentTarget.files?.[0] ?? null
                        )
                        setPreview(null)
                        setError("")
                        setMessage("")
                      }}
                    />
                  </label>

                  <div className="flex flex-wrap gap-3">
                    <button
                      type="button"
                      onClick={handleLocalPreview}
                      disabled={busy || !file}
                      className={secondaryButtonClass}
                    >
                      预览本地文件
                    </button>

                    <button
                      type="button"
                      onClick={handleUpload}
                      disabled={busy || !file}
                      className={buttonClass}
                    >
                      {busy && (
                        <Loader2 className="h-4 w-4 animate-spin" />
                      )}
                      上传文件
                    </button>
                  </div>
                </section>
              )}

              {/* 状态二：已上传但尚未导入 */}
              {selected.status === "uploaded" && (
                <section className="space-y-4">
                  <div className="flex items-start gap-3">
                    <CheckCircle2 className="h-6 w-6 shrink-0 text-emerald-600" />

                    <div>
                      <h3 className="text-lg font-medium">
                        文件已上传
                      </h3>

                      <p className="text-sm text-muted-foreground">
                        可以随时预览，也可以导入 PostgreSQL。
                      </p>
                    </div>
                  </div>

                  <div className="flex flex-wrap gap-3">
                    <button
                      type="button"
                      onClick={handleSavedPreview}
                      disabled={busy}
                      className={secondaryButtonClass}
                    >
                      查看已上传数据
                    </button>

                    <button
                      type="button"
                      onClick={handleImport}
                      disabled={busy}
                      className={buttonClass}
                    >
                      {busy && (
                        <Loader2 className="h-4 w-4 animate-spin" />
                      )}
                      导入数据库
                      <ArrowRight className="h-4 w-4" />
                    </button>
                  </div>
                </section>
              )}

              {/* 状态三：已导入数据库 */}
              {selected.status === "ready" && (
                <section className="space-y-4">
                  <div className="flex items-start gap-3">
                    <CheckCircle2 className="h-6 w-6 shrink-0 text-emerald-600" />

                    <div>
                      <h3 className="text-lg font-medium">
                        数据已准备就绪
                      </h3>

                      <p className="text-sm text-muted-foreground">
                        可以查看 PostgreSQL 中的数据，
                        也可以进行 AI 分析。
                      </p>
                    </div>
                  </div>

                  <div className="flex flex-wrap gap-3">
                    <button
                      type="button"
                      onClick={handleSavedPreview}
                      disabled={busy}
                      className={secondaryButtonClass}
                    >
                      查看已导入数据
                    </button>

                    <Link
                      to="/analysis"
                      className={buttonClass}
                    >
                      开始 AI 分析
                      <ArrowRight className="h-4 w-4" />
                    </Link>
                  </div>
                </section>
              )}

              {/* 统一预览区域：三个状态都可以显示 */}
              {preview && (
                <PreviewPanel data={preview} />
              )}
            </div>
          )}
        </main>
      </div>
    </div>
  )
}
