'use strict';
/* Import liveness probe. The untrusted LX script runs only inside a Web
   Worker sandbox (probe-worker.js, loaded same-origin so the server can
   give it its own CSP allowing eval while the admin page CSP stays strict;
   no DOM, no cookies, network globals removed); its lx.request calls are
   forwarded to the admin server proxy, and the playback address it returns
   is Range-verified by the server.

   Verdicts: ok / failed / skipped. Only evidence that would also fail on
   the phone counts as failed (dead 410/404 address, placeholder, .ogg,
   explicit script error). Everything that merely proves the probe could
   not confirm from the server's egress — total-budget timeout, init
   timeout, upstream 5xx/timeout/transport errors, search finding nothing,
   probe-environment limits — is skipped (未检测), never a death sentence:
   the script will run on the phone, not on this server. */
(function () {
  const WORKER_URL = (typeof document !== 'undefined' && document.currentScript &&
                      document.currentScript.src)
    ? new URL('probe-worker.js', document.currentScript.src).href
    : 'probe-worker.js';
  // Browser CSP refusal wordings differ (Chrome "Refused to
  // evaluate… 'unsafe-eval'…", Firefox "call to eval() blocked by
  // CSP", wasm "Refused to compile or instantiate WebAssembly…"):
  // every one is the probe environment refusing, never evidence
  // the source is dead on the phone.
  const isEnvError = (text) => /unsafe-eval|trusted-types-eval|Content Security Policy|Refused to (evaluate|compile|load|create)|blocked by CSP|eval\(\) blocked|Function\(\) blocked|worker script.*blocked|blocked.*worker|WebAssembly.*(blocked|refused|not allowed)/i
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
  // One source, one budget: loading + searching + musicUrl + media checks
  // together may not exceed this, however many platforms/tracks/keywords
  // the script declares. Attempts are also capped so a source with many
  // slow backends cannot burn the whole batch queue slot.
  const TOTAL_BUDGET_MS = 60000;
  const MAX_VERIFY_ATTEMPTS = 8;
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
    // Script-supplied: an object/string/huge duration_ms used
    // to ride to the server and 422 the media check into a
    // skipped verdict for a playable address.
    const declared = Number(hit.duration_ms);
    if (Number.isFinite(declared) && declared > 0) {
      return Math.min(Math.round(declared), 86400000);
    }
    const parts = String(hit.interval || '').split(':').map(Number);
    // Negative or fractional fields ("-1:30", "4:29.5") used
    // to produce a negative/fractional duration_ms the server
    // schema refused, skipping a playable address.
    const sane = parts.every((p) => Number.isInteger(p) && p >= 0)
      && parts.slice(1).every((p) => p < 60);
    if (sane && parts.length === 2) return (parts[0] * 60 + parts[1]) * 1000;
    if (sane && parts.length === 3) return ((parts[0] * 60 + parts[1]) * 60 + parts[2]) * 1000;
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
  // Transport/upstream trouble seen through the server proxy: the backend
  // may well answer the phone while refusing this server's egress.
  const isUpstreamTrouble = (text) =>
    /上游请求超时|上游请求失败|上游重定向|请求超时|取地址超时|搜索超时|请求失败（5\d\d）|HTTP 5\d\d|502|503|504|522|非 JSON|not valid JSON|Unexpected token/i
      .test(String(text || ''));
  // Auth/rate refusals from the probe server's egress (CDN IP or
  // referer blocks, backend rate limiting): the phone may well be
  // served, so these are unconfirmed, not dead -- unlike 404/410.
  const isEgressRefusal = (status) => status === 401 || status === 403 || status === 429;

  /* deps: { proxy(req)->{status,headers,body|body_base64},
             media(url,durationMs)->{ok,kind,message},
             catalog(keyword)->hit|null }
     info: currentScriptInfo for the sandbox, shaped like the client's
     ({name, description, version, author, homepage, rawScript}); some
     scripts refuse to init without it. */
  async function probeScript(script, deps, info, options) {
    const totalBudgetMs = (options && options.totalBudgetMs) || TOTAL_BUDGET_MS;
    const initTimeoutMs = (options && options.initTimeoutMs) || 12000;
    let worker;
    try {
      worker = new Worker(WORKER_URL);
    } catch (err) {
      return { status: 'skipped', message: '浏览器不支持探活沙箱，未检测', capabilities: null };
    }
    // Declared capabilities from the script's inited payload, in the shape
    // the server stores ({platform: {actions, qualitys}}; name dropped).
    // Null until the script inits; attached to every verdict, including
    // budget/abort cutoffs after init, so confirm can store the label even
    // when playback itself could not be verified from here.
    let capabilities = null;
    const deadline = Date.now() + totalBudgetMs;
    const remaining = () => deadline - Date.now();
    // Track what the proxy last saw so a script error that merely relays
    // an upstream 5xx can be told apart from a real script failure.
    let lastProxyStatus = 0, lastProxyError = '';
    const trackedDeps = {
      ...deps,
      proxy: async (req) => {
        try {
          const response = await deps.proxy(req);
          lastProxyStatus = response && response.status || 0;
          lastProxyError = '';
          return response;
        } catch (err) {
          lastProxyStatus = err && err.status || 0;
          lastProxyError = String((err && err.message) || err || '');
          throw err;
        }
      },
    };
    let seq = 0;
    const waiters = new Map();
    const settle = (key, value) => {
      const waiter = waiters.get(key);
      if (waiter) { waiters.delete(key); waiter(value); }
    };
    let proxyInFlight = 0;
    worker.onmessage = async (event) => {
      const msg = event.data || {};
      if (msg.type === 'request') {
        // Host-side cap too: the script shares the worker
        // global and can postMessage forged request envelopes
        // around lx.request's own pending cap.
        if (proxyInFlight >= 64) {
          worker.postMessage({ type: 'response', id: msg.id,
            error: 'Too many pending requests' });
          return;
        }
        proxyInFlight++;
        try {
          const response = await trackedDeps.proxy(msg);
          worker.postMessage({ type: 'response', id: msg.id, response });
        } catch (err) {
          worker.postMessage({ type: 'response', id: msg.id, error: oneLine(err.message) || 'request failed' });
        } finally { proxyInFlight--; }
        return;
      }
      if (msg.type === 'inited') {
        const declared = {};
        for (const [platform, source] of Object.entries(msg.sources || {})) {
          // A null/primitive source entry (forged envelope)
          // threw here and the inited waiter never settled:
          // the probe burned its whole init timeout as
          // "skipped" instead of reading the declaration.
          const entry = source && typeof source === 'object' ? source : {};
          declared[platform] = {
            actions: Array.isArray(entry.actions) ? Array.from(entry.actions) : [],
            qualitys: Array.isArray(entry.qualitys) ? Array.from(entry.qualitys) : [],
          };
        }
        capabilities = Object.keys(declared).length ? declared : null;
        settle('inited', { sources: msg.sources });
      }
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
      const timer = setTimeout(() => { waiters.delete(key); resolve(null); }, Math.max(1, ms));
      waiters.set(key, (value) => { clearTimeout(timer); resolve(value); });
    });
    const call = async (source, action, callInfo) => {
      const left = remaining();
      const budget = Math.min(15000, left);
      if (budget <= 0) throw new Error('探活总时长已用完');
      const id = String(++seq);
      // When the call deadline IS the total deadline, wait a
      // beat past it so the total-budget verdict wins the race
      // instead of a same-instant 取地址超时 (the worker is
      // terminated either way).
      const replyPromise = waitFor('call:' + id,
        budget >= left ? budget + 1000 : budget);
      worker.postMessage({ type: 'call', id, source, action, info: callInfo });
      const reply = await replyPromise;
      if (!reply) throw new Error(action === 'musicUrl' ? '取地址超时' : '搜索超时');
      if (!reply.ok) throw new Error(reply.error || '音源没有返回有效数据');
      return reply;
    };
    const unsupported = (err) => String(err && err.message || '').includes('PROBE_UNSUPPORTED_CRYPTO');
    const skippedCrypto = { status: 'skipped', message: '浏览器探活不支持该脚本的加密方式，未检测' };
    let verifyAttempts = 0, unconfirmedAttempts = 0;

    const run = async () => {
      const initLeft = remaining();
      const loadedPromise = waitFor('inited',
        initTimeoutMs >= initLeft ? initLeft + 1000 : initTimeoutMs);
      worker.postMessage({ type: 'load', script, info: info || {} });
      const loaded = await loadedPromise;
      if (!loaded) {
        return { status: 'skipped', message: '脚本初始化超时（' + Math.round(initTimeoutMs / 1000) + ' 秒内没完成初始化），未能确认' };
      }
      if (loaded.error) {
        if (unsupported(loaded)) return skippedCrypto;
        if (isEnvError(loaded.error)) return skippedEnv;
        return { status: 'failed', message: '加载失败：' + oneLine(loaded.error) };
      }
      const sources = loaded.sources || {};
      const platforms = Object.keys(sources).sort();
      if (!platforms.length) return { status: 'failed', message: '加载失败：脚本未声明任何平台' };

      // Ranked outcomes: a verified-dead address (410/placeholder/.ogg)
      // beats an explicit script error, which beats upstream trouble and
      // other unconfirmed outcomes. Any ok wins immediately.
      let deadFailure = null, scriptFailure = null, unconfirmed = null;
      const record = (verdict) => {
        if (!verdict || verdict.status === 'ok') return verdict;
        if (verdict.status === 'skipped') unconfirmedAttempts++;
        if (verdict.dead) deadFailure = deadFailure || verdict;
        else if (verdict.status === 'failed') scriptFailure = scriptFailure || verdict;
        else unconfirmed = verdict; // last unconfirmed wording wins
        return null;
      };
      // A single platform's explicit error does not condemn the source
      // while other attempts merely could not be confirmed from here.
      const best = () => deadFailure || unconfirmed || scriptFailure ||
        { status: 'skipped', message: '探活没找到可测的歌，未能确认' };
      const strip = (verdict) => verdict && { status: verdict.status, message: verdict.message };

      const verify = async (platform, hit, okMessage) => {
        const infoForTrack = musicInfo(platform, hit);
        if (!infoForTrack) return { status: 'skipped', message: '没有可用的试播歌曲' };
        if (verifyAttempts >= MAX_VERIFY_ATTEMPTS || remaining() <= 0) return null;
        verifyAttempts++;
        const song = '《' + (hit.name || hit.title || '测试歌曲') + '》';
        let url;
        lastProxyStatus = 0; lastProxyError = '';
        try {
          const reply = await call(platform, 'musicUrl',
            { type: standardToken(sources[platform].qualitys), musicInfo: infoForTrack });
          url = reply.url;
        } catch (err) {
          if (unsupported(err)) return skippedCrypto;
          if (isEnvError(err.message)) return skippedEnv;
          const detail = oneLine(err.message);
          if (lastProxyStatus >= 400) {
            return { status: 'skipped',
              message: '用' + song + '测：音源后端对探活服务器回 HTTP ' + lastProxyStatus + '，未能确认' };
          }
          if (/没找到|没搜到|找不到|not found/i.test(detail)) {
            return { status: 'skipped',
              message: '用' + song + '测：音源后端没找到这首歌（' + detail + '），未能确认' };
          }
          if (isUpstreamTrouble(detail) || isUpstreamTrouble(lastProxyError)) {
            return { status: 'skipped',
              message: '用' + song + '测：探活服务器连不上音源后端（' + detail + '），未能确认' };
          }
          return { status: 'failed', message: '用' + song + '测：拿不到播放地址：' + detail };
        }
        if (!url || !String(url).trim()) {
          return { status: 'failed', message: '用' + song + '测：音源没有返回有效地址' };
        }
        let verdict;
        for (let attempt = 0; ; attempt++) {
          try {
            verdict = await trackedDeps.media(url, durationMS(hit));
          } catch (err) {
            if (attempt === 0 && remaining() > 3000) {
              await new Promise((resolve) => setTimeout(resolve, 900));
              continue;
            }
            return { status: 'skipped',
              message: '用' + song + '测：播放地址验活请求失败（' + oneLine(err.message) + '），未能确认' };
          }
          const upstreamFlake = !verdict.ok && (verdict.kind === 'timeout' ||
            verdict.kind === 'network' ||
            (verdict.kind === 'dead' && (verdict.status >= 500 ||
              isEgressRefusal(verdict.status))));
          if (upstreamFlake && attempt === 0 && remaining() > 3000) {
            await new Promise((resolve) => setTimeout(resolve, 900));
            continue;
          }
          break;
        }
        if (verdict.ok) return { status: 'ok', message: '用' + song + '测的，' + okMessage };
        const detail = verdict.message || '播放地址已失效';
        if (verdict.kind === 'timeout' || verdict.kind === 'network' ||
            (verdict.kind === 'dead' && (verdict.status >= 500 ||
              isEgressRefusal(verdict.status)))) {
          return { status: 'skipped',
            message: '用' + song + '测：探活服务器验地址时' + detail + '，未能确认' };
        }
        return { status: 'failed', dead: true, message: '用' + song + '测：' + detail };
      };

      const searchable = platforms.filter((p) => p !== 'qs' &&
        (sources[p].actions.includes('search') || sources[p].actions.includes('musicSearch')));
      if (searchable.length) {
        // Several keywords in turn: a source that simply has no 晴天 must
        // not be condemned. But a backend that errors the same way twice
        // will not recover on keyword three; stop and fall through to the
        // playback tracks below instead of burning the whole budget.
        // Every searchable platform, not just the first two
        // alphabetically: a source declaring kg/kw/tx search was
        // condemned on kg+kw alone while tx search was never tried.
        // The total budget, verify-attempt cap and unconfirmed cap
        // below still bound the work.
        for (const platform of searchable) {
          let searchErrors = 0, searched = 0;
          for (const keyword of PROBE_KEYWORDS) {
            if (remaining() <= 0 || verifyAttempts >= MAX_VERIFY_ATTEMPTS || unconfirmedAttempts >= 3) break;
            let hits = [], error = null;
            lastProxyStatus = 0; lastProxyError = '';
            for (let attempt = 0; attempt < 2; attempt++) {
              try {
                const reply = await call(platform, 'search', { keyword, page: 1, limit: 20 });
                hits = (reply.results || []).filter((r) => r && typeof r === 'object');
                if (hits.length) break;
                if (attempt === 0 && keyword === PROBE_KEYWORDS[0]) continue;
                break;
              } catch (err) {
                // A verified-dead address from an earlier
                // platform is stronger evidence than this
                // platform's probe-environment limit.
                if (unsupported(err)) return deadFailure ? strip(deadFailure) : skippedCrypto;
                if (isEnvError(err.message)) return deadFailure ? strip(deadFailure) : skippedEnv;
                if (/不支持|not support|unsupported/i.test(err.message || '')) {
                  try {
                    const reply = await call(platform, 'musicSearch', { keyword, page: 1, limit: 20 });
                    hits = (reply.results || []).filter((r) => r && typeof r === 'object');
                  } catch (err2) {
                    if (unsupported(err2)) return deadFailure ? strip(deadFailure) : skippedCrypto;
                    if (isEnvError(err2.message)) return deadFailure ? strip(deadFailure) : skippedEnv;
                    error = oneLine(err2.message);
                  }
                } else {
                  error = oneLine(err.message);
                }
                break;
              }
            }
            searched++;
            if (error) {
              searchErrors++;
              if (isUpstreamTrouble(error) || lastProxyStatus >= 500 ||
                  isEgressRefusal(lastProxyStatus)) {
                record({ status: 'skipped',
                  message: platform + ' 搜歌时探活服务器连不上音源后端（' + error + '），未能确认' });
              } else if (/没找到|没搜到|未找到|找不到|not found|no results/i.test(error)) {
                record({ status: 'skipped',
                  message: platform + ' 搜「' + keyword + '」没找到结果，未能确认' });
              } else {
                record({ status: 'failed',
                  message: platform + ' 搜「' + keyword + '」失败：' + error });
              }
              if (searchErrors >= 2) break;
              continue;
            }
            const usable = hits.filter((h) => musicInfo(platform, h));
            if (!usable.length) continue;
            const hit = usable.find((h) => String(h.name || '').includes(keyword)) || usable[0];
            const verdict = await verify(platform, hit, '搜到 ' + hits.length + ' 首，地址可播');
            if (verdict && verdict.status === 'ok') return strip(verdict);
            record(verdict);
          }
          if (!deadFailure && !scriptFailure && searched > 0 && !unconfirmed) {
            record({ status: 'skipped',
              message: platform + ' 搜歌没找到结果（试了' + PROBE_KEYWORDS.join('、') + '），未能确认' });
          }
        }
        // Search alone never condemns or clears a source that also
        // declares musicUrl platforms: fall through to preset tracks.
        const hasPlayback = platforms.some((p) => p !== 'qs' &&
          sources[p].actions.includes('musicUrl'));
        if (!hasPlayback) return strip(best());
      }

      // Playback tracks: one per platform in turn (round-robin), so a
      // single dead platform cannot eat the budget before others are tried.
      const trackLists = [];
      for (const platform of platforms) {
        if (platform === 'qs' || !sources[platform].actions.includes('musicUrl')) continue;
        const tracks = (PRESET_TRACKS[platform] || []).slice();
        if (platform === 'wy' && trackedDeps.catalog && remaining() > 0) {
          // wy has a single preset track; every other platform
          // gets two chances before a dead verdict. Top it up
          // from the catalog with a second keyword when the
          // first hit is the preset song itself (or missing), so
          // one copyright-dead song cannot condemn the source.
          for (const keyword of ['晴天', '七里香']) {
            if (tracks.length >= 2 || remaining() <= 0) break;
            try {
              const hit = await Promise.race([
                trackedDeps.catalog(keyword),
                new Promise((resolve) => setTimeout(() => resolve(null), 5000)),
              ]);
              if (hit && !tracks.some((t) => String(t.id) === String(hit.id))) tracks.push(hit);
            } catch (err) { /* catalog is best-effort */ }
          }
        }
        if (tracks.length) trackLists.push([platform, tracks]);
      }
      let tried = false;
      for (let round = 0; ; round++) {
        let anyThisRound = false;
        for (const [platform, tracks] of trackLists) {
          if (round >= tracks.length) continue;
          if (remaining() <= 0 || verifyAttempts >= MAX_VERIFY_ATTEMPTS || unconfirmedAttempts >= 3) break;
          anyThisRound = true;
          tried = true;
          const verdict = await verify(platform, tracks[round], '拿到播放地址，可播');
          if (verdict && verdict.status === 'ok') return strip(verdict);
          record(verdict);
        }
        if (!anyThisRound || remaining() <= 0 || verifyAttempts >= MAX_VERIFY_ATTEMPTS || unconfirmedAttempts >= 3) break;
      }
      if (!tried && !deadFailure && !scriptFailure && !unconfirmed) {
        return { status: 'skipped', message: '探活没找到可测的歌，未能确认' };
      }
      return strip(best());
    };

    let budgetTimer = null;
    const signal = options && options.signal;
    let onAbort = null;
    try {
      const racers = [
        run(),
        new Promise((resolve) => {
          budgetTimer = setTimeout(() => resolve({
            status: 'skipped',
            message: '探活超时（' + Math.round(totalBudgetMs / 1000) + ' 秒内没探完），未能确认',
          }), totalBudgetMs);
        }),
      ];
      if (signal) {
        racers.push(new Promise((resolve) => {
          const stopped = { status: 'skipped', message: '已停止探活，未能确认' };
          if (signal.aborted) resolve(stopped);
          else {
            // Removed in finally: a batch reuses one signal
            // for every source, and each finished probe left
            // its listener (and worker closure) on it.
            onAbort = () => resolve(stopped);
            signal.addEventListener('abort', onAbort, { once: true });
          }
        }));
      }
      const verdict = await Promise.race(racers);
      return { ...verdict, capabilities };
    } catch (err) {
      if (isEnvError(err && err.message)) return { ...skippedEnv, capabilities };
      return { status: 'skipped', message: '探活未完成（' + oneLine(err && err.message) + '），未能确认', capabilities };
    } finally {
      if (budgetTimer) clearTimeout(budgetTimer);
      if (signal && onAbort) signal.removeEventListener('abort', onAbort);
      worker.terminate();
    }
  }

  /* Batch probe queue: at most `concurrency` tasks in flight (3 keeps a
     40-source list well under the server probe-proxy rate limit, since
     each probe is seconds of search/musicUrl/media round trips and one
     source is capped at TOTAL_BUDGET_MS; the admin UI runs 2 with a
   stagger). shouldStop() is checked before
     taking the next item, so stopping lets in-flight probes finish and
     drops the rest of the queue. Task results carry a verdict status
     (ok/failed/skipped); a throwing task counts as failed. onProgress
     receives a fresh summary after every completion. */
  async function runBatch(items, task, options) {
    const opts = options || {};
    const wanted = Number.isFinite(opts.concurrency)
      ? Math.floor(opts.concurrency) : 3;
    const concurrency = Math.max(1, Math.min(wanted, items.length || 1));
    const summary = { total: items.length, done: 0, ok: 0, failed: 0, skipped: 0, stopped: false };
    let next = 0;
    const runner = async (slot) => {
      // Stagger starts so concurrent probes do not hit the same upstream
      // backends in the same instant.
      if (slot && opts.startDelayMs) {
        await new Promise((resolve) => setTimeout(resolve, slot * opts.startDelayMs));
      }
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
        // A throwing progress callback must not reject the
        // batch while sibling runners keep probing.
        if (opts.onProgress) {
          try { opts.onProgress({ ...summary }); } catch (err) {}
        }
      }
    };
    await Promise.all(Array.from({ length: concurrency }, (_, slot) => runner(slot)));
    if (opts.shouldStop && opts.shouldStop()) summary.stopped = true;
    return summary;
  }

  /* Capability label shared by the imported list and the repo probe log:
     支持搜索 (any platform declares search/musicSearch) vs 仅换地址,
     platform names, and the best declared quality by tokenOrder. Returns
     null for unknown (no capabilities observed yet). */
  const PLATFORM_NAMES = { wy: '网易云', tx: 'QQ音乐', kg: '酷狗', kw: '酷我', mg: '咪咕', qs: '汽水' };
  function capabilitySummary(capabilities) {
    if (!capabilities || typeof capabilities !== 'object') return null;
    const platforms = Object.keys(PLATFORM_NAMES).filter((p) => capabilities[p]);
    if (!platforms.length) return null;
    const list = (value) => Array.isArray(value) ? value : [];
    const searchable = platforms.some((p) => {
      const actions = list(capabilities[p] && capabilities[p].actions);
      return actions.includes('search') || actions.includes('musicSearch');
    });
    const bestQuality = TOKEN_ORDER.slice().reverse().find((token) =>
      platforms.some((p) => list(capabilities[p] && capabilities[p].qualitys).includes(token))) || null;
    const parts = [searchable ? '支持搜索' : '仅换地址',
                   platforms.map((p) => PLATFORM_NAMES[p]).join('/')];
    if (bestQuality) parts.push('最高 ' + bestQuality);
    return { searchable, platforms, bestQuality, text: parts.join(' · ') };
  }

  const api = { probeScript, runBatch, capabilitySummary };
  if (typeof window !== 'undefined') window.ImunProbe = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
