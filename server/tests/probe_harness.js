'use strict';
/* Node harness for web/probe.js: mocks Worker with a vm context running the
   real same-origin web/probe-worker.js, so the sandbox shim and verdict
   logic run for real against fixture scripts. (CSP itself is not enforced
   here; that needs a real browser.) */
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

global.Worker = class {
  constructor(url) {
    assert.ok(String(url).endsWith('probe-worker.js'), 'worker must load same-origin, got ' + url);
    const workerCode = fs.readFileSync(
      path.join(__dirname, '..', 'app', 'web', 'probe-worker.js'), 'utf8');
    const self = {
      setTimeout, clearTimeout, setInterval, clearInterval,
      TextEncoder, TextDecoder, atob, btoa, crypto: global.crypto,
      navigator: {}, console,
      postMessage: (msg) => { if (this.onmessage) this.onmessage({ data: msg }); },
    };
    self.self = self;
    self.globalThis = self;
    this.context = vm.createContext(self);
    this.self = self;
    vm.runInContext(workerCode, this.context);
  }
  postMessage(msg) { if (this.self.onmessage) this.self.onmessage({ data: msg }); }
  terminate() {}
};
global.window = global;
const { probeScript, runBatch, capabilitySummary } = require(path.join(__dirname, '..', 'app', 'web', 'probe.js'));

const header = (name) => '/*\n * @name ' + name + '\n * @version 1.0\n */\n';
const searchable = (musicUrlBody) => header('探活源') + `
const { EVENT_NAMES, on, send, request, utils } = globalThis.lx;
on(EVENT_NAMES.request, ({ action, info }) => {
  if (action === 'search') {
    if (utils.crypto.md5('abc') !== '900150983cd24fb0d6963f7d28e17f72') throw new Error('md5 broken');
    return Promise.resolve([{ name: '晴天', singer: '周杰伦', albumName: '叶惠美',
      id: '12345', source: 'wy', interval: '04:29' }]);
  }
  if (action === 'musicUrl') { ${musicUrlBody} }
  throw new Error('unsupported');
});
send(EVENT_NAMES.inited, { sources: { wy: { name: 'wy', type: 'music',
  actions: ['search', 'musicUrl'], qualitys: ['128k', '320k'] } } });
`;
const deps = (media) => ({
  proxy: async (req) => {
    assert.strictEqual(req.url, 'https://backend.example/api');
    return { status: 200, headers: { 'content-type': 'application/json' },
             body: JSON.stringify({ url: 'https://cdn.example/song.mp3' }) };
  },
  media,
  catalog: async () => ({ id: '999', name: '晴天', singer: '周杰伦', duration_ms: 269000 }),
});

(async () => {
  // Normal source: search -> lx.request via proxy -> media verified.
  let verdict = await probeScript(searchable(`
    return new Promise((resolve, reject) => {
      request('https://backend.example/api', { method: 'get' }, (err, resp, body) => {
        if (err) return reject(err);
        resolve(body.url);
      });
    });`), deps(async () => ({ ok: true, message: '地址可播' })));
  assert.deepStrictEqual(verdict, { status: 'ok', message: '用《晴天》测的，搜到 1 首，地址可播',
    capabilities: { wy: { actions: ['search', 'musicUrl'], qualitys: ['128k', '320k'] } } });
  // Capability label: searchable vs playback-only, platform names, best
  // quality by tokenOrder, unknown stays null.
  assert.deepStrictEqual(capabilitySummary(verdict.capabilities),
    { searchable: true, platforms: ['wy'], bestQuality: '320k',
      text: '支持搜索 · 网易云 · 最高 320k' });
  assert.strictEqual(capabilitySummary(
    { tx: { actions: ['musicUrl'], qualitys: ['128k', 'flac24bit', 'flac'] },
      qs: { actions: ['musicUrl'], qualitys: [] } }).text,
    '仅换地址 · QQ音乐/汽水 · 最高 flac24bit');
  assert.strictEqual(capabilitySummary(
    { kg: { actions: ['musicSearch'], qualitys: [] } }).text, '支持搜索 · 酷狗');
  assert.strictEqual(capabilitySummary(null), null);
  assert.strictEqual(capabilitySummary({}), null);

  // Dead address (410) and placeholder verdicts pass through as failed.
  verdict = await probeScript(searchable(`return Promise.resolve('https://cdn.example/dead.mp3');`),
    deps(async () => ({ ok: false, message: '播放地址已失效（HTTP 410）' })));
  assert.strictEqual(verdict.status, 'failed');
  assert.strictEqual(verdict.message, '用《晴天》测：播放地址已失效（HTTP 410）');
  assert.deepStrictEqual(verdict.capabilities,
    { wy: { actions: ['search', 'musicUrl'], qualitys: ['128k', '320k'] } });
  verdict = await probeScript(searchable(`return Promise.resolve('https://cdn.example/voice.mp3');`),
    deps(async () => ({ ok: false, message: '地址是试听/占位音频' })));
  assert.strictEqual(verdict.status, 'failed');
  assert.strictEqual(verdict.message, '用《晴天》测：地址是试听/占位音频');
  verdict = await probeScript(searchable(`return Promise.resolve('https://cdn.example/x.ogg');`),
    deps(async () => ({ ok: false, message: '地址是 .ogg，iOS 无法播放' })));
  assert.strictEqual(verdict.status, 'failed');
  assert.ok(verdict.message.includes('.ogg'));

  // Load failure.
  verdict = await probeScript(header('坏源') + 'throw new Error("boom");',
    deps(async () => ({ ok: true, message: '地址可播' })));
  assert.strictEqual(verdict.status, 'failed');
  assert.ok(verdict.message.startsWith('加载失败'), verdict.message);

  // Playback-only wy source exercised via the catalog hit.
  const playbackOnly = header('播放源') + `
    const { EVENT_NAMES, on, send } = globalThis.lx;
    on(EVENT_NAMES.request, ({ action, info }) => {
      if (action === 'musicUrl' && info.musicInfo.id === '186016') {
        return Promise.resolve('https://cdn.example/song.mp3');
      }
      throw new Error('unsupported');
    });
    send(EVENT_NAMES.inited, { sources: { wy: { name: 'wy', type: 'music',
      actions: ['musicUrl'], qualitys: ['128k'] } } });`;
  verdict = await probeScript(playbackOnly, deps(async () => ({ ok: true, message: '地址可播' })));
  assert.deepStrictEqual(verdict, { status: 'ok', message: '用《晴天》测的，拿到播放地址，可播',
    capabilities: { wy: { actions: ['musicUrl'], qualitys: ['128k'] } } });

  // Playback-only tx source: preset tracks are tried.
  verdict = await probeScript(playbackOnly.replace(/wy/g, 'tx')
      .replace("'186016'", "'0039MnYb0qxYhV'"),
    deps(async () => ({ ok: true, message: '地址可播' })));
  assert.strictEqual(verdict.status, 'ok');
  assert.ok(verdict.message.includes('《晴天》'), verdict.message);

  // First keyword finds nothing, second keyword hits and verifies -> ok.
  const secondKeyword = header('二选源') + `
    const { EVENT_NAMES, on, send } = globalThis.lx;
    on(EVENT_NAMES.request, ({ action, info }) => {
      if (action === 'search') {
        if (info.keyword === '晴天') return Promise.resolve([]);
        return Promise.resolve([{ name: '稻香', singer: '周杰伦', id: '777',
          source: 'wy', interval: '03:43' }]);
      }
      if (action === 'musicUrl') return Promise.resolve('https://cdn.example/song.mp3');
      throw new Error('unsupported');
    });
    send(EVENT_NAMES.inited, { sources: { wy: { name: 'wy', type: 'music',
      actions: ['search', 'musicUrl'], qualitys: ['128k'] } } });`;
  verdict = await probeScript(secondKeyword, deps(async () => ({ ok: true, message: '地址可播' })));
  assert.strictEqual(verdict.status, 'ok');
  assert.ok(verdict.message.includes('《稻香》'), verdict.message);

  // Search finds nothing but the source also declares musicUrl: the
  // probe falls back to preset playback tracks (huanyin shape: its mg
  // search backend refuses server IPs while tx/kw/wy playback works).
  const emptySearch = secondKeyword.replace(/return Promise\.resolve\(\[\{[^}]*\}\]\);/, 'return Promise.resolve([]);');
  verdict = await probeScript(emptySearch, deps(async () => ({ ok: true, message: '地址可播' })));
  assert.strictEqual(verdict.status, 'ok', JSON.stringify(verdict));

  // Nothing found anywhere and playback explicitly dead -> the search
  // wording names the platform and keywords tried, never a bare 没找到.
  const emptySource = header('空源') + `
    const { EVENT_NAMES, on, send } = globalThis.lx;
    on(EVENT_NAMES.request, ({ action }) => {
      if (action === 'search') return Promise.reject(new Error('没找到'));
      if (action === 'musicUrl') return Promise.resolve('https://cdn.example/dead.mp3');
      throw new Error('unsupported');
    });
    send(EVENT_NAMES.inited, { sources: { mg: { name: 'mg', type: 'music',
      actions: ['search', 'musicUrl'], qualitys: ['128k'] } } });`;
  verdict = await probeScript(emptySource,
    deps(async () => ({ ok: false, kind: 'dead', status: 410, message: '播放地址已失效（HTTP 410）' })));
  assert.strictEqual(verdict.status, 'failed');
  assert.ok(verdict.message.includes('410'), verdict.message);
  verdict = await probeScript(emptySource.replace('dead.mp3', 'x.mp3'),
    deps(async () => ({ ok: false, kind: 'timeout', message: '后端无响应（超时）' })));
  assert.strictEqual(verdict.status, 'skipped', JSON.stringify(verdict));
  assert.ok(verdict.message.includes('未能确认'), verdict.message);

  // currentScriptInfo is required by some scripts before they init
  // (flower/grass fetch version info and compare against it).
  const infoSource = header('信息源') + `
    const { EVENT_NAMES, on, send, currentScriptInfo } = globalThis.lx;
    if (!currentScriptInfo.version || !currentScriptInfo.rawScript) {
      // never inits, like flower/grass with an empty info object
    } else {
      on(EVENT_NAMES.request, ({ action }) => {
        if (action === 'musicUrl') return Promise.resolve('https://cdn.example/song.mp3');
        throw new Error('unsupported');
      });
      send(EVENT_NAMES.inited, { sources: { wy: { name: 'wy', type: 'music',
        actions: ['musicUrl'], qualitys: ['128k'] } } });
    }`;
  verdict = await probeScript(infoSource, deps(async () => ({ ok: true, message: '地址可播' })),
    { name: '信息源', description: '', version: '1.0', author: '', homepage: '', rawScript: infoSource });
  assert.strictEqual(verdict.status, 'ok', JSON.stringify(verdict));
  verdict = await probeScript(infoSource, deps(async () => ({ ok: true, message: '地址可播' })),
    {}, { initTimeoutMs: 300 });
  assert.strictEqual(verdict.status, 'skipped', JSON.stringify(verdict));
  assert.ok(verdict.message.includes('初始化超时'), verdict.message);

  // AES/RSA in the sandbox match the client host semantics (vectors from
  // openssl: CBC+PKCS7, ECB no padding, raw RSA left zero-padded).
  const cryptoSource = header('加密源') + `
    const { EVENT_NAMES, on, send, utils } = globalThis.lx;
    const buf = utils.buffer;
    const key = buf.from('0123456789abcdef', 'utf-8');
    const iv = buf.from('fedcba9876543210', 'utf-8');
    const plain = buf.from('hello lx probe!!', 'utf-8');
    const cbc = buf.bufToString(utils.crypto.aesEncrypt(plain, 'aes-128-cbc', key, iv), 'base64');
    if (cbc !== 'WxfKWKh7Cj5kzAe50aAEsD2NaVOKnd1DAW6fW1+mS4c=') throw new Error('aes cbc ' + cbc);
    const ecb = buf.bufToString(utils.crypto.aesEncrypt(plain, 'aes-128-ecb', key, null), 'base64');
    if (ecb !== 'noQMX7MOAeKMp8fKQlOx8A==') throw new Error('aes ecb ' + ecb);
    const pub = '-----BEGIN PUBLIC KEY-----\\n' +
      'MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQCjLqgKJldWUKb0XrcH/7W4tK5S\\n' +
      'HcqVW4KezOTvwNlbYt044qA1/IX+a6II7zJBFuvVSyBmuONwCt5fGhFwVzgRAnFP\\n' +
      'UD2m+wd6GtRKNDvyv49oTiIi4Xio3581tJnsvozVGYLCBvxdwjCps2Z88nSs/cdi\\n' +
      'w1hHo9Kcevd3bnr58wIDAQAB\\n-----END PUBLIC KEY-----';
    const rsa = buf.bufToString(utils.crypto.rsaEncrypt(buf.from('hello', 'utf-8'), pub), 'base64');
    if (rsa !== 'T8VS76SmXb47ekxaITqGAhA1RSMVXReG/KCEfNawI0+uOLBA+PqXZHi5rWBtdYrk1hBaTlVW78fY5P8/DnvR/6gdX8lCCJbA+QChpKe8h1cGdk6RLZbr/DC9Gt9FejxOTU7JiduKFr/gMTdlvTQxKJZTCXMfCOTb4vnPk3T1ulo=') {
      throw new Error('rsa ' + rsa);
    }
    on(EVENT_NAMES.request, ({ action }) => {
      if (action === 'musicUrl') return Promise.resolve('https://cdn.example/song.mp3');
      throw new Error('unsupported');
    });
    send(EVENT_NAMES.inited, { sources: { wy: { name: 'wy', type: 'music',
      actions: ['musicUrl'], qualitys: ['128k'] } } });`;
  verdict = await probeScript(cryptoSource, deps(async () => ({ ok: true, message: '地址可播' })));
  assert.strictEqual(verdict.status, 'ok', JSON.stringify(verdict));

  // Total budget: a source whose musicUrl never answers is cut off and
  // reported skipped, so a batch queue slot is never held forever.
  const hangSource = header('卡死源') + `
    const { EVENT_NAMES, on, send } = globalThis.lx;
    on(EVENT_NAMES.request, () => new Promise(() => {}));
    send(EVENT_NAMES.inited, { sources: { wy: { name: 'wy', type: 'music',
      actions: ['musicUrl'], qualitys: ['128k'] } } });`;
  const hangStarted = Date.now();
  verdict = await probeScript(hangSource, deps(async () => ({ ok: true, message: '地址可播' })),
    {}, { totalBudgetMs: 800 });
  assert.strictEqual(verdict.status, 'skipped', JSON.stringify(verdict));
  assert.ok(verdict.message.includes('探活超时'), verdict.message);
  assert.ok(Date.now() - hangStarted < 5000, 'total budget not enforced');

  // Upstream 502 relayed by the script is unconfirmed, not dead: the
  // backend may answer the phone while refusing this server's egress.
  const upstreamSource = header('上游源') + `
    const { EVENT_NAMES, on, send, request } = globalThis.lx;
    on(EVENT_NAMES.request, ({ action }) => {
      if (action === 'musicUrl') return new Promise((resolve, reject) => {
        request('https://backend.example/api', { method: 'get' }, (err, resp) => {
          if (err) return reject(err);
          if (resp.statusCode >= 500) return reject(new Error('服务端返回非 JSON 数据'));
          resolve(resp.body.url);
        });
      });
      throw new Error('unsupported');
    });
    send(EVENT_NAMES.inited, { sources: { wy: { name: 'wy', type: 'music',
      actions: ['musicUrl'], qualitys: ['128k'] } } });`;
  verdict = await probeScript(upstreamSource, {
    proxy: async () => ({ status: 502, headers: {}, body: '<html>502 Bad Gateway</html>' }),
    media: async () => ({ ok: true, message: '地址可播' }),
    catalog: async () => null,
  });
  assert.strictEqual(verdict.status, 'skipped', JSON.stringify(verdict));
  assert.ok(verdict.message.includes('HTTP 502'), verdict.message);

  // Probe-environment errors (CSP refusing eval) are skipped, not failed:
  // they say nothing about the source.
  verdict = await probeScript(header('环境源') +
    'throw new Error("Refused to evaluate a string as JavaScript because ' +
    "'unsafe-eval' is not an allowed source of script in the following " +
    'Content Security Policy directive: \\"default-src \'self\'\\"");',
    deps(async () => ({ ok: true, message: '地址可播' })));
  assert.deepStrictEqual(verdict,
    { status: 'skipped', message: '探活环境受浏览器安全策略限制，未能确认', capabilities: null });

  // No Worker support at all is likewise skipped.
  const RealWorker = global.Worker;
  global.Worker = class { constructor() { throw new Error('Worker is not defined'); } };
  try {
    verdict = await probeScript(searchable(`return Promise.resolve('https://cdn.example/song.mp3');`),
      deps(async () => ({ ok: true, message: '地址可播' })));
  } finally {
    global.Worker = RealWorker;
  }
  assert.deepStrictEqual(verdict,
    { status: 'skipped', message: '浏览器不支持探活沙箱，未检测', capabilities: null });

  // Media verify retries once on an upstream 521 (batch probing can trip
  // upstream limits a single import does not), then reports ok.
  {
    let mediaCalls = 0;
    verdict = await probeScript(searchable(`return Promise.resolve('https://cdn.example/song.mp3');`),
      deps(async () => (++mediaCalls === 1
        ? { ok: false, kind: 'dead', status: 521, message: '后端错误（HTTP 521）' }
        : { ok: true, message: '地址可播' })));
    assert.strictEqual(verdict.status, 'ok', JSON.stringify(verdict));
    assert.strictEqual(mediaCalls, 2);
  }

  // Abort signal stops a hanging probe promptly as skipped.
  {
    const controller = new AbortController();
    const started = Date.now();
    const pending = probeScript(searchable(
      `return new Promise(() => {});`),
      deps(async () => ({ ok: true, message: '地址可播' })),
      {}, { signal: controller.signal });
    setTimeout(() => controller.abort(), 60);
    verdict = await pending;
    assert.strictEqual(verdict.status, 'skipped', JSON.stringify(verdict));
    assert.ok(verdict.message.includes('已停止探活'), verdict.message);
    assert.ok(Date.now() - started < 3000, 'abort took too long');
  }

  // Batch queue: concurrency capped at 3, verdicts counted, progress fires.
  {
    let active = 0, peak = 0, progressCalls = 0;
    const items = Array.from({ length: 10 }, (_, i) => i);
    const summary = await runBatch(items, async (i) => {
      active++; peak = Math.max(peak, active);
      await new Promise((resolve) => setTimeout(resolve, 15));
      active--;
      if (i === 9) throw new Error('boom');
      return { status: i % 3 === 0 ? 'ok' : i % 3 === 1 ? 'failed' : 'skipped' };
    }, { concurrency: 3, onProgress: () => progressCalls++ });
    assert.strictEqual(peak, 3, 'peak concurrency ' + peak);
    assert.deepStrictEqual(summary,
      { total: 10, done: 10, ok: 3, failed: 4, skipped: 3, stopped: false });
    assert.strictEqual(progressCalls, 10);
  }

  // Stopping drops the remaining queue; in-flight probes finish.
  {
    let stop = false;
    const seen = [];
    const summary = await runBatch([1, 2, 3, 4, 5, 6], async (i) => {
      seen.push(i);
      await new Promise((resolve) => setTimeout(resolve, 10));
      if (seen.length >= 3) stop = true;
      return { status: 'ok' };
    }, { concurrency: 3, shouldStop: () => stop });
    assert.strictEqual(summary.stopped, true);
    assert.strictEqual(summary.done, 3);
    assert.strictEqual(seen.length, 3);
  }

  // Binary lx.request bodies ride as base64, not as a
  // JSON-serialized Uint8Array ({"0":...}).
  {
    const binarySource = header('二进制源') + `
      const { EVENT_NAMES, on, send, request } = globalThis.lx;
      on(EVENT_NAMES.request, ({ action }) => {
        if (action === 'musicUrl') return new Promise((resolve, reject) => {
          request('https://backend.example/api',
            { method: 'post', body: new Uint8Array([1, 2, 250]) },
            (err, resp) => err ? reject(err) : resolve(resp.body.url));
        });
        throw new Error('unsupported');
      });
      send(EVENT_NAMES.inited, { sources: { wy: { name: 'wy', type: 'music',
        actions: ['musicUrl'], qualitys: ['128k'] } } });`;
    let seen = null;
    verdict = await probeScript(binarySource, {
      proxy: async (req) => {
        seen = req;
        return { status: 200, headers: {},
                 body: JSON.stringify({ url: 'https://cdn.example/song.mp3' }) };
      },
      media: async () => ({ ok: true, message: '地址可播' }),
      catalog: async () => null,
    });
    assert.strictEqual(verdict.status, 'ok', JSON.stringify(verdict));
    assert.strictEqual(seen.body, null);
    assert.strictEqual(seen.bodyBase64,
      Buffer.from([1, 2, 250]).toString('base64'));
  }

  console.log('probe harness OK');
})().catch((err) => { console.error(err); process.exit(1); });
