import { StreamClip } from './stream-player.js'

const replies = []
let current = null
let incoming = null
let muted = false
let onPlay, onEnd, onClipEnd

export function onStateChange(start, end, acknowledge) {
  onPlay = start
  onEnd = end
  onClipEnd = acknowledge
}

// After a reconnect the next clip or reply boundary may arrive without clip_end.
// Only the newest clip can still be receiving bytes.
function discardIncompleteClip() {
  const clip = incoming?.clip
  if (!clip || clip.ended || clip.closed) return
  clip.stop()
  if (current === clip) current = null
  else incoming.clips.pop()
  if (incoming.status !== 'error') incoming.status = 'stopped'
}

export function begin(format) {
  discardIncompleteClip()
  if (!incoming) {
    incoming = {clips: [], status: 'ended', complete: false}
    replies.push(incoming)
    if (replies.length === 1) onPlay?.()
  }
  incoming.clip = new StreamClip(format)
  incoming.clips.push(incoming.clip)
  advance()
}

export function write(bytes) {
  incoming?.clip?.write(bytes)
}

export function endClip() {
  incoming?.clip?.end()
}

export function endReply(id) {
  if (!incoming) return
  discardIncompleteClip()
  incoming.id = id
  incoming.complete = true
  incoming = null
  advance()
}

function advance() {
  if (current) return
  const reply = replies[0]
  if (!reply) return
  if (reply.clips.length) {
    current = reply.clips.shift()
    if (muted && reply.status === 'ended') reply.status = 'muted'
    current.start(muted, status => {
      if (status === 'error') reply.status = 'error'
      current = null
      advance()
    })
  } else if (reply.complete) {
    replies.shift()
    onClipEnd?.(reply.id, reply.status)
    if (!replies.length) onEnd?.()
    else advance()
  }
}

export function stopAll() {
  current?.stop()
  current = incoming = null
  for (const reply of replies.splice(0)) {
    if (reply.complete) onClipEnd?.(reply.id, 'stopped')
  }
}

export function setMuted(value) {
  muted = value
  current?.mute(value)
  if (value && current && replies[0].status === 'ended') replies[0].status = 'muted'
}

export function isPlaying() {
  return replies.length > 0
}
