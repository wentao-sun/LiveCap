import axios from 'axios'
import { ElMessage } from 'element-plus'
import { openLocalSession } from './session'

const http = axios.create({
  baseURL: '/',
  timeout: 15000,
})

http.interceptors.response.use(
  (response) => response.data,
  async (error) => {
    if (error.response?.status === 401 && error.config && !error.config.localSessionRetry) {
      try {
        await openLocalSession()
      } catch {
        if (!error.config.silent) ElMessage.error({ message: '本地会话已失效，请刷新页面', grouping: true })
        throw error
      }
      // The backend rejects unauthenticated requests before dispatching the operation.
      return http.request({ ...error.config, localSessionRetry: true })
    }
    if (!error.config?.silent) {
      const detail = error.response?.data?.detail
      const timedOut = error.code === 'ECONNABORTED' || error.code === 'ETIMEDOUT'
      const message = typeof detail === 'string' && detail ? detail : timedOut ? '本地服务响应超时'
        : error.response ? '请求失败' : '暂时无法连接本地服务'
      ElMessage.error({ message, grouping: true })
    }
    return Promise.reject(error)
  }
)

export const api = {
  get: (url, params) => http.get(url, { params }),
  post: (url, data) => http.post(url, data),
  put: (url, data) => http.put(url, data),
  patch: (url, data) => http.patch(url, data),
  delete: (url) => http.delete(url),
}

export default http
