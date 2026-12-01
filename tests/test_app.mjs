import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'

test('dialing stays pending until summary readiness, then resumes the same call after reconnect', async () => {
  const nodes = new Map()
  const element = (id) => {
    if (!nodes.has(id)) nodes.set(id, {
      dataset:{}, hidden:false, disabled:false, textContent:'', value:'', options:[], handlers:{}, attrs:{},
      classList:{toggle() {}},
      setAttribute(key, value) { this.attrs[key] = value },
      removeAttribute() {},
      querySelector() { return {setAttribute() {}} },
      addEventListener(name, callback) { this.handlers[name] = callback },
      replaceChildren(...items) { this.options = items },
      add(option) { this.options.push(option) },
    })
    return nodes.get(id)
  }
  element('session-select').options = [{value:'', textContent:''}]
  globalThis.document = {
    documentElement:{dataset:{}}, getElementById:element,
    querySelectorAll:() => [], querySelector:element, addEventListener() {},
  }
  globalThis.Option = class {
    constructor(text, value) { this.textContent = text; this.value = value }
  }
  const controls = []
  let connected = false
  let onMessage
  let onStatus
  let onUtterance
  let onActivity
  let listening = false
  globalThis.window = {
    PluginPageContext:{ready:async () => ({locale:'zh', isDark:false}), onContext() {}},
    addEventListener() {},
  }
  const stubs = {
    ws:{
      connect(message, status) { onMessage = message; onStatus = status; connected = true; status('connected') },
      isConnected:() => connected,
      sendControl:(type, data = {}) => controls.push({type, ...data}),
      sendAudio() {}, disconnect() { connected = false },
    },
    recorder:{
      init:async () => true, setMuted() {},
      start(utterance, activity) { onUtterance = utterance; onActivity = activity },
      setListening(value) { listening = value }, isListening:() => listening,
      dispose:async () => { listening = false },
    },
    player:{onStateChange() {}, isPlaying:() => false, stopAll() {}, setMuted() {}, enqueue() {}},
    i18n:{setLocale() {}, t:key => key},
    persona:{loadPersona:async () => ({name:'Fixture', id:null}), loadPersonaAvatar:async () => null},
    sessions:{loadSessions:async () => [{id:'chat:dm:user', title:'Alice'}]},
  }
  globalThis.__phoneAppTest = stubs
  let source = await readFile(new URL('../web/js/app.js', import.meta.url), 'utf8')
  source = source.replace(/^import .* from '\.\/([\w-]+)\.js'$/gm, (line, name) => {
    const exports = Object.keys(stubs[name]).map(key =>
      `export const ${key} = (...args) => globalThis.__phoneAppTest.${name}.${key}(...args)`,
    ).join('\n')
    const url = 'data:text/javascript;base64,' + Buffer.from(exports).toString('base64')
    return line.replace('./' + name + '.js', url)
  })
  await import('data:text/javascript;base64,' + Buffer.from(source).toString('base64'))
  await new Promise(setImmediate)
  assert.equal(element('session-select').options[1].value, 'chat:dm:user')
  element('session-select').value = 'chat:dm:user'
  try {
    element('btn-call').handlers.click()
    await new Promise(setImmediate)
    assert.deepEqual(controls.at(-1), {type:'start', session_id:'chat:dm:user'})
    assert.equal(element('status-text').textContent, 'connecting')
    assert.equal(element('call-duration').textContent, '00:00')
    assert.equal(listening, false)
    assert.equal(element('session-select').disabled, true)
    onMessage({type:'bound', call_id:'stable-call'})
    onMessage({type:'ready', busy:false})
    assert.equal(element('status-text').textContent, 'listening')
    assert.equal(listening, true)
    onActivity('speech')
    assert.deepEqual(controls.at(-1), {type:'availability', available:false})
    await onUtterance(new Blob(['voice'], {type:'audio/mp4'}))
    assert.equal(controls.at(-1).type, 'audio_end')
    assert.equal(controls.at(-1).mime, 'audio/mp4')
    assert.ok(controls.at(-1).utterance_id)
    connected = false
    onStatus('disconnected')
    connected = true
    onStatus('connected')
    assert.deepEqual(controls.at(-1), {type:'start', call_id:'stable-call'})
    assert.equal(listening, false)
    onMessage({type:'ready', busy:false})
    assert.equal(listening, true)
  } finally {
    element('btn-call').handlers.click()
    await new Promise(setImmediate)
    assert.equal(controls.at(-1).type, 'hangup')
    assert.equal(listening, false)
    delete globalThis.__phoneAppTest
  }
})
