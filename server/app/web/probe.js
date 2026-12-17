'use strict';
/* Import liveness probe. The untrusted LX script runs only inside a Web
   Worker sandbox (probe-worker.js, loaded same-origin so the server can
   give it its own CSP allowing eval while the admin page CSP stays strict;
   no DOM, no cookies, network globals removed); its lx.request calls are
   forwarded to the admin server proxy, and the playback address it returns
   is Range-verified by the server. Verdicts mirror the client's strict
   health check: ok / failed / skipped. Probe-environment failures (CSP
   refusing eval, no Worker support) are skipped, never failed: they say
   nothing about the source. */
(function () {
  const WORKER_URL = (typeof document !== 'undefined' && document.currentScript &&
                      document.currentScript.src)
    ? new URL('probe-worker.js', document.currentScript.src).href
    : 'probe-worker.js';
  const isEnvError = (text) => /unsafe-eval|trusted-types-eval|Content Security Policy|Refused to evaluate/i
    .test(String(text || ''));
  const skippedEnv = { status: 'skipped', message: '探活环境受浏览器安全策略限制，未能确认' };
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
      worker = new Worker(WORKER_URL);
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
      const loadedPromise = waitFor('inited', 12000);
      worker.postMessage({ type: 'load', script, info: {} });
      const loaded = await loadedPromise;
      if (!loaded) return { status: 'failed', message: '加载失败：脚本未在限定时间内完成初始化' };
      if (loaded.error) {
        if (unsupported(loaded)) return skippedCrypto;
        if (isEnvError(loaded.error)) return skippedEnv;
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
          if (isEnvError(err.message)) return skippedEnv;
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
                if (isEnvError(err.message)) return skippedEnv;
                if (/不支持|not support|unsupported/i.test(err.message || '')) {
                  try {
                    const reply = await call(platform, 'musicSearch', { keyword, page: 1, limit: 20 });
                    hits = (reply.results || []).filter((r) => r && typeof r === 'object');
                  } catch (err2) {
                    if (unsupported(err2)) return skippedCrypto;
                    if (isEnvError(err2.message)) return skippedEnv;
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

  /* Batch probe queue: at most `concurrency` tasks in flight (3 keeps a
     40-source list well under the server probe-proxy rate limit, since
     each probe is seconds of search/musicUrl/media round trips).
     shouldStop() is checked before taking the next item, so stopping lets
     in-flight probes finish and drops the rest of the queue. Task results
     carry a verdict status (ok/failed/skipped); a throwing task counts as
     failed. onProgress receives a fresh summary after every completion. */
  async function runBatch(items, task, options) {
    const opts = options || {};
    const concurrency = Math.max(1, Math.min(opts.concurrency || 3, items.length || 1));
    const summary = { total: items.length, done: 0, ok: 0, failed: 0, skipped: 0, stopped: false };
    let next = 0;
    const runner = async () => {
      while (next < items.length) {
        if (opts.shouldStop && opts.shouldStop()) { summary.stopped = true; return; }
        const item = items[next++];
        let status;
        try {
          const result = await task(item);
          status = result && result.status;
        } catch (err) {
          status = 'failed';
        }
        summary.done++;
        if (status === 'ok') summary.ok++;
        else if (status === 'skipped') summary.skipped++;
        else summary.failed++;
        if (opts.onProgress) opts.onProgress({ ...summary });
      }
    };
    await Promise.all(Array.from({ length: concurrency }, runner));
    if (opts.shouldStop && opts.shouldStop() && summary.done < summary.total) summary.stopped = true;
    return summary;
  }

  const api = { probeScript, runBatch };
  if (typeof window !== 'undefined') window.ImunProbe = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
