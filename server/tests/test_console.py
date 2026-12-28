"""Complete admin exercise in a fresh worker with a temporary SQLite DB."""
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import unittest


class ConsoleTest(unittest.TestCase):
    def test_isolated_console(self):
        with tempfile.TemporaryDirectory() as root:
            subprocess.run([sys.executable,'-B',str(Path(__file__).resolve())],check=True,
                           cwd=Path(__file__).resolve().parents[1],
                           env={**os.environ,'DATABASE_URL':f'sqlite:///{root}/ops.db','REGISTER_ENABLED':'true',
                                'JWT_SECRET':secrets.token_urlsafe(44),'TEST_OPERATOR_DIR':root})


def exercise():
    from time import time
    import json
    import sqlite3
    from fastapi.testclient import TestClient
    from app.main import app
    from app.db import SessionLocal,engine
    from app.admin_auth import digest
    from app.ops import Operator
    from app import licensed
    from app.catalog import PROVIDERS
    from unittest.mock import AsyncMock,patch
    from app.schemas import CatalogItem, CatalogDetail
    root=Path(os.environ['TEST_OPERATOR_DIR'])
    assert Path(engine.url.database)==root/'ops.db'
    licensed.ROOT=root
    code=secrets.token_urlsafe(24)
    admin_password=secrets.token_hex(8)
    headers={'X-Imun-Console':'1','Origin':'https://testserver'}
    base='/admin/api/'
    with TestClient(app,base_url='https://testserver') as c:
        from app.ops import runtime as _rt7; _rt7.controls.registration = True  # round7 fail-closed
        assert c.get('/admin/').status_code==200
        assert c.get('/admin/app.js').status_code==200
        assert c.get('/admin/screen.css').status_code==200
        assert c.get(base+'session').json()=={'initialized':False,'authenticated':False}
        assert c.get(base+'overview').status_code==401
        assert c.post(base+'activate',json={'code':code,'password':admin_password},headers=headers).status_code==403
        with SessionLocal() as db:
            db.add(Operator(id=1,password_hash='',activation_digest=digest(code),valid_until=int(time())+600));db.commit()
        account={'email':'admin-test@example.com','password':secrets.token_urlsafe(20)}
        user=c.post('/v1/auth/register',json=account).json()
        auth={'Authorization':'Bearer '+user['access_token']}
        assert c.get(base+'users',headers=auth).status_code==401
        assert c.post(base+'activate',json={'code':code,'password':admin_password},headers=headers).status_code==200
        assert c.post(base+'activate',json={'code':code,'password':admin_password},headers=headers).status_code==403
        assert c.get(base+'session').json()['authenticated']
        assert c.post(base+'cache',json={}).status_code==403
        assert c.post(base+'cache',json={},headers={**headers,'Origin':'https://other.example'}).status_code==403
        def post(path,body=None):
            r=c.post(base+path,json={} if body is None else body,headers=headers)
            assert r.status_code==200,(path,r.status_code)
            return r.json()
        info=c.get(base+'overview').json()
        assert info['users']==1 and info['traffic'][-1]['requests']>=1
        # Failure composition: only App /v1 routes are counted (admin and
        # probe-proxy traffic never enter Traffic), broken down by code.
        assert isinstance(info['today_error_breakdown'], list)
        assert all(set(e)=={'code','route','count','at'} and e['route'].startswith('/v1')
                   for e in info['today_error_breakdown'])
        assert c.get(base+'users?q=admin-test').json()['total']==1
        controls=info['settings']
        def delta(before,**changes):
            return dict(expected={k:before[k] for k in changes},changes=changes)
        post('settings',delta(controls,registration=False))
        off=post('settings',delta(controls,netease=False,netease_licensed=False))
        assert not off['registration']
        assert c.post(base+'settings',headers=headers,json=delta(controls,registration=True)).status_code==409
        assert c.post('/v1/auth/register',json=account).status_code==403
        assert c.get('/v1/catalog/playlists?provider=netease').status_code==503
        assert c.post(base+'settings',headers=headers,json=delta(off,netease=True,netease_licensed=True)).status_code==409
        export={'provider':'netease','reference':'test-export','expires':'2099-05-01T00:00:00Z',
                'playlists':[{'provider':'netease','id':'83','title':'Example','items':[
                     {'id':'23','title':'Sample','provider':'netease','kind':'song','metadata':{'album':'Sample','extra':'omit'}}]}]}
        document=root/'netease.json'
        document.write_text(json.dumps(export))
        licensed.reload_exports()
        post('settings',delta(off,netease=True,netease_licensed=True))
        assert c.get('/v1/catalog/playlists?provider=netease').json()[0]['track_count']==1
        match=c.get('/v1/catalog/search/songs?q=sample&provider=netease',headers=auth).json()
        assert len(match)==1 and match[0]['metadata']=={'album':'Sample'}
        assert c.get('/v1/catalog/playlists/netease/83').json()['items'][0]['id']=='23'
        export['expires']='2000-01-01T00:00:00Z'
        document.write_text(json.dumps(export))
        licensed.reload_exports()
        assert c.get('/v1/catalog/playlists/netease/83').status_code==503
        post('settings',delta(controls,shelf_seconds=827))
        post('settings',delta({**off,'netease':True,'netease_licensed':True},netease=True,netease_licensed=False,registration=True))
        post('users/1/state',{'active':False})
        assert c.get('/v1/me/favorites',headers=auth).status_code==401
        post('users/1/state',{'active':True})
        assert c.get('/v1/me/favorites',headers=auth).status_code==401
        assert c.post('/v1/auth/login',json=account).status_code==200
        reset=secrets.token_urlsafe(16)
        post('users/1/password',{'password':reset})
        assert c.post('/v1/auth/login',json=account).status_code==401
        assert c.post('/v1/auth/login',json={**account,'password':reset}).status_code==200
        with patch.object(PROVIDERS['netease'],'playlists',AsyncMock(return_value=[CatalogItem(id='2',provider='netease',title='A',kind='playlist')])), patch.object(PROVIDERS['netease'],'playlist',AsyncMock(return_value=CatalogDetail(provider='netease',id='2'))):
            assert post('providers/netease/check')['status']=='empty'
            song=CatalogItem(provider='netease',kind='song',id='123',title='A')
            PROVIDERS['netease'].playlist.return_value=CatalogDetail(provider='netease',id='2',items=[song])
            assert post('providers/netease/check')['ok']
        events=c.get(base+'logs?kind=events').json()
        assert events['items'] and events['total']>=len(events['items'])
        # total feeds the 异常接口 fold summary （共 N 条）.
        errors=c.get(base+'logs?kind=errors').json()
        assert errors['total']==len(errors['items']) or errors['pages']>1
        assert set(errors)=={'page','pages','total','items'}
        old=c.get(base+'logs?kind=errors&day=2000-01-01').json()
        assert old['items']==[] and old['total']==0
        post('cache')
        details=post('backup')
        with sqlite3.connect(root/'backups'/details['file']) as db:
            assert db.execute('pragma integrity_check').fetchone()[0]=='ok'
            assert db.execute('select count(*) from imun_admin_sessions').fetchone()[0]==0
        for length in (9,129):
            assert c.post(base+'password',headers=headers,json={'current':admin_password,'password':'a'*length}).status_code==422
        old_password=admin_password
        admin_password=secrets.token_hex(9)
        post('password',{'current':old_password,'password':admin_password})
        post('logout')
        assert c.get(base+'users').status_code==401
        assert c.post(base+'login',headers=headers,json={'password':old_password}).status_code==401
        post('login',{'password':admin_password})
        assert c.get(base+'overview').status_code==200
        post('settings',delta({'shelf_seconds':827},shelf_seconds=828))
    with TestClient(app,base_url='https://testserver') as c:
        post('login',{'password':admin_password})
        again=c.get(base+'overview')
        assert again.json()['providers']['netease']['probe']['ok']
        assert again.json()['settings']['shelf_seconds']==828
        assert not any(v in again.text for v in (code,admin_password,account['password'],reset))
        print('Admin access, state, login, isolation, backup, cache, controls and restart OK')


if __name__=='__main__' and 'TEST_OPERATOR_DIR' in os.environ:
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
    exercise()
