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

    def _account_with_verify(self, poll_payloads):
        acc = make_account(poll_payloads)
        acc.launched = []
        acc._launch_verification = acc.launched.append
        return acc

    def test_2046_starts_verification_then_repolls_with_biz(self):
        acc = self._account_with_verify([
            {'message': 'error', 'data': {
                'error_code': 2046, 'verify_from': 'verify',
                'url': 'https://lf3-static.bytetos.com/obj/verify.js',
                'biz_params': {'scene': 'qr', 'token': 'must-not-leak'},
                'event_params': '{"verify_reason":"risk"}'}},
            {'message': 'success', 'data': {
                'status': '3', 'error_code': 0,
                'session_cookie': 'sessionid_ss=fake-session'}},
        ])
        result = asyncio.run(acc.check())
        self.assertEqual(result['status'], 'verification_required')
        self.assertTrue(result['verify'])
        self.assertEqual(acc.verify_state, 'running')
        self.assertEqual(len(acc.launched), 1)
        self.assertEqual(acc.launched[0]['url'],
                         'https://lf3-static.bytetos.com/obj/verify.js')
        # While running, check stays in verification without re-polling.
        again = asyncio.run(acc.check())
        self.assertEqual(again['status'], 'verification_required')
        self.assertEqual(len(acc.captured), 1)
        # User completes the official challenge; next check re-polls the
        # same token with biz_params + isResend and connects.
        acc.verify_state = 'done'
        result = asyncio.run(acc.check())
        self.assertEqual(result['status'], 'connected')
        address, _method, _headers, body = acc.captured[1]
        self.assertIn('isResend=true', address)
        self.assertIn('scene=qr', body)
        self.assertNotIn('must-not-leak', body)

    def test_2046_verify_center_expands_pack_verify_ways(self):
        acc = self._account_with_verify([
            {'message': 'error', 'data': {
                'error_code': 2046, 'verify_from': 'verify_center',
                'biz_params': '{}'}},
            {'message': 'success', 'data': {
                'url': {'host': 'lf3-static.bytetos.com',
                        'path': '/obj/verify.js'},
                'biz_params': {'scene': 'center'}}},
        ])
        result = asyncio.run(acc.check())
        self.assertEqual(result['status'], 'verification_required')
        self.assertIn('/passport/safe/pack_verify_ways_data/',
                      acc.captured[1][0])
        self.assertEqual(acc.launched[0]['url'],
                         'https://lf3-static.bytetos.com/obj/verify.js')
        self.assertEqual(acc.verify_biz, {'scene': 'center'})

    def test_2046_rejects_non_official_verification_url(self):
        acc = self._account_with_verify([
            {'message': 'error', 'data': {
                'error_code': 2046, 'url': 'https://evil.example.com/x.js'}},
        ])
        result = asyncio.run(acc.check())
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(acc.launched, [])

    def test_verification_failed_or_cancelled_ends_flow(self):
        acc = self._account_with_verify([
            {'message': 'error', 'data': {
                'error_code': 2046,
                'url': 'https://lf3-static.bytetos.com/obj/verify.js'}},
        ])
        asyncio.run(acc.check())
        acc.verify_state = 'cancelled'
        acc.verify_message = '安全验证未完成，可以重新扫码。'
        result = asyncio.run(acc.check())
        self.assertEqual(result['status'], 'failed')

    def test_verification_url_and_params_shapes(self):
        url = QishuiAccount._verification_url
        self.assertEqual(url('/obj/v.js'), 'https://api.qishui.com/obj/v.js')
        self.assertIsNone(url('http://lf3-static.bytetos.com/v.js'))
        self.assertIsNone(url({'host': 'evil.com/x', 'path': '/v.js'}))
        params = QishuiAccount._verification_params
        self.assertEqual(params('{"a":1,"token":"x"}'), {'a': '1'})
        self.assertEqual(params('a=1&b=2'), {'a': '1', 'b': '2'})
        self.assertEqual(params({'aid': '386088'}, protecting=False),
                         {'aid': '386088'})


class FakeVerifyField:
    def __init__(self, page):
        self.page = page

    @property
    def first(self):
        return self

    async def click(self, timeout=None):
        self.page.focused = True

    async def press_sequentially(self, text, delay=None, timeout=None):
        if self.page.focused:
            self.page.value += text

    async def input_value(self, timeout=None):
        return self.page.value

    async def evaluate(self, script, arg):
        self.page.value = arg


class FakeVerifyPage:
    """SMS verify page: typing only lands once the field is focused."""

    def __init__(self, has_field=True):
        self.value = ''
        self.focused = False
        self.has_field = has_field
        self.keyboard = self

    async def evaluate(self, script, arg=None):
        return self.has_field

    def locator(self, selector):
        return FakeVerifyField(self)

    async def press(self, key):
        if key == 'Backspace' and self.focused:
            self.value = ''

    async def type(self, text, delay=None):
        if self.focused:
            self.value += text


class VerifyTextInputTest(unittest.TestCase):
    def _account(self, page):
        acc = QishuiAccount()
        acc.verify_state = 'running'
        acc.verify_page = page
        return acc

    def test_text_event_focuses_field_and_reports_filled(self):
        page = FakeVerifyPage()
        result = asyncio.run(self._account(page).verify_input(
            [{'t': 'text', 'text': '123456'}]))
        self.assertTrue(result['filled'])
        self.assertEqual(page.value, '123456')

    def test_text_event_without_field_reports_unfilled(self):
        page = FakeVerifyPage(has_field=False)
        result = asyncio.run(self._account(page).verify_input(
            [{'t': 'text', 'text': '123456'}]))
        self.assertFalse(result['filled'])
        self.assertIn('没能', result['message'])


if __name__ == '__main__':
    unittest.main()
