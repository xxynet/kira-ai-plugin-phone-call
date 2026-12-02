/** Load selectable IM sessions without fetching their conversation contents. */
import { fetchWebUI } from './api.js'

export async function loadSessions(signal) {
  const response = await fetchWebUI('/api/sessions', signal)
  if (!response.ok) throw new Error('Unable to load sessions: HTTP ' + response.status)
  const data = await response.json()
  return (data.sessions || []).filter((session) =>
    session.kind === 'im' && session.internal_id && ['dm', 'gm'].includes(session.session_type),
  )
}
