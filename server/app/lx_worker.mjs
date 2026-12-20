// LX Music custom-source worker: one Node process per source script.
//
// The script runs in a vm context. `lx`, the timers and `console` are
// defined *inside* the context by the bootstrap below (same pattern as
// the iOS LXHostPreload), so no host-realm function or object is ever
// reachable from script code: the only bridge is a closure-captured
// host function exchanging JSON strings, deleted from the global before
// the script runs. That closes the usual vm escapes
// (lx.request.constructor, response.constructor, prepareStackTrace);
// the parent additionally spawns this process with an empty env,
// cwd /tmp, a heap cap and, where the Node version supports it, the
// permission model (no fs/child-process access).
//
// All network access goes through lx.request, forwarded to the parent
// (lx_runtime.py) over stdout JSON lines; the parent performs the fetch
// behind the SSRF guard in audio_sources.probe_request and answers on
// stdin. Protocol (one JSON object per line):
//   in : load{script,info} | call{id,source,action,info} | cancel{id}
//        | response{reqId,error,response} | ping{id}
//   out: inited{sources} | error{error} | reply{id,ok,url|results|error}
//        | request{reqId,callId,url,method,timeout,headers,body,form,
//                  formData,binary,bodyBase64?} | cancelRequest{reqId}
//        | pong{id} | updateAlert{log,updateUrl} | scriptError{error}
// A script exception never crashes the process; a script stuck in a
// synchronous loop blocks the event loop, which the parent detects via
// ping and fixes by restarting this process.
import vm from 'node:vm'
import crypto from 'node:crypto'
import readline from 'node:readline'
import { AsyncLocalStorage } from 'node:async_hooks'

// Which call (or 'load') the currently executing script code belongs to,
// so cancel can abandon exactly that call's in-flight lx.requests.
const als = new AsyncLocalStorage()
const dispatchKey = crypto.randomBytes(16).toString('hex')

let sendFailed = false
const send = (obj) => {
  if (sendFailed) return
  try {
    process.stdout.write(JSON.stringify(obj) + '\n')
  } catch {
    sendFailed = true
  }
}
process.stdout.on('error', () => process.exit(0))

const errText = (err) => String((err && err.message) || err || 'failed').slice(0, 300)
// A repeat timer throwing every 10ms used to flood the parent
// reader with a scriptError line per throw, forever; the parent
// ignores them by design, so rate-limit to a trickle.
let scriptErrorWindow = 0
let scriptErrorCount = 0
const reportScriptError = (err) => {
  const now = Date.now()
  if (now - scriptErrorWindow > 60000) {
    scriptErrorWindow = now
    scriptErrorCount = 0
  }
  if (++scriptErrorCount > 10) return
  send({ type: 'scriptError', error: errText(err) })
}
process.on('uncaughtException', reportScriptError)
process.on('unhandledRejection', reportScriptError)

// --- host side of the bridge (JSON strings in, strings out) ----------------
const hostTimers = new Map()
let dispatch = null // context-realm __lx_dispatch__, set at load

const bridge = (action, payload) => {
  switch (action) {
    case 'forward': {
      const msg = JSON.parse(payload)
      if (['inited', 'updateAlert', 'reply', 'cancelRequest'].includes(msg.type)) send(msg)
      return ''
    }
    case 'callId':
      return als.getStore() || ''
    case 'request': {
      const msg = JSON.parse(payload)
      msg.callId = als.getStore() || null
      send(msg)
      return msg.callId || ''
    }
    case 'timer': {
      const { id, delay, repeat } = JSON.parse(payload)
      // Capture the owning call: a timer callback that issues
      // lx.request must attribute it to that call, or cancel
      // cannot abandon it.
      const callId = als.getStore() || null
      const fire = () => {
        if (!repeat) hostTimers.delete(id)
        if (!dispatch) return
        if (callId) als.run(callId, () => dispatch(dispatchKey, 'timer', String(id)))
        else dispatch(dispatchKey, 'timer', String(id))
      }
      const handle = repeat ? setInterval(fire, delay) : setTimeout(fire, delay)
      if (handle.unref) handle.unref()
      hostTimers.set(id, handle)
      return ''
    }
    case 'clearTimer': {
      const handle = hostTimers.get(Number(payload))
      if (handle) { clearTimeout(handle); clearInterval(handle); hostTimers.delete(Number(payload)) }
      return ''
    }
    case 'md5':
      return crypto.createHash('md5').update(payload, 'utf8').digest('hex')
    case 'randomBytes': {
      const n = Math.floor(Number(payload))
      if (!(n >= 0) || n > 1024 * 1024) throw new Error('Invalid size')
      return crypto.randomBytes(n).toString('base64')
    }
    case 'aes': {
      const { data, key, iv, cbc } = JSON.parse(payload)
      const keyBuf = Buffer.from(key, 'base64')
      if (![16, 24, 32].includes(keyBuf.length)) throw new Error('aesEncrypt failed')
      const algorithm = 'aes-' + keyBuf.length * 8 + '-' + (cbc ? 'cbc' : 'ecb')
      const ivBuf = cbc ? (iv ? Buffer.from(iv, 'base64') : Buffer.alloc(16)) : null
      if (cbc && ivBuf.length !== 16) throw new Error('aesEncrypt failed')
      const cipher = crypto.createCipheriv(algorithm, keyBuf, ivBuf)
      cipher.setAutoPadding(cbc) // client parity: CBC pads, ECB does not
      return Buffer.concat([cipher.update(Buffer.from(data, 'base64')), cipher.final()])
        .toString('base64')
    }
    case 'rsa': {
      const { data, key } = JSON.parse(payload)
      const pem = key.includes('BEGIN')
        ? key
        : '-----BEGIN PUBLIC KEY-----\n' + key.replace(/\s+/g, '') + '\n-----END PUBLIC KEY-----'
      const keyObject = crypto.createPublicKey(pem)
      const blockSize = Math.ceil(keyObject.asymmetricKeyDetails.modulusLength / 8)
      const input = Buffer.from(data, 'base64')
      if (input.length > blockSize) throw new Error('rsaEncrypt failed')
      const padded = Buffer.alloc(blockSize) // raw RSA, left-padded like LX
      input.copy(padded, blockSize - input.length)
      return crypto.publicEncrypt(
        { key: keyObject, padding: crypto.constants.RSA_NO_PADDING }, padded)
        .toString('base64')
    }
    default:
      throw new Error('Unknown bridge action')
  }
}

// --- in-context bootstrap: defines lx/timers/console in the script realm ---
// No template literals or ${} in here: this is embedded as a raw string.
const BOOTSTRAP = String.raw`
'use strict'
globalThis.__lx_setup__ = (key, infoJson) => {
  delete globalThis.__lx_setup__
  const bridge = globalThis.__lx_bridge__
  delete globalThis.__lx_bridge__
  // A script-set prepareStackTrace receives host CallSite objects when a
  // host frame is on the stack: lock it off before any script code runs.
  try {
    Object.defineProperty(Error, 'prepareStackTrace',
      { value: undefined, writable: false, configurable: false })
  } catch (e) {}
  const hostCall = (action, payload) => {
    try { return bridge(action, payload) }
    catch (err) { throw new Error(String((err && err.message) || err).slice(0, 300)) }
  }
  const forward = (obj) => hostCall('forward', JSON.stringify(obj))
  const MAX_TEXT = 4 * 1024 * 1024
  const checked = (text) => {
    if (typeof text === 'string' && text.length > MAX_TEXT) throw new Error('Input too long')
    return text
  }
  const utf8Encode = (text) => {
    const bytes = []
    for (let i = 0; i < text.length; i++) {
      let code = text.charCodeAt(i)
      if (code >= 0xd800 && code < 0xdc00 && i + 1 < text.length) {
        const next = text.charCodeAt(i + 1)
        if (next >= 0xdc00 && next < 0xe000) {
          code = 0x10000 + ((code - 0xd800) << 10) + (next - 0xdc00)
          i++
        }
      }
      // Lone surrogates encode as U+FFFD (TextEncoder/Buffer
      // parity); the old path emitted CESU-8 bytes for them,
      // so buffer.from/md5 inputs signed different bytes than
      // every other host for the same string.
      if (code >= 0xd800 && code < 0xe000) code = 0xfffd
      if (code < 0x80) bytes.push(code)
      else if (code < 0x800) bytes.push(0xc0 | (code >> 6), 0x80 | (code & 63))
      else if (code < 0x10000) bytes.push(0xe0 | (code >> 12), 0x80 | ((code >> 6) & 63), 0x80 | (code & 63))
      else bytes.push(0xf0 | (code >> 18), 0x80 | ((code >> 12) & 63), 0x80 | ((code >> 6) & 63), 0x80 | (code & 63))
    }
    return bytes
  }
  const utf8Decode = (bytes) => {
    // Invalid or truncated sequences decode to U+FFFD like
    // TextDecoder: reading past the end used to fold undefined
    // into the code point, and an out-of-range result made
    // String.fromCodePoint throw RangeError at the script.
    let out = ''
    for (let i = 0; i < bytes.length;) {
      const b = bytes[i]
      const cont = (j) => bytes[j] !== undefined && (bytes[j] & 0xc0) === 0x80
      let code = null
      let width = 1
      if (b < 0x80) { code = b; width = 1 }
      else if (b >= 0xc2 && b < 0xe0 && cont(i + 1)) {
        code = ((b & 31) << 6) | (bytes[i + 1] & 63); width = 2
      } else if (b >= 0xe0 && b < 0xf0 && cont(i + 1) && cont(i + 2)) {
        code = ((b & 15) << 12) | ((bytes[i + 1] & 63) << 6) | (bytes[i + 2] & 63)
        width = 3
        if (code < 0x800 || (code >= 0xd800 && code < 0xe000)) code = null
      } else if (b >= 0xf0 && b < 0xf5 && cont(i + 1) && cont(i + 2) && cont(i + 3)) {
        code = ((b & 7) << 18) | ((bytes[i + 1] & 63) << 12) |
               ((bytes[i + 2] & 63) << 6) | (bytes[i + 3] & 63)
        width = 4
        if (code < 0x10000 || code > 0x10ffff) code = null
      }
      out += code === null ? '\ufffd' : String.fromCodePoint(code)
      i += code === null ? 1 : width
    }
    return out
  }
  const B64 = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/'
  const b64Encode = (bytes) => {
    let out = ''
    for (let i = 0; i < bytes.length; i += 3) {
      const n = (bytes[i] << 16) | ((bytes[i + 1] || 0) << 8) | (bytes[i + 2] || 0)
      out += B64[(n >> 18) & 63] + B64[(n >> 12) & 63]
      out += i + 1 < bytes.length ? B64[(n >> 6) & 63] : '='
      out += i + 2 < bytes.length ? B64[n & 63] : '='
    }
    return out
  }
  const b64Decode = (text) => {
    const clean = String(text).replace(/[^A-Za-z0-9+/_-]/g, '').replace(/-/g, '+').replace(/_/g, '/')
    const bytes = []
    let buffer = 0
    let bits = 0
    for (const ch of clean) {
      buffer = (buffer << 6) | B64.indexOf(ch)
      bits += 6
      if (bits >= 8) { bits -= 8; bytes.push((buffer >> bits) & 0xff) }
    }
    return new Uint8Array(bytes)
  }
  const toBytes = (data) => {
    if (typeof data === 'string') return utf8Encode(data)
    // DataView is an ArrayBuffer view but Array.from(view) is
    // [] -- a script signing with a DataView body silently
    // encrypted/sent zero bytes.
    if (data instanceof DataView) {
      return Array.from(new Uint8Array(data.buffer, data.byteOffset, data.byteLength))
    }
    if (Array.isArray(data) || ArrayBuffer.isView(data)) {
      const bytes = Array.from(data)
      for (const byte of bytes) {
        // Out-of-range entries used to index the base64 table
        // negatively and splice the text "undefined" into
        // encoded output instead of failing.
        if (!Number.isInteger(byte) || byte < 0 || byte > 255) {
          throw new Error('Invalid byte value')
        }
      }
      return bytes
    }
    if (data instanceof ArrayBuffer) return Array.from(new Uint8Array(data))
    throw new Error('Unsupported data type: ' + typeof data)
  }

  const timers = new Map()
  let timerSeq = 1
  const armTimer = (callback, delay, repeat, args) => {
    if (typeof callback !== 'function') throw new Error('callback required a function')
    if (timers.size >= 1000) throw new Error('Too many timers')
    const id = timerSeq++
    const ms = Math.min(Math.max(repeat ? 10 : 0, Number(delay) || 0), 600000)
    timers.set(id, { callback, args, repeat })
    try {
      hostCall('timer', JSON.stringify({ id, delay: ms, repeat }))
    } catch (err) {
      timers.delete(id) // a leaked entry held a timer slot forever
      throw err
    }
    return id
  }
  const clearTimer = (id) => {
    const numeric = Number(id) // clearTimeout('3') must clear timer 3
    if (timers.delete(numeric)) hostCall('clearTimer', String(numeric))
  }
  const fireTimer = (id) => {
    const timer = timers.get(id)
    if (!timer) return
    if (!timer.repeat) timers.delete(id)
    timer.callback.apply(null, timer.args)
  }

  const pendingRequests = new Map()
  const cancelledCalls = new Set()
  let requestSeq = 1
  const request = (url, options, callback) => {
    if (typeof options === 'function') { callback = options; options = {} }
    if (typeof callback !== 'function') throw new Error('callback required a function')
    const failSoon = (message) => {
      // Not armTimer: at the 1000-timer cap armTimer throws, so
      // a refusal that should reach the callback instead threw
      // synchronously out of lx.request.
      Promise.resolve().then(() => callback(new Error(message), null, null))
      return () => {}
    }
    if (pendingRequests.size >= 64) return failSoon('Too many pending requests')
    const opts = options || {}
    const headers = {}
    if (opts.headers && typeof opts.headers === 'object') {
      for (const name of Object.keys(opts.headers).slice(0, 32)) {
        const value = opts.headers[name]
        if (typeof value === 'string' || typeof value === 'number') {
          headers[String(name).slice(0, 64)] = String(value).slice(0, 2048)
        }
      }
    }
    // Cap every body shape at 256KB here, before it rides the
    // wire: string/object/form bodies used to be unbounded, so
    // one fat lx.request produced a multi-MB line that killed
    // the worker at the parent's stream limit (and every later
    // resolve paid a respawn). Binary bodies are capped below.
    const MAX_BODY = 256 * 1024
    const bodySize = (value) => {
      if (typeof value === 'string') return value.length
      try {
        const text = JSON.stringify(value)
        return text ? text.length : 0
      } catch (e) { return Infinity }
    }
    if (opts.body !== undefined && opts.body !== null &&
        (typeof opts.body === 'string' ||
         (typeof opts.body === 'object' && !ArrayBuffer.isView(opts.body) &&
          !(opts.body instanceof ArrayBuffer))) &&
        bodySize(opts.body) > MAX_BODY) {
      return failSoon('Request body too large')
    }
    if (opts.form && typeof opts.form === 'object' &&
        bodySize(opts.form) > MAX_BODY) {
      return failSoon('Request body too large')
    }
    if (opts.formData &&
        (typeof opts.formData === 'object' ||
         typeof opts.formData === 'string') &&
        bodySize(opts.formData) > MAX_BODY) {
      return failSoon('Request body too large')
    }
    if (String(url).length > 4096) return failSoon('Request URL too long')
    const message = {
      type: 'request',
      reqId: String(requestSeq++),
      url: String(url),
      method: String(opts.method || 'get').toUpperCase().slice(0, 16),
      timeout: typeof opts.timeout === 'number' && opts.timeout > 0 ? opts.timeout : 0,
      headers,
      body: null,
      form: opts.form && typeof opts.form === 'object' ? opts.form : null,
      formData: opts.formData && (typeof opts.formData === 'object' || typeof opts.formData === 'string') ? opts.formData : null,
      binary: opts.binary === true,
    }
    if ((opts.form !== undefined && opts.form !== null &&
         (typeof opts.form !== 'object' || Array.isArray(opts.form))) ||
        (opts.formData !== undefined && opts.formData !== null &&
         typeof opts.formData !== 'string' &&
         (typeof opts.formData !== 'object' || Array.isArray(opts.formData)))) {
      // Arrays/scalars used to be silently dropped by the
      // parent, so the upstream got a bodyless request.
      return failSoon('Invalid form data')
    }
    const body = opts.body
    if (body !== undefined && body !== null) {
      if (typeof body === 'string' || (typeof body === 'object' && !ArrayBuffer.isView(body) && !(body instanceof ArrayBuffer))) {
        message.body = body
      } else if (typeof body === 'object') {
        let bytes
        try { bytes = toBytes(body) } catch (e) { return failSoon(e.message) }
        if (bytes.length > 256 * 1024) return failSoon('Request body too large')
        message.bodyBase64 = b64Encode(bytes)
      } else {
        // number/boolean bodies threw synchronously from
        // toBytes instead of failing through the callback.
        return failSoon('Unsupported request body type')
      }
    }
    // Refuse a cancelled call's chained request BEFORE sending
    // it: the old order sent the request to the parent first and
    // only then checked, so the parent still fetched it (a real
    // upstream call for a call already abandoned) and the
    // response was dropped here.
    const ownerCallId = hostCall('callId', '')
    if (ownerCallId && cancelledCalls.has(ownerCallId)) {
      return failSoon('cancelled')
    }
    // The host stamps the owning call id (AsyncLocalStorage) and returns
    // it, so cancel can abandon exactly this call's requests.
    const callId = hostCall('request', JSON.stringify(message))
    if (callId && cancelledCalls.has(callId)) return failSoon('cancelled')
    const pending = { callback, callId, timer: null }
    pendingRequests.set(message.reqId, pending)
    // Worker-side request timeout: a request the parent drops
    // (forward-limit error replies are bounded, excess is
    // silently dropped) used to leak its pending slot forever;
    // 64 such leaks wedged every later request on this worker
    // into 'Too many pending requests' while ping stayed fine,
    // so the worker was never restarted. The parent caps the
    // script timeout at 30s per hop; grace covers redirect hops.
    const timeoutMs = message.timeout > 0
      ? Math.min(message.timeout, 30000) + 5000 : 35000
    try {
      pending.timer = armTimer(() => {
        if (pendingRequests.delete(message.reqId)) {
          forward({ type: 'cancelRequest', reqId: message.reqId })
          callback(new Error('request timeout'), null, null)
        }
      }, timeoutMs, false, [])
    } catch (e) { pending.timer = null }
    return () => {
      if (pendingRequests.delete(message.reqId)) {
        if (pending.timer !== null) clearTimer(pending.timer)
        forward({ type: 'cancelRequest', reqId: message.reqId })
      }
    }
  }
  // Two-phase: the host first asks which call owns this
  // response (prepare), then re-dispatches the actual callback
  // inside als.run(callId). Without that, a callback issuing a
  // chained lx.request got callId=null: cancel could not
  // abandon the chained request and it outlived its call.
  const handleResponsePrepare = (data) => {
    const pending = pendingRequests.get(data.reqId)
    return pending ? (pending.callId || '') : null
  }
  const handleResponse = (data) => {
    const pending = pendingRequests.get(data.reqId)
    if (!pending || !pendingRequests.delete(data.reqId)) return
    if (pending.timer !== null && pending.timer !== undefined) {
      clearTimer(pending.timer)
    }
    if (data.error) return pending.callback(new Error(String(data.error).slice(0, 300)), null, null)
    const response = data.response || {}
    if (response.bodyBase64 != null) {
      response.body = b64Decode(response.bodyBase64)
      delete response.bodyBase64
    }
    pending.callback(null, response, response.body)
  }
  const handleCancel = (id) => {
    cancelledCalls.add(id)
    // Evict oldest, never clear whole: clearing forgot every
    // recently cancelled call at once, and a timer callback
    // (up to 10 minutes out) from one of them could then issue
    // a chained request that was no longer refused.
    while (cancelledCalls.size > 4096) {
      cancelledCalls.delete(cancelledCalls.values().next().value)
    }
    for (const entry of Array.from(pendingRequests)) {
      if (entry[1].callId !== id) continue
      pendingRequests.delete(entry[0])
      if (entry[1].timer !== null && entry[1].timer !== undefined) {
        clearTimer(entry[1].timer)
      }
      try { entry[1].callback(new Error('cancelled'), null, null) } catch (e) {}
    }
  }

  const EVENT_NAMES = { request: 'request', inited: 'inited', updateAlert: 'updateAlert' }
  const PLATFORMS = ['kw', 'kg', 'tx', 'wy', 'mg', 'qs']
  let requestHandler = null
  let isInited = false
  let isAlerted = false
  const handleInited = (info) => {
    const sources = {}
    const declared = (info && info.sources) || {}
    for (const platform of PLATFORMS) {
      const source = declared[platform]
      if (!source || source.type !== 'music') continue
      sources[platform] = {
        name: typeof source.name === 'string' ? source.name.slice(0, 200) : '',
        actions: Array.isArray(source.actions) ? source.actions.filter(a => typeof a === 'string').slice(0, 16) : [],
        qualitys: Array.isArray(source.qualitys) ? source.qualitys.filter(q => typeof q === 'string').slice(0, 16) : [],
      }
    }
    forward({ type: 'inited', sources })
  }
  const handleCall = (data) => {
    const id = data.id
    const fail = (err) => {
      if (!cancelledCalls.has(id)) {
        forward({ type: 'reply', id, ok: false, error: String((err && err.message) || err || 'failed').slice(0, 300) })
      }
    }
    if (!requestHandler) return fail('The script did not register a request handler')
    let result
    try {
      result = requestHandler.call(globalThis.lx, { source: data.source, action: data.action, info: data.info })
    } catch (err) { return fail(err) }
    Promise.resolve(result).then((value) => {
      if (cancelledCalls.has(id)) return
      if (data.action === 'musicUrl') {
        // Scripts in the wild answer with a padded string, a
        // protocol-relative address, or an envelope object/array
        // ({url}, {data:{url}}, [url]) instead of the bare string
        // the spec asks for; each used to fail the candidate as
        // 'Invalid music URL' and record a health failure for an
        // address that was right there.
        let url = value
        if (Array.isArray(url)) url = url[0]
        if (url && typeof url === 'object') {
          url = url.url || url.play_url || url.audio_url ||
            (url.data && (typeof url.data === 'string' ? url.data : url.data.url))
        }
        if (typeof url === 'string') {
          url = url.trim()
          if (url.startsWith('//')) url = 'https:' + url
        }
        if (typeof url !== 'string' || url.length > 4096 || !/^https?:\/\//i.test(url)) {
          return fail('Invalid music URL')
        }
        return forward({ type: 'reply', id, ok: true, url })
      }
      if (data.action === 'search' || data.action === 'musicSearch') {
        if (!Array.isArray(value)) return fail('Invalid search results')
        const results = value.slice(0, 100)
        let size = 0
        try { size = JSON.stringify(results).length } catch (e) { return fail('Invalid search results') }
        if (size > 2 * 1024 * 1024) return fail('Search results too large')
        return forward({ type: 'reply', id, ok: true, results })
      }
      return fail('Unsupported action')
    }).catch(fail)
  }

  const utils = {
    crypto: {
      md5(text) {
        if (typeof text !== 'string') throw new Error('param required a string')
        return hostCall('md5', checked(text))
      },
      randomBytes(size) {
        return b64Decode(hostCall('randomBytes', String(size)))
      },
      aesEncrypt(buffer, mode, keyBytes, iv) {
        if (typeof mode !== 'string' ||
            !/^(aes-)?(128|192|256)?-?(cbc|ecb)$/i.test(mode.trim())) {
          throw new Error('aesEncrypt failed')
        }
        // Length-check key/iv from their shape before toBytes
        // copies them: a multi-MB "key" array was copied and
        // base64-encoded whole only for the host to refuse it.
        const shapeLen = (v) => typeof v === 'string' ? v.length
          : Array.isArray(v) || ArrayBuffer.isView(v) ? v.length ?? v.byteLength
          : v instanceof ArrayBuffer ? v.byteLength : -1
        if (![16, 24, 32].includes(shapeLen(keyBytes))) {
          throw new Error('aesEncrypt failed')
        }
        if (/cbc/i.test(mode) && iv != null && shapeLen(iv) !== 16) {
          throw new Error('aesEncrypt failed')
        }
        const data = toBytes(buffer)
        if (data.length > MAX_TEXT) throw new Error('Input too long')
        const result = hostCall('aes', JSON.stringify({
          data: b64Encode(data),
          key: b64Encode(toBytes(keyBytes)),
          iv: iv == null ? '' : b64Encode(toBytes(iv)),
          cbc: String(mode).toLowerCase().includes('cbc'),
        }))
        return b64Decode(result)
      },
      rsaEncrypt(buffer, publicKey) {
        if (typeof publicKey !== 'string' ||
            publicKey.length > 65536) throw new Error('Invalid RSA key')
        const data = toBytes(buffer)
        if (data.length > MAX_TEXT) throw new Error('Input too long')
        const result = hostCall('rsa', JSON.stringify({
          data: b64Encode(data), key: publicKey,
        }))
        return b64Decode(result)
      },
    },
    buffer: {
      from(input, encoding) {
        if (typeof input === 'string') {
          switch (encoding) {
            case 'base64':
            case 'base64url': return b64Decode(input)
            case 'hex': {
              // Node parity: only whole hex pairs decode; an
              // odd trailing nibble or a non-hex pair stops
              // the decode instead of becoming a 0 byte
              // (parseInt('zz') is NaN, Uint8Array made it 0).
              const bytes = []
              for (let i = 0; i + 1 < input.length; i += 2) {
                const pair = input.slice(i, i + 2)
                if (!/^[0-9a-fA-F]{2}$/.test(pair)) break
                bytes.push(parseInt(pair, 16))
              }
              return new Uint8Array(bytes)
            }
            case 'binary':
            case 'latin1': return new Uint8Array(Array.from(input, ch => ch.charCodeAt(0) & 0xff))
            default: return new Uint8Array(utf8Encode(input))
          }
        }
        return new Uint8Array(toBytes(input))
      },
      bufToString(buf, format) {
        const bytes = toBytes(buf)
        switch (format) {
          case 'hex': return bytes.map(b => b.toString(16).padStart(2, '0')).join('')
          case 'base64': return b64Encode(bytes)
          case 'base64url':
            return b64Encode(bytes).replace(/\+/g, '-')
              .replace(/\//g, '_').replace(/=+$/, '')
          case 'binary':
          case 'latin1': return bytes.map(b => String.fromCharCode(b)).join('')
          default: return utf8Decode(bytes)
        }
      },
    },
  }

  const lx = {
    EVENT_NAMES,
    request,
    send(eventName, data) {
      return new Promise((resolve, reject) => {
        switch (eventName) {
          case EVENT_NAMES.inited:
            if (isInited) return reject(new Error('Script is inited'))
            // Validate before consuming the once-flag: a
            // throwing sources getter used to burn the one
            // inited slot, so the retry that would have worked
            // was refused and the worker never became ready.
            try { handleInited(data) } catch (err) { return reject(err) }
            isInited = true
            return resolve()
          case EVENT_NAMES.updateAlert:
            if (isAlerted) return reject(new Error('The update alert can only be called once.'))
            if (!data || typeof data.log !== 'string') return reject(new Error('log is required.'))
            isAlerted = true
            forward({
              type: 'updateAlert',
              log: data.log.slice(0, 1024),
              updateUrl: typeof data.updateUrl === 'string' && /^https?:\/\//i.test(data.updateUrl) ? data.updateUrl.slice(0, 1024) : null,
            })
            return resolve()
          default:
            return reject(new Error('The event is not supported: ' + eventName))
        }
      })
    },
    on(eventName, handler) {
      if (eventName !== EVENT_NAMES.request) {
        return Promise.reject(new Error('The event is not supported: ' + eventName))
      }
      if (typeof handler !== 'function') {
        return Promise.reject(new Error('handler required a function'))
      }
      requestHandler = handler
      return Promise.resolve()
    },
    utils,
    currentScriptInfo: JSON.parse(infoJson),
    version: '2.0.0',
    env: 'mobile',
  }
  const deepFreeze = (value) => {
    if (value == null || (typeof value !== 'object' && typeof value !== 'function') || Object.isFrozen(value)) return
    Object.freeze(value)
    for (const child of Object.values(value)) deepFreeze(child)
  }
  deepFreeze(lx)
  Object.defineProperty(globalThis, 'lx',
    { value: lx, writable: false, configurable: false, enumerable: true })
  const noop = () => {}
  globalThis.console = { log: noop, info: noop, warn: noop, error: noop,
    debug: noop, trace: noop, dir: noop, table: noop, group: noop,
    groupEnd: noop, groupCollapsed: noop, time: noop, timeEnd: noop,
    count: noop, assert: noop, clear: noop }
  // A bare vm context has no TextEncoder/atob/queueMicrotask;
  // scripts using them died at load on the server while the
  // browser probe worker (native globals) passed them.
  globalThis.TextEncoder = class {
    encode(text) { return new Uint8Array(utf8Encode(String(text ?? ''))) }
  }
  globalThis.TextDecoder = class {
    decode(bytes) { return utf8Decode(toBytes(bytes ?? new Uint8Array())) }
  }
  globalThis.btoa = (text) => {
    const bytes = Array.from(String(text), (ch) => {
      const code = ch.charCodeAt(0)
      if (code > 255) throw new Error('Invalid character')
      return code
    })
    return b64Encode(bytes)
  }
  globalThis.atob = (text) => Array.from(b64Decode(String(text)),
    (byte) => String.fromCharCode(byte)).join('')
  globalThis.queueMicrotask = (callback) => {
    if (typeof callback !== 'function') throw new Error('callback required a function')
    Promise.resolve().then(callback)
  }
  globalThis.setTimeout = (cb, delay, ...args) => armTimer(cb, delay, false, args)
  globalThis.clearTimeout = clearTimer
  globalThis.setInterval = (cb, delay, ...args) => armTimer(cb, delay, true, args)
  globalThis.clearInterval = clearTimer

  Object.defineProperty(globalThis, '__lx_dispatch__', {
    enumerable: false, configurable: false, writable: false,
    value: (callerKey, action, payload) => {
      if (callerKey !== key) return
      if (action === 'timer') return fireTimer(Number(payload))
      if (action === 'cancel') return handleCancel(payload)
      const data = JSON.parse(payload)
      if (action === 'responsePrepare') return handleResponsePrepare(data)
      if (action === 'response') return handleResponse(data)
      if (action === 'call') return handleCall(data)
    },
  })
}
`

let loaded = false
const load = ({ script, info }) => {
  if (loaded) return send({ type: 'error', error: 'Script already loaded' })
  loaded = true
  if (typeof script !== 'string' || !script) {
    return send({ type: 'error', error: 'Empty script' })
  }
  // Null-prototype sandbox: globalThis.constructor must not lead anywhere.
  const sandbox = Object.create(null)
  sandbox.__lx_bridge__ = bridge
  const context = vm.createContext(sandbox, {
    name: 'imun-lx-source',
    // Obfuscated sources eval themselves; wasm stays off.
    codeGeneration: { strings: true, wasm: false },
  })
  try {
    vm.runInContext(BOOTSTRAP, context)
    sandbox.__lx_setup__(dispatchKey, JSON.stringify(info || {}))
    delete sandbox.__lx_bridge__
    delete sandbox.__lx_setup__
    dispatch = sandbox.__lx_dispatch__
    // Synchronous init is capped; async init (lx.request then inited) is
    // bounded by the parent's 12s init timeout.
    new vm.Script(script, { filename: 'lx-source.js' })
      .runInContext(context, { timeout: 10000 })
  } catch (err) {
    send({ type: 'error', error: errText(err) })
  }
}

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity })
rl.on('line', (line) => {
  if (!line || line.length > 16 * 1024 * 1024) return
  let msg
  try { msg = JSON.parse(line) } catch { return }
  try {
    switch (msg.type) {
      case 'load': return als.run('load', () => load(msg))
      case 'call': {
        if (!dispatch) {
          return send({ type: 'reply', id: msg.id, ok: false, error: 'Script not loaded' })
        }
        return als.run(msg.id, () => dispatch(dispatchKey, 'call', JSON.stringify(msg)))
      }
      case 'cancel':
        // Cancel callbacks run under the cancelled call id, so
        // a chained request they issue is refused as cancelled
        // instead of escaping with callId=null.
        if (dispatch) als.run(String(msg.id), () => dispatch(dispatchKey, 'cancel', String(msg.id)))
        return
      case 'response': {
        if (!dispatch) return
        const callId = dispatch(dispatchKey, 'responsePrepare', JSON.stringify(msg))
        if (callId === null || callId === undefined) return
        if (callId) als.run(callId, () => dispatch(dispatchKey, 'response', JSON.stringify(msg)))
        else dispatch(dispatchKey, 'response', JSON.stringify(msg))
        return
      }
      case 'ping': return send({ type: 'pong', id: msg.id })
      default: return
    }
  } catch (err) {
    send({ type: 'scriptError', error: errText(err) })
  }
})
rl.on('close', () => process.exit(0))
