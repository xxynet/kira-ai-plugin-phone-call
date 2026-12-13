/**
 * WebSocket connection manager for the phone call plugin.
 */

let ws = null
let messageHandler = null
let statusHandler = null
let reconnectTimer = null
let reconnectDelay = 1000
let reconnectEnabled = false
const MAX_RECONNECT_DELAY = 10000

/**
 * Connect to the phone call WebSocket endpoint.
 * @param {Function} onMessage - Callback for incoming JSON messages (parsed object).
 * @param {Function} onStatusChange - Callback for connection status changes.
 */
export function connect(onMessage, onStatusChange) {
  messageHandler = onMessage
  statusHandler = onStatusChange
  reconnectEnabled = true
  _doConnect()
}

function _doConnect() {
  if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
    return
  }

  // Use PluginPageContext.createWebSocket to inject auth token automatically
  const socket = window.PluginPageContext.createWebSocket('/call')
  ws = socket
  socket.binaryType = 'arraybuffer'

  socket.onopen = () => {
    if (ws !== socket) return
    reconnectDelay = 1000
    statusHandler?.('connected')
  }

  socket.onmessage = (event) => {
    if (ws !== socket) return
    if (event.data instanceof ArrayBuffer) {
      messageHandler?.({type: 'chunk', bytes: new Uint8Array(event.data)})
    } else if (typeof event.data === 'string') {
      let data
      try {
        data = JSON.parse(event.data)
      } catch (_) {
        return
      }
      messageHandler?.(data)
    }
  }

  socket.onerror = () => {
    // onerror is always followed by onclose
  }

  socket.onclose = () => {
    if (ws !== socket) return
    ws = null
    statusHandler?.('disconnected')
    if (!reconnectEnabled) return

    // Auto-reconnect with exponential backoff
    clearTimeout(reconnectTimer)
    reconnectTimer = setTimeout(() => {
      reconnectDelay = Math.min(reconnectDelay * 2, MAX_RECONNECT_DELAY)
      _doConnect()
    }, reconnectDelay)
  }
}

/**
 * Send binary audio data to the server.
 * @param {Blob|ArrayBuffer} data - Audio data.
 */
export function sendAudio(data) {
  if (!ws || ws.readyState !== WebSocket.OPEN) return
  ws.send(data)
}

/**
 * Send a JSON control message.
 * @param {string} type - Message type (e.g. 'audio_end', 'clear').
 */
export function sendControl(type, payload = {}) {
  if (!ws || ws.readyState !== WebSocket.OPEN) return
  ws.send(JSON.stringify({ ...payload, type }))
}

/**
 * Check if the WebSocket is currently connected.
 * @returns {boolean}
 */
export function isConnected() {
  return ws && ws.readyState === WebSocket.OPEN
}

/**
 * Disconnect and stop reconnecting.
 */
export function disconnect() {
  reconnectEnabled = false
  clearTimeout(reconnectTimer)
  if (ws) {
    ws.onclose = null
    ws.close()
    ws = null
  }
}
