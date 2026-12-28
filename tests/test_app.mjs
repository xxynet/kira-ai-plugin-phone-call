import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'

test('call readiness, microphone muting and reconnect preserve delivery state', async (t) => {
  const nodes = new Map()
  const element = (id) => {
    if (!nodes.has(id)) nodes.set(id, {
      style:{removeProperty() {}}, dataset:{}, hidden:false, disabled:false, textContent:'', children:[], handlers:{}, attrs:{}, open:false,
      classList:{values:new Set(), toggle(name, enabled) { enabled ? this.values.add(name) : this.values.delete(name) }},
      setAttribute(key, value) { this.attrs[key] = value },
      removeAttribute() {},
      matches() { return false },
      querySelector() { return {setAttribute() {}} },
      addEventListener(name, callback) { this.handlers[name] = callback },
      replaceChildren(...items) { this.children = items },
      get lastElementChild() { return this.children.at(-1) },
      append(...items) {
        for (const item of items) item.parentElement = this
        this.children.push(...items)
      },
      remove() { this.parentElement.children = this.parentElement.children.filter(item => item !== this) },
      appendChild(item) { item.previousElementSibling = this.lastElementChild; this.append(item) },
      focus() { document.activeElement = this },
      showModal() { this.open = true },
      close() { this.open = false; this.handlers.close?.(); element('session-select').focus() },
      getBoundingClientRect() { return {left:10, top:10, right:400, bottom:400} },
    })
    return nodes.get(id)
  }
  element('caption-panel').hidden = true
  let created = 0
  const documentHandlers = {}
  globalThis.document = {
    documentElement:{dataset:{}}, getElementById:element,
    querySelectorAll:() => [], querySelector:element,
    createElement:() => element('created-' + created++),
    addEventListener(name, callback) { documentHandlers[name] = callback },
  }
  const controls = []
  let connected = false
  let onMessage
  let onStatus
  let onUtterance
  let onActivity
  let listening = false
  let playing = false
  let captureMuted = false
  let ringing = false
  let ringbackMuted = false
  let disposals = 0
  const windowHandlers = {}
  globalThis.window = {
    PluginPageContext:{ready:async () => ({locale:'zh', isDark:false}), onContext() {}},
    addEventListener(name, callback) { windowHandlers[name] = callback },
  }
  const stubs = {
    ws:{
      connect(message, status) { onMessage = message; onStatus = status; connected = true; status('connected') },
      isConnected:() => connected,
      sendControl:(type, data = {}) => controls.push({type, ...data}),
      sendAudio() {}, disconnect() { connected = false },
    },
    recorder:{
      init:async () => true, setMuted(value) { captureMuted = value },
      start(utterance, activity) { onUtterance = utterance; onActivity = activity },
      setListening(value) { listening = value }, isListening:() => listening,
      dispose:async () => { listening = false; disposals++ },
    },
    player:{onStateChange() {}, isPlaying:() => playing, stopAll() { playing = false }, setMuted() {}, enqueue() {}},
    ringback:{load:async () => {}, dispose() { ringing = false }, start() { ringing = true }, stop() { ringing = false }, setMuted(value) { ringbackMuted = value }},
    i18n:{setLocale() {}, t:key => key},
    persona:{loadPersona:async () => ({name:'Fixture', id:null}), loadPersonaAvatar:async () => null},
    sessions:{loadSessions:async () => [{id:'chat:dm:user', title:'Alice'}]},
  }
  globalThis.__phoneAppTest = stubs
  const tones = []
  globalThis.Audio = class {
    constructor(src) { this.src = src }
    async play() { tones.push(this) }
    pause() {}
  }
  let source = await readFile(new URL('../web/js/app.js', import.meta.url), 'utf8')
  const pickerSource = await readFile(new URL('../web/js/session-picker.js', import.meta.url), 'utf8')
  source = source.replace(/^import .* from '\.\/([\w-]+)\.js'$/gm, (line, name) => {
    if (name === 'session-picker') return line.replace('./session-picker.js',
      'data:text/javascript;base64,' + Buffer.from(pickerSource).toString('base64'))
    const exports = Object.keys(stubs[name]).map(key =>
      `export const ${key} = (...args) => globalThis.__phoneAppTest.${name}.${key}(...args)`,
    ).join('\n')
    const url = 'data:text/javascript;base64,' + Buffer.from(exports).toString('base64')
    return line.replace('./' + name + '.js', url)
  })
  await import('data:text/javascript;base64,' + Buffer.from(source).toString('base64'))
  await new Promise(setImmediate)
  await t.test('sessions open in an in-page modal, retain selection on refresh and dismiss on the backdrop', async () => {
    element('session-select').handlers.click()
    assert.equal(element('session-modal').open, true)
    assert.equal(element('session-select').attrs['aria-expanded'], 'true')
    const option = element('session-list').children[0]
    assert.equal(document.activeElement, option)
    assert.equal(option.children[0].textContent, 'Alice')
    option.handlers.click()
    assert.equal(element('session-modal').open, false)
    assert.equal(element('session-value').textContent, 'Alice · chat:dm:user')
    assert.equal(element('session-select').attrs['aria-expanded'], 'false')
    await element('btn-refresh-sessions').handlers.click()
    assert.equal(element('session-value').textContent, 'Alice · chat:dm:user')
    element('session-select').handlers.click()
    assert.equal(element('session-list').children[0].attrs['aria-pressed'], 'true')
    element('session-modal').handlers.click({target:element('session-modal'), clientX:20, clientY:20})
    assert.equal(element('session-modal').open, true)
    element('session-modal').handlers.click({target:element('session-modal'), clientX:0, clientY:0})
    assert.equal(element('session-modal').open, false)
  })
  try {
    element('btn-call').handlers.click()
    await new Promise(setImmediate)
    assert.deepEqual(controls.at(-1), {type:'start', session_id:'chat:dm:user'})
    assert.equal(element('status-text').textContent, 'connecting')
    assert.equal(ringing, true)
    element('btn-speaker').handlers.click()
    assert.equal(ringbackMuted, true)
    element('btn-speaker').handlers.click()
    assert.equal(ringbackMuted, false)
    assert.equal(element('call-duration').textContent, '00:00')
    assert.equal(listening, false)
    assert.equal(element('session-select').disabled, true)
    element('session-select').handlers.click()
    assert.equal(element('session-modal').open, false)
    onMessage({type:'bound', call_id:'stable-call'})
    assert.equal(ringing, true)
    onMessage({type:'ready', busy:false})
    assert.equal(ringing, false)
    assert.equal(element('status-text').textContent, 'listening')
    assert.equal(listening, true)
    assert.deepEqual(controls.at(-1), {type:'availability', available:true, listening:true})
    await t.test('captions open the transcript and preserve received text when toggled', () => {
      element('btn-captions').handlers.click()
      assert.equal(element('caption-panel').hidden, false)
      assert.equal(element('app').classList.values.has('captions-visible'), true)
      onMessage({type:'transcript', role:'user', text:'Hello'})
      assert.equal(element('live-user').textContent, 'Hello')
      onMessage({type:'caption', delta:'A '})
      onMessage({type:'caption', delta:'spoken'})
      assert.equal(element('transcript').children[1].children[1].textContent, 'A spoken')
      assert.equal(element('live-assistant').textContent, 'A spoken')
      onMessage({type:'transcript', role:'assistant', text:'A spoken reply'})
      assert.equal(element('transcript').children[1].children[1].textContent, 'A spoken reply')
      assert.equal(element('live-assistant').textContent, 'A spoken reply')
      assert.equal(element('live-user').textContent, 'Hello')
      element('btn-close-captions').handlers.click()
      assert.equal(element('caption-panel').hidden, true)
      element('btn-captions').handlers.click()
      assert.equal(element('transcript').children.length, 2)
      const log = element('transcript')
      Object.assign(log, {scrollHeight:600, clientHeight:200, scrollTop:400})
      log.handlers.scroll()
      log.scrollHeight = 800
      windowHandlers.resize()
      assert.equal(log.scrollTop, 800)
      log.scrollTop = 100
      log.handlers.scroll()
      log.scrollHeight = 900
      windowHandlers.resize()
      assert.equal(log.scrollTop, 100)

      const settings = element('call-settings')
      window.CSS = {supports:() => true}
      settings.matches = () => true
      documentHandlers.keydown({key:'Escape'})
      assert.equal(element('caption-panel').hidden, false)
      window.CSS.supports = () => false
      settings.matches = () => { throw new SyntaxError('Unsupported selector') }
      documentHandlers.keydown({key:'Escape'})
      assert.equal(element('btn-captions').attrs['aria-pressed'], 'false')
      onMessage({type:'transcript', role:'user', text:'Next'})
      assert.equal(element('live-assistant').textContent, '')
      onMessage({type:'caption', delta:'Discard me'})
      onMessage({type:'discard'})
      assert.equal(element('live-assistant').textContent, '')
      assert.equal(element('live-user').textContent, 'Next')
      onMessage({type:'cleared'})
      assert.equal(element('live-user').textContent, '')
      assert.equal(element('transcript').children.length, 0)
    })
    await t.test('muting cancels speech capture and allows task replies without sending microphone audio', async () => {
      onActivity('speech')
      element('btn-mute').handlers.click()
      assert.equal(captureMuted, true)
      assert.equal(listening, false)
      assert.deepEqual(controls.at(-1), {type:'availability', available:true, listening:false})
      const count = controls.length
      await onUtterance(new Blob(['discarded voice'], {type:'audio/mp4'}))
      assert.equal(controls.length, count)
      element('btn-mute').handlers.click()
      assert.equal(captureMuted, false)
      assert.equal(listening, true)
      assert.deepEqual(controls.at(-1), {type:'availability', available:true, listening:true})
    })
    await t.test('muting does not release availability while processing or playing a reply', () => {
      onMessage({type:'status', state:'thinking'})
      let count = controls.length
      element('btn-mute').handlers.click()
      assert.equal(controls.length, count)
      assert.equal(listening, false)
      element('btn-mute').handlers.click()
      assert.equal(controls.length, count)
      playing = true
      onMessage({type:'status', state:'idle'})
      count = controls.length
      element('btn-mute').handlers.click()
      assert.equal(controls.length, count)
      assert.equal(listening, false)
      element('btn-mute').handlers.click()
      assert.equal(controls.length, count)
      playing = false
      onMessage({type:'status', state:'idle'})
      assert.equal(listening, true)
    })
    onActivity('speech')
    assert.deepEqual(controls.at(-1), {type:'availability', available:false})
    await onUtterance(new Blob(['voice'], {type:'audio/mp4'}))
    assert.equal(controls.at(-1).type, 'audio_end')
    assert.equal(controls.at(-1).mime, 'audio/mp4')
    assert.ok(controls.at(-1).utterance_id)
    connected = false
    onStatus('disconnected')
    assert.equal(ringing, true)
    connected = true
    onStatus('connected')
    assert.deepEqual(controls.at(-1), {type:'start', call_id:'stable-call'})
    assert.equal(listening, false)
    onMessage({type:'ready', busy:false})
    assert.equal(ringing, false)
    assert.equal(listening, true)
    await t.test('speech stops playback and preserves the interrupting utterance', async () => {
      onMessage({type:'ready', busy:true, interruptible:true})
      playing = true
      onMessage({type:'status', state:'speaking'})
      assert.equal(listening, true)
      onActivity('speech')
      assert.equal(controls.at(-1).type, 'interrupt')
      assert.equal(playing, false)
      onMessage({type:'chunk', bytes:new Uint8Array([1])})
      onMessage({type:'status', state:'idle'})
      assert.equal(controls.at(-1).type, 'interrupt')
      onMessage({type:'reply_end', id:47})
      assert.deepEqual(controls.at(-1), {type:'playback_done', id:47, status:'stopped'})
      onMessage({type:'interrupted'})
      await onUtterance(new Blob(['new voice'], {type:'audio/webm'}))
      assert.equal(controls.at(-1).type, 'audio_end')
    })
    await t.test('AI hangup releases the microphone and connection without sending another hangup', async () => {
      const count = controls.length
      const previousDisposals = disposals
      onMessage({type:'ended'})
      assert.deepEqual(tones.map(tone => tone.src), ['./audio/hangup.mp3'])
      element('btn-speaker').handlers.click()
      assert.equal(tones[0].muted, true)
      element('btn-speaker').handlers.click()
      assert.equal(tones[0].muted, false)
      assert.equal(tones.length, 1)
      onMessage({type:'status', state:'idle'})
      await new Promise(setImmediate)
      assert.equal(controls.length, count)
      assert.equal(connected, false)
      assert.equal(listening, false)
      assert.equal(ringing, false)
      assert.equal(disposals, previousDisposals + 1)
      assert.equal(element('status-text').textContent, 'ended')
      assert.equal(element('session-select').disabled, false)
      assert.equal(element('btn-call').disabled, false)
      element('btn-call').handlers.click()
      await new Promise(setImmediate)
      assert.deepEqual(controls.at(-1), {type:'start', session_id:'chat:dm:user'})
    })
    await t.test('hanging up or failing during dialing stops the ringback tone', async () => {
      await element('btn-call').handlers.click()
      element('btn-call').handlers.click()
      await new Promise(setImmediate)
      assert.equal(ringing, true)
      await element('btn-call').handlers.click()
      assert.equal(ringing, false)
      element('btn-call').handlers.click()
      await new Promise(setImmediate)
      assert.equal(ringing, true)
      onMessage({type:'error', fatal:true, message:'Fixture preparation failure'})
      assert.equal(ringing, false)
      await new Promise(setImmediate)
    })
    await t.test('leaving the page during dialing stops the ringback tone', async () => {
      element('btn-call').handlers.click()
      await new Promise(setImmediate)
      assert.equal(ringing, true)
      windowHandlers.pagehide()
      assert.equal(ringing, false)
      await new Promise(setImmediate)
    })
  } finally {
    if (connected) element('btn-call').handlers.click()
    await new Promise(setImmediate)
    assert.equal(controls.at(-1).type, 'hangup')
    assert.equal(listening, false)
    assert.equal(ringing, false)
    delete globalThis.__phoneAppTest
  }
})
