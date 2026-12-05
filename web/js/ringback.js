/** Loop the dialing tone independently of the spoken-reply queue. */
import { fetchWebUI } from './api.js'

let currentAudio = null
let muted = false
let audioUrl = null

export async function load(signal) {
  dispose()
  const response = await fetchWebUI('/api/plugin/kira-ai-plugin-phone-call/ringback/audio', signal)
  if (response.status === 204) return
  if (!response.ok) throw new Error(`Ringback audio request failed (${response.status}): ${await response.text()}`)
  const audio = await response.blob()
  signal.throwIfAborted()
  audioUrl = URL.createObjectURL(audio)
}

export function start() {
  if (currentAudio || !audioUrl) return
  const audio = new Audio(audioUrl)
  audio.loop = true
  audio.muted = muted
  currentAudio = audio
  audio.onerror = (event) => {
    if (currentAudio !== audio) return
    console.error('[ringback] audio playback error:', event, audio.error)
    stop()
  }
  audio.play().catch((error) => {
    if (currentAudio !== audio) return
    console.error('[ringback] play() rejected:', error)
    stop()
  })
}

export function stop() {
  if (!currentAudio) return
  const audio = currentAudio
  currentAudio = null
  audio.onerror = null
  audio.pause()
  audio.currentTime = 0
}

export function setMuted(value) {
  muted = value
  if (currentAudio) currentAudio.muted = muted
}

export function dispose() {
  stop()
  if (audioUrl) URL.revokeObjectURL(audioUrl)
  audioUrl = null
}
