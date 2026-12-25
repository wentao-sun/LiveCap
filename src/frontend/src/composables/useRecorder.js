import api from '../api'
import { createRecorderController } from '../state/recorder'

// 跨页面保留操作状态，切换页面不会重复发出启停请求。
const recorder = createRecorderController(api)
export const useRecorder = () => recorder
