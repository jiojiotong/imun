"""Qishui QR login: session_cookie injection + verify/save path.

Regression for 2026-12-18 02:50: phone confirmed, poll answered 2156,
soft-verify /luna/pc/me answered 1000016 in a loop because the session
arrives as data.session_cookie, which the server never injected into
the browser context.
"""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from app import account_qishui
from app.account_qishui import QishuiAccount


class FakeResponse:
    def __init__(self, status, payload):
        self.status = status
        self._payload = payload

    async def json(self):
        return self._payload


class FakeRequest:
    def __init__(self, context):
        self.context = context

    async def get(self, url, **kwargs):
        names = {c['name'] for c in self.context.jar}
        if names & {'sessionid', 'sessionid_ss'}:
            return FakeResponse(200, {'my_info': {'id': 12345, 'nickname': '测试用户'},
                                      'status_code': 0})
        return FakeResponse(200, {'status_code': 1000016, 'status_info': {}})


class FakeContext:
    def __init__(self):
        self.jar = [{'name': 'passport_csrf_token', 'value': 'csrf',
                     'domain': '.qishui.com'}]
        self.request = FakeRequest(self)

    async def add_cookies(self, cookies):
        for cookie in cookies:
            self.jar = [c for c in self.jar if c['name'] != cookie['name']]
            self.jar.append(cookie)

    async def cookies(self):
        return list(self.jar)

    async def storage_state(self, path):
        Path(path).write_text(json.dumps({'cookies': self.jar}))


def make_account(poll_payloads):
    acc = QishuiAccount()
    acc.context = FakeContext()
    acc.page = object()
    acc.token = 'qr-token'
    import time
    acc.expires = time.time() + 300
    responses = list(poll_payloads)

    async def fake_open():
        return None

    acc.captured = []

    async def fake_passport(address, method='POST', headers=None, body=None):
        acc.captured.append((address, method, headers or {}, body))
        payload = responses.pop(0)
        return {'status': 200, 'text': json.dumps(payload)}

    acc._open = fake_open
    acc._passport = fake_passport
    return acc


class QishuiLoginTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_state = account_qishui.STATE
        self.old_dir = account_qishui.STATE_DIR
        account_qishui.STATE_DIR = Path(self.tmp.name)
        account_qishui.STATE = Path(self.tmp.name) / 'qishui' / 'state.json'

    def tearDown(self):
        account_qishui.STATE = self.old_state
        account_qishui.STATE_DIR = self.old_dir
        self.tmp.cleanup()

    def test_2156_with_session_cookie_verifies_and_saves(self):
        acc = make_account([
            {'message': 'error', 'data': {
                'error_code': 2156,
                'session_cookie': 'sessionid_ss=fake-session; sid_guard=guard; evil=1'}},
        ])
        result = asyncio.run(acc.check())
        self.assertEqual(result['status'], 'connected')
        self.assertEqual(result['nickname'], '测试用户')
        self.assertTrue(acc.has_session_cookie)
        names = {c['name'] for c in acc.context.jar}
        self.assertIn('sessionid_ss', names)
        self.assertNotIn('evil', names)
        saved = json.loads(account_qishui.STATE.read_text())
        self.assertIn('sessionid_ss', {c['name'] for c in saved['cookies']})

    def test_confirmed_with_session_cookie_verifies(self):
        acc = make_account([
            {'message': 'success', 'data': {
                'status': '3', 'error_code': 0,
                'session_cookie': 'sessionid=fake-session; sid_guard=guard'}},
        ])
        result = asyncio.run(acc.check())
        self.assertEqual(result['status'], 'connected')

    def test_2156_without_session_stays_processing(self):
        acc = make_account([
            {'message': 'error', 'data': {'error_code': 2156}},
        ])
        result = asyncio.run(acc.check())
        self.assertEqual(result['status'], 'processing')
        self.assertFalse(acc.has_session_cookie)

    def test_poll_request_shape_matches_swift_client(self):
        import hashlib
        acc = make_account([
            {'message': 'success', 'data': {'status': 'new', 'error_code': 0}},
        ])
        asyncio.run(acc.check())
        address, method, headers, body = acc.captured[0]
        for needle in ('device_id=', 'install_id=', 'did=', 'iid=',
                       'device_platform=PC', 'version_code=3.5.2',
                       'account_sdk_source=web', 'biz_trace_id='):
            self.assertIn(needle, address)
        self.assertEqual(headers['X-Tt-Passport-Csrf-Token'], 'csrf')
        self.assertEqual(headers['X-Ss-Stub'],
                         hashlib.md5(body.encode()).hexdigest().upper())
        self.assertTrue(headers['X-Tt-Passport-Verify-Portrait'].endswith('.login'))
        self.assertIn('token=qr-token', body)

    def test_unscanned_still_waiting(self):
        acc = make_account([
            {'message': 'success', 'data': {'status': 'new', 'error_code': 0}},
        ])
        result = asyncio.run(acc.check())
        self.assertEqual(result['status'], 'waiting')


if __name__ == '__main__':
    unittest.main()
