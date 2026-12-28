/** Persona-based phone call screen and hands-free call lifecycle. */
import * as ws from './ws.js'
import * as recorder from './recorder.js'
import * as player from './player.js'
import * as ringback from './ringback.js'
import { setLocale, t } from './i18n.js'
import { loadPersona, loadPersonaAvatar } from './persona.js'
import { loadSessions } from './sessions.js'
import { SessionPicker } from './session-picker.js'

const $ = (id) => document.getElementById(id)
let state = 'disconnected'
let callActive = false
let ending = false
let busy = false
let interruptible = false
let interruptPending = false
let clearing = false
let micMuted = false
let speakerEnabled = true
let callGeneration = 0
let microphoneTask = null
let hangupTone = null
let startedAt = null
let durationTimer = null
let personaName = ''
let avatarUrl = null
let personaRequest = 0
let personaController = null
let avatarController = null
let ringbackController = null
let errorKey = null
let callId = null
let callReady = false
let boundSession = null
let sessionsLoading = false
let sessionPicker

async function refreshSessions() {
  if (callActive || sessionsLoading) return
  sessionsLoading = true
  render()
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), 10000)
  try {
    const sessions = await loadSessions(controller.signal)
    sessionPicker.setSessions(sessions)
    if (errorKey === 'sessionsError') clearError()
  } catch {
    showError('', 'sessionsError')
  } finally {
    clearTimeout(timer)
    sessionsLoading = false
    render()
  }
}

async function loadRingback() {
  const controller = new AbortController()
  ringbackController = controller
  const timer = setTimeout(() => controller.abort(new DOMException('Loading dialing audio timed out', 'TimeoutError')), 10000)
  try {
    await ringback.load(controller.signal)
  } catch (error) {
    if (ringbackController !== controller) return
    console.error('[ringback] unable to load dialing audio:', error)
    showError('', 'ringbackError')
  } finally {
    clearTimeout(timer)
    if (ringbackController === controller) ringbackController = null
  }
}

function setIcon(id, icon) {
  $(id).querySelector('use').setAttribute('href', './icons.svg#' + icon)
}

function render() {
  sessionPicker.setDisabled(callActive || ending || sessionsLoading)
  $('btn-refresh-sessions').disabled = callActive || ending || sessionsLoading
  $('app').dataset.active = String(callActive)
  $('app').dataset.state = state
  $('app').dataset.muted = String(micMuted)
  $('status-text').textContent = t(clearing ? 'clearing' : micMuted && state === 'listening' ? 'muted' : state)
  $('btn-call').classList.toggle('hangup', callActive)
  $('btn-call').setAttribute('aria-label', t(callActive ? 'hangup' : 'dial'))
  $('call-label').textContent = t(ending ? 'ending' : callActive ? 'hangup' : 'dial')
  $('btn-clear').disabled = !callReady || !callActive || !ws.isConnected() || busy || clearing || player.isPlaying()
  $('btn-mute').disabled = !callActive || !ws.isConnected()
  $('btn-mute').setAttribute('aria-pressed', String(micMuted))
  $('btn-mute').setAttribute('aria-label', t(micMuted ? 'unmuteAction' : 'muteAction'))
  $('mute-label').textContent = t(micMuted ? 'muted' : 'mute')
  setIcon('btn-mute', micMuted ? 'mic-off' : 'mic')
  $('btn-speaker').setAttribute('aria-pressed', String(speakerEnabled))
  $('btn-speaker').setAttribute('aria-label', t(speakerEnabled ? 'speakerOffAction' : 'speakerOnAction'))
  $('speaker-label').textContent = t(speakerEnabled ? 'speaker' : 'speakerOff')
  setIcon('btn-speaker', speakerEnabled ? 'volume-2' : 'volume-x')
  $('contact-name').textContent = personaName || t('assistant')
  for (const label of document.querySelectorAll('.msg-label')) {
    label.textContent = label.dataset.role === 'assistant' ? personaName || t('assistant') : t('user')
  }
  if (errorKey) $('call-error').textContent = t(errorKey)
}

function setState(value) {
  state = value
  if (callActive && state === 'connecting') ringback.start()
  else ringback.stop()
  render()
}

function applyContext(ctx) {
  document.documentElement.dataset.theme = ctx.isDark ? 'dark' : 'light'
  setLocale(ctx.locale)
  document.title = t('title')
  for (const element of document.querySelectorAll('[data-i18n]')) {
    element.textContent = t(element.dataset.i18n)
  }
  $('call-duration').setAttribute('aria-label', t('duration'))
  document.querySelector('.controls').setAttribute('aria-label', t('controls'))
  $('btn-close-captions').setAttribute('aria-label', t('closeCaptions'))
  $('btn-close-sessions').setAttribute('aria-label', t('closeSessions'))
  $('btn-refresh-sessions').title = t('refreshSessions')
  $('btn-settings').title = t('settings')
  $('btn-captions').title = t('captionTitle')
  sessionPicker.render()
  for (const element of document.querySelectorAll('[data-no-speech]')) element.textContent = t('noSpeech')
  render()
  updateCaptions()
}

function showError(message, key = null) {
  errorKey = key
  $('call-error').textContent = key ? t(key) : message
  $('call-error').hidden = false
}

function clearError() {
  errorKey = null
  $('call-error').hidden = true
  $('call-error').textContent = ''
}

let draft = null
let pendingAck = null

function updateCaptions() {
  const log = $('transcript')
  const latest = log.lastElementChild
  const reply = latest?.dataset.role === 'assistant' ? latest : null
  const heard = reply ? reply.previousElementSibling : latest
  const user = heard?.dataset.role === 'user' ? heard : null
  $('live-user').textContent = user?.lastElementChild.textContent || ''
  $('live-assistant').textContent = reply?.lastElementChild.textContent || ''
  followCaptions()
}

function followCaptions() {
  for (const id of ['live-user', 'live-assistant']) {
    const line = $(id)
    line.scrollTop = line.scrollHeight
    line.classList.toggle('overflow', line.scrollTop > 0)
  }
}

function clearTranscript() {
  draft = null
  $('transcript').replaceChildren()
  $('caption-empty').hidden = false
  updateCaptions()
}

function appendMessage(role, text) {
  if (role !== 'user' && role !== 'assistant') return
  const message = document.createElement('div')
  message.className = 'caption-message'
  message.dataset.role = role
  const label = document.createElement('span')
  label.className = 'msg-label'
  label.dataset.role = role
  label.textContent = role === 'assistant' ? personaName || t('assistant') : t('user')
  const content = document.createElement('p')
  if (text === '(no speech detected)') {
    content.dataset.noSpeech = ''
    content.textContent = t('noSpeech')
  } else {
    content.textContent = text
  }
  message.append(label, content)
  $('transcript').appendChild(message)
  $('caption-empty').hidden = true
  return content
}

async function refreshAvatar(persona, request) {
  const controller = new AbortController()
  avatarController = controller
  const timeout = setTimeout(() => controller.abort(), 30000)
  try {
    const image = await loadPersonaAvatar(persona, controller.signal)
    if (!image || request !== personaRequest) return
    avatarUrl = URL.createObjectURL(image)
    $('avatar-image').alt = personaName || t('assistant')
    $('avatar-image').src = avatarUrl
  } catch {
    // Optional image failures keep the contact initial and never block dialing.
  } finally {
    clearTimeout(timeout)
    if (avatarController === controller) avatarController = null
  }
}

async function refreshPersona() {
  const request = ++personaRequest
  personaController?.abort()
  avatarController?.abort()
  const controller = new AbortController()
  personaController = controller
  const timeout = setTimeout(() => controller.abort(), 8000)
  let persona
  try {
    persona = await loadPersona(controller.signal)
  } catch (error) {
    if (request === personaRequest) {
      const key = controller.signal.aborted ? 'personaTimeout'
        : error.status === 401 || error.status === 403 ? 'personaAuthError' : 'personaError'
      showError('', key)
    }
    return false
  } finally {
    clearTimeout(timeout)
    if (personaController === controller) personaController = null
  }

  if (request !== personaRequest) return false
  personaName = persona.name
  if (avatarUrl) URL.revokeObjectURL(avatarUrl)
  avatarUrl = null
  $('app').style.removeProperty('--portrait')
  $('avatar-image').hidden = true
  $('avatar-image').removeAttribute('src')
  $('avatar-fallback').hidden = false
  $('avatar-fallback').textContent = Array.from(personaName)[0]?.toUpperCase() || 'AI'
  if (errorKey?.startsWith('persona')) clearError()
  render()
  void refreshAvatar(persona, request)
  return true
}

function updateDuration() {
  if (startedAt === null) return
  const seconds = Math.floor((performance.now() - startedAt) / 1000)
  const parts = seconds >= 3600
    ? [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
    : [Math.floor(seconds / 60), seconds % 60]
  $('call-duration').textContent = parts.map((part) => String(part).padStart(2, '0')).join(':')
}

function pauseListening() {
  recorder.setListening(false)
}

function monitorReply() {
  if (!interruptible || micMuted || !callReady || clearing) pauseListening()
  else if (!recorder.isListening()) recorder.setListening(true)
}

function removeDraft() {
  draft?.parentElement?.remove()
  draft = null
  $('caption-empty').hidden = $('transcript').children.length > 0
}

function interruptReply() {
  if (!interruptible || interruptPending || !callReady || micMuted || clearing ||
      (!busy && !player.isPlaying())) return
  interruptPending = true
  ws.sendControl('interrupt')
  player.stopAll()
  removeDraft()
  updateCaptions()
  busy = false
  setState('listening')
}

function resumeListening() {
  if (!callReady || !callActive || !ws.isConnected() || busy || clearing || player.isPlaying()) return
  if (!micMuted && !recorder.isListening()) recorder.setListening(true)
  setState('listening')
  ws.sendControl('availability', { available: true, listening: !micMuted })
}

async function handleUtterance(blob) {
  if (!callReady || !callActive || micMuted || busy || clearing || !ws.isConnected()) return
  const generation = callGeneration
  busy = true
  pauseListening()
  setState('thinking')
  ws.sendControl('availability', { available: false })
  try {
    const buffer = await blob.arrayBuffer()
    if (!callActive || generation !== callGeneration || !ws.isConnected()) return
    ws.sendAudio(buffer)
    ws.sendControl('audio_end', { mime: blob.type, utterance_id: crypto.randomUUID() })
  } catch {
    if (generation !== callGeneration) return
    busy = false
    showError('', 'callError')
    resumeListening()
  }
}

player.onStateChange(
  () => {
    if (!callActive) return
    monitorReply()
    setState('speaking')
  },
  () => { if (callActive) resumeListening() },
  (id, status) => {
    if (!id || !callActive) return
    if (callReady && ws.isConnected()) ws.sendControl('playback_done', { id, status })
    else pendingAck = { id, status }
  },
)

function nearTranscriptEnd(log) {
  return log.scrollHeight - log.scrollTop - log.clientHeight < 24
}

function handleMessage(data) {
  if (!callActive) return
  if (data.type === 'interrupted') {
    interruptPending = false
    return
  }
  if (interruptPending && data.type === 'reply_end') {
    ws.sendControl('playback_done', { id: data.id, status: 'stopped' })
    return
  }
  if (interruptPending && ['status', 'caption', 'discard', 'clip', 'chunk', 'clip_end'].includes(data.type)) return
  const log = $('transcript')
  const captionChanged = ['caption', 'transcript', 'discard'].includes(data.type)
  const follow = captionChanged && nearTranscriptEnd(log)
  switch (data.type) {
    case 'bound':
      callId = data.call_id
      break
    case 'ready':
      ringback.stop()
      callReady = true
      interruptPending = false
      interruptible = data.interruptible === true
      if (pendingAck) ws.sendControl('playback_done', pendingAck)
      pendingAck = null
      busy = data.busy === true
      if (startedAt === null) {
        startedAt = performance.now()
        durationTimer = setInterval(updateDuration, 1000)
      }
      if (busy || player.isPlaying()) monitorReply()
      if (player.isPlaying()) setState('speaking')
      else if (busy) setState('thinking')
      else resumeListening()
      break
    case 'status':
      if (data.state === 'thinking' || data.state === 'speaking') {
        busy = true
        monitorReply()
        setState(data.state)
      } else if (data.state === 'idle') {
        busy = false
        if (!player.isPlaying()) resumeListening()
        render()
      }
      break
    case 'caption':
      draft ??= appendMessage('assistant', '')
      draft.textContent += data.delta
      break
    case 'transcript':
      if (draft && data.role === 'assistant') {
        draft.textContent = data.text
        draft = null
      } else if (data.role && data.text) appendMessage(data.role, data.text)
      break
    case 'discard':
      removeDraft()
      player.stopAll()
      if (busy) setState('thinking')
      break
    case 'clip':
      player.begin(data.format)
      break
    case 'chunk':
      player.write(data.bytes)
      break
    case 'clip_end':
      player.endClip()
      break
    case 'reply_end':
      player.endReply(data.id)
      break
    case 'ended':
      void endCall(false)
      break
    case 'error':
      if (data.message) showError(data.message)
      else showError('', 'callError')
      if (data.fatal) void endCall()
      break
    case 'cleared':
      clearing = false
      clearTranscript()
      resumeListening()
      break
  }
  if (captionChanged) {
    updateCaptions()
    if (follow) log.scrollTop = log.scrollHeight
  }
}

async function startCall() {
  if (callActive || ending) return
  boundSession = sessionPicker.value
  if (!boundSession) {
    showError('', 'sessionRequired')
    return
  }
  callId = null
  callReady = false
  const generation = ++callGeneration
  callActive = true
  busy = false
  micMuted = false
  hangupTone?.pause()
  startedAt = null
  $('call-duration').textContent = '00:00'
  clearError()
  clearTranscript()
  setState('connecting')
  microphoneTask = recorder.init()
  const [micReady, personaReady] = await Promise.all([microphoneTask, refreshPersona()])
  microphoneTask = null
  if (!callActive || generation !== callGeneration) return
  if (!micReady || !personaReady) {
    await endCall()
    if (!micReady) showError('', 'microphoneError')
    return
  }

  recorder.setMuted(false)
  recorder.start(handleUtterance, (activity) => {
    if (activity === 'speech') {
      ws.sendControl('availability', { available: false })
      interruptReply()
    }
  }, () => busy || player.isPlaying())
  pauseListening()
  try {
    ws.connect(
      (data) => { if (generation === callGeneration) handleMessage(data) },
      (connection) => {
        if (!callActive || generation !== callGeneration) return
        busy = false
        clearing = false
        if (connection === 'connected') {
          ws.sendControl('start', callId ? { call_id: callId } : { session_id: boundSession })
        } else {
          callReady = false
          // The same call resumes with the next bytes of the current clip.
          pauseListening()
          setState('connecting')
        }
      },
    )
  } catch {
    await endCall()
    showError('', 'callError')
  }
}

async function endCall(notifyServer = true) {
  if (!callActive || ending) return
  ending = true
  callActive = false
  ++callGeneration
  ++personaRequest
  personaController?.abort()
  avatarController?.abort()
  if (notifyServer) ws.sendControl('hangup')
  ws.disconnect()
  pendingAck = null
  callReady = false
  player.stopAll()
  if (startedAt !== null && speakerEnabled) {
    try {
      hangupTone = new Audio('./audio/hangup.mp3')
      void hangupTone.play().catch(error => console.error('[hangup]', error))
    } catch (error) {
      console.error('[hangup]', error)
    }
  }
  updateDuration()
  clearInterval(durationTimer)
  durationTimer = null
  busy = false
  clearing = false
  micMuted = false
  $('btn-call').disabled = true
  setState('ended')
  try {
    await microphoneTask
    await recorder.dispose()
  } finally {
    ending = false
    $('btn-call').disabled = false
    render()
  }
}

function showCaptions(visible) {
  $('app').classList.toggle('captions-visible', visible)
  $('caption-panel').hidden = !visible
  $('btn-captions').setAttribute('aria-pressed', String(visible))
  $('btn-captions').setAttribute('aria-expanded', String(visible))
  followCaptions()
  if (visible) $('transcript').scrollTop = $('transcript').scrollHeight
}

async function init() {
  sessionPicker = new SessionPicker(t)
  const ctx = await window.PluginPageContext.ready()
  applyContext(ctx)
  window.PluginPageContext.onContext(applyContext)
  $('avatar-image').onload = () => {
    $('app').style.setProperty('--portrait', 'url("' + avatarUrl + '")')
    $('avatar-image').hidden = false
    $('avatar-fallback').hidden = true
  }
  $('avatar-image').onerror = () => {
    $('avatar-image').hidden = true
    $('avatar-fallback').hidden = false
  }
  $('btn-call').addEventListener('click', () => callActive ? endCall() : startCall())
  $('btn-refresh-sessions').addEventListener('click', refreshSessions)
  $('btn-mute').addEventListener('click', () => {
    micMuted = !micMuted
    recorder.setMuted(micMuted)
    if (micMuted) pauseListening()
    else if (busy || player.isPlaying()) monitorReply()
    resumeListening()
    render()
  })
  $('btn-speaker').addEventListener('click', () => {
    speakerEnabled = !speakerEnabled
    player.setMuted(!speakerEnabled)
    ringback.setMuted(!speakerEnabled)
    if (hangupTone) hangupTone.muted = !speakerEnabled
    render()
  })
  $('live-toggle').addEventListener('change', () => {
    $('live-captions').setAttribute('aria-hidden', String(!$('live-toggle').checked))
    followCaptions()
  })
  const log = $('transcript')
  let pinned = true
  log.addEventListener('scroll', () => {
    pinned = nearTranscriptEnd(log)
  })
  window.addEventListener('resize', () => {
    followCaptions()
    if (pinned && !$('caption-panel').hidden) log.scrollTop = log.scrollHeight
  })
  $('btn-captions').addEventListener('click', () => showCaptions($('caption-panel').hidden))
  $('btn-close-captions').addEventListener('click', () => {
    showCaptions(false)
    $('btn-captions').focus()
  })
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && !$('caption-panel').hidden && !$('session-modal').open
      && !(window.CSS?.supports('selector(:popover-open)') && $('call-settings').matches(':popover-open'))) {
      showCaptions(false)
      $('btn-captions').focus()
    }
  })
  $('btn-clear').addEventListener('click', () => {
    if ($('btn-clear').disabled) return
    clearing = true
    pauseListening()
    clearError()
    render()
    ws.sendControl('clear')
  })
  window.addEventListener('pagehide', () => {
    endCall()
    ringbackController?.abort()
    ringbackController = null
    ringback.dispose()
    ++personaRequest
    personaController?.abort()
    avatarController?.abort()
    if (avatarUrl) URL.revokeObjectURL(avatarUrl)
  })
  await Promise.all([refreshPersona(), refreshSessions(), loadRingback()])
  $('btn-call').disabled = false
}

init()
