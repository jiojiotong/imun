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
  self.console = { log() {}, info() {}, warn() {}, error() {}, debug() {},
    group() {}, groupEnd() {}, groupCollapsed() {}, table() {}, dir() {},
    time() {}, timeEnd() {}, trace() {}, assert() {}, count() {} };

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
    // DataView / wider typed arrays: new Uint8Array(view)
    // copies element VALUES (DataView has none, so it sent
    // zero bytes; Uint16Array values truncated mod 256)
    // instead of the underlying bytes the server worker sends.
    if (data instanceof DataView) {
      return new Uint8Array(data.buffer, data.byteOffset, data.byteLength).slice();
    }
    if (ArrayBuffer.isView(data)) {
      return new Uint8Array(data.buffer, data.byteOffset, data.byteLength).slice();
    }
    if (Array.isArray(data)) {
      for (const byte of data) {
        if (!Number.isInteger(byte) || byte < 0 || byte > 255) {
          throw new Error('Invalid byte value');
        }
      }
      return new Uint8Array(data);
    }
    if (data instanceof ArrayBuffer) return new Uint8Array(data);
    throw new Error('Unsupported data type');
  };
  // Compact MD5 (RFC 1321), enough for lx.utils.crypto.md5.
  const md5 = (input) => {
    if (typeof input !== 'string') throw new Error('param required a string');
    if (input.length > 4 * 1024 * 1024) throw new Error('Input too long');
    const bytes = Array.from(new TextEncoder().encode(input));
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


  // AES-128 encrypt (client parity: CBC uses PKCS#7 padding, ECB none) and
  // raw RSA encrypt (left zero-padded to the block size, like the client),
  // in plain JS so scripts that sign requests (e.g. wy weapi) probe for
  // real instead of being waved through as uncheckable.
  const aesSbox = (() => {
    const p = new Uint8Array(256), q = new Uint8Array(256), sbox = new Uint8Array(256);
    let x = 1, y = 1;
    do {
      x = x ^ ((x << 1) & 0xff) ^ (x & 0x80 ? 0x1b : 0);
      y ^= (y << 1) & 0xff; y ^= (y << 2) & 0xff; y ^= (y << 4) & 0xff;
      y &= 0xff; if (y & 0x80) y ^= 0x09;
      p[x] = y; q[y] = x;
    } while (x !== 1);
    for (let i = 0; i < 256; i++) {
      const v = q[i];
      sbox[i] = (v ^ ((v << 1) | (v >> 7)) ^ ((v << 2) | (v >> 6)) ^
                 ((v << 3) | (v >> 5)) ^ ((v << 4) | (v >> 4)) ^ 0x63) & 0xff;
    }
    return sbox;
  })();
  const aesEncryptBlock = (block, roundKeys) => {
    const state = new Uint8Array(16);
    for (let i = 0; i < 16; i++) state[i] = block[i] ^ roundKeys[i];
    const xtime = (v) => ((v << 1) ^ (v & 0x80 ? 0x1b : 0)) & 0xff;
    for (let round = 1; round <= 10; round++) {
      for (let i = 0; i < 16; i++) state[i] = aesSbox[state[i]];
      const shifted = new Uint8Array(16);
      for (let r = 0; r < 4; r++)
        for (let c = 0; c < 4; c++) shifted[c * 4 + r] = state[((c + r) % 4) * 4 + r];
      state.set(shifted);
      if (round < 10) {
        for (let c = 0; c < 4; c++) {
          const a = state.slice(c * 4, c * 4 + 4);
          state[c * 4] = xtime(a[0]) ^ (xtime(a[1]) ^ a[1]) ^ a[2] ^ a[3];
          state[c * 4 + 1] = a[0] ^ xtime(a[1]) ^ (xtime(a[2]) ^ a[2]) ^ a[3];
          state[c * 4 + 2] = a[0] ^ a[1] ^ xtime(a[2]) ^ (xtime(a[3]) ^ a[3]);
          state[c * 4 + 3] = (xtime(a[0]) ^ a[0]) ^ a[1] ^ a[2] ^ xtime(a[3]);
        }
      }
      for (let i = 0; i < 16; i++) state[i] ^= roundKeys[round * 16 + i];
    }
    return state;
  };
  const aesEncrypt = (buffer, mode, keyBytes, iv) => {
    const key = toBytes(keyBytes);
    if (key.length !== 16) throw new Error('PROBE_UNSUPPORTED_CRYPTO aes key length');
    const roundKeys = new Uint8Array(176);
    roundKeys.set(key);
    let rcon = 1;
    for (let i = 16; i < 176; i += 4) {
      let temp = Array.from(roundKeys.slice(i - 4, i));
      if (i % 16 === 0) {
        temp = [aesSbox[temp[1]] ^ rcon, aesSbox[temp[2]], aesSbox[temp[3]], aesSbox[temp[0]]];
        rcon = ((rcon << 1) ^ (rcon & 0x80 ? 0x1b : 0)) & 0xff;
      }
      for (let j = 0; j < 4; j++) roundKeys[i + j] = roundKeys[i - 16 + j] ^ temp[j];
    }
    if (typeof mode !== 'string' ||
        !/^(aes-)?(128|192|256)?-?(cbc|ecb)$/i.test(mode.trim())) {
      throw new Error('aesEncrypt failed');
    }
    const isCBC = /cbc/i.test(mode);
    let data = Array.from(toBytes(buffer));
    if (isCBC) {
      const pad = 16 - (data.length % 16);
      for (let i = 0; i < pad; i++) data.push(pad);
    } else if (data.length % 16 !== 0) {
      throw new Error('aesEncrypt failed');
    }
    const out = new Uint8Array(data.length);
    let previous = isCBC ? toBytes(iv == null ? new Uint8Array(16) : iv) : null;
    if (previous && previous.length !== 16) throw new Error('aesEncrypt failed');
    for (let off = 0; off < data.length; off += 16) {
      const block = data.slice(off, off + 16);
      if (isCBC) for (let i = 0; i < 16; i++) block[i] ^= previous[i];
      const encrypted = aesEncryptBlock(block, roundKeys);
      out.set(encrypted, off);
      previous = encrypted;
    }
    return out;
  };
  const rsaEncrypt = (buffer, publicKey) => {
    if (typeof publicKey !== 'string' || publicKey.length > 65536) {
      throw new Error('Invalid RSA key');
    }
    const der = b64Decode(publicKey.replace(/-----BEGIN PUBLIC KEY-----/g, '')
      .replace(/-----END PUBLIC KEY-----/g, '').replace(/\s+/g, ''));
    // Minimal DER walk: SEQUENCE { SEQUENCE { OID, NULL }, BIT STRING {
    // 0x00, SEQUENCE { INTEGER modulus, INTEGER exponent } } }; a bare
    // PKCS#1 SEQUENCE { INTEGER, INTEGER } is accepted too.
    let pos = 0;
    const readLength = () => {
      let len = der[pos++];
      if (len & 0x80) {
        const count = len & 0x7f; len = 0;
        for (let i = 0; i < count; i++) len = len * 256 + der[pos++];
      }
      return len;
    };
    const readTlv = () => {
      const tag = der[pos++];
      const len = readLength();
      const start = pos; pos += len;
      return { tag, start, len };
    };
    let outer = readTlv();
    if (outer.tag !== 0x30) throw new Error('Invalid RSA key');
    pos = outer.start;
    let first = readTlv();
    if (first.tag === 0x30) { // SPKI: skip algorithm id, enter bit string
      const bitString = readTlv();
      if (bitString.tag !== 0x03) throw new Error('Invalid RSA key');
      pos = bitString.start + 1; // unused-bits byte
      outer = readTlv();
      if (outer.tag !== 0x30) throw new Error('Invalid RSA key');
      pos = outer.start;
      first = readTlv();
    }
    if (first.tag !== 0x02) throw new Error('Invalid RSA key');
    const modulusBytes = der.slice(first.start, first.start + first.len);
    const exponentTlv = readTlv();
    if (exponentTlv.tag !== 0x02) throw new Error('Invalid RSA key');
    const exponentBytes = der.slice(exponentTlv.start, exponentTlv.start + exponentTlv.len);
    const toBigInt = (bytes) => bytes.reduce((acc, b) => (acc << 8n) | BigInt(b), 0n);
    // A forged oversized modulus/exponent turned the BigInt
    // modexp into a worker-freezing computation; real LX keys
    // are 1024-4096 bit with a small exponent.
    if (modulusBytes.length > 1024 || exponentBytes.length > 8) {
      throw new Error('Invalid RSA key');
    }
    const modulus = toBigInt(modulusBytes);
    const exponent = toBigInt(exponentBytes);
    const blockSize = modulusBytes.length - (modulusBytes[0] === 0 ? 1 : 0);
    const input = toBytes(buffer);
    if (input.length > blockSize) throw new Error('rsaEncrypt failed');
    const padded = new Uint8Array(blockSize);
    padded.set(input, blockSize - input.length);
    let result = 1n, base = toBigInt(padded) % modulus, exp = exponent;
    while (exp > 0n) {
      if (exp & 1n) result = (result * base) % modulus;
      base = (base * base) % modulus;
      exp >>= 1n;
    }
    const out = new Uint8Array(blockSize);
    for (let i = blockSize - 1; i >= 0; i--) { out[i] = Number(result & 0xffn); result >>= 8n; }
    return out;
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
      if (typeof callback !== 'function') throw new Error('callback required a function');
      const opts = options || {};
      const failSoon = (message) => {
        setTimeout(() => callback(new Error(message), null, null), 0);
        return () => {};
      };
      // Same pending cap as the server worker: an interval
      // flooding lx.request used to queue unbounded proxy
      // fetches in the admin page for the whole probe budget.
      if (pending.size >= 64) return failSoon('Too many pending requests');
      // Same caps the server worker enforces before the wire:
      // an unbounded body/form/headers object rode postMessage
      // to the host page and into a JSON body the proxy then
      // refused wholesale, instead of failing this request.
      if (String(url).length > 4096) return failSoon('Request URL too long');
      const bodySize = (value) => {
        if (typeof value === 'string') return value.length;
        try {
          const text = JSON.stringify(value);
          return text ? text.length : 0;
        } catch (e) { return Infinity; }
      };
      for (const field of ['body', 'form', 'formData', 'headers']) {
        const value = opts[field];
        if (value !== undefined && value !== null &&
            typeof value !== 'object' && field !== 'body' &&
            field !== 'formData') {
          return failSoon('Invalid request options');
        }
        if (value && typeof value === 'object' &&
            !ArrayBuffer.isView(value) &&
            !(value instanceof ArrayBuffer) &&
            bodySize(value) > 256 * 1024) {
          return failSoon('Request body too large');
        }
        if (typeof value === 'string' && value.length > 256 * 1024) {
          return failSoon('Request body too large');
        }
      }
      if ((opts.form !== undefined && opts.form !== null &&
           (typeof opts.form !== 'object' || Array.isArray(opts.form))) ||
          (opts.formData !== undefined && opts.formData !== null &&
           typeof opts.formData !== 'string' &&
           (typeof opts.formData !== 'object' || Array.isArray(opts.formData))) ||
          (opts.headers !== undefined && opts.headers !== null &&
           (typeof opts.headers !== 'object' || Array.isArray(opts.headers)))) {
        return failSoon('Invalid form data');
      }
      let body = opts.body === undefined ? null : opts.body;
      let bodyBase64 = null;
      if (body !== null && typeof body === 'object' &&
          (ArrayBuffer.isView(body) || body instanceof ArrayBuffer)) {
        // A Uint8Array JSON-serializes to {"0":...} on the way
        // to the proxy; send real bytes as base64 instead.
        const bytes = toBytes(body);
        if (bytes.length > 256 * 1024) return failSoon('Request body too large');
        bodyBase64 = b64Encode(bytes);
        body = null;
      } else if (body !== null && typeof body !== 'string' &&
                 typeof body !== 'object') {
        return failSoon('Unsupported request body type');
      }
      const id = String(requestSeq++);
      pending.set(id, callback);
      self.postMessage({
        type: 'request', id, url: String(url),
        method: String(opts.method || 'get').toUpperCase().slice(0, 16),
        headers: opts.headers || {},
        body, bodyBase64,
        form: opts.form || null,
        formData: opts.formData === undefined ? null : opts.formData,
        binary: opts.binary === true,
        timeout: typeof opts.timeout === 'number' && opts.timeout > 0
          ? Math.min(opts.timeout, 120000) : 0,
      });
      return () => { pending.delete(id); };
    },
    on(eventName, fn) {
      if (eventName !== EVENT_NAMES.request) return Promise.reject(new Error('The event is not supported: ' + eventName));
      if (typeof fn !== 'function') return Promise.reject(new Error('handler required a function'));
      handler = fn;
      return Promise.resolve();
    },
    send(eventName, data) {
      return new Promise((resolve, reject) => {
        if (eventName === EVENT_NAMES.inited) {
          if (isInited) return reject(new Error('Script is inited'));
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
          // Consume the once-flag only after the declaration
          // parsed: a throwing getter burned it and the
          // retry was refused (server-worker parity).
          isInited = true;
          if (initedResolve) initedResolve(sources);
          return resolve();
        }
        if (eventName === EVENT_NAMES.updateAlert) {
          if (!data || typeof data.log !== 'string') {
            return reject(new Error('log is required.'));
          }
          return resolve();
        }
        return reject(new Error('The event is not supported: ' + eventName));
      });
    },
    utils: {
      crypto: {
        md5,
        randomBytes(size) {
          const n = Math.floor(Number(size));
          if (!(n >= 0) || n > 1024 * 1024) throw new Error('Invalid size');
          const bytes = new Uint8Array(n);
          crypto.getRandomValues(bytes);
          return bytes;
        },
        aesEncrypt,
        rsaEncrypt,
      },
      buffer: {
        from(input, encoding) {
          if (typeof input === 'string') {
            if (encoding === 'base64' || encoding === 'base64url') return b64Decode(input);
            if (encoding === 'hex') {
              const bytes = [];
              for (let i = 0; i + 1 < input.length; i += 2) {
                const pair = input.slice(i, i + 2);
                if (!/^[0-9a-fA-F]{2}$/.test(pair)) break;
                bytes.push(parseInt(pair, 16));
              }
              return new Uint8Array(bytes);
            }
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
          if (format === 'base64url') {
            return b64Encode(bytes).replace(/\+/g, '-')
              .replace(/\//g, '_').replace(/=+$/, '');
          }
          if (format === 'binary' || format === 'latin1') return Array.from(bytes, (b) => String.fromCharCode(b)).join('');
          return new TextDecoder().decode(bytes);
        },
      },
    },
  };
  // Freeze like the client host, except currentScriptInfo: the client
  // knows it at setup time, the probe only learns it with the load
  // message, so its holder object stays mutable and is filled in then.
  const deepFreeze = (value) => {
    if (value == null || (typeof value !== 'object' && typeof value !== 'function') || Object.isFrozen(value)) return;
    Object.freeze(value);
    for (const [key, child] of Object.entries(value)) {
      if (value === lx && key === 'currentScriptInfo') continue;
      deepFreeze(child);
    }
  };
  deepFreeze(lx);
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
      if (!response.statusMessage) response.statusMessage = String(response.status || '');
      callback(null, response, body);
      return;
    }
    if (msg.type === 'load') {
      for (const key of Object.keys(lx.currentScriptInfo)) delete lx.currentScriptInfo[key];
      Object.assign(lx.currentScriptInfo, msg.info || {});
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
            const results = result.slice(0, 100);
            let size = 0;
            try { size = JSON.stringify(results).length; }
            catch (e) { throw new Error('Invalid search results'); }
            if (size > 2 * 1024 * 1024) throw new Error('Search results too large');
            self.postMessage({ type: 'reply', id: msg.id, ok: true, results });
          }).catch(fail);
      } catch (err) { fail(err); }
    }
  };
}
lxWorkerMain();
