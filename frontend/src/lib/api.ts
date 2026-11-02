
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
