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
    case 'url': {
      // Full WHATWG parsing on the host (Node's URL): the
      // in-context subset kept default ports, dot segments
      // and unencoded spaces, and read "http:example.com"
      // with an empty host, so a script signing over
      // url.href signed a different string here than in
      // every real host. Only JSON fields cross back.
      const { url, base } = JSON.parse(payload)
      const parsed = base ? new URL(url, base) : new URL(url)
      return JSON.stringify({
        href: parsed.href, protocol: parsed.protocol,
        username: parsed.username, password: parsed.password,
        host: parsed.host, hostname: parsed.hostname,
        port: parsed.port, pathname: parsed.pathname,
        search: parsed.search, hash: parsed.hash,
        origin: parsed.origin,
      })
    }
    case 'textDecoder': {
      // Canonical label + decode for non-UTF-8 encodings
      // (gbk & friends): the in-context decoder silently
      // reported utf-8 and mojibake-decoded GBK lyric bytes.
      const { label, data, fatal, ignoreBOM } = JSON.parse(payload)
      const decoder = new TextDecoder(label,
        { fatal: !!fatal, ignoreBOM: !!ignoreBOM })
      if (data === null) return decoder.encoding
      return decoder.decode(Buffer.from(data, 'base64'))
    }
    case 'hash': {
      const { algorithm, data } = JSON.parse(payload)
      const name = String(algorithm).toLowerCase().replace('-', '')
      if (!['sha1', 'sha256', 'sha384', 'sha512'].includes(name)) {
        throw new Error('Unsupported hash algorithm')
      }
      return crypto.createHash(name)
        .update(Buffer.from(data, 'base64')).digest('base64')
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
    if (ArrayBuffer.isView(data)) {
      // Wider views sign their underlying bytes, like the
      // probe worker: Array.from(Uint16Array) gave element
      // values (and threw past 255), so the same script
      // signed different bytes in probe and production.
      return Array.from(new Uint8Array(data.buffer, data.byteOffset, data.byteLength))
    }
    if (Array.isArray(data)) {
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
  const armTimer = (callback, delay, repeat, args, internal) => {
    if (typeof callback !== 'function') throw new Error('callback required a function')
    // Internal timers (the request timeout below) bypass the
    // script cap: a script holding 1000 timers made armTimer
    // throw, the catch left pending.timer null, and a request
    // the parent dropped leaked its pending slot forever --
    // the exact wedge the timeout exists to prevent.
    if (!internal && timers.size >= 1000) throw new Error('Too many timers')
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
  const requestImpl = (url, options, callback) => {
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
    // Headers instances / pair arrays used to JSON-degrade
    // to {} here (Object.keys of a Headers is empty), so a
    // script building headers the fetch way sent none.
    // First 32 VALID entries ride: junk entries ahead of a
    // real User-Agent used to consume the whole budget.
    const headerEntries = []
    if (opts.headers instanceof HeadersImpl) {
      for (const pair of opts.headers.entries()) headerEntries.push(pair)
    } else if (Array.isArray(opts.headers)) {
      for (const pair of opts.headers) {
        if (Array.isArray(pair)) headerEntries.push(pair)
      }
    } else if (opts.headers && typeof opts.headers === 'object') {
      for (const name of Object.keys(opts.headers)) {
        headerEntries.push([name, opts.headers[name]])
      }
    }
    for (const [name, value] of headerEntries) {
      if (Object.keys(headers).length >= 32 &&
          !(String(name).slice(0, 64) in headers)) continue
      if (typeof value === 'string' || typeof value === 'number' ||
          typeof value === 'boolean') {
        headers[String(name).slice(0, 64)] = String(value).slice(0, 2048)
      }
    }
    const setDefaultHeader = (name, value) => {
      const exists = Object.keys(headers)
        .some((k) => k.toLowerCase() === name)
      if (!exists && Object.keys(headers).length < 32) {
        headers[name] = value
      }
    }
    // FormData / URLSearchParams in form, formData or body
    // slots convert to the plain shapes the parent forwards;
    // as raw objects they JSON-serialized to {} and the
    // upstream got an empty form.
    const formToObject = (value) => {
      if (value instanceof FormDataImpl ||
          value instanceof URLSearchParamsImpl) {
        const out = {}
        for (const [k, v] of value.entries()) {
          out[String(k)] = v instanceof BlobImpl
            ? utf8Decode(v._bytes()) : String(v)
        }
        return out
      }
      return value
    }
    let formValue = formToObject(opts.form)
    let formDataValue = formToObject(opts.formData)
    let bodyValue = opts.body
    if (bodyValue instanceof URLSearchParamsImpl) {
      bodyValue = bodyValue.toString()
      setDefaultHeader('content-type',
        'application/x-www-form-urlencoded;charset=UTF-8')
    } else if (bodyValue instanceof FormDataImpl) {
      if (formDataValue === undefined || formDataValue === null) {
        formDataValue = formToObject(bodyValue)
      }
      bodyValue = null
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
    if (bodyValue !== undefined && bodyValue !== null &&
        (typeof bodyValue === 'string' ||
         (typeof bodyValue === 'object' && !ArrayBuffer.isView(bodyValue) &&
          !(bodyValue instanceof ArrayBuffer) &&
          !(bodyValue instanceof BlobImpl))) &&
        bodySize(bodyValue) > MAX_BODY) {
      return failSoon('Request body too large')
    }
    if (formValue && typeof formValue === 'object' &&
        bodySize(formValue) > MAX_BODY) {
      return failSoon('Request body too large')
    }
    if (formDataValue &&
        (typeof formDataValue === 'object' ||
         typeof formDataValue === 'string') &&
        bodySize(formDataValue) > MAX_BODY) {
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
      form: formValue && typeof formValue === 'object' ? formValue : null,
      formData: formDataValue && (typeof formDataValue === 'object' || typeof formDataValue === 'string') ? formDataValue : null,
      binary: opts.binary === true,
    }
    if ((formValue !== undefined && formValue !== null &&
         (typeof formValue !== 'object' || Array.isArray(formValue))) ||
        (formDataValue !== undefined && formDataValue !== null &&
         typeof formDataValue !== 'string' &&
         (typeof formDataValue !== 'object' || Array.isArray(formDataValue)))) {
      // Arrays/scalars used to be silently dropped by the
      // parent, so the upstream got a bodyless request.
      return failSoon('Invalid form data')
    }
    const body = bodyValue
    if (body !== undefined && body !== null) {
      if (body instanceof BlobImpl) {
        const bytes = body._bytes()
        if (bytes.length > 256 * 1024) {
          return failSoon('Request body too large')
        }
        if (body.type) setDefaultHeader('content-type', body.type)
        message.headers = headers
        message.bodyBase64 = b64Encode(bytes)
      } else if (typeof body === 'string' || (typeof body === 'object' && !ArrayBuffer.isView(body) && !(body instanceof ArrayBuffer))) {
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
    if (opts.signal && opts.signal.aborted) {
      return failSoon('AbortError')
    }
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
      }, timeoutMs, false, [], true)
    } catch (e) { pending.timer = null }
    const cancelRequest = () => {
      if (pendingRequests.delete(message.reqId)) {
        if (pending.timer !== null) clearTimer(pending.timer)
        forward({ type: 'cancelRequest', reqId: message.reqId })
      }
    }
    if (opts.signal &&
        typeof opts.signal.addEventListener === 'function') {
      opts.signal.addEventListener('abort', () => {
        if (pendingRequests.has(message.reqId)) {
          cancelRequest()
          callback(new Error('AbortError'), null, null)
        }
      })
    }
    return cancelRequest
  }
  const request = (url, options, callback) => {
    if (typeof options === 'function') { callback = options; options = {} }
    if (typeof callback !== 'function') throw new Error('callback required a function')
    try { return requestImpl(url, options, callback) }
    catch (err) {
      // Throwing getters on options/headers/body used to
      // escape synchronously instead of failing through the
      // callback like every other request refusal.
      Promise.resolve().then(() =>
        callback(new Error(String((err && err.message) || err).slice(0, 300)), null, null))
      return () => {}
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
        // byteLength, not element count: a Uint16Array(8)
        // key is 16 bytes of key material (toBytes reads the
        // underlying bytes) but measured 8 and was refused.
        const shapeLen = (v) => typeof v === 'string' ? v.length
          : Array.isArray(v) ? v.length
          : ArrayBuffer.isView(v) ? v.byteLength
          : v instanceof ArrayBuffer ? v.byteLength : -1
        if (![16, 24, 32].includes(shapeLen(keyBytes))) {
          throw new Error('aesEncrypt failed')
        }
        const sizeMatch = /(128|192|256)/.exec(mode)
        if (sizeMatch && shapeLen(keyBytes) !== Number(sizeMatch[1]) / 8) {
          // 'aes-128-ecb' with a 32-byte key silently ran
          // AES-256 (host picks by key length), signing bytes
          // no other LX host would produce for that call.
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
          checked(input)
          switch (String(encoding || '').toLowerCase()) {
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
            case 'latin1':
            case 'ascii': return new Uint8Array(Array.from(input, ch => ch.charCodeAt(0) & 0xff))
            case 'utf16le':
            case 'utf-16le':
            case 'ucs2':
            case 'ucs-2': {
              // Fell through to UTF-8 before: a utf16le key
              // string encrypted different bytes here than in
              // the client host.
              const bytes = new Uint8Array(input.length * 2)
              for (let i = 0; i < input.length; i++) {
                const code = input.charCodeAt(i)
                bytes[i * 2] = code & 0xff
                bytes[i * 2 + 1] = code >> 8
              }
              return bytes
            }
            case 'utf8':
            case 'utf-8':
            case '':
            case 'undefined': return new Uint8Array(utf8Encode(input))
            default: return new Uint8Array(utf8Encode(input))
          }
        }
        return new Uint8Array(toBytes(input))
      },
      bufToString(buf, format) {
        const bytes = toBytes(buf)
        if (bytes.length > MAX_TEXT) throw new Error('Input too long')
        switch (String(format || '').toLowerCase()) {
          case 'hex': return bytes.map(b => b.toString(16).padStart(2, '0')).join('')
          case 'base64': return b64Encode(bytes)
          case 'base64url':
            return b64Encode(bytes).replace(/\+/g, '-')
              .replace(/\//g, '_').replace(/=+$/, '')
          case 'binary':
          case 'latin1': return bytes.map(b => String.fromCharCode(b)).join('')
          case 'ascii':
            // Node masks the high bit decoding ascii; UTF-8
            // decoding turned 0xe9 into U+FFFD.
            return bytes.map(b => String.fromCharCode(b & 0x7f)).join('')
          case 'utf16le':
          case 'utf-16le':
          case 'ucs2':
          case 'ucs-2': {
            let out = ''
            for (let i = 0; i + 1 < bytes.length; i += 2) {
              out += String.fromCharCode(bytes[i] | (bytes[i + 1] << 8))
            }
            return out
          }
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
    count: noop, countReset: noop, assert: noop, clear: noop,
    dirxml: noop, timeLog: noop, profile: noop, profileEnd: noop }
  // A bare vm context has no TextEncoder/atob/queueMicrotask;
  // scripts using them died at load on the server while the
  // browser probe worker (native globals) passed them.
  globalThis.TextEncoder = class {
    get encoding() { return 'utf-8' }
    encode(text) { return new Uint8Array(utf8Encode(checked(String(text ?? '')))) }
    encodeInto(text, destination) {
      if (!ArrayBuffer.isView(destination) ||
          destination instanceof DataView) {
        throw new TypeError('destination must be a Uint8Array')
      }
      const source = String(text ?? '')
      const bytes = utf8Encode(checked(source))
      const written = Math.min(bytes.length, destination.byteLength)
      // Never split a multi-byte sequence at the boundary:
      // back off to the last whole code point that fits.
      let fit = written
      if (fit < bytes.length) {
        while (fit > 0 && (bytes[fit] & 0xc0) === 0x80) fit--
      }
      const view = new Uint8Array(destination.buffer,
        destination.byteOffset, destination.byteLength)
      view.set(bytes.slice(0, fit))
      const read = utf8Decode(bytes.slice(0, fit)).length
      return { read, written: fit }
    }
  }
  globalThis.TextDecoder = class {
    constructor(label, options) {
      this.fatal = !!(options && options.fatal)
      this.ignoreBOM = !!(options && options.ignoreBOM)
      this._pending = []
      this._started = false
      this._hostPending = []
      this._hostEmitted = 0
      const name = label === undefined ? 'utf-8' : String(label)
      // Canonicalize through the host: an unknown label
      // throws RangeError there, and 'gbk' reports 'gbk'
      // instead of silently claiming utf-8 while decoding
      // GBK lyric bytes as mojibake.
      this.encoding = hostCall('textDecoder', JSON.stringify({
        label: name, data: null, fatal: this.fatal,
        ignoreBOM: this.ignoreBOM,
      }))
    }
    decode(bytes, options) {
      const stream = !!(options && options.stream)
      let raw
      if (bytes === undefined) raw = []
      else if (ArrayBuffer.isView(bytes) ||
               bytes instanceof ArrayBuffer) raw = toBytes(bytes)
      else throw new TypeError(
        'The provided value is not of type ArrayBuffer or ArrayBufferView')
      if (raw.length > MAX_TEXT) throw new Error('Input too long')
      if (this.encoding !== 'utf-8') {
        // Host decodes; stream chunks accumulate and only
        // the newly-stable prefix is emitted.
        this._hostPending = this._hostPending.concat(raw)
        if (this._hostPending.length > MAX_TEXT) {
          throw new Error('Input too long')
        }
        const all = hostCall('textDecoder', JSON.stringify({
          label: this.encoding,
          data: b64Encode(this._hostPending),
          fatal: this.fatal, ignoreBOM: this.ignoreBOM,
        }))
        let stable = all.length
        if (stream && stable > 0 &&
            all.charCodeAt(stable - 1) === 0xfffd) stable--
        const out = all.slice(this._hostEmitted, stable)
        this._hostEmitted = stable
        if (!stream) { this._hostPending = []; this._hostEmitted = 0 }
        return out
      }
      let data = this._pending.concat(raw)
      this._pending = []
      if (stream && data.length) {
        // Hold back a trailing incomplete sequence (or a
        // split BOM) for the next chunk instead of emitting
        // U+FFFD for bytes that are merely unfinished.
        let hold = 0
        if (!this._started && data.length < 3 &&
            [0xef, 0xbb, 0xbf].slice(0, data.length)
              .every((b, i) => data[i] === b)) {
          hold = data.length
        } else {
          for (let back = 1; back <= 3 && back <= data.length; back++) {
            const lead = data[data.length - back]
            const width = lead >= 0xc2 && lead < 0xe0 ? 2
              : lead >= 0xe0 && lead < 0xf0 ? 3
              : lead >= 0xf0 && lead < 0xf5 ? 4 : 0
            if (width > back) {
              const tail = data.slice(data.length - back + 1)
              if (tail.every((b) => (b & 0xc0) === 0x80)) {
                hold = back
              }
              break
            }
            if ((lead & 0xc0) !== 0x80) break
          }
        }
        if (hold) {
          this._pending = data.slice(data.length - hold)
          data = data.slice(0, data.length - hold)
        }
      }
      let body = data
      if (!this._started && data.length) {
        this._started = true
        // A UTF-8 BOM is stripped unless ignoreBOM; it used
        // to ride into the text as U+FEFF and break JSON
        // parsing of BOM'd upstream payloads.
        if (!this.ignoreBOM && body[0] === 0xef &&
            body[1] === 0xbb && body[2] === 0xbf) {
          body = body.slice(3)
        }
      }
      if (!stream) { this._started = false; this._pending = [] }
      const text = utf8Decode(body)
      // fatal:true was ignored: invalid bytes decoded to
      // U+FFFD where every other host throws, so a script
      // validating a payload by fatal decode accepted it here.
      if (this.fatal && utf8Encode(text).length !== body.length) {
        throw new TypeError('The encoded data was not valid')
      }
      return text
    }
  }
  globalThis.btoa = (text) => {
    const bytes = Array.from(checked(String(text)), (ch) => {
      const code = ch.charCodeAt(0)
      if (code > 255) throw new Error('Invalid character')
      return code
    })
    return b64Encode(bytes)
  }
  globalThis.atob = (text) => {
    let clean = checked(String(text)).replace(/[\t\n\f\r ]/g, '')
    // WHATWG forgiving-base64: padding is only stripped when
    // the length is a multiple of 4, so 'YQ=' (one pad, short
    // length) throws instead of decoding to 'a', while the
    // unpadded 'YQ' and padded 'YQ==' both decode.
    if (clean.length % 4 === 0) {
      if (clean.endsWith('==')) clean = clean.slice(0, -2)
      else if (clean.endsWith('=')) clean = clean.slice(0, -1)
    }
    if (clean.length % 4 === 1 ||
        !/^[A-Za-z0-9+/]*$/.test(clean)) {
      throw new Error('Invalid character')
    }
    return Array.from(b64Decode(clean),
      (byte) => String.fromCharCode(byte)).join('')
  }
  globalThis.queueMicrotask = (callback) => {
    if (typeof callback !== 'function') throw new Error('callback required a function')
    Promise.resolve().then(callback)
  }
  // A bare vm context has no URL either: scripts parsing the
  // address they just built (new URL(url).searchParams...)
  // died at load on the server while the browser probe
  // worker (native URL) passed them. Minimal WHATWG-shaped
  // subset covering what LX sources actually read.
  const formEncode = (text) => {
    // application/x-www-form-urlencoded serializer: space is
    // '+', and !'()~ percent-encode while * stays literal.
    // encodeURIComponent got all of those backwards, so a
    // signature over searchParams.toString() diverged.
    let out = ''
    for (const byte of utf8Encode(String(text))) {
      const ch = String.fromCharCode(byte)
      if (/[A-Za-z0-9*\-._]/.test(ch)) out += ch
      else if (byte === 0x20) out += '+'
      else out += '%' + byte.toString(16).toUpperCase().padStart(2, '0')
    }
    return out
  }
  const formDecode = (text) => {
    const bytes = []
    const raw = String(text).replace(/\+/g, ' ')
    for (let i = 0; i < raw.length; i++) {
      if (raw[i] === '%' && /^[0-9a-fA-F]{2}$/.test(raw.slice(i + 1, i + 3))) {
        bytes.push(parseInt(raw.slice(i + 1, i + 3), 16)); i += 2
      } else {
        for (const b of utf8Encode(raw[i])) bytes.push(b)
      }
    }
    return utf8Decode(bytes)
  }
  const parseQuery = (search) => {
    const pairs = []
    const text = search.startsWith('?') ? search.slice(1) : search
    if (text) for (const part of text.split('&')) {
      if (!part) continue
      const eq = part.indexOf('=')
      pairs.push(eq < 0 ? [formDecode(part), '']
        : [formDecode(part.slice(0, eq)), formDecode(part.slice(eq + 1))])
    }
    return pairs
  }
  class URLSearchParamsImpl {
    constructor(init) {
      this._pairs = []
      this._onChange = null
      if (init === undefined || init === null) return
      if (typeof init === 'string') { this._pairs = parseQuery(init); return }
      if (init instanceof URLSearchParamsImpl) {
        this._pairs = init._pairs.map((pair) => pair.slice()); return
      }
      if (typeof init === 'object' &&
          typeof init[Symbol.iterator] === 'function') {
        for (const pair of init) {
          const items = Array.from(pair)
          // [['a']] used to become a=undefined; a pair that
          // is not exactly two items is a TypeError in hosts.
          if (items.length !== 2) {
            throw new TypeError('URLSearchParams pair must have 2 items')
          }
          this._pairs.push([String(items[0]), String(items[1])])
        }
        return
      }
      if (typeof init === 'object') {
        for (const key of Object.keys(init)) {
          this._pairs.push([key, String(init[key])])
        }
        return
      }
      throw new TypeError('Invalid URLSearchParams init')
    }
    _changed() { if (this._onChange) this._onChange() }
    get size() { return this._pairs.length }
    get(name) { const hit = this._pairs.find(([k]) => k === String(name)); return hit ? hit[1] : null }
    getAll(name) { return this._pairs.filter(([k]) => k === String(name)).map(([, v]) => v) }
    has(name, value) {
      return this._pairs.some(([k, v]) => k === String(name) &&
        (value === undefined || v === String(value)))
    }
    set(name, value) {
      // Replaces in place at the first occurrence; deleting
      // and re-appending moved the key to the end and broke
      // order-sensitive signatures.
      const key = String(name)
      let placed = false
      this._pairs = this._pairs.filter(([k]) => {
        if (k !== key) return true
        if (placed) return false
        placed = true; return true
      })
      if (placed) {
        const at = this._pairs.findIndex(([k]) => k === key)
        this._pairs[at] = [key, String(value)]
      } else this._pairs.push([key, String(value)])
      this._changed()
    }
    append(name, value) {
      this._pairs.push([String(name), String(value)]); this._changed()
    }
    delete(name, value) {
      this._pairs = this._pairs.filter(([k, v]) =>
        !(k === String(name) &&
          (value === undefined || v === String(value))))
      this._changed()
    }
    sort() {
      this._pairs = this._pairs
        .map((pair, i) => [pair, i])
        .sort((a, b) => a[0][0] < b[0][0] ? -1
          : a[0][0] > b[0][0] ? 1 : a[1] - b[1])
        .map(([pair]) => pair)
      this._changed()
    }
    forEach(callback, thisArg) {
      for (const [k, v] of this._pairs.slice()) {
        callback.call(thisArg, v, k, this)
      }
    }
    keys() { return this._pairs.map(([k]) => k)[Symbol.iterator]() }
    values() { return this._pairs.map(([, v]) => v)[Symbol.iterator]() }
    entries() {
      return this._pairs.map((pair) => pair.slice())[Symbol.iterator]()
    }
    toString() {
      return this._pairs.map(([k, v]) =>
        formEncode(k) + '=' + formEncode(v)).join('&')
    }
    [Symbol.iterator]() { return this.entries() }
  }
  // Parsing delegates to the host's WHATWG URL (bridge
  // 'url'): the in-context subset kept default ports, dot
  // segments and literal spaces, read 'http:example.com'
  // with an empty host, and setters like hash= dropped the
  // '#'. Only JSON fields cross the bridge.
  const parseUrl = (url, base) => JSON.parse(hostCall('url',
    JSON.stringify({ url: String(url),
      base: base === undefined ? null : String(base) })))
  class URLImpl {
    constructor(url, base) {
      let fields
      try {
        fields = parseUrl(url, base === undefined ? undefined
          : (base instanceof URLImpl ? base.href : base))
      } catch (e) { throw new TypeError('Invalid URL') }
      this._apply(fields)
    }
    _apply(fields) {
      this._fields = fields
      const params = new URLSearchParamsImpl(fields.search)
      params._onChange = () => { this._searchDirty = true }
      this._searchParams = params
      this._searchDirty = false
    }
    get searchParams() { return this._searchParams }
    get protocol() { return this._fields.protocol }
    get username() { return this._fields.username }
    get password() { return this._fields.password }
    get host() { return this._fields.host }
    get hostname() { return this._fields.hostname }
    get port() { return this._fields.port }
    get pathname() { return this._fields.pathname }
    get origin() { return this._fields.origin }
    get search() {
      if (this._searchDirty) {
        const q = this._searchParams.toString()
        return q ? '?' + q : ''
      }
      return this._fields.search
    }
    get hash() { return this._fields.hash }
    get href() {
      if (!this._searchDirty) return this._fields.href
      const f = this._fields
      const auth = f.username
        ? f.username + (f.password ? ':' + f.password : '') + '@' : ''
      const authority = f.host || auth ? '//' + auth + f.host : ''
      return f.protocol + authority + f.pathname + this.search + f.hash
    }
    _set(part, value) {
      // Rebuild a candidate and re-canonicalize on the host;
      // an invalid assignment is ignored, like native setters.
      const f = this._fields
      const auth = f.username
        ? f.username + (f.password ? ':' + f.password : '') + '@' : ''
      const parts = {
        protocol: f.protocol,
        authority: f.host || auth ? '//' + auth + f.host : '',
        pathname: f.pathname, search: this.search, hash: f.hash,
        username: f.username, password: f.password,
        host: f.host, hostname: f.hostname, port: f.port,
      }
      parts[part] = String(value)
      if (part === 'username' || part === 'password') {
        const a = parts.username
          ? parts.username + (parts.password ? ':' + parts.password : '') + '@' : ''
        parts.authority = '//' + a + f.host
      }
      if (part === 'host') parts.authority = '//' + auth + parts.host
      if (part === 'hostname' || part === 'port') {
        const hp = parts.hostname +
          (parts.port ? ':' + parts.port : '')
        parts.authority = '//' + auth + hp
      }
      if (part === 'search' && parts.search &&
          !parts.search.startsWith('?')) parts.search = '?' + parts.search
      if (part === 'hash' && parts.hash &&
          !parts.hash.startsWith('#')) parts.hash = '#' + parts.hash
      if (part === 'protocol' && !parts.protocol.endsWith(':')) {
        parts.protocol += ':'
      }
      const candidate = parts.protocol + parts.authority +
        parts.pathname + parts.search + parts.hash
      try { this._apply(parseUrl(candidate)) } catch (e) { /* ignored */ }
    }
    set href(value) {
      let fields
      try { fields = parseUrl(value) }
      catch (e) { throw new TypeError('Invalid URL') }
      this._apply(fields)
    }
    set protocol(v) { this._set('protocol', v) }
    set username(v) { this._set('username', v) }
    set password(v) { this._set('password', v) }
    set host(v) { this._set('host', v) }
    set hostname(v) { this._set('hostname', v) }
    set port(v) { this._set('port', v) }
    set pathname(v) { this._set('pathname', v) }
    set search(v) { this._set('search', v) }
    set hash(v) { this._set('hash', v) }
    toString() { return this.href }
    toJSON() { return this.href }
    static canParse(url, base) {
      try { new URLImpl(url, base); return true }
      catch (e) { return false }
    }
  }
  globalThis.URL = URLImpl
  globalThis.URLSearchParams = URLSearchParamsImpl

  // Browser-shaped globals the probe worker has natively:
  // a script touching self/performance/Headers at load
  // passed probe and died on the server. Minimal subsets,
  // no window/global (scripts sniff those to pick a host).
  globalThis.self = globalThis
  const perfStart = Date.now()
  globalThis.performance = {
    timeOrigin: perfStart,
    now: () => Date.now() - perfStart,
  }
  globalThis.navigator = {
    userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) ' +
      'AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148',
    language: 'zh-CN', languages: ['zh-CN', 'en'],
    platform: 'iPhone', onLine: true,
  }
  class HeadersImpl {
    constructor(init) {
      this._map = new Map()
      if (init instanceof HeadersImpl) {
        for (const [k, v] of init.entries()) this.append(k, v)
      } else if (Array.isArray(init)) {
        for (const pair of init) this.append(pair[0], pair[1])
      } else if (init && typeof init === 'object') {
        for (const key of Object.keys(init)) this.append(key, init[key])
      }
    }
    _key(name) { return String(name).toLowerCase() }
    append(name, value) {
      const key = this._key(name)
      const prev = this._map.get(key)
      this._map.set(key, prev === undefined
        ? String(value) : prev + ', ' + String(value))
    }
    set(name, value) { this._map.set(this._key(name), String(value)) }
    get(name) {
      const value = this._map.get(this._key(name))
      return value === undefined ? null : value
    }
    has(name) { return this._map.has(this._key(name)) }
    delete(name) { this._map.delete(this._key(name)) }
    forEach(callback, thisArg) {
      for (const [k, v] of this._map) callback.call(thisArg, v, k, this)
    }
    keys() { return Array.from(this._map.keys())[Symbol.iterator]() }
    values() { return Array.from(this._map.values())[Symbol.iterator]() }
    entries() {
      return Array.from(this._map.entries())[Symbol.iterator]()
    }
    [Symbol.iterator]() { return this.entries() }
  }
  globalThis.Headers = HeadersImpl
  class BlobImpl {
    constructor(parts, options) {
      this._parts = parts === undefined ? [] : Array.from(parts)
      this.type = options && options.type
        ? String(options.type).toLowerCase() : ''
      this.size = this._bytes().length
    }
    _bytes() {
      const chunks = []
      for (const part of this._parts) {
        if (part instanceof BlobImpl) chunks.push(part._bytes())
        else if (typeof part === 'string') chunks.push(utf8Encode(part))
        else chunks.push(toBytes(part))
      }
      return chunks.flat()
    }
    async text() { return utf8Decode(this._bytes()) }
    async arrayBuffer() {
      return new Uint8Array(this._bytes()).buffer
    }
    slice(start, end, type) {
      const bytes = this._bytes()
      const from = start === undefined ? 0
        : start < 0 ? Math.max(0, bytes.length + start)
        : Math.min(bytes.length, start)
      const to = end === undefined ? bytes.length
        : end < 0 ? Math.max(0, bytes.length + end)
        : Math.min(bytes.length, end)
      return new BlobImpl(
        [new Uint8Array(bytes.slice(from, Math.max(from, to)))],
        { type: type || '' })
    }
  }
  globalThis.Blob = BlobImpl
  class FormDataImpl {
    constructor() { this._pairs = [] }
    append(name, value) {
      this._pairs.push([String(name),
        value instanceof BlobImpl ? value : String(value)])
    }
    set(name, value) {
      const key = String(name)
      let placed = false
      this._pairs = this._pairs.filter(([k]) => {
        if (k !== key) return true
        if (placed) return false
        placed = true; return true
      })
      const entry = [key,
        value instanceof BlobImpl ? value : String(value)]
      if (placed) {
        this._pairs[this._pairs.findIndex(([k]) => k === key)] = entry
      } else this._pairs.push(entry)
    }
    get(name) {
      const hit = this._pairs.find(([k]) => k === String(name))
      return hit ? hit[1] : null
    }
    getAll(name) {
      return this._pairs.filter(([k]) => k === String(name))
        .map(([, v]) => v)
    }
    has(name) { return this._pairs.some(([k]) => k === String(name)) }
    delete(name) {
      this._pairs = this._pairs.filter(([k]) => k !== String(name))
    }
    forEach(callback, thisArg) {
      for (const [k, v] of this._pairs.slice()) {
        callback.call(thisArg, v, k, this)
      }
    }
    keys() { return this._pairs.map(([k]) => k)[Symbol.iterator]() }
    values() { return this._pairs.map(([, v]) => v)[Symbol.iterator]() }
    entries() {
      return this._pairs.map((pair) => pair.slice())[Symbol.iterator]()
    }
    [Symbol.iterator]() { return this.entries() }
  }
  globalThis.FormData = FormDataImpl
  class AbortSignalImpl {
    constructor() {
      this.aborted = false
      this.reason = undefined
      this.onabort = null
      this._listeners = []
    }
    addEventListener(type, listener) {
      if (type === 'abort' && typeof listener === 'function') {
        this._listeners.push(listener)
      }
    }
    removeEventListener(type, listener) {
      this._listeners = this._listeners.filter((fn) => fn !== listener)
    }
    throwIfAborted() { if (this.aborted) throw this.reason }
    _fire() {
      const event = { type: 'abort', target: this }
      if (typeof this.onabort === 'function') {
        try { this.onabort(event) } catch (e) {}
      }
      for (const fn of this._listeners.slice()) {
        try { fn(event) } catch (e) {}
      }
    }
    static abort(reason) {
      const signal = new AbortSignalImpl()
      signal.aborted = true
      signal.reason = reason === undefined
        ? new Error('AbortError') : reason
      return signal
    }
    static timeout(ms) {
      const controller = new AbortControllerImpl()
      armTimer(() => controller.abort(new Error('TimeoutError')),
        Number(ms) || 0, false, [])
      return controller.signal
    }
  }
  class AbortControllerImpl {
    constructor() { this.signal = new AbortSignalImpl() }
    abort(reason) {
      if (this.signal.aborted) return
      this.signal.aborted = true
      this.signal.reason = reason === undefined
        ? new Error('AbortError') : reason
      this.signal._fire()
    }
  }
  globalThis.AbortSignal = AbortSignalImpl
  globalThis.AbortController = AbortControllerImpl
  globalThis.structuredClone = (value) => {
    const seen = new WeakMap()
    const clone = (item) => {
      if (item === null || typeof item !== 'object') {
        if (typeof item === 'function' || typeof item === 'symbol') {
          throw new Error('could not be cloned')
        }
        return item
      }
      if (seen.has(item)) return seen.get(item)
      if (item instanceof Date) return new Date(item.getTime())
      if (item instanceof RegExp) return new RegExp(item.source, item.flags)
      if (item instanceof ArrayBuffer) return item.slice(0)
      if (ArrayBuffer.isView(item)) {
        if (item instanceof DataView) {
          return new DataView(item.buffer.slice(
            item.byteOffset, item.byteOffset + item.byteLength))
        }
        return new item.constructor(item)
      }
      if (item instanceof Map) {
        const out = new Map(); seen.set(item, out)
        for (const [k, v] of item) out.set(clone(k), clone(v))
        return out
      }
      if (item instanceof Set) {
        const out = new Set(); seen.set(item, out)
        for (const v of item) out.add(clone(v))
        return out
      }
      if (item instanceof Error) {
        const out = new Error(item.message); seen.set(item, out)
        return out
      }
      const out = Array.isArray(item) ? [] : {}
      seen.set(item, out)
      for (const key of Object.keys(item)) out[key] = clone(item[key])
      return out
    }
    return clone(value)
  }
  globalThis.crypto = {
    getRandomValues(array) {
      if (!ArrayBuffer.isView(array) || array instanceof DataView) {
        throw new TypeError('expected an integer typed array')
      }
      if (array.byteLength > 65536) {
        throw new Error('QuotaExceededError')
      }
      const bytes = b64Decode(hostCall('randomBytes',
        String(array.byteLength)))
      new Uint8Array(array.buffer, array.byteOffset,
        array.byteLength).set(bytes)
      return array
    },
    randomUUID() {
      const bytes = Array.from(b64Decode(hostCall('randomBytes', '16')))
      bytes[6] = (bytes[6] & 0x0f) | 0x40
      bytes[8] = (bytes[8] & 0x3f) | 0x80
      const hex = bytes.map((b) =>
        b.toString(16).padStart(2, '0')).join('')
      return hex.slice(0, 8) + '-' + hex.slice(8, 12) + '-' +
        hex.slice(12, 16) + '-' + hex.slice(16, 20) + '-' +
        hex.slice(20)
    },
    subtle: {
      async digest(algorithm, data) {
        const name = typeof algorithm === 'string'
          ? algorithm : algorithm && algorithm.name
        const bytes = toBytes(data)
        // Same cap as aes/rsa/buffer: an uncapped digest
        // base64-copied the whole input through the bridge
        // JSON, so one fat call OOM-killed the worker (and
        // crash-looped it on every later resolve).
        if (bytes.length > MAX_TEXT) throw new Error('Input too long')
        const result = hostCall('hash', JSON.stringify({
          algorithm: String(name || ''),
          data: b64Encode(bytes),
        }))
        return new Uint8Array(b64Decode(result)).buffer
      },
    },
  }
  globalThis.setImmediate = (cb, ...args) => armTimer(cb, 0, false, args)
  globalThis.clearImmediate = clearTimer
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
