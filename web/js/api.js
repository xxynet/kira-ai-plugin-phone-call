/** Fetch core WebUI resources using the current authenticated session. */
export async function fetchWebUI(path, signal) {
  const options = { credentials: 'same-origin', cache: 'no-store', signal }
  const response = await fetch(path, options)
  if (response.status !== 401) return response
  const token = window.PluginPageContext.getToken()
  if (!token) return response
  return fetch(path, { ...options, headers: { Authorization: 'Bearer ' + token } })
}
