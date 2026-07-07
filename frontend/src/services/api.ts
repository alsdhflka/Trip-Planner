import axios from 'axios'
import type { TripEditResponse, TripFormData, TripPlan, TripPlanResponse } from '@/types'

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || 'http://localhost:8000'
const API_TIMEOUT_MS = Number(import.meta.env.VITE_API_TIMEOUT_MS || 180000)
const TRIP_PLAN_TIMEOUT_MS = Number(import.meta.env.VITE_TRIP_PLAN_TIMEOUT_MS || 600000)

const apiClient = axios.create({
  baseURL: API_BASE_URL,
  timeout: API_TIMEOUT_MS,
  headers: {
    'Content-Type': 'application/json'
  }
})

// 请求拦截器
apiClient.interceptors.request.use(
  (config) => {
    console.log('发送请求:', config.method?.toUpperCase(), config.url)
    return config
  },
  (error) => {
    console.error('请求错误:', error)
    return Promise.reject(error)
  }
)

// 响应拦截器
apiClient.interceptors.response.use(
  (response) => {
    console.log('收到响应:', response.status, response.config.url)
    return response
  },
  (error) => {
    console.error('响应错误:', error.response?.status, error.message)
    return Promise.reject(error)
  }
)

/**
 * 生成旅行计划
 */
export async function generateTripPlan(formData: TripFormData): Promise<TripPlanResponse> {
  try {
    const response = await apiClient.post<TripPlanResponse>('/api/trip/plan', formData, {
      timeout: TRIP_PLAN_TIMEOUT_MS
    })
    return response.data
  } catch (error: any) {
    console.error('生成旅行计划失败:', error)
    if (error.code === 'ECONNABORTED') {
      throw new Error(`生成旅行计划超时：后端仍可能在处理中，请稍后重试或把 VITE_TRIP_PLAN_TIMEOUT_MS 调大。当前超时 ${TRIP_PLAN_TIMEOUT_MS / 1000} 秒`)
    }
    throw new Error(error.response?.data?.detail || error.message || '生成旅行计划失败')
  }
}

/**
 * Generate an auditable JSON Patch edit for an existing trip plan.
 */
export async function editTripPlan(currentPlan: TripPlan, userInstruction: string): Promise<TripEditResponse> {
  try {
    const response = await apiClient.post<TripEditResponse>('/api/trip/edit', {
      current_plan: currentPlan,
      user_instruction: userInstruction
    })
    return response.data
  } catch (error: any) {
    console.error('AI edit trip plan failed:', error)
    throw new Error(error.response?.data?.detail || error.message || 'AI edit trip plan failed')
  }
}

/**
 * 健康检查
 */
export async function healthCheck(): Promise<any> {
  try {
    const response = await apiClient.get('/health')
    return response.data
  } catch (error: any) {
    console.error('健康检查失败:', error)
    throw new Error(error.message || '健康检查失败')
  }
}

export default apiClient
