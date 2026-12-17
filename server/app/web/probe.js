'use strict';
/* Import liveness probe. The untrusted LX script runs only inside a Web
   Worker sandbox (no DOM, no cookies, network globals removed); its
   lx.request calls are forwarded to the admin server proxy, and the
   playback address it returns is Range-verified by the server. Verdicts
   mirror the client's strict health check: ok / failed / skipped. */
(function () {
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

  const PROBE_KEYWORDS = ['晴天', '周杰伦', '爱你', '起风了', '稻香'];
  const PRESET_TRACKS = {
    wy: [{ id: '186016', name: '晴天', singer: '周杰伦', interval: '04:29' }],
    tx: [{ id: '0039MnYb0qxYhV', name: '晴天', singer: '周杰伦', interval: '04:29' },
         { id: '004Z8Ihr0JIu5s', name: '七里香', singer: '周杰伦', interval: '04:57' }],
    kw: [{ id: '228908', name: '晴天', singer: '周杰伦', interval: '04:29' },
         { id: '69978943', name: '在你的身边', singer: '盛哲', interval: '' }],
    kg: [{ id: '6D6BC2D6AE2B21943F810A2CD23E2260', name: '晴天', singer: '周杰伦', interval: '04:29' },
         { id: 'D89EFC4F198C5E5BAC6ED455EE4ABD0C', name: '青花瓷', singer: '周杰伦', interval: '' }],
    mg: [{ id: '60054701934', name: '七里香', singer: '周杰伦', interval: '04:57' },
         { id: '60054704382', name: '东风破', singer: '周杰伦', interval: '' }],
  };
  const TOKEN_ORDER = ['128k', '320k', 'flac', 'flac24bit'];
  function standardToken(declared) {
    const known = TOKEN_ORDER.filter((t) => (declared || []).includes(t));
    if (!known.length) return '128k';
    const capped = known.filter((t) => TOKEN_ORDER.indexOf(t) <= 0);
    return capped.length ? capped[capped.length - 1] : known[0];
  }
  function oneLine(text) {
    return String(text || '').replace(/\s+/g, ' ').trim().slice(0, 200);
  }
  function durationMS(hit) {
    if (hit.duration_ms) return hit.duration_ms;
    const parts = String(hit.interval || '').split(':').map(Number);
    if (parts.length === 2 && parts.every(Number.isFinite)) return (parts[0] * 60 + parts[1]) * 1000;
    if (parts.length === 3 && parts.every(Number.isFinite)) return ((parts[0] * 60 + parts[1]) * 60 + parts[2]) * 1000;
    return 0;
  }
  function musicInfo(platform, hit) {
    const id = String((hit.meta && hit.meta[platform + '.id']) || hit.id || '');
    if (!id) return null;
    const info = {
      name: hit.name || hit.title || '', singer: hit.singer || hit.subtitle || '',
      albumName: hit.albumName || '', interval: hit.interval || '', source: platform,
      img: '', albumId: '', types: [], _types: {}, typeUrl: {},
      songmid: id, id,
    };
    if (platform === 'tx') { info.strMediaMid = id; info.songId = id; }
    if (platform === 'kg') { info.hash = id.toUpperCase(); info.songmid = id.toUpperCase(); info.albumAudioId = ''; }
    return info;
  }

  /* deps: { proxy(req)->{status,headers,body|body_base64},
             media(url,durationMs)->{ok,message},
             catalog()->hit|null  (netease 晴天 hit for playback-only wy) } */
  async function probeScript(script, deps) {
    let worker;
    try {
      const blob = new Blob(['(' + lxWorkerMain.toString() + ')()'], { type: 'text/javascript' });
      worker = new Worker(URL.createObjectURL(blob));
    } catch (err) {
      return { status: 'skipped', message: '浏览器不支持探活沙箱，未检测' };
    }
    let seq = 0;
    const waiters = new Map();
    const settle = (key, value) => {
      const waiter = waiters.get(key);
      if (waiter) { waiters.delete(key); waiter(value); }
    };
    worker.onmessage = async (event) => {
      const msg = event.data || {};
      if (msg.type === 'request') {
        try {
          const response = await deps.proxy(msg);
          worker.postMessage({ type: 'response', id: msg.id, response });
        } catch (err) {
          worker.postMessage({ type: 'response', id: msg.id, error: oneLine(err.message) || 'request failed' });
        }
        return;
      }
      if (msg.type === 'inited') settle('inited', { sources: msg.sources });
      else if (msg.type === 'load-error') settle('inited', { error: msg.error });
      else if (msg.type === 'reply') settle('call:' + msg.id, msg);
    };
    worker.onerror = (event) => {
      settle('inited', { error: oneLine(event.message) || '脚本错误' });
      for (const key of Array.from(waiters.keys())) {
        if (key.startsWith('call:')) settle(key, { ok: false, error: oneLine(event.message) || '脚本错误' });
      }
    };
    const waitFor = (key, ms) => new Promise((resolve) => {
      const timer = setTimeout(() => { waiters.delete(key); resolve(null); }, ms);
      waiters.set(key, (value) => { clearTimeout(timer); resolve(value); });
    });
    const call = async (source, action, info, ms) => {
      const id = String(++seq);
      worker.postMessage({ type: 'call', id, source, action, info });
      const reply = await waitFor('call:' + id, ms || 15000);
      if (!reply) throw new Error(action === 'musicUrl' ? '取地址超时' : '搜索超时');
      if (!reply.ok) throw new Error(reply.error || '音源没有返回有效数据');
      return reply;
    };
    const unsupported = (err) => String(err && err.message || '').includes('PROBE_UNSUPPORTED_CRYPTO');
    const skippedCrypto = { status: 'skipped', message: '浏览器探活不支持该脚本的加密方式，未检测' };

    try {
      worker.postMessage({ type: 'load', script, info: {} });
      const loaded = await waitFor('inited', 12000);
      if (!loaded) return { status: 'failed', message: '加载失败：脚本未在限定时间内完成初始化' };
      if (loaded.error) {
        if (unsupported(loaded)) return skippedCrypto;
        return { status: 'failed', message: '加载失败：' + oneLine(loaded.error) };
      }
      const sources = loaded.sources || {};
      const platforms = Object.keys(sources).sort();
      if (!platforms.length) return { status: 'failed', message: '加载失败：脚本未声明任何平台' };

      const verify = async (platform, hit, okMessage) => {
        const info = musicInfo(platform, hit);
        if (!info) return { status: 'skipped', message: '没有可用的试播歌曲' };
        let url;
        try {
          const reply = await call(platform, 'musicUrl',
            { type: standardToken(sources[platform].qualitys), musicInfo: info });
          url = reply.url;
        } catch (err) {
          if (unsupported(err)) return skippedCrypto;
          return { status: 'failed', message: '用《' + (hit.name || hit.title || '测试歌曲') + '》测：拿不到播放地址：' + oneLine(err.message) };
        }
        const song = '《' + (hit.name || hit.title || '测试歌曲') + '》';
        if (!url || !String(url).trim()) return { status: 'failed', message: '用' + song + '测：音源没有返回有效地址' };
        const verdict = await deps.media(url, durationMS(hit));
        if (!verdict.ok) return { status: 'failed', message: '用' + song + '测：' + (verdict.message || '播放地址已失效') };
        return { status: 'ok', message: '用' + song + '测的，' + okMessage };
      };

      const searchable = platforms.filter((p) => p !== 'qs' &&
        (sources[p].actions.includes('search') || sources[p].actions.includes('musicSearch')));
      if (searchable.length) {
        // Several keywords in turn: a source that simply has no 晴天 must
        // not be condemned. Empty results are "not found" (skipped);
        // explicit errors and dead addresses are failures.
        let verifyFailure = null, errorFailure = null, skipped = null;
        for (const platform of searchable.slice(0, 2)) {
          for (const keyword of PROBE_KEYWORDS) {
            let hits = [], error = null;
            for (let attempt = 0; attempt < 2; attempt++) {
              try {
                const reply = await call(platform, 'search', { keyword, page: 1, limit: 20 });
                hits = (reply.results || []).filter((r) => r && typeof r === 'object');
                if (hits.length) break;
                if (attempt === 0 && keyword === PROBE_KEYWORDS[0]) continue;
                break;
              } catch (err) {
                if (unsupported(err)) return skippedCrypto;
                if (/不支持|not support|unsupported/i.test(err.message || '')) {
                  try {
                    const reply = await call(platform, 'musicSearch', { keyword, page: 1, limit: 20 });
                    hits = (reply.results || []).filter((r) => r && typeof r === 'object');
                  } catch (err2) {
                    if (unsupported(err2)) return skippedCrypto;
                    error = oneLine(err2.message);
                  }
                } else {
                  error = oneLine(err.message);
                }
                break;
              }
            }
            if (error) { errorFailure = errorFailure || { status: 'failed', message: error }; continue; }
            const usable = hits.filter((h) => musicInfo(platform, h));
            if (!usable.length) continue;
            const hit = usable.find((h) => String(h.name || '').includes(keyword)) || usable[0];
            const verdict = await verify(platform, hit, '搜到 ' + hits.length + ' 首，地址可播');
            if (verdict.status === 'ok') return verdict;
            if (verdict.status === 'failed') verifyFailure = verifyFailure || verdict;
            else skipped = skipped || verdict;
          }
        }
        if (verifyFailure) return verifyFailure;
        if (errorFailure) return errorFailure;
        return skipped || { status: 'skipped', message: '探活没找到可测的歌，未能确认' };
      }

      // Playback-only source: preset test tracks per platform (wy also
      // gets live catalog hits for each keyword), any playable wins.
      let failure = null, skipped = null, tried = false;
      for (const platform of platforms) {
        if (platform === 'qs' || !sources[platform].actions.includes('musicUrl')) continue;
        const tracks = (PRESET_TRACKS[platform] || []).slice();
        if (platform === 'wy' && deps.catalog) {
          for (const keyword of PROBE_KEYWORDS) {
            try {
              const hit = await deps.catalog(keyword);
              if (hit && !tracks.some((t) => String(t.id) === String(hit.id))) tracks.push(hit);
            } catch (err) { /* catalog is best-effort */ }
          }
        }
        for (const hit of tracks) {
          tried = true;
          const verdict = await verify(platform, hit, '拿到播放地址，可播');
          if (verdict.status === 'ok') return verdict;
          if (verdict.status === 'failed') failure = failure || verdict;
          else skipped = skipped || verdict;
        }
      }
      if (failure) return failure;
      if (!tried) return { status: 'skipped', message: '探活没找到可测的歌，未能确认' };
      return skipped || { status: 'skipped', message: '探活没找到可测的歌，未能确认' };
    } finally {
      worker.terminate();
    }
  }

  const api = { probeScript };
  if (typeof window !== 'undefined') window.ImunProbe = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
