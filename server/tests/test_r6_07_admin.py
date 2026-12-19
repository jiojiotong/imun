"""Round 6 deep audit passes 31-35 (admin console).

31 repo-list upgrade preview matching (ranked, ambiguity, branch
segment), version downgrade shapes; 32 probe verdict boundaries
(CSP refusal wordings, egress 401/403/429, searchable platforms
past the first two, wy second-track top-up); 33 settings
expected-type message, backup contents; 34 account polling
deadline handling in app.js (static shape; real browser still
required); 35 errors window upper bound, today breakdown by
code, zero-count failures, deleted-source health badge shape.
"""
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault('DATABASE_URL', 'sqlite://')
os.environ.setdefault('JWT_SECRET', secrets.token_urlsafe(44))

ROOT = Path(__file__).resolve().parents[1]


class RepoMatchTest(unittest.TestCase):
    def rows(self):
        return [
            SimpleNamespace(name='fish', version='0.9', enabled=True,
                            source_url=''),
            SimpleNamespace(
                name='fish_music', version='1.9.0', enabled=False,
                source_url='https://raw.githubusercontent.com/o/r/main/fish/1.9.0.js'),
        ]

    def test_exact_name_beats_prefix_regardless_of_order(self):
        from app.admin import _repo_existing_row
        rows = self.rows()
        item = {'name': 'fish', 'path': 'fish/latest.js'}
        # Exact header name is the row an import would upgrade.
        self.assertIs(_repo_existing_row(rows, item), rows[0])
        self.assertIs(_repo_existing_row(list(reversed(rows)), item),
                      rows[0])

    def test_ambiguous_prefix_names_no_row(self):
        from app.admin import _repo_match
        rows = [
            SimpleNamespace(name='kw_a', version='1', enabled=False,
                            source_url=''),
            SimpleNamespace(name='kw_b', version='2', enabled=True,
                            source_url=''),
        ]
        row, any_candidate = _repo_match(
            rows, {'name': 'kw', 'path': 'kw/latest.js'})
        self.assertIsNone(row)
        self.assertTrue(any_candidate)

    def test_branch_segment_is_not_a_directory_match(self):
        from app.admin import _repo_match
        rows = [SimpleNamespace(
            name='other', version='1', enabled=True,
            source_url='https://raw.githubusercontent.com/o/r/main/knife/1.0.js')]
        # A directory literally named like the branch must not
        # match every row imported from that branch.
        row, any_candidate = _repo_match(
            rows, {'name': 'main', 'path': 'main/latest.js'})
        self.assertIsNone(row)
        self.assertFalse(any_candidate)
        row, _ = _repo_match(rows, {'name': 'knife',
                                    'path': 'knife/latest.js'})
        self.assertIs(row, rows[0])

    def test_root_entry_gets_no_url_signal(self):
        from app.admin import _repo_match
        rows = [SimpleNamespace(
            name='other', version='1', enabled=True,
            source_url='https://raw.githubusercontent.com/o/r/main/fish.js')]
        row, any_candidate = _repo_match(
            rows, {'name': 'main', 'path': 'main.js'})
        self.assertIsNone(row)
        self.assertFalse(any_candidate)

    def test_downgrade_shapes(self):
        from app.admin import _downgrade_warning
        self.assertTrue(_downgrade_warning('1.10.0', '1.9.0')[0])
        self.assertFalse(_downgrade_warning('1.9.0', '1.10.0')[0])
        self.assertTrue(_downgrade_warning('1.2.3', '1.2')[0])
        self.assertFalse(_downgrade_warning('1.2', '1.2.0')[0])
        self.assertFalse(_downgrade_warning('', '1.0')[0])
        self.assertFalse(_downgrade_warning('1.0', '')[0])


class StatsShapeTest(unittest.TestCase):
    def test_sanitize_failures_drops_zero_counts(self):
        from app.ops import sanitize_failures
        cleaned = sanitize_failures(
            {'500 /v1/z': [0, 100], '401 /v1/a': [2, 90]})
        self.assertEqual(cleaned, {'401 /v1/a': [2, 90]})

    def test_console_static_shapes(self):
        app_js = (ROOT / 'app' / 'web' / 'app.js').read_text()
        # 34: active account status always schedules polling and
        # expires_in extends (never only sets once).
        self.assertIn('until=Math.max(until,', app_js)
        self.assertIn('else if(!until)until=Date.now()+180*1000', app_js)
        # 35: deleted sources badge as deleted, not suspected-dead.
        self.assertIn("s.in_library===false", app_js)
        self.assertIn('已删除', app_js)
        # 33: backup scope stated where the button is.
        self.assertIn('不含网易/汽水平台登录态', app_js)
        # 31: ambiguous repo preview wording.
        self.assertIn('item.ambiguous', app_js)


class IsolatedDbTest(unittest.TestCase):
    def test_overview_logs_settings_backup(self):
        with tempfile.TemporaryDirectory() as root:
            env = {**os.environ,
                   'DATABASE_URL': f'sqlite:///{root}/ops.db',
                   'JWT_SECRET': secrets.token_urlsafe(44),
                   'TEST_R6_07_DIR': root,
                   'PYTHONPATH': str(ROOT)}
            result = subprocess.run(
                [sys.executable, '-B', str(Path(__file__).resolve())],
                capture_output=True, text=True, timeout=120,
                cwd=ROOT, env=env)
            self.assertEqual(result.returncode, 0,
                             result.stdout + result.stderr)
            self.assertIn('r6-07 db OK', result.stdout)


def exercise_db():
    import sqlite3
    from datetime import datetime, timedelta
    from pathlib import Path as P
    from app import admin
    from app.db import (AudioSource, PlaybackLog, SessionLocal, User,
                        engine, init_db)
    from app.ops import LOCAL, AdminSession, Operator, Traffic

    root = P(os.environ['TEST_R6_07_DIR'])
    init_db(engine)
    today = datetime.now(LOCAL).date()
    with SessionLocal() as db:
        db.add(User(id=1, email='a@example.com', password_hash='x'))
        db.flush()
        db.add(Traffic(day=today.isoformat(), total=100, errors=9,
                       failures={'401 /v1/a': [5, 1000],
                                 '401 /v1/b': [3, 1001],
                                 '502 /v1/c': [1, 1002],
                                 '404 /v1/x': [50, 1003],
                                 '500 /v1/z': [0, 1004]}))
        db.add(Traffic(day=(today + timedelta(days=2)).isoformat(),
                       total=7, errors=7,
                       failures={'500 /v1/future': [7, 2000]}))
        db.add(Operator(id=1, password_hash='HASH',
                        activation_digest='act', valid_until=9999999999))
        db.add(AdminSession(digest='d' * 64, expires=9999999999))
        db.add(AudioSource(name='kept', script='x', version='1',
                           enabled=True, source_url=''))
        for i in range(12):
            db.add(PlaybackLog(
                user_id=1, title=f'song{i}', artist='a', platform='wy',
                source_name='gone', source_managed_id=9999,
                result='fail', reason='HTTP 410', quality='128k',
                duration_ms=100))
        db.commit()
    with SessionLocal() as db:
        overview = admin.overview(db)
        # 35: composition aggregated by code, zero/404 excluded.
        breakdown = {e['code']: e for e in overview['today_error_breakdown']}
        assert breakdown[401]['count'] == 8, breakdown
        assert breakdown[401]['route'] == '/v1/a', breakdown
        assert 500 not in breakdown and 404 not in breakdown, breakdown
        assert all(e['count'] > 0 for e in overview['errors'])
        # 35: default errors window excludes future-dated rows;
        # an explicit day still reaches them.
        logs = admin.logs('errors', page=1, db=db)
        assert all('future' not in e['route'] for e in logs['items']), logs
        future = admin.logs('errors', day=today + timedelta(days=2),
                            page=1, db=db)
        assert future['total'] == 1, future
        # 35: deleted source health is annotated, never suggested.
        health = admin.playback_log_list(page=1, db=db)['source_health']
        assert health and health[0]['in_library'] is False, health
        assert health[0]['enabled'] is None, health
        assert health[0]['suggest_disable'] is False, health
        # 33: wrong-typed expected is a type error, not a conflict.
        current = admin.controls()
        try:
            admin.save(admin.SettingsPatch(
                changes={'shelf_seconds': 301},
                expected={'shelf_seconds': float(current['shelf_seconds'])}),
                db)
            raise AssertionError('float expected accepted')
        except Exception as exc:
            assert getattr(exc, 'status_code', None) == 422, exc
        # 33: backup carries sources, drops admin sessions and
        # the activation code; platform cookies are not in the DB.
        out = admin.backup(db)
        with sqlite3.connect(root / 'backups' / out['file']) as backup:
            assert backup.execute(
                'select count(*) from audio_sources').fetchone()[0] == 1
            assert backup.execute(
                'select count(*) from imun_admin_sessions'
            ).fetchone()[0] == 0
            row = backup.execute(
                'select activation_digest, valid_until '
                'from imun_operator').fetchone()
            assert row == ('', 0), row
    print('r6-07 db OK')


NODE_SCRIPT = r"""
'use strict';
const fs = require('fs'), path = require('path'), vm = require('vm');
const assert = require('assert');
const root = process.argv[2];
global.Worker = class {
  constructor(url) {
    assert.ok(String(url).endsWith('probe-worker.js'));
    const code = fs.readFileSync(
      path.join(root, 'app/web/probe-worker.js'), 'utf8');
    const self = { setTimeout, clearTimeout, setInterval, clearInterval,
      TextEncoder, TextDecoder, atob, btoa, crypto: global.crypto,
      navigator: {}, console,
      postMessage: (m) => { if (this.onmessage) this.onmessage({data: m}); } };
    self.self = self; self.globalThis = self; this.self = self;
    vm.runInContext(code, vm.createContext(self));
  }
  postMessage(m) { if (this.self.onmessage) this.self.onmessage({data: m}); }
  terminate() {}
};
global.window = global;
const { probeScript } = require(path.join(root, 'app/web/probe.js'));
const header = '/*\n * @name x\n * @version 1\n */\n';
const mk = (sources, handler) => header +
  `const {EVENT_NAMES,on,send}=globalThis.lx;on(EVENT_NAMES.request,${handler});` +
  `send(EVENT_NAMES.inited,{sources:${JSON.stringify(sources)}});`;
const deps = (media, catalog) => ({
  proxy: async () => ({status: 200, headers: {}, body: '{}'}),
  media, catalog: catalog || (async () => null)});
(async () => {
  // 32: CSP refusal wordings are skipped, never failed.
  for (const msg of ['call to eval() blocked by CSP',
                     'new Function() blocked by CSP',
                     'Blocked a worker script from loading']) {
    const v = await probeScript(
      header + `throw new Error(${JSON.stringify(msg)});`,
      deps(async () => ({ok: true, message: 'ok'})));
    assert.strictEqual(v.status, 'skipped', msg + ' -> ' + v.status);
  }
  // 32: media 403/429 from the probe egress is unconfirmed.
  let script = mk({tx: {name: 'tx', type: 'music',
                        actions: ['musicUrl'], qualitys: ['128k']}},
                  `() => Promise.resolve('https://cdn.example/x.mp3')`);
  let v = await probeScript(script, deps(async () =>
    ({ok: false, kind: 'dead', status: 403, message: '后端错误（HTTP 403）'})));
  assert.strictEqual(v.status, 'skipped', JSON.stringify(v));
  // 31/32: wy playback-only gets a second catalog track when the
  // first catalog hit is the preset song itself.
  script = mk({wy: {name: 'wy', type: 'music',
                    actions: ['musicUrl'], qualitys: ['128k']}},
              `({info}) => Promise.resolve('https://cdn.example/' +
               info.musicInfo.id + '.mp3')`);
  const catalogCalls = [];
  v = await probeScript(script, deps(
    async (url) => url.includes('777')
      ? {ok: true, message: '地址可播'}
      : {ok: false, kind: 'dead', status: 410, message: '失效'},
    async (keyword) => { catalogCalls.push(keyword);
      return keyword === '晴天'
        ? {id: '186016', name: '晴天', singer: '周杰伦', duration_ms: 269000}
        : {id: '777', name: '七里香', singer: '周杰伦', duration_ms: 297000}; }));
  assert.strictEqual(v.status, 'ok', JSON.stringify(v));
  assert.deepStrictEqual(catalogCalls, ['晴天', '七里香']);
  // 32: searchable platforms past the first two are tried: kg/kw
  // search errors, tx search hit verifies (its preset tracks are
  // dead, so only the searched song can clear it).
  script = mk({
    kg: {name: 'kg', type: 'music', actions: ['search'], qualitys: []},
    kw: {name: 'kw', type: 'music', actions: ['search'], qualitys: []},
    tx: {name: 'tx', type: 'music', actions: ['search', 'musicUrl'],
         qualitys: ['128k']}},
    `({source, action}) => {
       if (source !== 'tx') throw new Error('backend broken ' + source);
       if (action === 'search')
         return Promise.resolve([{name: '晴天', singer: '周杰伦',
                                  id: 'searched', interval: '04:29'}]);
       return Promise.resolve('https://cdn.example/searched.mp3');
     }`);
  v = await probeScript(script, deps(async (url) =>
    url.includes('searched')
      ? {ok: true, message: '地址可播'}
      : {ok: false, kind: 'dead', status: 410, message: '失效'}));
  assert.strictEqual(v.status, 'ok', JSON.stringify(v));
  console.log('r6-07 node OK');
})().catch((err) => { console.error(err); process.exit(1); });
"""


class ProbeNodeTest(unittest.TestCase):
    def test_probe_verdict_boundaries(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('node not available')
        with tempfile.NamedTemporaryFile(
                'w', suffix='.js', delete=False) as handle:
            handle.write(NODE_SCRIPT)
            script = handle.name
        try:
            result = subprocess.run([node, script, str(ROOT)],
                                    capture_output=True, text=True,
                                    timeout=120)
        finally:
            os.unlink(script)
        self.assertEqual(result.returncode, 0,
                         result.stdout + result.stderr)
        self.assertIn('r6-07 node OK', result.stdout)


if __name__ == '__main__' and os.environ.get('TEST_R6_07_DIR'):
    exercise_db()
elif __name__ == '__main__':
    unittest.main()
