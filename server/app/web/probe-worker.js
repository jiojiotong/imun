'use strict';
/* Probe sandbox worker, loaded same-origin from /admin/probe-worker.js so
   the server can give this response its own CSP (script-src 'unsafe-eval'
   for the untrusted LX script, connect-src 'none' and friends to keep the
   worker sealed) without loosening the admin page CSP. A Blob worker would
   inherit the page CSP and eval would be refused. No DOM, no cookies,
   network globals removed below; lx.request goes via the host page to the
   server proxy. */
function lxWorkerMain() {
  // No direct network from the sandbox: everything goes through the
  // host page to the server proxy.
  for (const name of ['fetch', 'XMLHttpRequest', 'WebSocket', 'EventSource',
                      'importScripts', 'Worker', 'SharedWorker']) {
    try { Object.defineProperty(self, name, { value: undefined, writable: false, configurable: false }); }
    catch (e) { try { self[name] = undefined; } catch (e2) {} }
  }
  try { if (self.navigator) Object.defineProperty(self.navigator, 'sendBeacon', { value: undefined }); } catch (e) {}
  self.console = { log() {}, info() {}, warn() {}, error() {}, debug() {} };

  const pending = new Map();
  let requestSeq = 1;
  let handler = null;
  let initedResolve = null;
  let isInited = false;

  const b64Decode = (text) => {
    const bin = atob(String(text).replace(/-/g, '+').replace(/_/g, '/'));
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    return bytes;
  };
  const b64Encode = (bytes) => {
    let bin = '';
    for (const b of bytes) bin += String.fromCharCode(b);
    return btoa(bin);
  };
  const toBytes = (data) => {
    if (typeof data === 'string') return new TextEncoder().encode(data);
    if (Array.isArray(data) || ArrayBuffer.isView(data)) return new Uint8Array(data);
    if (data instanceof ArrayBuffer) return new Uint8Array(data);
    throw new Error('Unsupported data type');
  };
  // Compact MD5 (RFC 1321), enough for lx.utils.crypto.md5.
  const md5 = (input) => {
    const bytes = Array.from(new TextEncoder().encode(String(input)));
    const bitLen = bytes.length * 8;
    bytes.push(0x80);
    while (bytes.length % 64 !== 56) bytes.push(0);
    for (let i = 0; i < 8; i++) bytes.push(Math.floor(bitLen / Math.pow(2, 8 * i)) % 256);
    const S = [7,12,17,22,7,12,17,22,7,12,17,22,7,12,17,22,5,9,14,20,5,9,14,20,5,9,14,20,5,9,14,20,
               4,11,16,23,4,11,16,23,4,11,16,23,4,11,16,23,6,10,15,21,6,10,15,21,6,10,15,21,6,10,15,21];
    const K = [];
    for (let i = 0; i < 64; i++) K.push(Math.floor(Math.abs(Math.sin(i + 1)) * 4294967296));
    let a0 = 0x67452301, b0 = 0xefcdab89, c0 = 0x98badcfe, d0 = 0x10325476;
    const rotl = (x, c) => ((x << c) | (x >>> (32 - c))) >>> 0;
    for (let off = 0; off < bytes.length; off += 64) {
      const M = [];
      for (let i = 0; i < 16; i++) {
        M.push((bytes[off + i * 4] | (bytes[off + i * 4 + 1] << 8) |
                (bytes[off + i * 4 + 2] << 16) | (bytes[off + i * 4 + 3] << 24)) >>> 0);
      }
      let A = a0, B = b0, C = c0, D = d0;
      for (let i = 0; i < 64; i++) {
        let F, g;
        if (i < 16) { F = (B & C) | (~B & D); g = i; }
        else if (i < 32) { F = (D & B) | (~D & C); g = (5 * i + 1) % 16; }
        else if (i < 48) { F = B ^ C ^ D; g = (3 * i + 5) % 16; }
        else { F = C ^ (B | ~D); g = (7 * i) % 16; }
        F = (F + A + K[i] + M[g]) >>> 0;
        A = D; D = C; C = B;
        B = (B + rotl(F, S[i])) >>> 0;
      }
      a0 = (a0 + A) >>> 0; b0 = (b0 + B) >>> 0; c0 = (c0 + C) >>> 0; d0 = (d0 + D) >>> 0;
    }
    return [a0, b0, c0, d0].map((word) =>
      [0, 8, 16, 24].map((shift) => ((word >>> shift) & 0xff).toString(16).padStart(2, '0')).join('')
    ).join('');
  };

  const EVENT_NAMES = { request: 'request', inited: 'inited', updateAlert: 'updateAlert' };
  const PLATFORMS = ['kw', 'kg', 'tx', 'wy', 'mg', 'qs'];
  const lx = {
    EVENT_NAMES,
    version: '2.0.0',
    env: 'mobile',
    currentScriptInfo: {},
    request(url, options, callback) {
      if (typeof options === 'function') { callback = options; options = {}; }
      const opts = options || {};
      const id = String(requestSeq++);
      pending.set(id, callback);
      self.postMessage({
        type: 'request', id, url: String(url),
        method: String(opts.method || 'get').toUpperCase(),
        headers: opts.headers || {},
        body: opts.body === undefined ? null : opts.body,
        form: opts.form || opts.formData || null,
        binary: opts.binary === true,
      });
      return () => { pending.delete(id); };
    },
    on(eventName, fn) {
      if (eventName !== EVENT_NAMES.request) return Promise.reject(new Error('The event is not supported: ' + eventName));
      handler = fn;
      return Promise.resolve();
    },
    send(eventName, data) {
      return new Promise((resolve, reject) => {
        if (eventName === EVENT_NAMES.inited) {
          if (isInited) return reject(new Error('Script is inited'));
          isInited = true;
          const sources = {};
          const declared = (data && data.sources) || {};
          for (const platform of PLATFORMS) {
            const source = declared[platform];
            if (!source || source.type !== 'music') continue;
            sources[platform] = {
              name: typeof source.name === 'string' ? source.name : '',
              actions: Array.isArray(source.actions) ? source.actions.filter((a) => typeof a === 'string') : [],
              qualitys: Array.isArray(source.qualitys) ? source.qualitys.filter((q) => typeof q === 'string') : [],
            };
          }
          if (initedResolve) initedResolve(sources);
          return resolve();
        }
        if (eventName === EVENT_NAMES.updateAlert) return resolve();
        return reject(new Error('The event is not supported: ' + eventName));
      });
    },
    utils: {
      crypto: {
        md5,
        randomBytes(size) {
          const bytes = new Uint8Array(size);
          crypto.getRandomValues(bytes);
          return bytes;
        },
        aesEncrypt() { throw new Error('PROBE_UNSUPPORTED_CRYPTO aesEncrypt'); },
        rsaEncrypt() { throw new Error('PROBE_UNSUPPORTED_CRYPTO rsaEncrypt'); },
      },
      buffer: {
        from(input, encoding) {
          if (typeof input === 'string') {
            if (encoding === 'base64') return b64Decode(input);
            if (encoding === 'hex') return new Uint8Array((input.match(/.{1,2}/g) || []).map((h) => parseInt(h, 16)));
            if (encoding === 'binary' || encoding === 'latin1') {
              return new Uint8Array(Array.from(input, (ch) => ch.charCodeAt(0) & 0xff));
            }
            return new TextEncoder().encode(input);
          }
          return toBytes(input);
        },
        bufToString(buf, format) {
          const bytes = toBytes(buf);
          if (format === 'hex') return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
          if (format === 'base64') return b64Encode(bytes);
          if (format === 'binary' || format === 'latin1') return Array.from(bytes, (b) => String.fromCharCode(b)).join('');
          return new TextDecoder().decode(bytes);
        },
      },
    },
  };
  Object.defineProperty(self, 'lx', { value: lx, writable: false, configurable: false, enumerable: true });

  self.onmessage = (event) => {
    const msg = event.data || {};
    if (msg.type === 'response') {
      const callback = pending.get(msg.id);
      pending.delete(msg.id);
      if (typeof callback !== 'function') return;
      if (msg.error) return callback(new Error(msg.error), null, null);
      const response = msg.response || {};
      let body = response.body;
      if (response.body_base64 != null) body = b64Decode(response.body_base64);
      else if (typeof body === 'string') {
        try { const parsed = JSON.parse(body); if (parsed && typeof parsed === 'object') body = parsed; } catch (e) {}
      }
      response.body = body;
      response.statusCode = response.status;
      callback(null, response, body);
      return;
    }
    if (msg.type === 'load') {
      lx.currentScriptInfo = msg.info || {};
      const inited = new Promise((resolve) => { initedResolve = resolve; });
      try {
        (0, eval)(msg.script);
      } catch (err) {
        self.postMessage({ type: 'load-error', error: String((err && err.message) || err).slice(0, 300) });
        return;
      }
      inited.then((sources) => self.postMessage({ type: 'inited', sources }));
      return;
    }
    if (msg.type === 'call') {
      const fail = (err) => self.postMessage({
        type: 'reply', id: msg.id, ok: false,
        error: String((err && err.message) || err || 'failed').slice(0, 300),
      });
      if (!handler) return fail('The script did not register a request handler');
      try {
        Promise.resolve(handler.call(lx, { source: msg.source, action: msg.action, info: msg.info }))
          .then((result) => {
            if (msg.action === 'musicUrl') {
              if (typeof result !== 'string' || result.length > 4096 || !/^https?:/i.test(result)) {
                throw new Error('Invalid music URL');
              }
              self.postMessage({ type: 'reply', id: msg.id, ok: true, url: result });
              return;
            }
            if (!Array.isArray(result)) throw new Error('Invalid search results');
            self.postMessage({ type: 'reply', id: msg.id, ok: true, results: result });
          }).catch(fail);
      } catch (err) { fail(err); }
    }
  };
}
lxWorkerMain();
