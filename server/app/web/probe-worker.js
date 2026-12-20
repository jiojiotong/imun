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
    time() {}, timeEnd() {}, trace() {}, assert() {}, count() {},
    countReset() {}, dirxml() {}, timeLog() {}, profile() {},
    profileEnd() {}, clear() {} };

  const pending = new Map();
  let requestSeq = 1;
  let handler = null;
  let initedResolve = null;
  let isInited = false;
  let isAlerted = false;
  // Host-issued nonce echoed on every envelope: the script
  // shares this global and could postMessage a forged
  // {type:'reply',id:'1',ok:true,url:<playable>} on an
  // interval, passing the probe while its real handler
  // throws. It never sees the nonce (sent with load, before
  // eval; call messages do not carry it).
  let probeNonce = '';
  const post = (msg) => self.postMessage({ ...msg, nonce: probeNonce });

  const b64Decode = (text) => {
    // Server-worker parity: strip characters outside the
    // alphabet instead of atob-throwing on a key/body the
    // server happily decodes (probe condemned, prod fine).
    const clean = String(text).replace(/[^A-Za-z0-9+/_-]/g, '')
      .replace(/-/g, '+').replace(/_/g, '/');
    const bin = atob(clean + '='.repeat((4 - clean.length % 4) % 4));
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
    if (typeof mode !== 'string' ||
        !/^(aes-)?(128|192|256)?-?(cbc|ecb)$/i.test(mode.trim())) {
      throw new Error('aesEncrypt failed');
    }
    // Shape-check before copying: a multi-MB key/iv/data
    // array was copied whole only to be refused (server
    // worker checks byteLength first).
    const shapeLen = (v) => typeof v === 'string' ? v.length
      : Array.isArray(v) ? v.length
      : ArrayBuffer.isView(v) ? v.byteLength
      : v instanceof ArrayBuffer ? v.byteLength : -1;
    if (![16, 24, 32].includes(shapeLen(keyBytes))) {
      throw new Error('aesEncrypt failed');
    }
    if (/cbc/i.test(mode) && iv != null && shapeLen(iv) !== 16) {
      throw new Error('aesEncrypt failed');
    }
    if (shapeLen(buffer) > 4 * 1024 * 1024) {
      throw new Error('Input too long');
    }
    const key = toBytes(keyBytes);
    const sizeMatch = /(128|192|256)/.exec(mode);
    if (sizeMatch && key.length !== Number(sizeMatch[1]) / 8) {
      // Server-worker parity: aes-128 with a 32-byte key is
      // a script error, not an unsupported-crypto skip.
      throw new Error('aesEncrypt failed');
    }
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
    const isCBC = /cbc/i.test(mode);
    const rawData = toBytes(buffer);
    if (rawData.length > 4 * 1024 * 1024) throw new Error('Input too long');
    let data = Array.from(rawData);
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
    // PKCS#1 'BEGIN RSA PUBLIC KEY' too: only the SPKI
    // header was stripped, so a PKCS#1 PEM hit atob with
    // dashes in it and the probe condemned a working key.
    const der = b64Decode(publicKey
      .replace(/-----BEGIN [A-Z ]*PUBLIC KEY-----/g, '')
      .replace(/-----END [A-Z ]*PUBLIC KEY-----/g, '')
      .replace(/\s+/g, ''));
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
      // Native Headers/FormData/URLSearchParams convert to
      // plain shapes (server-worker parity): as raw objects
      // they postMessage/JSON-degrade to {} and the probe
      // sent an empty form prod would have sent full.
      const formToObject = (value) => {
        if (typeof FormData !== 'undefined' &&
            value instanceof FormData ||
            typeof URLSearchParams !== 'undefined' &&
            value instanceof URLSearchParams) {
          const out = {};
          for (const [k, v] of value.entries()) {
            out[String(k)] = typeof v === 'string' ? v : '';
          }
          return out;
        }
        return value;
      };
      const headersOut = {};
      const headerEntries = [];
      if (typeof Headers !== 'undefined' &&
          opts.headers instanceof Headers) {
        for (const pair of opts.headers.entries()) {
          headerEntries.push(pair);
        }
      } else if (Array.isArray(opts.headers)) {
        for (const pair of opts.headers) {
          if (Array.isArray(pair)) headerEntries.push(pair);
        }
      } else if (opts.headers && typeof opts.headers === 'object') {
        for (const name of Object.keys(opts.headers)) {
          headerEntries.push([name, opts.headers[name]]);
        }
      }
      for (const [name, value] of headerEntries) {
        if (Object.keys(headersOut).length >= 32 &&
            !(String(name).slice(0, 64) in headersOut)) continue;
        if (typeof value === 'string' || typeof value === 'number' ||
            typeof value === 'boolean') {
          headersOut[String(name).slice(0, 64)] =
            String(value).slice(0, 2048);
        }
      }
      let formValue = formToObject(opts.form);
      let formDataValue = formToObject(opts.formData);
      let bodyValue = opts.body;
      if (typeof URLSearchParams !== 'undefined' &&
          bodyValue instanceof URLSearchParams) {
        bodyValue = bodyValue.toString();
        if (!Object.keys(headersOut).some(
            (k) => k.toLowerCase() === 'content-type')) {
          headersOut['content-type'] =
            'application/x-www-form-urlencoded;charset=UTF-8';
        }
      } else if (typeof FormData !== 'undefined' &&
                 bodyValue instanceof FormData) {
        if (formDataValue === undefined || formDataValue === null) {
          formDataValue = formToObject(bodyValue);
        }
        bodyValue = null;
      }
      const normalized = { body: bodyValue, form: formValue,
        formData: formDataValue, headers: headersOut };
      for (const field of ['body', 'form', 'formData', 'headers']) {
        const value = normalized[field];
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
      if ((formValue !== undefined && formValue !== null &&
           (typeof formValue !== 'object' || Array.isArray(formValue))) ||
          (formDataValue !== undefined && formDataValue !== null &&
           typeof formDataValue !== 'string' &&
           (typeof formDataValue !== 'object' ||
            Array.isArray(formDataValue)))) {
        return failSoon('Invalid form data');
      }
      let body = bodyValue === undefined ? null : bodyValue;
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
      let cancelled = false;
      const sendRequest = () => {
        if (cancelled) return;
        post({
          type: 'request', id, url: String(url),
          method: String(opts.method || 'get').toUpperCase().slice(0, 16),
          headers: headersOut,
          body, bodyBase64,
          form: formValue || null,
          formData: formDataValue === undefined ? null : formDataValue,
          binary: opts.binary === true,
          timeout: typeof opts.timeout === 'number' && opts.timeout > 0
            ? Math.min(opts.timeout, 120000) : 0,
        });
      };
      if (typeof Blob !== 'undefined' && body instanceof Blob) {
        // Blob JSON-degrades to {} on the wire; read its
        // bytes and send base64 like a typed-array body.
        if (body.size > 256 * 1024) {
          pending.delete(id);
          return failSoon('Request body too large');
        }
        if (body.type && !Object.keys(headersOut).some(
            (k) => k.toLowerCase() === 'content-type')) {
          headersOut['content-type'] = body.type;
        }
        body.arrayBuffer().then((buffer) => {
          bodyBase64 = b64Encode(new Uint8Array(buffer));
          body = null;
          sendRequest();
        }).catch(() => {
          if (pending.delete(id)) {
            callback(new Error('Unsupported request body type'),
              null, null);
          }
        });
      } else {
        sendRequest();
      }
      return () => { cancelled = true; pending.delete(id); };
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
              name: typeof source.name === 'string' ? source.name.slice(0, 200) : '',
              actions: Array.isArray(source.actions) ? source.actions.filter((a) => typeof a === 'string').slice(0, 16) : [],
              qualitys: Array.isArray(source.qualitys) ? source.qualitys.filter((q) => typeof q === 'string').slice(0, 16) : [],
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
          if (isAlerted) return reject(new Error('The update alert can only be called once.'));
          if (!data || typeof data.log !== 'string') {
            return reject(new Error('log is required.'));
          }
          isAlerted = true;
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
          // getRandomValues refuses >65536 bytes per call;
          // the server worker serves the full 1MB cap.
          for (let off = 0; off < n; off += 65536) {
            crypto.getRandomValues(bytes.subarray(off, off + 65536));
          }
          return bytes;
        },
        aesEncrypt,
        rsaEncrypt,
      },
      buffer: {
        from(input, encoding) {
          // Same 4MB cap as the server worker: an unbounded
          // string/bytes here OOMed the probe tab while prod
          // refused the same call cleanly.
          const inLen = typeof input === 'string' ? input.length
            : Array.isArray(input) ? input.length
            : ArrayBuffer.isView(input) ? input.byteLength
            : input instanceof ArrayBuffer ? input.byteLength : 0;
          if (inLen > 4 * 1024 * 1024) throw new Error('Input too long');
          if (typeof input === 'string') {
            const enc = String(encoding || '').toLowerCase();
            if (enc === 'base64' || enc === 'base64url') return b64Decode(input);
            if (enc === 'hex') {
              const bytes = [];
              for (let i = 0; i + 1 < input.length; i += 2) {
                const pair = input.slice(i, i + 2);
                if (!/^[0-9a-fA-F]{2}$/.test(pair)) break;
                bytes.push(parseInt(pair, 16));
              }
              return new Uint8Array(bytes);
            }
            if (enc === 'binary' || enc === 'latin1' || enc === 'ascii') {
              return new Uint8Array(Array.from(input, (ch) => ch.charCodeAt(0) & 0xff));
            }
            if (enc === 'utf16le' || enc === 'utf-16le' ||
                enc === 'ucs2' || enc === 'ucs-2') {
              const bytes = new Uint8Array(input.length * 2);
              for (let i = 0; i < input.length; i++) {
                const code = input.charCodeAt(i);
                bytes[i * 2] = code & 0xff;
                bytes[i * 2 + 1] = code >> 8;
              }
              return bytes;
            }
            return new TextEncoder().encode(input);
          }
          return toBytes(input);
        },
        bufToString(buf, format) {
          const bufLen = Array.isArray(buf) ? buf.length
            : ArrayBuffer.isView(buf) ? buf.byteLength
            : buf instanceof ArrayBuffer ? buf.byteLength
            : typeof buf === 'string' ? buf.length : 0;
          if (bufLen > 4 * 1024 * 1024) throw new Error('Input too long');
          const bytes = toBytes(buf);
          format = String(format || '').toLowerCase();
          if (format === 'hex') return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
          if (format === 'base64') return b64Encode(bytes);
          if (format === 'base64url') {
            return b64Encode(bytes).replace(/\+/g, '-')
              .replace(/\//g, '_').replace(/=+$/, '');
          }
          if (format === 'binary' || format === 'latin1') return Array.from(bytes, (b) => String.fromCharCode(b)).join('');
          if (format === 'ascii') return Array.from(bytes, (b) => String.fromCharCode(b & 0x7f)).join('');
          if (format === 'utf16le' || format === 'utf-16le' ||
              format === 'ucs2' || format === 'ucs-2') {
            let out = '';
            for (let i = 0; i + 1 < bytes.length; i += 2) {
              out += String.fromCharCode(bytes[i] | (bytes[i + 1] << 8));
            }
            return out;
          }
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
      probeNonce = String(msg.nonce || '');
      for (const key of Object.keys(lx.currentScriptInfo)) delete lx.currentScriptInfo[key];
      Object.assign(lx.currentScriptInfo, msg.info || {});
      const inited = new Promise((resolve) => { initedResolve = resolve; });
      try {
        (0, eval)(msg.script);
      } catch (err) {
        post({ type: 'load-error', error: String((err && err.message) || err).slice(0, 300) });
        return;
      }
      inited.then((sources) => post({ type: 'inited', sources }));
      return;
    }
    if (msg.type === 'call') {
      const fail = (err) => post({
        type: 'reply', id: msg.id, ok: false,
        error: String((err && err.message) || err || 'failed').slice(0, 300),
      });
      if (!handler) return fail('The script did not register a request handler');
      try {
        Promise.resolve(handler.call(lx, { source: msg.source, action: msg.action, info: msg.info }))
          .then((result) => {
            if (msg.action === 'musicUrl') {
              // Server-worker parity: padded strings,
              // protocol-relative addresses and envelope
              // objects/arrays are unwrapped there, so the
              // probe must not condemn them here.
              let url = result;
              if (Array.isArray(url)) url = url[0];
              if (url && typeof url === 'object') {
                url = url.url || url.play_url || url.audio_url ||
                  (url.data && (typeof url.data === 'string' ? url.data : url.data.url));
              }
              if (typeof url === 'string') {
                url = url.trim();
                if (url.startsWith('//')) url = 'https:' + url;
              }
              if (typeof url !== 'string' || url.length > 4096 || !/^https?:\/\//i.test(url)) {
                throw new Error('Invalid music URL');
              }
              post({ type: 'reply', id: msg.id, ok: true, url });
              return;
            }
            if (!Array.isArray(result)) throw new Error('Invalid search results');
            const results = result.slice(0, 100);
            let size = 0;
            try { size = JSON.stringify(results).length; }
            catch (e) { throw new Error('Invalid search results'); }
            if (size > 2 * 1024 * 1024) throw new Error('Search results too large');
            post({ type: 'reply', id: msg.id, ok: true, results });
          }).catch(fail);
      } catch (err) { fail(err); }
    }
  };
}
lxWorkerMain();
