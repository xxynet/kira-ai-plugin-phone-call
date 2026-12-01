/**
 * Audio playback queue for TTS responses.
 * Plays audio clips sequentially using base64 data URLs.
 */

let queue = []
let playing = false
let muted = false
let currentAudio = null

/** @type {Function|null} */
let onPlayCallback = null
/** @type {Function|null} */
let onEndCallback = null
let onClipEndCallback = null

/**
 * Register callbacks for playback state changes.
 * @param {Function} onPlay - Called when audio starts playing.
 * @param {Function} onEnd  - Called when all queued audio finishes.
 */
export function onStateChange(onPlay, onEnd, onClipEnd) {
  onPlayCallback = onPlay
  onEndCallback = onEnd
  onClipEndCallback = onClipEnd
}

/**
 * Enqueue a base64-encoded audio clip for playback.
 * @param {string} base64Data - Raw base64 string (no data: prefix).
 * @param {string} mime       - MIME type, e.g. 'audio/mpeg'.
 */
export function enqueue(base64Data, mime, id) {
  queue.push({ base64Data, mime, id })
  if (!playing) {
    _playNext()
  }
}

function _playNext() {
  if (queue.length === 0) {
    playing = false
    currentAudio = null
    if (onEndCallback) onEndCallback()
    return
  }

  playing = true
  const { base64Data, mime, id } = queue.shift()

  if (onPlayCallback) onPlayCallback()

  const audio = new Audio(`data:${mime};base64,${base64Data}`)
  audio.muted = muted
  currentAudio = audio
  audio.clipId = id
  audio.wasMuted = muted

  audio.onended = () => {
    if (currentAudio !== audio) return
    onClipEndCallback?.(id, audio.wasMuted ? 'muted' : 'ended')
    currentAudio = null
    _playNext()
  }

  audio.onerror = (e) => {
    if (currentAudio !== audio) return
    console.error('[player] audio playback error:', e)
    onClipEndCallback?.(id, 'error')
    currentAudio = null
    _playNext()
  }

  audio.play().catch((err) => {
    if (currentAudio !== audio) return
    console.error('[player] play() rejected:', err)
    onClipEndCallback?.(id, 'error')
    currentAudio = null
    _playNext()
  })
}

/**
 * Stop all playback and clear the queue.
 */
export function stopAll() {
  queue = []
  if (currentAudio) {
    onClipEndCallback?.(currentAudio.clipId, 'stopped')
    currentAudio.onended = null
    currentAudio.onerror = null
    currentAudio.pause()
    currentAudio.currentTime = 0
    currentAudio = null
  }
  playing = false
}

/** Apply the reply-audio switch to both current and future clips. */
export function setMuted(value) {
  muted = value
  if (currentAudio) {
    currentAudio.muted = muted
    currentAudio.wasMuted ||= muted
  }
}

/** Check whether reply audio is currently playing. */
export function isPlaying() {
  return playing
}
