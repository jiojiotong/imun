import os
import secrets
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient


class ServiceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        from app.config import settings
        from pydantic import SecretStr
        settings.database_url = 'sqlite:///' + cls.tmp.name + '/test.db'
        settings.jwt_secret = SecretStr(secrets.token_urlsafe(42))
        from app.main import app
        from app.db import engine
        if engine.url.database != cls.tmp.name + '/test.db':
            raise RuntimeError('Tests must use a fresh process and an isolated database')
        cls.addClassCleanup(engine.dispose)
        cls.app = app

    def test_accounts_and_persistence(self):
        accounts = [dict(email=f'listener{i}@example.com', password=secrets.token_urlsafe(20)) for i in range(2)]
        path = '/v1/me/favorites'
        with TestClient(self.app) as c:
            from app.ops import runtime as _rt7; _rt7.controls.registration = True  # round7 fail-closed
            self.assertEqual(c.get(path).status_code, 401)
            self.assertEqual(c.get('/healthz').json()['ok'], True)
            invalid = c.post('/v1/auth/register', json={'email':'invalid','password':'bad-input'})
            self.assertEqual(invalid.status_code, 422)
            self.assertNotIn('bad-input', invalid.text)
            def auth(account, route='register'):
                r = c.post('/v1/auth/' + route, json=account)
                self.assertEqual(r.status_code, 200)
                return {'Authorization':'Bearer ' + r.json()['access_token']}
            a, b = map(auth, accounts)
            self.assertEqual(c.post('/v1/auth/register', json=accounts[0]).status_code, 409)
            self.assertEqual(c.post('/v1/auth/login', json={**accounts[0],'password':secrets.token_urlsafe(20)}).status_code, 401)
            for provider in ['qishui','netease']:
                for kind in ['song','radio','playlist','album','artist']:
                    record = {'kind':kind, 'provider':provider,'remote_id':'18446744073709551613',
                              'title':'测试歌曲','metadata':{'duration_ms':'228300'}}
                    first = c.post(path, headers=a, json=record)
                    self.assertEqual(first.status_code, 200)
                    self.assertEqual(first.json()['payload'],record['metadata'])
                    second = c.post(path, headers=a, json=record)
                    self.assertEqual(first.json(), second.json())
            # Unknown metadata keys are filtered, not rejected (same
            # sanitize-then-store rule as playlist songs): the url
            # never lands in the stored payload.
            filtered = c.post(path, headers=a, json={**record, 'metadata':{'url':'rejected'}})
            self.assertEqual(filtered.status_code,200)
            self.assertNotIn('url', filtered.json()['payload'])
            self.assertEqual(c.get(path,headers=b).json(),[])
            # Dig round 6 idempotent delete: another user's
            # favorite delete is 204 (desired state for B)
            # and deletes nothing -- A's 10 rows verified below.
            self.assertEqual(c.delete(path+'/'+str(first.json()['id']),headers=b).status_code,204)
        with TestClient(self.app) as c:
            again = auth(accounts[0],'login')
            rows = c.get(path,headers=again).json()
            self.assertEqual(len(rows),10)
            for row in rows:
                self.assertEqual(c.delete(path+'/'+str(row['id']), headers=again).status_code,204)
            self.assertEqual(c.get(path, headers=again).json(),[])

    def test_catalog(self):
        from app.catalog import PROVIDERS, _cache
        from app.schemas import CatalogItem
        from app.transport import UpstreamProviderError
        _cache.clear()
        with TestClient(self.app) as c:
            from app.ops import runtime as _rt7; _rt7.controls.registration = True
            reg = c.post('/v1/auth/register', json={
                'email': 'catalog@example.com',
                'password': secrets.token_urlsafe(20)})
            auth = {'Authorization': 'Bearer ' + reg.json()['access_token']}
            a = AsyncMock(return_value=[CatalogItem(id=str(i),provider='netease',kind='song',title='专辑') for i in (1,2)])
            b = AsyncMock(return_value=[CatalogItem(id='1',provider='qishui',kind='song',title='专辑')])
            from app import account_qishui
            with patch.object(PROVIDERS['netease'],'search_songs',a),patch.object(PROVIDERS['qishui'],'search_songs',b),patch.object(account_qishui,'search_songs',AsyncMock(return_value=None)):
                url='/v1/catalog/search/songs?q=测试%2B歌曲&limit=2'
                r=c.get(url, headers=auth)
                self.assertEqual([x['provider'] for x in r.json()],['netease','qishui','netease'])
                self.assertEqual(r.headers['X-Imun-More'],'1')
                c.get(url, headers=auth)
                a.assert_awaited_once_with('测试+歌曲',2,0)
                b.side_effect=UpstreamProviderError('qishui','unavailable')
                r=c.get(url+'&offset=2', headers=auth)
                self.assertEqual(r.headers['X-Imun-Unavailable'],'qishui')
                self.assertEqual(len(r.json()),2)
                a.side_effect=UpstreamProviderError('netease','unavailable')
                self.assertEqual(c.get(url+'&offset=4', headers=auth).status_code,502)
            self.assertEqual(c.get('/v1/catalog/playlists/netease/xyz').status_code,422)
            self.assertEqual(c.get('/v1/catalog/playlists?provider=bad').status_code,404)

    def test_music_index(self):
        from app.catalog import PROVIDERS, _cache, library
        from app.schemas import CatalogDetail, CatalogItem
        from app.transport import UpstreamProviderError
        song=CatalogItem(id='12323',provider='netease',kind='song',title='本地曲库验证')
        detail=CatalogDetail(id='345678',provider='netease',title='测试歌单',items=[song,song])
        url='/v1/catalog/playlists/netease/345678'
        with TestClient(self.app) as c, patch.object(PROVIDERS['netease'],'playlist',AsyncMock(return_value=detail)) as fetch:
            self.assertEqual(c.get(url).status_code,200)
            _cache.clear()
            # Detail refresh: once the response cache expires the
            # upstream is asked again. The 7-day index snapshot is
            # only the stale-if-error fallback; serving it fresh
            # hid platform playlist changes for a week.
            self.assertEqual([i['id'] for i in c.get(url).json()['items']],['12323','12323'])
            self.assertEqual(fetch.await_count,2)
            self.assertEqual(len(library.matches('netease','song',song.title,10,0)),1)
            self.assertEqual(c.get('/admin/api/library').status_code,401)
            # Upstream down: the stored snapshot still answers.
            _cache.clear()
            fetch.side_effect=UpstreamProviderError('netease','down',502)
            self.assertEqual([i['id'] for i in c.get(url).json()['items']],['12323','12323'])

    def test_qishui_stale(self):
        from app.catalog import _cache, runtime, PROVIDERS
        from app.schemas import CatalogDetail
        from app.transport import UpstreamProviderError
        import time
        url = '/v1/catalog/playlists/qishui/123456'
        with TestClient(self.app) as c, patch.object(PROVIDERS['qishui'], 'playlist', AsyncMock()) as fetch:
            fetch.side_effect = UpstreamProviderError('qishui','temporary',502)
            self.assertEqual(c.get(url).status_code,502)
            key = (runtime.version, 'qishui', 'detail', '123456')
            row = CatalogDetail(id='123456',provider='qishui')
            _cache[key] = time.monotonic()-1, row
            self.assertEqual(c.get(url).json()['id'],'123456')
            _cache[key] = time.monotonic()-3601, row
            self.assertEqual(c.get(url).status_code,502)
            _cache.pop(key,None)

    def test_qishui_public_playlist(self):
        from app.catalog import PROVIDERS, _cache
        _cache.clear()
        playlist = {'id': '7397123456789100001','public_title':'电音','count_tracks':2}
        def row(i):
            return {'entity':{'track_wrapper':{'track':{'name':'春日','id':str(i),'duration':218133,'artists':[{'name':'某某'}], 'extra':'private'}}}}
        pages = [{'playlist':playlist,'media_resources':[row(1)],'next_cursor':'1','has_more':True},
                 {'playlist':playlist,'media_resources':[row(1),row(2)]}]
        with TestClient(self.app) as c, patch.object(PROVIDERS['qishui'],'_read',AsyncMock(side_effect=pages)):
            response = c.get('/v1/catalog/playlists/qishui/'+playlist['id'])
            self.assertEqual(response.status_code,200)
            self.assertEqual([x['id'] for x in response.json()['items']],['1','2'])
            self.assertEqual(response.json()['items'][0]['duration_ms'],218133)
            self.assertNotIn('private', response.text)


if __name__ == '__main__':
    unittest.main()
