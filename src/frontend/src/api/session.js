let opening = null
let browserGrant = null
if (globalThis.window?.location?.hash.startsWith('#dlr-grant=')) {
  browserGrant = window.location.hash.slice('#dlr-grant='.length)
  window.history.replaceState(window.history.state, '', window.location.pathname + window.location.search)
}

function desktopApi() {
  if (typeof window.pywebview?.api?.session_grant === 'function') return Promise.resolve(window.pywebview.api)
  return new Promise(resolve => {
    function ready() {
      clearTimeout(timeout)
      resolve(window.pywebview?.api)
    }
    const timeout = setTimeout(() => {
      window.removeEventListener('pywebviewready', ready)
      resolve(null)
    }, 4000)
    window.addEventListener('pywebviewready', ready, { once: true })
  })
}

async function establishSession() {
  const headers = { 'X-DLR-Session': '1' }
  if (browserGrant) {
    headers['X-DLR-Grant'] = browserGrant
    browserGrant = null
  }
  let response = await fetch('/api/session', { headers })
  if (response.ok) return
  const bridge = await desktopApi()
  const grant = await bridge?.session_grant?.()
  if (grant) {
    response = await fetch('/api/session', { headers: { 'X-DLR-Session': '1', 'X-DLR-Grant': grant } })
    if (response.ok) return
  }
  if (response.status === 401) throw new Error('请在桌面软件的「设置」中授权浏览器访问。')
  throw new Error('无法建立本地会话。确认软件已启动后，请刷新页面。')
}

export function openLocalSession() {
  if (!opening) {
    opening = establishSession().finally(() => { opening = null })
  }
  return opening
}
