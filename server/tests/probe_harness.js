'use strict';
/* Node harness for web/probe.js: mocks Worker with a vm context so the
   sandbox shim and verdict logic run for real against fixture scripts. */
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

let workerCode = null;
global.Blob = class { constructor(parts) { workerCode = parts.join(''); } };
global.URL.createObjectURL = () => 'blob:mock';
global.Worker = class {
  constructor() {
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
const { probeScript } = require(path.join(__dirname, '..', 'app', 'web', 'probe.js'));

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
  assert.deepStrictEqual(verdict, { status: 'ok', message: '用《晴天》测的，搜到 1 首，地址可播' });

  // Dead address (410) and placeholder verdicts pass through as failed.
  verdict = await probeScript(searchable(`return Promise.resolve('https://cdn.example/dead.mp3');`),
    deps(async () => ({ ok: false, message: '播放地址已失效（HTTP 410）' })));
  assert.deepStrictEqual(verdict, { status: 'failed', message: '用《晴天》测：播放地址已失效（HTTP 410）' });
  verdict = await probeScript(searchable(`return Promise.resolve('https://cdn.example/voice.mp3');`),
    deps(async () => ({ ok: false, message: '地址是试听/占位音频' })));
  assert.deepStrictEqual(verdict, { status: 'failed', message: '用《晴天》测：地址是试听/占位音频' });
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
  assert.deepStrictEqual(verdict, { status: 'ok', message: '用《晴天》测的，拿到播放地址，可播' });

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

  // Nothing found for any keyword -> skipped (未检测), never failed.
  const emptySource = secondKeyword.replace(/return Promise\.resolve\(\[\{[^}]*\}\]\);/, 'return Promise.resolve([]);');
  verdict = await probeScript(emptySource, deps(async () => ({ ok: true, message: '地址可播' })));
  assert.deepStrictEqual(verdict,
    { status: 'skipped', message: '探活没找到可测的歌，未能确认' });

  console.log('probe harness OK');
})().catch((err) => { console.error(err); process.exit(1); });
