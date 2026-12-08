// hermes-gemini-live — voice control that lives IN the composer, beside core's own voice
// affordances. Uncompiled ESM, one self-contained file: the loader resolves only
// @hermes/plugin-sdk and react*, and JSX is unavailable in this format, so every element
// goes through createElement.
//
// Audio leaves this window as 16 kHz s16le frames over a sibling WebSocket; the Gemini
// key is never sent here and never read here. The relay owns it.
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, host, icons, resolveSiblingWsUrl, useValue } from '@hermes/plugin-sdk'
import { createElement as h, useEffect, useRef, useState } from 'react'

const RELAY_PATH = '/api/plugins/hermes-gemini-live/relay'
const SEND_RATE = 16000
const SEND_CHUNK = 1600
const DEFAULT_TUNING = { echoCancellation: true, noiseSuppression: true, autoGainControl: true, halfDuplex: false }

const WORKLET_SOURCE = `
class ResampleToPcm extends AudioWorkletProcessor {
  constructor () {
    super()
    this.queue = new Float32Array(${SEND_CHUNK * 4})
    this.length = 0
    this.carry = 0
  }
  push (frame) {
    if (this.length + frame.length > this.queue.length) {
      const grown = new Float32Array((this.queue.length + frame.length) * 2)
      grown.set(this.queue.subarray(0, this.length))
      this.queue = grown
    }
    this.queue.set(frame, this.length)
    this.length += frame.length
  }
  drain () {
    const step = sampleRate / ${SEND_RATE}
    const out = new Int16Array(Math.max(0, Math.floor(this.length / step)))
    for (let i = 0; i < out.length; i++) {
      const at = i * step + this.carry
      const low = Math.floor(at)
      const high = Math.min(low + 1, this.length - 1)
      const value = this.queue[low] * (1 - (at - low)) + this.queue[high] * (at - low)
      out[i] = Math.max(-1, Math.min(1, value)) * 32767
    }
    this.carry = (this.length / step) % 1
    this.queue.copyWithin(0, Math.floor(out.length * step))
    this.length -= Math.floor(out.length * step)
    return out
  }
  process (inputs) {
    const channel = inputs[0] && inputs[0][0]
    if (channel && channel.length) {
      this.push(Float32Array.prototype.slice.call(channel))
      if (this.length >= Math.ceil(${SEND_CHUNK} * (sampleRate / ${SEND_RATE}))) {
        const pcm = this.drain()
        if (pcm.length) this.port.postMessage({ pcm, peak: peakOf(pcm) }, [pcm.buffer])
      }
    }
    return true
  }
}
function peakOf (pcm) {
  let peak = 0
  for (let i = 0; i < pcm.length; i += 8) peak = Math.max(peak, Math.abs(pcm[i]))
  return peak / 32767
}
registerProcessor('pcm-out', ResampleToPcm)
`

function toBase64 (pcm) {
  const bytes = new Uint8Array(pcm.buffer, pcm.byteOffset, pcm.byteLength)
  let binary = ''
  for (let i = 0; i < bytes.length; i += 0x8000) {
    binary += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000))
  }
  return btoa(binary)
}

function fromBase64 (text) {
  const binary = atob(text)
  const bytes = new Uint8Array(binary.length)
  for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i)
  return bytes
}

/**
 * Capture one mic stream into 16 kHz s16le chunks. Constraints come from the backend,
 * because echo cancellation is the difference between a call and a model that keeps
 * interrupting itself through a loudspeaker.
 */
async function startCapture (onChunk, tuning) {
  const stream = await navigator.mediaDevices.getUserMedia({
    audio: {
      autoGainControl: tuning.autoGainControl,
      echoCancellation: tuning.echoCancellation,
      noiseSuppression: tuning.noiseSuppression
    }
  })
  const context = new AudioContext()
  await context.resume()
  const source = context.createMediaStreamSource(stream)
  const sink = context.createGain()
  sink.gain.value = 0
  source.connect(sink)
  sink.connect(context.destination)

  const stop = () => {
    stream.getTracks().forEach((track) => track.stop())
    void context.close().catch(() => {})
  }

  try {
    const url = URL.createObjectURL(new Blob([WORKLET_SOURCE], { type: 'text/javascript' }))
    await context.audioWorklet.addModule(url)
    URL.revokeObjectURL(url)
    const node = new AudioWorkletNode(context, 'pcm-out')
    node.port.onmessage = (event) => onChunk(event.data.pcm, event.data.peak)
    source.connect(node)
    return stop
  } catch {
    // Chromium without a worklet URL path: same math on the main thread, same contract.
    const node = context.createScriptProcessor(2048, 1, 1)
    let carry = 0
    node.onaudioprocess = (event) => {
      const input = event.inputBuffer.getChannelData(0)
      const step = context.sampleRate / SEND_RATE
      const count = Math.floor(input.length / step)
      if (!count) return
      const pcm = new Int16Array(count)
      for (let i = 0; i < count; i++) {
        const at = i * step + carry
        pcm[i] = Math.max(-1, Math.min(1, input[Math.min(Math.floor(at), input.length - 1)])) * 32767
      }
      carry = (input.length / step) % 1
      let peak = 0
      for (let i = 0; i < pcm.length; i += 8) peak = Math.max(peak, Math.abs(pcm[i]))
      onChunk(pcm, peak / 32767)
    }
    source.connect(node)
    node.connect(sink)
    return stop
  }
}

/** Playback for the model's 24 kHz speech, flushed the moment the user talks over it. */
function createPlayer () {
  const context = new AudioContext()
  const gain = context.createGain()
  const analyser = context.createAnalyser()
  analyser.fftSize = 512
  analyser.smoothingTimeConstant = 0.65
  const bins = new Uint8Array(analyser.frequencyBinCount)
  gain.connect(analyser)
  analyser.connect(context.destination)
  let next = 0
  const live = new Set()

  return {
    play (bytes) {
      const samples = new Int16Array(bytes.buffer, bytes.byteOffset, bytes.byteLength >> 1)
      const buffer = context.createBuffer(1, samples.length, 24000)
      const channel = buffer.getChannelData(0)
      for (let i = 0; i < samples.length; i++) channel[i] = samples[i] / 32767
      const node = context.createBufferSource()
      node.buffer = buffer
      node.connect(gain)
      next = Math.max(next, context.currentTime)
      node.start(next)
      next += buffer.duration
      live.add(node)
      node.onended = () => live.delete(node)
    },
    level () {
      analyser.getByteFrequencyData(bins)
      let peak = 0
      for (let i = 0; i < bins.length; i++) peak = Math.max(peak, bins[i])
      return Math.sqrt(peak / 255)
    },
    flush () {
      live.forEach((node) => {
        try {
          node.stop()
        } catch {
          /* already finished */
        }
      })
      live.clear()
      next = 0
    },
    close () {
      this.flush()
      void context.close().catch(() => {})
    }
  }
}

/**
 * Chrome copied from core's own voice surfaces
 * (`apps/desktop/src/app/chat/composer/voice-activity.tsx`): the same five-bar meter with
 * weights [0.5, 0.78, 1, 0.78, 0.5], the same mono `m:ss` clock, the same primary-tinted
 * disc. The row itself keeps core's geometry but no fill of its own — it sits on the
 * composer, so a second box inside it reads as a panel rather than as the app's voice lane.
 */
const PILL = 'flex h-8 items-center gap-2 px-1 text-xs text-muted-foreground'
const DISC = 'flex size-5 shrink-0 items-center justify-center rounded-full bg-primary/15 text-primary'
const BAR_WEIGHTS = [0.5, 0.78, 1, 0.78, 0.5]

function formatElapsed (seconds) {
  const safe = Math.max(0, Math.floor(seconds))
  const minutes = Math.floor(safe / 60)
  return `${minutes}:${(safe % 60).toString().padStart(2, '0')}`
}

function VoiceLevelBars ({ level, active }) {
  const normalized = Math.max(0, Math.min(level, 1))
  return h('div', { 'aria-hidden': 'true', className: 'flex h-4 items-center gap-0.5' },
    ...BAR_WEIGHTS.map((weight, index) => {
      const height = active ? 0.25 + Math.min(0.68, normalized * weight) : 0.25
      return h('span', {
        key: index,
        className: ['w-0.5 rounded-full bg-current transition-[height,opacity] duration-100 ease-out',
          active ? 'opacity-80' : 'animate-pulse opacity-45'].join(' '),
        style: { height: `${height * 100}%` }
      })
    }))
}

/**
 * The call is owned at module scope, not by the component. A `composer.actions` row is
 * remounted whenever the chat route changes — opening a session, switching pane — and a
 * call that dies with its row dies while the user is still talking, so the row only
 * subscribes and renders. Nothing here tears the socket down except Stop, a dropped
 * relay, or a frame that says the call failed.
 */
const call = {
  state: 'idle', detail: '', level: 0, elapsed: 0, speaking: false, pending: [], waiting: [],
  status: null,
  muted: false,
  socket: null, player: null, stopCapture: null,
  lastAudio: 0, lastInText: 0, startedAt: 0, taskAt: 0, micPeak: 0,
  tuning: DEFAULT_TUNING, raf: 0, listeners: new Set()
}

function publish () {
  for (const listener of call.listeners) listener()
}

/**
 * Voice control: the renderer half of the relay's control plane.
 *
 * The backend forwards model tool calls here as `control_request` frames; this
 * allowlisted dispatcher is the only code that can turn one into a `host.*`
 * call, so a model can never invoke arbitrary RPC — only the actions below,
 * each with parameters validated again at this end. Tier>=1 actions arrive as
 * `control_confirm` instead and wait for the full-screen overlay below; the
 * backend only sends the execute `control_request` after a proceed decision.
 */
function sendSocket (obj) {
  const ws = call.socket
  if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(obj))
}

function snapshotContext () {
  try {
    return {
      profile: host.state.focusedSessionProfile?.get() || host.state.profile?.get() || '',
      focusedStoredSessionId: host.state.focusedStoredSessionId?.get() || '',
      focusedSessionId: host.state.focusedSessionId?.get() || '',
      model: host.state.model?.get() || ''
    }
  } catch {
    return {}
  }
}

function sendContext () {
  sendSocket({ type: 'context', ...snapshotContext() })
}

const controlUi = { current: null, listeners: new Set() }

function publishControl () {
  for (const listener of controlUi.listeners) listener()
}

function useControlUi () {
  const [, rerender] = useState(0)
  useEffect(() => {
    const listener = () => rerender((n) => n + 1)
    controlUi.listeners.add(listener)
    return () => controlUi.listeners.delete(listener)
  }, [])
  return controlUi.current
}

const NAVIGATE_PATHS = new Set(['/kanban', '/capabilities', '/cron', '/messaging', '/settings', '/artifacts'])

function rowId (row) {
  return row?.id || row?.resolved_id || row?.session_id || ''
}

function rowTitle (row) {
  return row?.title || row?.name || '(untitled)'
}

async function listSessionRows (limit = 50, title) {
  const res = await host.request('session.list', { limit, ...(title ? { title } : {}) })
  return Array.isArray(res) ? res : (res?.sessions || [])
}

async function resolveSession (target) {
  const wanted = String(target || '').trim().toLowerCase()
  if (!wanted) {
    const ctx = snapshotContext()
    if (!ctx.focusedStoredSessionId) throw new Error('No session is in focus to act on.')
    return { id: ctx.focusedStoredSessionId, title: 'the focused session', profile: ctx.profile || undefined }
  }
  const rows = await listSessionRows(50)
  const found = rows.find((row) => rowId(row).toLowerCase() === wanted)
    || rows.find((row) => rowTitle(row).toLowerCase().includes(wanted))
  if (!found) throw new Error(`No session matches "${target}".`)
  return { id: rowId(found), title: rowTitle(found), profile: found.profile || undefined }
}

async function listModelRows () {
  const res = await host.request('model.options', {})
  const providers = Array.isArray(res) ? res : (res?.providers || [])
  const out = []
  const seen = new Set()
  for (const provider of providers) {
    const models = [...(provider.models || []), ...(provider.featured_models || [])]
    for (const model of models) {
      const row = { provider: provider.slug || provider.name || '', model: String(model) }
      const key = modelValueFor(row)
      if (seen.has(key)) continue
      seen.add(key)
      out.push(row)
    }
  }
  return out
}

function modelValueFor (row) {
  return row.provider ? `${row.provider}/${row.model}` : row.model
}

const THINKING_LEVELS = [
  { value: 'none', label: 'None · 0' },
  { value: 'low', label: 'Low · 1' },
  { value: 'medium', label: 'Medium · 2' },
  { value: 'high', label: 'High · 3' },
  { value: 'xhigh', label: 'XHigh · 4' },
  { value: 'max', label: 'Max · 5' },
  { value: 'ultra', label: 'Ultra · 6' }
]
const THINKING_BY_NUMBER = { '0': 'none', '1': 'low', '2': 'medium', '3': 'high', '4': 'xhigh', '5': 'max', '6': 'ultra' }

function resolveThinkingChoice (raw) {
  const s = String(raw || '').trim().toLowerCase()
  if (THINKING_BY_NUMBER[s]) return THINKING_BY_NUMBER[s]
  if (s === 'minimal') return 'minimal'
  return THINKING_LEVELS.some((l) => l.value === s) ? s : null
}

function modelTokens (s) {
  return String(s || '').toLowerCase().split(/[^a-z0-9]+/).filter(Boolean)
}

function normModel (s) {
  return modelTokens(s).join('')
}

function parsePickerNumber (raw) {
  const s = String(raw || '').trim().toLowerCase()
  const m = /^#?(\d{1,3})$/.exec(s) || /^(?:number|no|số)\s*#?\s*(\d{1,3})$/.exec(s)
  return m ? Number(m[1]) : null
}

async function resolveModel (target) {
  const wanted = String(target || '').trim()
  if (!wanted) throw new Error('Which model? Name one from list_models.')
  const rows = await listModelRows()
  const pos = parsePickerNumber(wanted)
  if (pos !== null) {
    if (pos >= 1 && pos <= rows.length) return rows[pos - 1]
    throw new Error(`Model number ${pos} is out of range (1-${rows.length}).`)
  }
  const norm = normModel(wanted)
  const exact = rows.filter((row) => normModel(modelValueFor(row)) === norm || normModel(row.model) === norm)
  if (exact.length === 1) return exact[0]
  if (exact.length > 1) {
    throw new Error(`Ambiguous model "${target}". Candidates: ${exact.slice(0, 5).map(modelValueFor).join(', ')}. Ask the user to pick an exact one.`)
  }
  const wantedTokens = new Set(modelTokens(wanted))
  const scored = rows
    .filter((row) => wantedTokens.size > 0 && [...wantedTokens].every((tok) => modelTokens(modelValueFor(row)).includes(tok)))
    .map((row) => ({ row, extra: modelTokens(modelValueFor(row)).filter((tok) => !wantedTokens.has(tok)).length }))
    .sort((a, b) => a.extra - b.extra)
  if (scored.length) {
    const best = scored.filter((s) => s.extra === scored[0].extra)
    if (best.length === 1) return best[0].row
    throw new Error(`Ambiguous model "${target}". Candidates: ${best.slice(0, 5).map((s) => modelValueFor(s.row)).join(', ')}. Ask the user to pick an exact one.`)
  }
  const partial = rows.filter((row) => norm && normModel(modelValueFor(row)).includes(norm))
  if (partial.length === 1) return partial[0]
  if (partial.length > 1) {
    throw new Error(`Ambiguous model "${target}". Candidates: ${partial.slice(0, 5).map(modelValueFor).join(', ')}. Ask the user to pick an exact one.`)
  }
  throw new Error(`No available model matches "${target}". Call list_models and pick an exact id.`)
}

function enabledFlag (params) {
  return !(params?.enabled === false || params?.enabled === 'false')
}

async function executeControl (action, params = {}) {
  const ctx = snapshotContext()
  switch (action) {
    case 'list_sessions': {
      const rows = await listSessionRows(10, params.target || undefined)
      if (!rows.length) return 'No sessions found.'
      return rows.map((row, i) => `${i + 1}. ${rowTitle(row)} (${rowId(row)}) — ${row.message_count ?? '?'} messages`).join('\n')
    }
    case 'session_status': {
      const session = await resolveSession(params.target)
      const st = await host.request('session.status', { session_id: session.id, profile: params.profile || session.profile })
      const output = typeof st === 'string' ? st : (st?.output || '')
      return `Session ${session.title} (${session.id}): ${output || 'no status output'}`
    }
    case 'current_model': {
      return `Current model: ${ctx.model || 'unknown'}; profile: ${ctx.profile || 'unknown'}; focused session: ${ctx.focusedStoredSessionId || 'none'}.`
    }
    case 'list_models': {
      const rows = await listModelRows()
      if (!rows.length) return 'No models reported.'
      return rows.slice(0, 60).map((row, i) => `${i + 1}. ${modelValueFor(row)}`).join('\n')
    }
    case 'list_profiles': {
      const res = await host.profiles.list()
      const rows = Array.isArray(res) ? res : (res?.profiles || [])
      if (!rows.length) return 'No profiles reported.'
      return rows.slice(0, 15).map((row) => row.name || row.profile || row.slug || JSON.stringify(row)).join('\n')
    }
    case 'gateway_status': {
      const status = await host.status()
      try { return JSON.stringify(status).slice(0, 1500) } catch { return String(status).slice(0, 1500) }
    }
    case 'open_session': {
      const session = await resolveSession(params.target)
      await host.openSession(session.id, { profile: params.profile || session.profile })
      return `Opened session ${session.title} (${session.id}).`
    }
    case 'new_chat': {
      host.newChat(params.profile || undefined)
      const text = String(params.text || '').trim()
      if (text) {
        let sent = false
        try { sent = host.composer.submit('new', text) } catch { sent = false }
        if (!sent) {
          try { host.composer.setDraft('new', text) } catch { /* draft is best-effort */ }
          return 'Started a new chat and left the prompt in the draft for the user to send.'
        }
        return 'Started a new chat and sent the prompt.'
      }
      return 'Started a new chat.'
    }
    case 'pin_session': {
      const session = await resolveSession(params.target)
      const on = enabledFlag(params)
      host.sessions.pin(session.id, on)
      return `${on ? 'Pinned' : 'Unpinned'} session ${session.title}.`
    }
    case 'navigate': {
      if (!NAVIGATE_PATHS.has(params.target)) throw new Error(`Page not allowed: ${params.target}`)
      host.navigate(params.target)
      return `Opened ${params.target}.`
    }
    case 'set_model': {
      const row = await resolveModel(params.value)
      // Core's own pick format (use-model-controls): bare model id plus an
      // explicit --provider flag. Scope is the user's picker choice:
      // --session pins this session only, --global persists the profile default.
      const suffix = params.scope === 'default' ? ' --global' : ' --session'
      const value = (row.provider ? `${row.model} --provider ${row.provider}` : row.model) + suffix
      const runtime = ctx.focusedSessionId
      if (!runtime) throw new Error('No focused live session to switch the model on.')
      let res
      try {
        res = await host.request('config.set', { key: 'model', value, session_id: runtime })
        if (res?.confirm_required) {
          res = await host.request('config.set', { key: 'model', value, session_id: runtime, confirm_expensive_model: true })
        }
      } catch (error) {
        throw new Error(`Model switch failed: ${message(error)}`)
      }
      const deferredNote = res?.deferred ? ' It will apply from the next turn.' : ''
      const applied = res?.scope === 'global' || params.scope === 'default'
        ? 'saved as the profile default' : 'this session only'
      let text = `Switched model to ${modelValueFor(row)} (${applied}).${deferredNote}${res?.confirm_message ? ' ' + res.confirm_message : ''}`
      if (params.thinking) {
        try {
          await host.request('config.set', { key: 'reasoning', value: String(params.thinking), session_id: runtime })
          text += ` Thinking level set to ${params.thinking}.`
        } catch (error) {
          text += ` Thinking level could not be set: ${message(error)}`
        }
      }
      return text
    }
    case 'set_thinking': {
      const runtime = ctx.focusedSessionId
      if (!runtime) throw new Error('No focused live session to set the thinking level on.')
      const level = resolveThinkingChoice(params.value) || String(params.value || '')
      await host.request('config.set', { key: 'reasoning', value: level, session_id: runtime })
      return `Set thinking level to ${level} for this session.`
    }
    case 'set_setting': {
      const key = String(params.target || '')
      const before = host.settings.get(key)
      let parsed = params.value
      if (typeof parsed === 'string') {
        const low = parsed.trim().toLowerCase()
        if (low === 'true') parsed = true
        else if (low === 'false') parsed = false
        else if (key === 'chatTextScale') { const n = Number(parsed); parsed = Number.isFinite(n) ? n : parsed }
      }
      host.settings.set(key, parsed)
      return `Setting ${key}: ${JSON.stringify(before)} -> ${JSON.stringify(parsed)}.`
    }
    case 'toggle_skill': {
      const on = enabledFlag(params)
      await host.skills.setEnabled(String(params.target || ''), on)
      return `${on ? 'Enabled' : 'Disabled'} skill ${params.target}.`
    }
    case 'toggle_toolset': {
      const on = enabledFlag(params)
      await host.toolsets.setEnabled(String(params.target || ''), on)
      return `${on ? 'Enabled' : 'Disabled'} toolset ${params.target}.`
    }
    case 'cron_manage': {
      const verb = String(params.value || 'list').toLowerCase()
      if (!['list', 'pause', 'resume', 'remove'].includes(verb)) throw new Error(`Unknown cron action: ${verb}`)
      const res = await host.request('cron.manage', { action: verb, name: params.target || undefined, include_disabled: true })
      try { return JSON.stringify(res).slice(0, 1500) } catch { return String(res).slice(0, 1500) }
    }
    case 'restart_gateway': {
      return 'Restarting the gateway now; this call will drop.'
    }
    case 'delete_session': {
      const session = await resolveSession(params.target)
      if (session.id === ctx.focusedStoredSessionId) {
        throw new Error('That session is currently open; open another session first, then delete it.')
      }
      await host.request('session.delete', { session_id: session.id, profile: params.profile || session.profile })
      return `Deleted session ${session.title} (${session.id}).`
    }
    default:
      throw new Error(`Unknown control action: ${action}`)
  }
}

function handleControlRequest (frame) {
  const { id, action, params } = frame
  executeControl(action, params || {}).then((result) => {
    sendSocket({ type: 'control_result', id, ok: true, result: String(result || '') })
    if (action === 'restart_gateway') {
      // After the result is on the wire: restarting first would eat the reply.
      window.setTimeout(() => {
        try { Promise.resolve(host.restartGateway()).catch(() => {}) } catch { /* gateway is restarting anyway */ }
      }, 400)
    }
  }).catch((error) => {
    console.warn('[gemini-live control]', action, message(error))
    sendSocket({ type: 'control_result', id, ok: false, error: message(error) })
  })
}

function handleControlConfirm (frame) {
  controlUi.current = { ...frame, voice: '', decided: false }
  publishControl()
}

function resolvePickerSelection (confirmation, selected) {
  const opts = confirmation?.options || []
  const raw = String(selected || '').trim()
  if (!raw || !opts.length) return { id: null, candidates: [] }
  const pos = parsePickerNumber(raw)
  if (pos !== null) {
    const hit = opts.find((o) => o.n === pos)
    return { id: hit ? hit.id : null, candidates: [] }
  }
  const norm = (s) => modelTokens(s).join('')
  const exact = opts.filter((o) => norm(o.id) === norm(raw))
  if (exact.length === 1) return { id: exact[0].id, candidates: [] }
  if (exact.length > 1) return { id: null, candidates: exact }
  const toks = new Set(modelTokens(raw))
  const hits = opts.filter((o) => [...toks].every((t) => modelTokens(o.id).includes(t)))
  if (hits.length === 1) return { id: hits[0].id, candidates: [] }
  return { id: null, candidates: hits }
}

function handleControlVoice (frame) {
  const current = controlUi.current
  if (!current || current.id !== frame.id) return
  if (frame.selected) {
    const resolved = resolvePickerSelection(current, frame.selected)
    if (resolved.id) {
      current.selectedModel = resolved.id
      current.voice = 'confirmed'
      current.hint = ''
    } else if (resolved.candidates.length > 1) {
      current.hint = `Ambiguous — say the number: ${resolved.candidates.map((o) => `#${o.n} ${o.id}`).join(' / ')}`
    } else {
      current.hint = `Couldn't match "${frame.selected}" to a row — tap a row or say its number.`
    }
  } else {
    current.voice = frame.decision === 'cancel' ? 'cancelled' : 'confirmed'
  }
  if (frame.scope === 'session' || frame.scope === 'default') current.scopeChoice = frame.scope
  if (frame.thinking) {
    const level = resolveThinkingChoice(frame.thinking)
    if (level) current.thinkingChoice = level
  }
  publishControl()
}

function decideControl (decision, via, text, selected, scope, thinking) {
  const current = controlUi.current
  if (!current || current.decided) return
  current.decided = true
  sendSocket({ type: 'control_decision', id: current.id, decision, via, text: text || '', selected: selected || '', scope: scope || '', thinking: thinking || '' })
  controlUi.current = null
  publishControl()
}

/**
 * The full-screen confirmation. Blurred backdrop, the action in plain words,
 * a reading timer scaled to the text (Proceed stays disabled until it runs
 * out), an editable prompt/note field when the action carries text, and for
 * tier 3 a typed phrase — voice confirmation never unlocks tier 3. Esc is
 * always Cancel.
 */
function ConfirmationOverlay ({ confirmation }) {
  const startedRef = useRef(Date.now())
  const [elapsed, setElapsed] = useState(0)
  const [text, setText] = useState(confirmation?.text || '')
  const [typed, setTyped] = useState('')
  const [query, setQuery] = useState(confirmation?.query || '')
  const [pickedId, setPickedId] = useState('')
  const [scopeChoice, setScopeChoice] = useState('session')
  const [thinkingChoice, setThinkingChoice] = useState('')

  useEffect(() => {
    const timer = window.setInterval(() => setElapsed((Date.now() - startedRef.current) / 1000), 100)
    return () => window.clearInterval(timer)
  }, [])

  const tier = confirmation?.tier || 0
  const minRead = confirmation?.minReadS || 0
  const readDone = elapsed >= minRead
  const phraseOk = tier < 3 || (typed.trim().length > 0
    && typed.trim().toLowerCase() === String(confirmation?.phrase || '').trim().toLowerCase())
  const canProceed = readDone && phraseOk
    && (confirmation?.kind !== 'model_picker' || !!(pickedId || confirmation?.selectedModel))

  useEffect(() => {
    if (confirmation?.voice === 'cancelled') decideControl('cancel', 'voice', text)
  }, [confirmation?.voice, text])

  useEffect(() => {
    if (confirmation?.voice === 'confirmed' && tier < 3 && readDone) {
      decideControl('proceed', 'voice', text, confirmation?.selectedModel || pickedId,
        confirmation?.scopeChoice || scopeChoice, confirmation?.thinkingChoice || thinkingChoice)
    }
  }, [confirmation?.voice, confirmation?.selectedModel, confirmation?.scopeChoice,
    confirmation?.thinkingChoice, tier, readDone, text, pickedId, scopeChoice, thinkingChoice])

  useEffect(() => {
    const onKey = (event) => { if (event.key === 'Escape') decideControl('cancel', 'button', text) }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [text])

  if (!confirmation) return null

  const remaining = Math.max(0, Math.ceil(minRead - elapsed))
  const pct = minRead > 0 ? Math.min(100, (elapsed / minRead) * 100) : 100
  const pickerOptions = confirmation.options || []
  const queryTokens = modelTokens(query)
  const filteredOptions = queryTokens.length
    ? pickerOptions.filter((o) => queryTokens.every((t) => modelTokens(o.id).includes(t)))
    : pickerOptions

  return h(Dialog, {
    open: true,
    onOpenChange: (value) => { if (!value) decideControl('cancel', 'button', text) }
  },
    h(DialogContent, {
      className: 'max-w-xl',
      overlayClassName: 'bg-black/45 backdrop-blur-md',
      'aria-label': confirmation.summary
    },
      h('div', { className: 'text-xs font-medium text-muted-foreground' }, `Risk level ${tier} of 3 — confirm on screen`),
      h(DialogHeader, null,
        h(DialogTitle, null, confirmation.summary),
        confirmation.detail
          ? h(DialogDescription, { className: 'whitespace-pre-line' }, confirmation.detail)
          : null),
      confirmation.text !== null && confirmation.text !== undefined
        ? h('textarea', {
          value: text,
          onChange: (event) => setText(event.target.value),
          rows: 3,
          placeholder: 'Prompt / note (editable before it runs)',
          className: 'mt-4 w-full rounded-md border border-border bg-background px-3 py-2 text-sm'
        })
        : null,
      tier >= 3
        ? h('input', {
          value: typed,
          onChange: (event) => setTyped(event.target.value),
          placeholder: `Type exactly: ${confirmation.phrase}`,
          className: 'mt-3 w-full rounded-md border border-border bg-background px-3 py-2 text-sm'
        })
        : null,
      confirmation.kind === 'model_picker'
        ? h('div', { className: 'mt-2' },
          h('input', {
            value: query,
            onChange: (event) => setQuery(event.target.value),
            placeholder: 'Search models… (e.g. gemini)',
            className: 'w-full rounded-md border border-border bg-background px-3 py-2 text-sm'
          }),
          h('div', { className: 'mt-2 max-h-72 space-y-1 overflow-y-auto rounded-md border border-border p-1' },
            filteredOptions.length
              ? filteredOptions.slice(0, 60).map((o) => h('button', {
                type: 'button',
                key: o.id,
                onClick: () => { confirmation.selectedModel = o.id; setPickedId(o.id); publishControl() },
                className: 'flex w-full items-center gap-3 rounded-md px-2 py-1.5 text-left text-sm hover:bg-muted '
                  + (pickedId === o.id ? 'bg-muted font-medium' : '')
              },
              h('span', { className: 'w-8 shrink-0 text-muted-foreground' }, `#${o.n}`),
              h('span', { className: 'truncate' }, o.id)))
              : h('p', { className: 'px-2 py-3 text-sm text-muted-foreground' }, 'No models match — clear the search.')),
          h('div', { className: 'mt-3 flex flex-wrap items-center gap-2' },
            h('span', { className: 'text-xs font-medium text-muted-foreground' }, 'Apply to:'),
            h('button', {
              type: 'button',
              'aria-pressed': scopeChoice === 'session',
              onClick: () => setScopeChoice('session'),
              className: 'rounded-full px-3 py-1 text-xs '
                + (scopeChoice === 'session' ? 'bg-primary text-primary-foreground' : 'border border-border hover:bg-muted')
            }, 'This session only'),
            h('button', {
              type: 'button',
              'aria-pressed': scopeChoice === 'default',
              onClick: () => setScopeChoice('default'),
              className: 'rounded-full px-3 py-1 text-xs '
                + (scopeChoice === 'default' ? 'bg-primary text-primary-foreground' : 'border border-border hover:bg-muted')
            }, 'Default for new chats')),
          h('div', { className: 'mt-2 flex flex-wrap items-center gap-2' },
            h('span', { className: 'text-xs font-medium text-muted-foreground' }, 'Thinking:'),
            h('button', {
              type: 'button',
              'aria-pressed': thinkingChoice === '',
              onClick: () => setThinkingChoice(''),
              className: 'rounded-full px-3 py-1 text-xs '
                + (thinkingChoice === '' ? 'bg-primary text-primary-foreground' : 'border border-border hover:bg-muted')
            }, 'Keep'),
            THINKING_LEVELS.map((l) => h('button', {
              key: l.value,
              type: 'button',
              'aria-pressed': thinkingChoice === l.value,
              onClick: () => setThinkingChoice(l.value),
              className: 'rounded-full px-3 py-1 text-xs '
                + (thinkingChoice === l.value ? 'bg-primary text-primary-foreground' : 'border border-border hover:bg-muted')
            }, l.label))),
          h('button', {
            type: 'button',
            onClick: () => setQuery(''),
            className: 'mt-1 text-xs text-muted-foreground underline'
          }, 'Clear search'),
          confirmation.hint
            ? h('p', { className: 'mt-1 text-xs text-destructive' }, confirmation.hint)
            : null,
          (pickedId || confirmation.selectedModel)
            ? h('p', { className: 'mt-1 text-sm' },
              `You are about to switch ${scopeChoice === 'default' ? 'the profile default model' : "this session's model"} to ${confirmation.selectedModel || pickedId}. `
              + 'New runs will use it and may incur provider charges.'
              + (thinkingChoice ? ` Thinking level: ${thinkingChoice}.` : ''))
            : h('p', { className: 'mt-1 text-xs text-muted-foreground' },
              'Pick a model above — switching applies from the next turn and may incur provider charges.'))
        : null,
      h('div', { className: 'mt-4 h-1.5 overflow-hidden rounded-full bg-muted' },
        h('div', { className: 'h-full bg-primary', style: { width: `${pct}%` } })),
      h('p', { className: 'mt-2 text-xs text-muted-foreground', 'aria-live': 'polite' },
        confirmation.voice === 'confirmed'
          ? 'Voice confirmation received — proceeding once the reading time finishes.'
          : readDone
            ? 'You can proceed now.'
            : `Read the details — proceeding unlocks in ${remaining}s.`),
      h(DialogFooter, null,
        h('button', {
          type: 'button',
          onClick: () => decideControl('cancel', 'button', text),
          className: 'rounded-full border border-border px-4 py-1.5 text-sm hover:bg-muted transition-colors'
        }, 'Cancel'),
        h('button', {
          type: 'button',
          disabled: !canProceed,
          onClick: () => decideControl('proceed', 'button', text, confirmation.selectedModel || pickedId, scopeChoice, thinkingChoice),
          className: 'rounded-full bg-primary px-4 py-1.5 text-sm font-medium text-primary-foreground transition-colors disabled:opacity-40'
        }, 'Proceed'))))
}

function useCall () {
  const [, rerender] = useState(0)
  useEffect(() => {
    const listener = () => rerender((n) => n + 1)
    call.listeners.add(listener)
    return () => call.listeners.delete(listener)
  }, [])
  return call
}

const message = (error) => (error && error.message ? error.message : String(error))

// One loop drives meter, speaking and the clock for the life of the call — not of the row.
function beginMeter () {
  if (call.raf) return
  const tick = () => {
    const now = Date.now()
    const played = call.player ? call.player.level() : 0
    call.speaking = now - call.lastAudio < 400 || played > 0.02
    call.level = call.speaking ? played : call.micPeak
    call.elapsed = (now - call.startedAt) / 1000
    publish()
    call.raf = window.requestAnimationFrame(tick)
  }
  call.raf = window.requestAnimationFrame(tick)
}

/** Stop everything the call holds. `note` replaces the visible reason; omit it to keep. */
function tearDown (note) {
  if (call.raf) {
    window.cancelAnimationFrame(call.raf)
    call.raf = 0
  }
  const ws = call.socket
  call.socket = null
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({ type: 'close' }))
    ws.close()
  }
  if (call.stopCapture) {
    call.stopCapture()
    call.stopCapture = null
  }
  call.player?.flush()
  call.state = 'idle'
  call.level = 0
  call.speaking = false
  call.pending = []
  call.waiting = []
  call.lastAudio = 0
  call.lastInText = 0
  call.micPeak = 0
  call.taskAt = 0
  call.muted = false
  if (note !== undefined) call.detail = note
  publish()
}

function toggleMute () {
  call.muted = !call.muted
  publish()
}

async function loadStatus (rest) {
  try {
    call.status = await rest('/status')
  } catch (error) {
    // Keep the backend's own words: "404 Plugin not found" means this home has the
    // plugin disabled, which is a different fix from a missing key.
    call.status = { ok: false, detail: 'backend: ' + message(error) }
  }
  call.tuning = { ...DEFAULT_TUNING, ...((call.status && call.status.audio) || {}) }
  publish()
}

function appendChunk (bytes, peak) {
  // Mute drops the frame at the last step before the socket, so the Live session, its
  // context and any run in flight all stay alive — the model just stops hearing the room.
  // There is no wire-level equivalent: pushToTalk, serverVad and activityEnd all close 1007.
  if (call.muted) return
  call.micPeak = peak
  const tuning = call.tuning
  // Half-duplex: when a loudspeaker beats the canceller, the model's own reply arrives
  // at the mic and Live reads it as a listener interrupting. Muting the uplink while it
  // speaks costs talk-over interruption and buys back a call that actually finishes.
  if (tuning.halfDuplex && Date.now() - call.lastAudio < 600) return
  const ws = call.socket
  if (!ws || ws.readyState !== WebSocket.OPEN) return
  ws.send(JSON.stringify({ type: 'audio', data: toBase64(bytes) }))
}

function receive (event) {
  let frame
  try {
    frame = JSON.parse(event.data)
  } catch {
    return
  }
  if (frame.type === 'audio') {
    call.lastAudio = Date.now()
    call.player?.play(fromBase64(frame.data))
  } else if (frame.type === 'speech_started') {
    call.player?.flush()
    call.lastAudio = 0
  } else if (frame.type === 'in_text' && frame.text) {
    // The user's own words are the only honest start of a "thinking" window: an
    // extended-thinking model is silent while it works, and silence alone reads dead.
    call.lastInText = Date.now()
  } else if (frame.type === 'task_started') {
    if (!call.taskAt) call.taskAt = Date.now()
    if (!call.pending.includes(frame.id)) call.pending = [...call.pending, frame.id]
    publish()
  } else if (frame.type === 'task_done') {
    call.pending = call.pending.filter((id) => id !== frame.id)
    call.waiting = call.waiting.filter((id) => id !== frame.id)
    if (frame.state && frame.state !== 'completed') {
      call.detail = 'Hermes could not finish that task (' + frame.state + ')'
    }
    publish()
  } else if (frame.type === 'task_needs_input') {
    // A run parked on an approval is not "still working" — it is waiting for a human, and
    // the difference is the one thing the user cannot hear while the model is quiet.
    if (!call.waiting.includes(frame.id)) call.waiting = [...call.waiting, frame.id]
    call.detail = frame.question || 'Hermes is asking you something'
    publish()
  } else if (frame.type === 'task_update') {
    if (frame.action === 'stop') {
      call.pending = call.pending.filter((id) => id !== frame.id)
      call.waiting = call.waiting.filter((id) => id !== frame.id)
    } else {
      call.waiting = call.waiting.filter((id) => id !== frame.id)
    }
    publish()
  } else if (frame.type === 'task_failed') {
    call.detail = frame.detail || 'Hermes refused that'
    publish()
  } else if (frame.type === 'lane') {
    call.detail = 'Hermes work is unavailable: ' + (frame.detail || frame.status)
    publish()
  } else if (frame.type === 'go_away') {
    call.detail = 'Gemini is ending this session' +
      (frame.timeLeft ? ' (' + frame.timeLeft + ')' : '') + ' — press Start to go on'
    publish()
  } else if (frame.type === 'control_request') {
    handleControlRequest(frame)
  } else if (frame.type === 'control_confirm') {
    handleControlConfirm(frame)
  } else if (frame.type === 'control_voice') {
    handleControlVoice(frame)
  } else if (frame.type === 'control_done') {
    call.detail = `${frame.action} ${frame.state}${frame.detail ? ': ' + frame.detail : ''}`
    publish()
  } else if (frame.type === 'error') {
    tearDown(String(frame.detail || 'the voice call failed'))
  }
}

/**
 * The user's own answer to a run parked on an approval. This press is the only thing that
 * can approve one: the voice model has no approve verb, because it also hears the room and
 * reads run output, and neither may unlock a command.
 */
function answerApproval (choice) {
  const id = call.waiting[0]
  const ws = call.socket
  if (!id || !ws || ws.readyState !== WebSocket.OPEN) return
  ws.send(JSON.stringify({ type: 'approval', id, choice }))
}

/**
 * The relay URL, minted the way a plugin socket is authenticated on current Hermes.
 *
 * `ctx.socket` cannot carry this call — it is receive-only JSON frames delivered to a
 * callback, and the microphone has to talk back — so the raw socket takes the same door
 * `ctx.socket` uses internally: on a local gateway, main mints a one-use native-http
 * grant for this plugin's namespace (`getPluginWsUrl`) and attaches it as a header to
 * this one dial, and the gateway's plugin-socket gate redeems it before routing. The
 * URL carries only a nonce; no credential ever appears in this file or in a log.
 *
 * `resolveSiblingWsUrl` remains for token-mode remotes, whose gateway URL carries a
 * standing `?token=` the relay's gate accepts. On a local gateway it instead mints a
 * `/api/ws`-scoped interactive ticket and swaps only the path, which the relay rightly
 * refuses — that mismatch is the "refused an unauthorized /relay upgrade" failure.
 * A null mint means "not a local gateway", the same signal `pluginSocket` falls back on.
 */
async function resolveRelayUrl () {
  const mint = window.hermesDesktop?.getPluginWsUrl
  if (typeof mint === 'function') {
    try {
      const url = await Promise.race([
        mint({ path: '/relay', pluginId: 'hermes-gemini-live' }),
        new Promise((_, reject) => window.setTimeout(
          () => reject(new Error('Timed out minting the relay WebSocket URL')), 15000))
      ])
      if (typeof url === 'string' && url) return url
      // null (remote backend) or { refused: 'permission' }: no local dial to make.
    } catch {
      // No bridge, a wedged mint, or a timeout: the sibling resolver is the token path.
    }
  }
  return resolveSiblingWsUrl({}, RELAY_PATH)
}

async function start (rest) {
  if (call.state !== 'idle') return
  call.state = 'connecting'
  call.detail = ''
  call.pending = []
  call.waiting = []
  call.level = 0
  call.speaking = false
  call.lastAudio = 0
  call.lastInText = 0
  call.taskAt = 0
  call.startedAt = Date.now()
  beginMeter()
  publish()
  void loadStatus(rest)
  call.player = call.player || createPlayer()
  let url
  try {
    url = await resolveRelayUrl()
  } catch (error) {
    tearDown(message(error))
    return
  }
  const ws = new WebSocket(url)
  call.socket = ws
  ws.onopen = async () => {
    call.state = 'live'
    publish()
    sendContext()
    try {
      call.stopCapture = await startCapture(appendChunk, call.tuning)
    } catch (error) {
      call.detail = 'microphone unavailable: ' + message(error)
      publish()
    }
  }
  ws.onmessage = receive
  ws.onclose = () => {
    // Only the live socket matters: Stop replaces it before its own close arrives. Keep
    // the frame that caused it (goAway, an error) when the server told us one.
    if (call.socket !== ws) return
    tearDown(call.detail || 'the voice call dropped')
  }
  ws.onerror = () => {
    call.detail = 'the relay socket failed'
    publish()
  }
}

function TalkControl ({ rest }) {
  useCall()
  const confirmation = useControlUi()
  const focusedProfile = useValue(host.state.focusedSessionProfile)
  const focusedStored = useValue(host.state.focusedStoredSessionId)
  const focusedRuntime = useValue(host.state.focusedSessionId)
  const modelNow = useValue(host.state.model)
  useEffect(() => { sendContext() }, [focusedProfile, focusedStored, focusedRuntime, modelNow])
  const status = call.status
  const blocked = !!(status && !status.ok)

  useEffect(() => {
    if (!status) void loadStatus(rest)
  }, [rest, status])

  if (call.state === 'idle') {
    return h('button', {
      type: 'button',
      title: call.detail || (blocked && status ? status.detail : 'Start a Gemini Live call'),
      'aria-label': 'Start Gemini Live call',
      disabled: blocked,
      onClick: () => void start(rest),
      className: 'inline-flex size-7 shrink-0 items-center justify-center rounded-full ' +
        'text-muted-foreground transition-colors hover:bg-muted hover:text-foreground disabled:opacity-50'
    }, h(icons.Mic, { className: icons.iconSize.sm }))
  }

  // A Hermes run takes tens of seconds and an extended-thinking model goes silent while
  // it works, so neither gap may look like a frozen app. Each gets its own label, clock
  // and disc, all built from chrome the app already uses: a spinning Loader2 to mean
  // "not idle", and the meter's own pulse (core's `animate-pulse opacity-45`) to mean
  // "alive, nothing coming out".
  const now = Date.now()
  const pending = call.pending
  const working = pending.length > 0
  // A task parked on an approval is still "working" by the count, but saying so hides the
  // one thing the user can act on — so the ask wins the label.
  const waiting = call.waiting.length > 0
  const thinking = call.state === 'live' && !working && !call.speaking &&
    call.lastInText > 0 && now - call.lastInText < 20000
  const busy = working || thinking || call.state === 'connecting'
  const counted = working ? call.taskAt : (thinking ? call.lastInText : call.startedAt)
  const shownSeconds = working || thinking ? (now - counted) / 1000 : call.elapsed
  const label = call.state === 'connecting' ? 'Connecting'
    : waiting ? (call.waiting.length > 1 ? `Hermes needs you · ${call.waiting.length} tasks`
      : 'Hermes needs you')
      : working ? (pending.length > 1 ? `Hermes is working · ${pending.length} tasks` : 'Hermes is working')
        : thinking ? 'Thinking'
          : call.speaking ? 'Speaking'
            : call.muted ? 'Muted'
              : call.detail || 'Listening'

  return h('div', { 'aria-live': 'polite', role: 'status', className: PILL },
    h('div', { className: DISC },
      busy
        ? h(icons.Loader2, { className: ['animate-spin', icons.iconSize.xs].join(' ') })
        : h(call.muted ? icons.MicOff : (call.speaking ? icons.Volume2 : icons.Mic),
          { className: icons.iconSize.xs })),
    h('div', { className: 'flex min-w-0 flex-1 items-center gap-2' },
      h('span', { className: 'truncate font-medium text-foreground/85' }, label),
      h('span', { 'aria-hidden': 'true', className: 'font-mono text-[0.6875rem] text-muted-foreground/85' },
        formatElapsed(shownSeconds))),
    h(VoiceLevelBars, { active: !thinking, level: call.level }),
    waiting && h('button', {
      type: 'button',
      'aria-label': 'Approve what Hermes is asking, once',
      title: call.detail || 'Approve once',
      onClick: () => answerApproval('approve'),
      className: 'inline-flex h-6 shrink-0 items-center rounded-full px-2 text-[0.6875rem] ' +
        'bg-muted text-foreground transition-colors hover:bg-muted/70'
    }, 'Approve'),
    waiting && h('button', {
      type: 'button',
      'aria-label': 'Deny what Hermes is asking',
      title: call.detail || 'Deny',
      onClick: () => answerApproval('deny'),
      className: 'inline-flex h-6 shrink-0 items-center rounded-full px-2 text-[0.6875rem] ' +
        'text-muted-foreground transition-colors hover:bg-muted hover:text-foreground'
    }, 'Deny'),
    h('button', {
      type: 'button',
      'aria-label': call.muted ? 'Unmute the microphone' : 'Mute the microphone',
      'aria-pressed': call.muted,
      title: call.muted
        ? 'The model still hears nothing; tasks it started keep running'
        : 'Stop hearing the room without hanging up',
      onClick: toggleMute,
      className: 'inline-flex size-6 shrink-0 items-center justify-center rounded-full ' +
        (call.muted ? 'bg-muted text-foreground' : 'text-muted-foreground') +
        ' transition-colors hover:bg-muted hover:text-foreground'
    }, h(call.muted ? icons.MicOff : icons.Mic, { className: icons.iconSize.xs })),
    h('button', {
      type: 'button',
      'aria-label': 'Stop Gemini Live call',
      onClick: () => tearDown(),
      className: 'inline-flex h-6 shrink-0 items-center gap-1 rounded-full px-2 text-[0.6875rem] ' +
        'text-muted-foreground transition-colors hover:bg-muted hover:text-foreground'
    }, h(icons.VolumeX, { className: icons.iconSize.xs }), 'Stop'),
    h(ConfirmationOverlay, { key: confirmation ? confirmation.id : 'none', confirmation }))
}

export default {
  id: 'hermes-gemini-live',
  name: 'Gemini Live',
  defaultEnabled: true,
  register (ctx) {
    ctx.register({
      id: 'talk',
      area: 'composer.actions',
      order: 40,
      render: () => h(TalkControl, { rest: ctx.rest })
    })
  }
}
