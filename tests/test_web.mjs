import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { fileURLToPath } from 'node:url'
import test from 'node:test'

const root = fileURLToPath(new URL('../web/js/', import.meta.url))
let serial = 0
async function moduleUrl(name) {
  let source = await readFile(root + name + '.js', 'utf8')
  for (const match of [...source.matchAll(/from '(\.\/([\w-]+)\.js)'/g)]) {
    source = source.replace(match[1], await moduleUrl(match[2]))
  }
  return 'data:text/javascript;base64,' + Buffer.from(source + '\n// ' + serial++).toString('base64')
}
function enqueue(player, text, id) {
  player.begin('mp3')
  player.write(new TextEncoder().encode(text))
  player.endClip()
  player.endReply(id)
}

async function fresh(name) {
  return import(await moduleUrl(name))
}

test('all Chinese and English UI keys match and have translations', async () => {
  globalThis.document = { documentElement: {} }
  const {messages, setLocale, t} = await fresh('i18n')
  assert.deepEqual(Object.keys(messages.zh).sort(), Object.keys(messages.en).sort())
  for (const lang of ['zh', 'en']) {
    setLocale(lang)
    for (const key of Object.keys(messages[lang])) assert.ok(t(key)?.trim(), key)
  }
})

test('valid session cookies take priority over stale tokens from another port', async () => {
  globalThis.window = {PluginPageContext:{getToken:() => { throw Error('stale token must not be read') }}}
  const requests = []
  globalThis.fetch = async (path, options) => {
    requests.push({path, options})
    return path === '/api/personas/active'
      ? Response.json({id:'persona / one', name:'小夏', reference_image_path:'private.png'})
      : new Response('fixture-image', {headers:{'Content-Type':'image/png'}})
  }
  const {loadPersona, loadPersonaAvatar} = await fresh('persona')
  const persona = await loadPersona(new AbortController().signal)
  assert.equal(persona.name, '小夏')
  assert.equal(requests.length, 1)
  const image = await loadPersonaAvatar(persona)
  assert.equal(await image.text(), 'fixture-image')
  assert.equal(requests[1].path, '/api/personas/persona%20%2F%20one/reference-image')
  for (const request of requests) {
    assert.equal(request.options.headers, undefined)
    assert.equal(request.options.credentials, 'same-origin')
    assert.equal(request.options.cache, 'no-store')
  }
})

test('a token-only session is retried after the cookie request is unauthorized', async () => {
  globalThis.window = {PluginPageContext:{getToken:() => 'fixture-session'}}
  const requests = []
  globalThis.fetch = async (path, options) => {
    requests.push(options)
    return options.headers?.Authorization === 'Bearer fixture-session'
      ? Response.json({id:'persona', name:'小夏'})
      : new Response('', {status:401})
  }
  const {loadPersona} = await fresh('persona')
  assert.equal((await loadPersona()).name, '小夏')
  assert.equal(requests.length, 2)
  assert.equal(requests[0].headers, undefined)
  assert.equal(requests[1].headers.Authorization, 'Bearer fixture-session')
})

test('missing persona or reference image has a usable contact fallback', async () => {
  const {loadPersona, loadPersonaAvatar} = await fresh('persona')
  globalThis.fetch = async () => new Response('', {status:404})
  const empty = await loadPersona()
  assert.deepEqual(empty, {id:null, name:'', referenceImagePath:null})
  assert.equal(await loadPersonaAvatar(empty), null)
  assert.equal(await loadPersonaAvatar({id:'persona', referenceImagePath:'missing.png'}), null)
  globalThis.window = {PluginPageContext:{getToken:() => null}}
  globalThis.fetch = async () => new Response('', {status:401})
  await assert.rejects(loadPersona(), error => error.status === 401)
})

test('persona details finish before a slow or failed avatar download', async () => {
  const {loadPersona, loadPersonaAvatar} = await fresh('persona')
  let imageRequested = false
  globalThis.fetch = async (path) => {
    if (path === '/api/personas/active') return Response.json({id:'persona', name:'小夏', reference_image_path:'large.png'})
    imageRequested = true
    throw new DOMException('Image request timed out', 'AbortError')
  }
  const persona = await loadPersona()
  assert.equal(persona.name, '小夏')
  assert.equal(imageRequested, false)
  await assert.rejects(loadPersonaAvatar(persona), {name:'AbortError'})
  assert.equal(persona.name, '小夏')
})
test('reply mute affects current and queued audio; stale playback cannot interrupt a new call', async () => {
  const clips = []
  globalThis.Audio = class {
    constructor() { clips.push(this) }
    play() { return new Promise((resolve, reject) => { this.reject = reject }) }
    pause() { this.paused = true }
  }
  const player = await fresh('player')
  let finished = 0
  player.onStateChange(() => {}, () => { finished++ })
  enqueue(player, 'first')
  enqueue(player, 'second')
  player.setMuted(true)
  assert.equal(clips[0].muted, true)
  clips[0].onended()
  assert.equal(clips[1].muted, true)
  player.setMuted(false)
  assert.equal(clips[1].muted, false)
  player.stopAll()
  enqueue(player, 'third')
  clips[1].reject(new Error('old call was stopped'))
  await new Promise(setImmediate)
  assert.equal(player.isPlaying(), true)
  assert.equal(finished, 0)
  clips[2].onended()
  assert.equal(player.isPlaying(), false)
  assert.equal(finished, 1)
})

test('ringback loops only once per dialing attempt and stale playback cannot stop a new attempt', async () => {
  const clips = []
  globalThis.Audio = class {
    constructor(src) { this.src = src; clips.push(this) }
    play() { return new Promise((resolve, reject) => { this.reject = reject }) }
    pause() { this.paused = true }
  }
  const ringback = await fresh('ringback')
  const requests = []
  globalThis.fetch = async (path) => {
    requests.push(path)
    return new Response('fixture ringback', {headers:{'Content-Type':'audio/mpeg'}})
  }
  await ringback.load(new AbortController().signal)
  assert.deepEqual(requests, ['/api/plugin/kira-ai-plugin-phone-call/ringback/audio'])
  ringback.setMuted(true)
  ringback.start()
  ringback.start()
  assert.equal(clips.length, 1)
  assert.ok(clips[0].src.startsWith('blob:'))
  assert.equal(clips[0].loop, true)
  assert.equal(clips[0].muted, true)
  ringback.setMuted(false)
  assert.equal(clips[0].muted, false)
  const staleError = clips[0].onerror
  ringback.stop()
  assert.equal(clips[0].paused, true)
  assert.equal(clips[0].currentTime, 0)
  assert.equal(clips[0].onerror, null)
  ringback.start()
  clips[0].reject(new DOMException('Playback stopped', 'AbortError'))
  staleError(new Error('Old audio failed'))
  await new Promise(setImmediate)
  assert.equal(clips[1].paused, undefined)
  ringback.stop()
  assert.equal(clips[1].paused, true)
  ringback.dispose()
  ringback.start()
  assert.equal(clips.length, 2)
})

test('disabled, missing or cancelled ringback audio never starts playback', async () => {
  let clips = 0
  globalThis.Audio = class { constructor() { clips++ } }
  const ringback = await fresh('ringback')
  globalThis.fetch = async () => new Response(null, {status:204})
  await ringback.load(new AbortController().signal)
  ringback.start()
  assert.equal(clips, 0)
  globalThis.fetch = async () => new Response('Audio path does not exist', {status:404})
  await assert.rejects(ringback.load(new AbortController().signal), /404.*Audio path does not exist/)
  ringback.start()
  assert.equal(clips, 0)
  const controller = new AbortController()
  globalThis.fetch = async () => {
    controller.abort()
    return new Response('cancelled audio')
  }
  await assert.rejects(ringback.load(controller.signal), {name:'AbortError'})
  ringback.start()
  assert.equal(clips, 0)
})

test('microphone mute disables the track and discards a pending utterance; disposal detaches events', async () => {
  const originalPerformance = globalThis.performance
  let now = 1
  let rms = 0
  let detectVoice
  const recordings = []
  const track = {enabled:true, stopped:false, stop() { this.stopped = true }}
  const stream = {active:true, getTracks:() => [track], getAudioTracks:() => [track]}
  class FakeRecorder {
    static isTypeSupported() { return true }
    constructor() { this.state = 'inactive'; this.mimeType = 'audio/webm'; recordings.push(this) }
    start() { this.state = 'recording' }
    stop() { this.state = 'inactive' }
  }
  globalThis.performance = {now: () => now}
  globalThis.MediaRecorder = FakeRecorder
  Object.defineProperty(globalThis, 'navigator', {configurable:true, value:{mediaDevices:{getUserMedia:async () => stream}}})
  globalThis.window = {
    MediaRecorder:FakeRecorder,
    setInterval(fn) { detectVoice = fn; return 0 },
    AudioContext:class {
      state = 'running'
      async resume() {}
      async close() { this.state = 'closed' }
      createMediaStreamSource() { return {connect() {}} }
      createAnalyser() { return {fftSize:2048, getFloatTimeDomainData(samples) { samples.fill(rms) }} }
    },
  }
  try {
    const recorder = await fresh('recorder')
    assert.equal(await recorder.init(), true)
    let utterances = 0
    recorder.start(() => { utterances++ })
    rms = .12; now = 50; detectVoice()
    now = 200; detectVoice()
    rms = 0; now = 1000; detectVoice()
    now = 1900; detectVoice()
    assert.equal(recordings[0].state, 'inactive')
    recorder.setMuted(true)
    recorder.setListening(false)
    assert.equal(track.enabled, false)
    recordings[0].ondataavailable({data:new Blob(['fixture'])})
    recordings[0].onstop()
    assert.equal(utterances, 0)
    recorder.setMuted(false)
    recorder.setListening(true)
    assert.equal(track.enabled, true)
    await recorder.dispose()
    assert.equal(track.stopped, true)
    assert.equal(recordings.at(-1).onstop, null)
    assert.equal(recordings.at(-1).ondataavailable, null)
    assert.equal(recorder.isReady(), false)
  } finally {
    globalThis.performance = originalPerformance
  }
})

test('speech confirmed at the idle rotation boundary stays captured and submits after silence', async () => {
  const originalPerformance = globalThis.performance
  let now = 1
  let rms = 0
  let detectVoice
  const recordings = []
  const activities = []
  const utterances = []
  const track = {stop() {}}
  const stream = {active:true, getTracks:() => [track], getAudioTracks:() => [track]}
  class FakeRecorder {
    static isTypeSupported() { return true }
    constructor() { this.state = 'inactive'; this.mimeType = 'audio/webm'; recordings.push(this) }
    start() { this.state = 'recording' }
    stop() { this.state = 'inactive' }
  }
  globalThis.performance = {now:() => now}
  globalThis.MediaRecorder = FakeRecorder
  Object.defineProperty(globalThis, 'navigator', {configurable:true, value:{mediaDevices:{getUserMedia:async () => stream}}})
  globalThis.window = {
    MediaRecorder:FakeRecorder,
    setInterval(fn) { detectVoice = fn; return 0 },
    AudioContext:class {
      state = 'running'
      async resume() {}
      async close() { this.state = 'closed' }
      createMediaStreamSource() { return {connect() {}} }
      createAnalyser() { return {fftSize:2048, getFloatTimeDomainData(samples) { samples.fill(rms) }} }
    },
  }
  let recorder
  try {
    recorder = await fresh('recorder')
    assert.equal(await recorder.init(), true)
    recorder.start(blob => utterances.push(blob), activity => activities.push(activity))
    now = 3001; detectVoice()
    assert.equal(recordings[0].state, 'inactive')
    recordings[0].ondataavailable({data:new Blob(['idle segment'])})
    recordings[0].onstop()
    assert.deepEqual(activities, [])
    assert.equal(utterances.length, 0)

    rms = .12; now = 5901; detectVoice()
    now = 5951; detectVoice()
    now = 6001; detectVoice()
    assert.deepEqual(activities, ['speech'])
    assert.equal(recordings[1].state, 'recording')
    assert.equal(recordings.length, 2)
    rms = 0; now = 6051; detectVoice()
    now = 6851; detectVoice()
    assert.deepEqual(activities, ['speech', 'silence'])
    assert.equal(recordings[1].state, 'inactive')
    recordings[1].ondataavailable({data:new Blob(['boundary speech'])})
    recordings[1].onstop()
    assert.equal(utterances.length, 1)
    assert.equal(await utterances[0].text(), 'boundary speech')
    assert.equal(recordings[2].state, 'recording')
  } finally {
    await recorder?.dispose()
    globalThis.performance = originalPerformance
  }
})

test('session selection includes IM sessions and uses cookie/token authentication', async () => {
  globalThis.window = {PluginPageContext:{getToken:() => 'fixture'}}
  const requests = []
  globalThis.fetch = async (path, options) => {
    requests.push({path, options})
    if (!options.headers) return new Response('', {status:401})
    return Response.json({sessions:[
      {id:'chat:dm:alice', internal_id:'alice', kind:'im', session_type:'dm'},
      {id:'chat:gm:group', internal_id:'group', kind:'im', session_type:'gm'},
      {id:'chat:dm:archive-only', internal_id:null, kind:'im', session_type:'dm'},
      {id:'subagent:dm:one', kind:'subagent', session_type:'dm'},
    ]})
  }
  const {loadSessions} = await fresh('sessions')
  assert.deepEqual((await loadSessions()).map(row => row.id), ['chat:dm:alice', 'chat:gm:group'])
  assert.equal(requests[0].path, '/api/sessions')
  assert.equal(requests[1].options.headers.Authorization, 'Bearer fixture')
})

test('playback acknowledges completed, muted, failed and stopped clips separately', async () => {
  const clips = []
  globalThis.Audio = class {
    constructor() { clips.push(this) }
    play() { return Promise.resolve() }
    pause() {}
  }
  const player = await fresh('player')
  const acknowledgements = []
  player.onStateChange(() => {}, () => {}, (id, state) => acknowledgements.push([id, state]))
  enqueue(player, 'one', 'one')
  clips[0].onended()
  player.setMuted(true)
  enqueue(player, 'two', 'two')
  clips[1].onended()
  enqueue(player, 'three', 'three')
  clips[2].onerror('fixture decoding failure')
  enqueue(player, 'four', 'four')
  player.stopAll()
  assert.deepEqual(acknowledgements, [['one','ended'], ['two','muted'], ['three','error'], ['four','stopped']])
})

test('a lost clip_end cannot block subsequent clips or reply acknowledgements', async () => {
  const clips = []
  globalThis.Audio = class {
    constructor() { clips.push(this) }
    async play() {}
    pause() {}
  }
  const player = await fresh('player')
  const acks = []
  player.onStateChange(() => {}, () => {}, (...args) => acks.push(args))
  const partial = () => {
    player.begin('mp3')
    player.write(new Uint8Array([1, 2]))
  }
  partial()
  // Reconnect directly at the reply boundary.
  player.endReply('first')
  assert.equal(player.isPlaying(), false)
  assert.deepEqual(acks, [['first', 'stopped']])

  partial()
  player.endClip()
  partial()
  // The lost boundary belongs to a queued clip, while the first is playing.
  partial()
  player.endClip()
  player.endReply('second')
  assert.equal(acks.length, 1)
  clips[0].onended()
  clips[1].onended()
  assert.equal(player.isPlaying(), false)
  enqueue(player, 'next', 'third')
  clips[2].onended()
  assert.deepEqual(acks, [['first', 'stopped'], ['second', 'stopped'], ['third', 'ended']])
})

test('split PCM headers and samples stream early with one acknowledgement per reply', async t => {
  const nodes = []
  class Context {
    currentTime = 0
    createGain() { return {gain:{}, connect() {}} }
    createBuffer(channels, frames, rate) {
      assert.equal(channels, 1)
      return {duration: frames / rate, getChannelData:() => new Float32Array(frames)}
    }
    createBufferSource() {
      return {connect() {}, start(at) { nodes.push({at, node:this}) }}
    }
    async resume() {}
    async close() {}
  }
  globalThis.AudioContext = Context
  t.after(() => { delete globalThis.AudioContext })
  const player = await fresh('player')
  const acks = []
  player.onStateChange(() => {}, () => {}, (...args) => acks.push(args))
  const wav = Buffer.alloc(44 + 4800)
  wav.write('RIFF')
  wav.writeUInt32LE(wav.length - 8, 4)
  wav.write('WAVEfmt ', 8)
  wav.writeUInt32LE(16, 16)
  wav.writeUInt16LE(1, 20)
  wav.writeUInt16LE(1, 22)
  wav.writeUInt32LE(24000, 24)
  wav.writeUInt16LE(16, 34)
  wav.write('data', 36)
  wav.writeUInt32LE(wav.length - 44, 40)
  player.begin(null)
  player.write(wav.subarray(0, 17))
  player.write(wav.subarray(17, 2445))
  assert.equal(nodes.length, 1)
  player.write(wav.subarray(2445))
  player.endClip()
  assert.equal(nodes[1].at, 0.05)
  nodes[1].node.onended()
  assert.equal(player.isPlaying(), true)
  player.begin('pcm')
  player.write(wav.subarray(44))
  player.endClip()
  player.endReply('record')
  assert.deepEqual(acks, [])
  player.setMuted(true)
  nodes[2].node.onended()
  assert.deepEqual(acks, [['record','muted']])
  player.setMuted(false)

  const tail = Buffer.from('JUNK\x04\x00\x00\x00testLIST\x04\x00\x00\x00INFO', 'latin1')
  const tagged = Buffer.concat([wav, tail])
  tagged.writeUInt32LE(tagged.length - 8, 4)
  for (const split of [tagged.length, wav.length + 3]) {
    const before = nodes.length
    player.begin('wav')
    player.write(tagged.subarray(0, split))
    if (split < tagged.length) player.write(tagged.subarray(split))
    player.endClip()
    player.endReply(String(split))
    assert.equal(nodes.length, before + 1)
    assert.equal(nodes.at(-1).node.buffer.duration, 0.1)
    nodes.at(-1).node.onended()
    assert.deepEqual(acks.at(-1), [String(split), 'ended'])
  }

  for (const size of [0, 0xffffffff]) {
    wav.writeUInt32LE(size, 40)
    player.begin('wav')
    player.write(wav)
    player.endClip()
    player.endReply(String(size))
    nodes.at(-1).node.onended()
    assert.deepEqual(acks.at(-1), [String(size), 'ended'])
  }
  assert.equal(player.isPlaying(), false)
})

test('WebSocket controls carry call IDs and obsolete sockets cannot affect a new call', async () => {
  const sockets = []
  class FakeSocket {
    static OPEN = 1
    static CONNECTING = 0
    readyState = 1
    sent = []
    send(data) { this.sent.push(data) }
    close() { this.readyState = 3 }
  }
  globalThis.WebSocket = FakeSocket
  globalThis.window = {PluginPageContext:{createWebSocket:() => {
    const socket = new FakeSocket()
    sockets.push(socket)
    return socket
  }}}
  const manager = await fresh('ws')
  const states = []
  const frames = []
  manager.connect(data => frames.push(data), state => states.push(state))
  assert.equal(sockets[0].binaryType, 'arraybuffer')
  const bytes = new Uint8Array([1,2,3])
  sockets[0].onmessage({data:bytes.buffer})
  assert.deepEqual(frames, [{type:'chunk', bytes}])
  const staleOpen = sockets[0].onopen
  const staleClose = sockets[0].onclose
  manager.sendControl('start', {call_id:'call-one'})
  assert.deepEqual(JSON.parse(sockets[0].sent[0]), {type:'start', call_id:'call-one'})
  manager.disconnect()
  manager.connect(() => {}, state => states.push(state))
  staleOpen()
  staleClose()
  assert.deepEqual(states, [])
  sockets[1].onopen()
  assert.deepEqual(states, ['connected'])
  assert.ok(manager.isConnected())
  manager.disconnect()
})
