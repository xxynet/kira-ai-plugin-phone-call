// One sentence. Transport packets can split headers, frames and PCM samples.
function join(parts) {
  const data = new Uint8Array(parts.reduce((n, p) => n + p.length, 0))
  let offset = 0
  for (const part of parts) {
    data.set(part, offset)
    offset += part.length
  }
  return data
}

function tag(bytes, at) {
  return String.fromCharCode(...bytes.subarray(at, at + 4))
}

function inspect(bytes, format) {
  if (bytes.length < 12) return
  if (tag(bytes, 0) === 'RIFF' && tag(bytes, 8) === 'WAVE') {
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.length)
    let info
    for (let i = 12; i + 8 <= bytes.length;) {
      const size = view.getUint32(i + 4, true)
      if (tag(bytes, i) === 'data') {
        if (!info) return {mime:'audio/wav'}
        // Streaming encoders may leave the length unset until the stream closes.
        const length = size === 0 || size === 0xffffffff ? Infinity : size
        return {...info, offset: i + 8, length}
      }
      if (tag(bytes, i) === 'fmt ' && size >= 16 && i + 24 <= bytes.length) {
        const channels = view.getUint16(i + 10, true)
        if (view.getUint16(i + 8, true) === 1 && view.getUint16(i + 22, true) === 16 &&
            (channels === 1 || channels === 2)) {
          info = {channels, rate:view.getUint32(i + 12, true)}
        }
      }
      i += 8 + size + (size & 1)
      if (i > 65536) return {mime:'audio/wav'}
    }
    return
  }
  if (format === 'pcm') return {channels:1, rate:24000, offset:0}
  if (tag(bytes, 0).startsWith('ID3') || (bytes[0] === 255 && (bytes[1] & 254) === 250)) {
    return {mime:'audio/mpeg'}
  }
  if (tag(bytes, 0) === 'OggS') return {mime:'audio/ogg'}
  if (tag(bytes, 0) === 'fLaC') return {mime:'audio/flac'}
  return {mime:({mp3:'audio/mpeg', aac:'audio/aac', wav:'audio/wav', opus:'audio/ogg'})[format] || ''}
}

export class StreamClip {
  constructor(format) {
    this.format = format
    this.parts = []
    this.closed = false
    this.ended = false
    this.nextTime = 0
  }

  start(muted, done) {
    this.done = done
    this.mute(muted)
    this.pump()
  }

  mute(value) {
    this.muted = value
    if (this.audio) this.audio.muted = value
    if (this.gain) this.gain.gain.value = value ? 0 : 1
  }

  write(bytes) {
    if (this.closed) return
    if (this.ctx) this.appendPCM(bytes)
    else this.parts.push(bytes)
    this.pump()
  }

  end() {
    this.ended = true
    this.pump()
  }

  finish(error) {
    if (this.closed) return
    if (error) console.error('[player] speech playback failed', error)
    this.stop()
    this.done(error ? 'error' : 'ended')
  }

  stop() {
    this.closed = true
    this.parts = []
    if (this.audio) {
      this.audio.onended = this.audio.onerror = null
      this.audio.pause()
      this.audio.removeAttribute?.('src')
      this.audio.load?.()
    }
    if (this.url) URL.revokeObjectURL(this.url)
    this.ctx?.close().catch(console.error)
  }

  pump() {
    if (!this.done || this.closed) return
    try {
      if (!this.info) {
        const bytes = join(this.parts)
        this.parts = [bytes]
        this.info = inspect(bytes, this.format)
        if (!this.info && !this.ended) return
        this.info ??= {mime:''}
        if (this.info.channels && globalThis.AudioContext) {
          this.parts = []
          this.remaining = this.info.length ?? Infinity
          this.appendPCM(bytes.subarray(this.info.offset))
          this.ctx = new AudioContext()
          this.gain = this.ctx.createGain()
          this.gain.connect(this.ctx.destination)
          this.mute(this.muted)
          this.ctx.resume().catch(err => this.finish(err))
        } else if (this.info.mime === 'audio/mpeg' && globalThis.MediaSource?.isTypeSupported('audio/mpeg')) {
          this.media = new MediaSource()
          this.media.onsourceopen = () => {
            if (this.closed || this.buffer) return
            try {
              this.buffer = this.media.addSourceBuffer('audio/mpeg')
              this.buffer.onupdateend = () => this.pump()
              this.buffer.onerror = err => this.finish(err)
              this.pump()
            } catch (err) { this.finish(err) }
          }
          this.play(this.media)
        }
      }
      if (this.ctx) this.schedule()
      else if (this.media) {
        if (!this.buffer || this.buffer.updating || this.media.readyState !== 'open') return
        if (this.parts.length) this.buffer.appendBuffer(this.parts.shift())
        else if (this.ended) this.media.endOfStream()
      } else if (this.ended && !this.audio) {
        this.play(new Blob(this.parts, {type:this.info.mime}))
        this.parts = []
      }
    } catch (err) { this.finish(err) }
  }

  play(source) {
    this.url = URL.createObjectURL(source)
    this.audio = new Audio(this.url)
    this.audio.muted = this.muted
    this.audio.onended = () => this.finish()
    this.audio.onerror = err => this.finish(err)
    this.audio.play().catch(err => this.finish(err))
  }

  appendPCM(bytes) {
    const samples = bytes.subarray(0, this.remaining)
    this.remaining -= samples.length
    if (samples.length) this.parts.push(samples)
  }

  schedule() {
    const {channels, rate} = this.info
    const bytes = join(this.parts)
    const frames = Math.floor(bytes.length / (2 * channels))
    if (this.ended && bytes.length % (2 * channels)) throw new Error('Incomplete PCM frame')
    if (frames && (this.ended || frames >= rate / 25)) {
      const buffer = this.ctx.createBuffer(channels, frames, rate)
      const view = new DataView(bytes.buffer)
      for (let c = 0; c < channels; c++) {
        const samples = buffer.getChannelData(c)
        for (let i = 0; i < frames; i++) samples[i] = view.getInt16((i * channels + c) * 2, true) / 32768
      }
      this.parts = [bytes.slice(frames * channels * 2)]
      const node = this.ctx.createBufferSource()
      node.buffer = buffer
      node.connect(this.gain)
      this.last = node
      node.onended = () => {
        if (this.last !== node) return
        this.last = null
        if (this.ended) this.finish()
      }
      const at = Math.max(this.ctx.currentTime, this.nextTime)
      node.start(at)
      this.nextTime = at + frames / rate
    } else if (this.ended && !this.last) {
      this.finish(this.nextTime ? null : new Error('Empty PCM stream'))
    }
  }
}
