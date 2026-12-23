
const API_BASE = (
  import.meta.env.VITE_API_URL || "http://localhost:8000"
).replace(/\/$/, "")

/**
 * 统一 API 请求函数
 *
 * T：后端返回数据的 TypeScript 类型
 * path：接口路径
 * options：请求方法、请求体等参数
 */
export async function apiRequest<T>(
  path: string,
  options: RequestInit = {},
): Promise<T> {
  // 1. 从现有登录机制读取 Token
  const token = localStorage.getItem("access_token")

  if (!token) {
    throw new Error("登录状态已失效，请重新登录")
  }

  // 2. 创建请求头
  const headers = new Headers(options.headers)

  headers.set("Authorization", `Bearer ${token}`)

  // 3. JSON 请求自动设置 Content-Type
  // FormData 上传文件时不手动设置 Content-Type
  if (
    typeof options.body === "string" &&
    !headers.has("Content-Type")
  ) {
    headers.set("Content-Type", "application/json")
  }

  // 4. 调用 FastAPI
  const response = await fetch(
    `${API_BASE}/api/v1${path}`,
    {
      ...options,
      headers,
    },
  )

  // 5. 尝试解析 JSON 响应
  const data: unknown = await response
    .json()
    .catch(() => null)

  // 6. 统一处理 HTTP 错误
  if (!response.ok) {
    let errorMessage = `请求失败：HTTP ${response.status}`

    if (data && typeof data === "object" && "detail" in data) {
      const detail = data.detail

      if (typeof detail === "string") {
        errorMessage = detail
      } else if (Array.isArray(detail)) {
        errorMessage = JSON.stringify(detail)
      }
    }

    throw new Error(errorMessage)
  }

  // 7. 返回数据
  return data as T
}

export type SSEMessage = {
  event: string
  data: unknown
}

/**
 * 带 Bearer 认证的 POST SSE 流式请求封装（支持 AbortSignal 取消）。
 */
export async function apiStreamSSE(
  path: string,
  body: Record<string, unknown>,
  onEvent: (message: SSEMessage) => void,
  signal?: AbortSignal,
): Promise<void> {
  const token = localStorage.getItem("access_token")
  if (!token) {
    throw new Error("登录状态已失效，请重新登录")
  }

  const response = await fetch(`${API_BASE}/api/v1${path}`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${token}`,
      "Content-Type": "application/json",
      Accept: "text/event-stream",
    },
    body: JSON.stringify(body),
    signal,
  })

  if (!response.ok) {
    const errData: unknown = await response.json().catch(() => null)
    let errorMessage = `请求失败：HTTP ${response.status}`
    if (errData && typeof errData === "object" && "detail" in errData) {
      const detail = (errData as { detail?: unknown }).detail
      if (typeof detail === "string") {
        errorMessage = detail
      } else if (Array.isArray(detail)) {
        errorMessage = JSON.stringify(detail)
      }
    }
    throw new Error(errorMessage)
  }

  if (!response.body) {
    throw new Error("浏览器不支持流式响应")
  }

  const reader = response.body.getReader()
  const decoder = new TextDecoder("utf-8")
  let buffer = ""

  while (true) {
    const { done, value } = await reader.read()
    if (done) break

    buffer += decoder.decode(value, { stream: true })
    const blocks = buffer.split("\n\n")
    buffer = blocks.pop() ?? ""

    for (const block of blocks) {
      if (!block.trim()) continue
      let eventName = "message"
      const dataLines: string[] = []

      for (const line of block.split(/\r?\n/)) {
        if (line.startsWith("event:")) {
          eventName = line.slice(6).trim()
        } else if (line.startsWith("data:")) {
          dataLines.push(line.slice(5).trim())
        }
      }

      if (dataLines.length === 0) continue
      const rawData = dataLines.join("\n")
      try {
        onEvent({ event: eventName, data: JSON.parse(rawData) })
      } catch {
        onEvent({ event: eventName, data: rawData })
      }
    }
  }
}
