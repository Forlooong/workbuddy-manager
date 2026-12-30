"""Fork safeguards. All upstream responses are local fixtures."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from email.utils import formatdate
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from server import config, db, keysvc, security
from server.custom import credit_hold, diagnostics, stream_result, task_gate
from server.routers import accounts, anthropic, gateway, logs, media, responses
from server.services import accountrisk, credits, tencent


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.object(config, 'DB_PATH', Path(self.tmp) / 'sample.db'))
        self.enterContext(mock.patch.object(db, '_conn', None))
        self.addCleanup(db.connect().close)
        self.app = FastAPI()
        for router in (gateway.router, anthropic.router, responses.router, media.router,
                       diagnostics.router, logs.router):
            self.app.include_router(router)
        self.app.dependency_overrides[security.current_user] = lambda: {'username': 'admin', 'role': 'admin'}
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)
        self.key = keysvc.create_key('fixture', daily_quota_credit=20)
        self.headers = {'Authorization': 'Bearer ' + self.key['key']}

    def pending(self):
        return db.query_one('SELECT count(*) AS n FROM credit_inflight')['n']

    def used(self):
        return keysvc.daily_credit_used(self.key['id'])


class VideoCatalog(Fixture):
    view = '/v1/models?view=video_capabilities'

    def setUp(self):
        super().setUp()
        from server.tests.test_video_capability import FULL
        self.cap = dict(FULL, complete=True, internal='private-value')
        self.data = [
            {'id': 'cn:demo-video', 'video_generation': True, 'name': 'private-title'},
            {'id': 'cn:demo-chat', 'video_generation': False},
            {'id': 'cn:demo-other', 'video_generation': True},
            {'id': 'global:demo-video', 'video_generation': True},
        ]
        self.catalog = {
            'source': 'tencent', 'via': 'private-account', 'errors': ['private-message'],
            'cached': True, 'cache_age': 12, 'partial': False,
            'models': [
                {'id': 'demo-video', 'generation_kind': 'video', 'video_capability': self.cap,
                 'is_default_video': True, 'sensitive': 'private-note'},
                {'id': 'demo-other', 'generation_kind': 'video', 'video_capability': self.cap},
                {'id': 'demo-chat', 'generation_kind': ''},
                {'id': 'not-in-list', 'generation_kind': 'video', 'video_capability': self.cap},
            ]
        }
        self.models = self.enterContext(mock.patch.object(
            gateway.modelcatalog, 'catalog', return_value=self.catalog))
        self.upstream = {'is_default': True, 'base_url': 'https://example.invalid'}
        self.enterContext(mock.patch.object(gateway, '_upstream_for', return_value=(self.upstream, None)))
        self.enterContext(mock.patch.object(gateway, '_upstream_headers', return_value={}))
        self.calls = []

        def fetch(req):
            self.calls.append((req.method, req.url.path))
            return httpx.Response(200, json={'object': 'list', 'data': self.data})

        self.enterContext(mock.patch.object(
            gateway.grouppool, 'upstream_client',
            side_effect=lambda *a, **kw: httpx.AsyncClient(transport=httpx.MockTransport(fetch))))
        self.headers = self.headers_for(['demo-video'])

    def headers_for(self, models):
        k = keysvc.create_key('video test', models=models, realm='cn')
        return {'Authorization': 'Bearer ' + k['key']}

    def test_scoped_read_only_view_no_private_metadata_or_chat_changes(self):
        self.assertEqual(self.client.get(self.view).status_code, 401)
        self.models.assert_not_awaited()
        self.assertEqual(self.calls, [])
        res = self.client.get(self.view, headers=self.headers)
        self.assertEqual(res.status_code, 200)
        doc = res.json()
        self.assertEqual(doc['video_catalog'], 1)
        self.assertEqual(doc['cache_age'], 12)
        self.assertTrue(doc['cached'])
        self.assertFalse(doc['partial'])
        self.assertEqual([m['id'] for m in doc['data']], ['demo-video'])
        self.assertEqual(doc['data'][0]['video_capability']['maxReferenceImages'], self.cap['maxReferenceImages'])
        self.assertTrue(doc['data'][0]['is_default_video'])
        self.assertNotIn('private', res.text)
        self.models.assert_awaited_once_with('cn', force=False)
        self.assertEqual(self.calls, [('GET', '/v1/models')])
        self.assertEqual(self.pending(), 0)
        self.assertEqual(self.used(), 0)
        for extra in ({}, {'anthropic-version': '2023-06-01'}):
            normal = self.client.get('/v1/models', headers={**self.headers, **extra})
            self.assertEqual(normal.status_code, 200)
            self.assertNotIn('video_catalog', normal.text)
            self.assertNotIn('video_capability', normal.text)

    def test_scoped_empty_and_retired_models_are_meaningful(self):
        r = self.client.get(self.view, headers=self.headers_for(['demo-chat']))
        self.assertEqual(r.json()['data'], [])
        self.assertFalse(r.json()['partial'])
        self.models.assert_not_awaited()
        self.catalog['models'] = self.catalog['models'][1:]
        r = self.client.get(self.view, headers=self.headers)
        self.assertEqual(r.json()['data'], [])
        self.assertFalse(r.json()['partial'])
        self.data.clear()
        self.assertEqual(self.client.get(self.view, headers=self.headers).status_code, 503)

    def test_no_cross_group_fallback_or_force_refresh(self):
        self.upstream.update(is_default=False, id=42)
        res = self.client.get(self.view, headers=self.headers)
        self.assertEqual(res.status_code, 403)
        self.models.assert_not_awaited()
        from server.custom import shared_pool
        with mock.patch.object(shared_pool, 'member', return_value=True):
            res = self.client.get(self.view + '&force=true', headers=self.headers)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.json()['data']), 1)
        self.models.assert_awaited_once_with('cn', force=False)

    def test_invalid_or_partial_capabilities_are_not_authoritative(self):
        for patch in ({'source': 'upstream'}, {'partial': True}, {'models': []}):
            self.models.return_value = {**self.catalog, **patch}
            answer = self.client.get(self.view, headers=self.headers).json()
            self.assertTrue(answer['partial'])
            self.assertIsNone(answer['data'][0]['video_capability'])
        self.models.return_value = self.catalog
        for broken in ({'complete': False}, {'resolutions': ['private-value']},
                       {'aspectRatios': ['private-value']}, {'maxReferenceVideos': -1},
                       {'audioMode': 'private-value'}, {'maxSeconds': 1000000}):
            with mock.patch.dict(self.cap, broken):
                answer = self.client.get(self.view, headers=self.headers)
                self.assertTrue(answer.json()['partial'])
                self.assertIsNone(answer.json()['data'][0]['video_capability'])
                self.assertNotIn('private', answer.text)
        self.models.side_effect = TimeoutError('private-value')
        r = self.client.get(self.view, headers=self.headers)
        self.assertTrue(r.json()['partial'])
        self.assertNotIn('private', r.text)

    def test_alias_and_actual_target_share_permissions(self):
        db.set_setting('model_map', {'movie': 'demo-video'})
        r = self.client.get(self.view, headers=self.headers_for(['movie']))
        self.assertEqual([m['id'] for m in r.json()['data']], ['movie'])
        self.assertNotIn('demo-video', r.text)
        self.assertTrue(r.json()['data'][0]['video_capability']['complete'])
        db.set_setting('model_map', {'demo-video': 'global:demo-video'})
        self.assertEqual(self.client.get(self.view, headers=self.headers).json()['data'], [])

    def test_realms_cannot_mix_and_quota_limits_still_apply(self):
        k = keysvc.create_key('world', realm='global')
        headers = {'Authorization': 'Bearer ' + k['key']}
        r = self.client.get(self.view, headers=headers)
        self.models.assert_awaited_once_with('global', force=False)
        self.assertEqual([m['id'] for m in r.json()['data']], ['global:demo-video'])
        db.set_setting('model_map', {'global:demo-video': 'demo-video'})
        self.assertEqual(self.client.get(self.view, headers=headers).json()['data'], [])
        k = keysvc.create_key('limited', daily_quota_credit=1)
        keysvc.touch(k, '127.0.0.1', 1, 1)
        r = self.client.get(self.view, headers={'Authorization': 'Bearer ' + k['key']})
        self.assertEqual(r.status_code, 429)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.models.await_count, 1)
        self.assertEqual(self.pending(), 0)

    def test_discrete_seconds_and_one_incomplete_model(self):
        cap = dict(self.cap, supportedSeconds=[10, 5, 10])
        cap.pop('minSeconds')
        cap.pop('maxSeconds')
        self.catalog['models'][0]['video_capability'] = cap
        self.catalog['models'][1]['video_capability'] = None
        doc = self.client.get(self.view, headers=self.headers_for([])).json()
        self.assertTrue(doc['partial'])
        self.assertEqual(doc['data'][0]['video_capability']['supportedSeconds'], [5, 10])
        self.assertIsNone(doc['data'][1]['video_capability'])
        self.assertEqual(len(doc['data']), 2)


class CreditGuard(Fixture):
    def test_parallel_admission_and_exact_settlement(self):
        keysvc.touch(self.key, '127.0.0.1', 1, 19.5)
        requests = [(SimpleNamespace(scope={}), dict(self.key)) for _ in range(12)]
        with ThreadPoolExecutor(max_workers=12) as workers:
            results = list(workers.map(lambda pair: credit_hold.reserve(*pair), requests))
        self.assertEqual(results.count(None), 1)
        self.assertEqual({r.code for r in results if r}, {'daily_credit_inflight'})
        self.assertEqual(self.used(), 19.5)
        req, key = requests[results.index(None)]
        self.assertEqual(self.pending(), 1)
        keysvc.touch(key, '127.0.0.1', 100, .25)
        self.assertEqual(self.pending(), 0)
        credit_hold.release(req.scope)
        self.assertEqual(self.used(), 19.75)
        self.assertIsNone(credit_hold.reserve(req, key))
        self.assertEqual(self.client.get('/v1/usage', headers=self.headers).status_code, 200)
        credit_hold.release(req.scope)

    def test_inflight_across_midnight_expiry_and_rollback(self):
        epoch = datetime.fromisoformat('2020-11-03T15:59:59+00:00').timestamp()
        req = SimpleNamespace(scope={})
        with mock.patch.object(time, 'time', return_value=epoch):
            keysvc.touch(self.key, '127.0.0.1', 2, 19.8)
            self.assertIsNone(credit_hold.reserve(req, self.key))
        with mock.patch.object(time, 'time', return_value=epoch + 5):
            keysvc.touch(self.key, '127.0.0.1', 1, 1.23)
            self.assertAlmostEqual(self.used(), 1.23)
            self.assertEqual(self.pending(), 0)
            self.assertIsNone(credit_hold.reserve(SimpleNamespace(scope={}), self.key))
        self.assertIsNone(credit_hold.reserve(SimpleNamespace(scope={}), self.key))
        self.assertEqual(self.pending(), 1)
        db.execute("""CREATE TRIGGER fail BEFORE INSERT ON api_key_daily_credit
                       BEGIN SELECT RAISE(ABORT,'test'); END""")
        with self.assertRaises(Exception):
            keysvc.touch(self.key, '127.0.0.1', 1, 1)
        self.assertEqual(self.pending(), 1)

    def test_daily_check_and_incomplete_or_deleted_logs_never_repair(self):
        today = datetime.now(diagnostics.DAILY_TIMEZONE).date()
        gateway._record(self.key, '127.0.0.1', 'm', 'm', 200, 200000, 2, 8, None, None, True,
                        first_token=123, usage={'credit': 2.5, 'prompt_cache_hit_tokens': 190000})
        gateway._record(self.key, '127.0.0.1', 'm', 'm', 200, 20, 2, 8, None, None, True,
                        first_token=14, stream_outcome='missing_usage')
        self.assertEqual(diagnostics.reconcile(today)['incomplete'], 1)
        stats = diagnostics.stats()
        self.assertEqual(stats['missing'], 1)
        self.assertEqual(stats['long']['first_token_p95'], 123)
        self.assertEqual(stats['short']['count'], 1)
        self.assertEqual(stats['long']['hit_rate'], 95)
        db.execute('DELETE FROM request_logs')
        self.assertEqual(diagnostics.reconcile(today)['mismatches'], 1)
        self.assertEqual(self.used(), 2.5)
        with mock.patch.object(db, 'add_request_log', side_effect=RuntimeError):
            gateway._record(self.key, '127.0.0.1', 'm', 'm', 200, 1, 1, 1, None, None, True, credit=1)
        self.assertEqual(self.used(), 3.5)
        self.assertEqual(diagnostics.reconcile(today)['incomplete'], 1)

    def test_runtime_is_admin_only_and_whitelisted(self):
        self.app.dependency_overrides[security.current_user] = lambda: {'role': 'viewer'}
        with mock.patch.object(security, 'load_users', return_value={}):
            self.assertIn(self.client.get('/api/logs/runtime').status_code, (401, 403))
        self.app.dependency_overrides[security.require_admin] = lambda: {'role': 'admin'}
        self.assertIsNone(diagnostics.runtime({'connected': True}))
        fake = {'connected': True, 'fork_runtime': {
            'tasks429': 2, 'source': 'abcdef123456', 'schedule': {'activity': False, 'extra': 'sensitive'},
            'gateway401': 1, 'unknown': 'sensitive'}, 'accounts': ['sensitive']}
        with mock.patch.object(diagnostics.wb2api, 'get_status', return_value=fake):
            r = self.client.get('/api/logs/runtime')
        self.assertEqual(r.status_code, 200)
        self.assertNotIn('sensitive', r.text)
        self.assertEqual(r.json()['go']['schedule'], {'activity': False})


class Wire:
    def __init__(self, payload=b'', status=200, **headers):
        self.payload = payload
        self.status_code = status
        self.headers = httpx.Headers(headers)
        self.text = self.payload.decode() if isinstance(payload, bytes) else ''
        self.calls = self.closed = 0
        self.raise_on_close = self.fail = False

    def build_request(self, *a, **kw):
        return object()

    async def send(self, req, **kwargs):
        self.calls += 1
        if self.fail:
            raise httpx.ConnectTimeout('fixture')
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def post(self, *args, **kwargs):
        self.calls += 1
        return self

    def json(self):
        return json.loads(self.text)

    async def aiter_bytes(self):
        if isinstance(self.payload, Exception):
            raise self.payload
        yield self.payload[:12]
        yield self.payload[12:]

    async def aclose(self):
        self.closed += 1
        if self.raise_on_close:
            raise RuntimeError('fixture')


CONTENT = b'data: {"choices":[{"delta":{"content":"yes"}}]}\n\n'
FEE = b'data: {"choices":[],"usage":{"prompt_tokens":11,"completion_tokens":2,"credit":0.75}}\n\n'
DONE = b'data: [DONE]\n\n'
PATHS = {
    '/v1/chat/completions': {'messages': [{'role': 'user', 'content': 'test'}]},
    '/v1/messages': {'max_tokens': 5, 'messages': [{'role': 'user', 'content': 'test'}]},
    '/v1/responses': {'input': 'test'},
}


class StreamGuard(Fixture):
    def send(self, path, wire, stream=True):
        with mock.patch.object(gateway.grouppool, 'upstream_client', return_value=wire):
            return self.client.post(path, headers=self.headers, json={
                'stream': stream, 'model': 'glm-5.2', **PATHS[path]})

    def test_valid_retry_after_for_503(self):
        for path in PATHS:
            for stream in [False, True]:
                for code, expected in [('upstream_gateway_paused', '35'), ('unrelated', '35')]:
                    with self.subTest(path=path, stream=stream, code=code):
                        body = {'error': {'code': code, 'message': 'wait 35 seconds'}}
                        wire = Wire(json.dumps(body).encode(), 503, **{'retry-after': '35'})
                        wire.raise_on_close = True
                        r = self.send(path, wire, stream)
                        self.assertEqual(r.status_code, 503)
                        self.assertEqual(r.headers.get('retry-after'), expected)
                        self.assertIn('35', r.text)
                        self.assertEqual(self.pending(), 0)
        for value in ('0', '1.2', '86401', '-1'):
            wire = Wire(b'', 503, **{'retry-after': value})
            self.assertFalse(gateway._http_failure(wire, {'error': {'code': 'upstream_gateway_paused'}}).headers)

    def test_stream_outcomes_and_closing_all_protocols(self):
        for path in PATHS:
            for data, outcome in [
                (CONTENT + FEE + DONE, 'complete'),
                (CONTENT + DONE, 'missing_usage'),
                (CONTENT, 'interrupted'),
                (CONTENT + b'data: {"error":{"code":"upstream_truncated"}}\n\n' + DONE, 'interrupted'),
                (CONTENT + b'data: {"error":{"message":"oops"}}\n\n' + DONE, 'stream_error'),
                (DONE, 'empty'),
            ]:
                with self.subTest(path=path, outcome=outcome):
                    wire = Wire(data)
                    wire.raise_on_close = True
                    r = self.send(path, wire)
                    self.assertEqual(r.status_code, 200)
                    if path.endswith('completions'):
                        self.assertEqual(r.content, data)
                    record = db.query_one('SELECT status,stream_outcome FROM request_logs ORDER BY id DESC')
                    self.assertEqual(record['status'], 502 if b'"error"' in data else 200)
                    self.assertEqual(record['stream_outcome'], outcome)
                    self.assertEqual(self.pending(), 0)
                    self.assertEqual(wire.calls, 1)
                    self.assertEqual(wire.closed, 2)
        self.assertAlmostEqual(self.used(), 2.25)
        response = self.client.get('/api/logs?status=error')
        self.assertEqual(response.json()['total'], 12)

    def test_same_frame_fee_and_error_settles_once(self):
        data = CONTENT + b'data: {"error":{"message":"partial"},"usage":{"credit":0.625}}\n\n' + DONE
        for path in PATHS:
            self.send(path, Wire(data))
            row = db.query_one('SELECT credit,stream_outcome FROM request_logs ORDER BY id DESC')
            self.assertEqual(row['credit'], .625)
            self.assertEqual(row['stream_outcome'], 'stream_error')
        self.assertAlmostEqual(self.used(), .625 * 3)

    def test_init_and_stream_timeout_release(self):
        for path in PATHS:
            wire = Wire()
            wire.fail = True
            resp = self.send(path, wire)
            self.assertEqual(resp.status_code, 502)
            self.assertEqual(self.pending(), 0)
            with self.assertRaises(Exception):
                self.send(path, Wire(httpx.ReadTimeout('test')))
            self.assertEqual(self.pending(), 0)
            self.assertEqual(db.query_one('SELECT stream_outcome FROM request_logs ORDER BY id DESC')[0], 'timeout')

        self.assertEqual(diagnostics.stats()['outcomes']['timeout'], 6)

    def test_no_iteration_and_disconnect_before_first_chunk(self):
        async def check(path, fail_at):
            body = json.dumps({'stream': True, 'model': 'glm-5.2', **PATHS[path]}).encode()
            scope = {'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.4'},
                     'method': 'POST', 'http_version': '1.1', 'path': path, 'scheme': 'http',
                     'headers': [(b'content-type', b'application/json'),
                                 (b'authorization', self.headers['Authorization'].encode())],
                     'query_string': b'', 'client': ('127.0.0.1', 9999)}
            sent = False

            async def receive():
                nonlocal sent
                if sent:
                    await asyncio.Event().wait()
                sent = True
                return {'type': 'http.request', 'body': body, 'more_body': False}

            async def send(msg):
                if msg['type'] == fail_at:
                    self.assertEqual(self.pending(), 1)
                    raise OSError('disconnected')

            wire = Wire(CONTENT + FEE + DONE)
            with mock.patch.object(gateway.grouppool, 'upstream_client', return_value=wire):
                with self.assertRaises(Exception):
                    await self.app(scope, receive, send)
            self.assertEqual(self.pending(), 0)
            self.assertEqual(wire.closed, 2)
            self.assertEqual(db.query_one('SELECT stream_outcome FROM request_logs ORDER BY id DESC')[0], 'cancelled')

        for path in PATHS:
            for event in ('http.response.start', 'http.response.body'):
                with self.subTest(path=path, event=event):
                    asyncio.run(check(path, event))


class CoordinationWire(Fixture):
    def test_incomplete_gateway_status_does_not_authorize_coordination(self):
        group = {'is_default': True, 'base_url': 'http://localhost/', 'api_key': 'fixture'}
        def serve(req):
            self.assertEqual(req.url.path, '/status')
            return httpx.Response(200, json={'fork_runtime': {'coordination': True}})
        def client(*args, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(serve))
        with mock.patch.object(config, 'http_client', side_effect=client):
            request = {'op': 'checkin', 'uid': 'fixture'}
            self.assertIsNone(asyncio.run(task_gate.exchange(group, request)))

    def test_only_advertised_coordinator_receives_requests(self):
        group = {'is_default': True, 'base_url': 'http://localhost/', 'api_key': 'fixture'}
        observed = []
        active = False

        def serve(req):
            self.assertEqual(req.headers['Authorization'], 'Bearer fixture')
            observed.append(req.url.path)
            if req.url.path == '/status':
                return httpx.Response(200, json={'accounts': [], 'total': 0,
                                                 'fork_runtime': {'coordination': active}})
            self.assertEqual(req.url.path, '/admin/task-coordination')
            self.assertEqual(set(json.loads(req.content)), {'op', 'uid'})
            return httpx.Response(200, json={'lease': '42'})

        def client(*args, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(serve))

        with mock.patch.object(config, 'http_client', side_effect=client):
            request = {'op': 'checkin', 'uid': 'fixture'}
            self.assertIsNone(asyncio.run(task_gate.exchange(group, request)))
            active = True
            self.assertEqual(asyncio.run(task_gate.exchange(group, request)), {'lease': '42'})
            self.assertEqual(observed, ['/status', '/status', '/admin/task-coordination'])
            observed.clear()
            probe = task_gate.capability(group, {'connected': True, 'fork_runtime': {'coordination': True}})
            request = {'op': 'balance', 'uid': 'fixture'}
            self.assertEqual(asyncio.run(task_gate.exchange(group, request, probe=probe)), {'lease': '42'})
            active = False
            other = dict(group, base_url='http://localhost:9010/')
            self.assertIsNone(asyncio.run(task_gate.exchange(other, request, probe=probe)))
            self.assertEqual(observed, ['/admin/task-coordination', '/status'])


class TaskGuard(Fixture):
    def setUp(self):
        super().setUp()
        self.directory = Path(self.tmp) / 'group'
        self.directory.mkdir()
        self.uid = 'fixture-user'
        self.raw = {'account': {'uid': self.uid}, 'auth': {'accessToken': 'fixture', 'realm': 'cn'}}
        self.auth = accounts._auth_dict(self.raw, self.directory)
        self.group = {'id': 0, 'auth_dir': str(self.directory), 'is_default': True, 'base_url': 'http://localhost'}
        self.enterContext(mock.patch.object(accounts, '_group', return_value=self.group))
        self.enterContext(mock.patch.object(accountrisk, '_group', return_value=self.group))
        self.enterContext(mock.patch.object(accounts, '_load', return_value=self.raw))
        self.enterContext(mock.patch.object(accounts.wb2api, 'read_account_file', return_value=self.raw))
        self.enterContext(mock.patch.object(accounts.wb2api, 'list_auth_accounts', return_value=[
            {'uid': self.uid, 'file': 'workbuddy-fixture.json'}]))
        self.enterContext(mock.patch.object(accounts.wb2api, 'get_status', return_value={'connected': True, 'accounts': []}))
        self.wire = Wire(b'private payload', 429, **{'retry-after': '45000'})
        self.local = self.enterContext(mock.patch.object(config, 'http_client', return_value=self.wire))
        self.feedback = []
        self.state = {'lease': '1'}

        async def exchange(group, payload, *, probe=None):
            self.assertEqual(group, self.group)
            self.assertEqual(self.uid, payload['uid'])
            self.feedback.append(payload)
            if payload['op'] == 'finish':
                return {'ok': True}
            if payload['op'] in ('pause_all', 'resume_all'):
                return {'ok': True, 'paused': payload['op'] == 'pause_all'}
            return self.state

        self.gate = self.enterContext(mock.patch.object(task_gate, 'exchange', side_effect=exchange))
        self.enterContext(mock.patch.object(tencent.checkinstatus, '_cache', {}))
        credits.invalidate(self.uid)
        self.addCleanup(credits.invalidate, self.uid)

    def test_manual_batch_login_personal_and_enterprise_429(self):
        self.assertEqual(asyncio.run(accounts.account_checkin('workbuddy-fixture.json'))['code'], 429)
        asyncio.run(accounts.checkin_all())
        self.assertEqual(self.wire.calls, 1)  # batch sees the cached status
        self.assertEqual(asyncio.run(accounts.auth_poll('fixture-state')), {'status': 'invalid'})
        self.assertEqual(self.wire.calls, 1)
        self.assertEqual([x['op'] for x in self.feedback], ['checkin', 'finish'] * 2)
        self.assertEqual(self.feedback[1]['result'], 'limited')
        self.assertEqual(self.feedback[1]['wait'], 45000)
        self.assertNotEqual(self.feedback[3]['result'], 'success')
        self.feedback.clear()

        asyncio.run(accounts.account_credits('workbuddy-fixture.json', force=True))
        asyncio.run(accounts.query_account_credits(None, force=True))
        self.assertEqual(self.wire.calls, 2)  # manual refresh also respects the wait
        asyncio.run(tencent.fetch_credits(dict(self.auth, enterprise_id='fixture')))
        self.assertEqual(self.wire.calls, 3)
        self.assertEqual([x['op'] for x in self.feedback], ['balance', 'finish'] * 2)
        for x in self.feedback[1::2]:
            self.assertEqual((x['result'], x['wait']), ('limited', 45000))
        self.assertNotIn('private payload', repr(self.feedback))
        self.assertNotIn('access_token', repr(self.feedback))

    def test_pause_between_balance_paths_stops_fallback(self):
        async def first(*args, **kwargs):
            task_gate.remember(self.directory, self.uid, True)
            return httpx.Response(404)

        with mock.patch.object(self.wire, 'post', side_effect=first) as post, \
                mock.patch.object(tencent, 'billing_paths', return_value=['/one', '/two']):
            self.assertFalse(asyncio.run(tencent.fetch_credits(self.auth))[0])
            self.assertEqual(post.await_count, 1)
            self.assertEqual(self.feedback[-1]['result'], 'failed')

    def test_wait_done_and_coordinator_failure_block_without_dispatch(self):
        self.state = {'wait': 333}
        self.assertEqual(asyncio.run(accounts.account_checkin('workbuddy-fixture.json'))['code'], 429)
        self.assertIn('333', asyncio.run(accounts.account_credits('workbuddy-fixture.json', True))['message'])
        self.state = {'done': True}
        self.assertEqual(asyncio.run(tencent.checkin(self.auth))[0], 10001)
        self.gate.side_effect = task_gate.Unavailable()
        self.assertFalse(asyncio.run(tencent.fetch_credits(self.auth))[0])
        self.assertEqual(self.wire.calls, 0)

    def test_full_pause_survives_status_outage_and_cannot_be_cleared_by_legacy_action(self):
        body = {'uid': self.uid, 'paused': True}
        with mock.patch.object(security, 'audit'):
            asyncio.run(accounts.account_full_pause('workbuddy-fixture.json', body))
            self.assertTrue(task_gate.paused(self.directory, self.uid))
            self.assertTrue(accountrisk.paused_cached(self.uid, self.directory))
            self.assertFalse(asyncio.run(accounts.account_checkin('workbuddy-fixture.json'))['ok'])
            self.assertFalse(asyncio.run(accounts.account_credits('workbuddy-fixture.json', True))['ok'])
            self.assertFalse(asyncio.run(tencent.refresh_token(dict(self.auth, refresh_token='fixture')))[0])
            self.assertFalse(asyncio.run(tencent.refresh_token(dict(
                self.auth, refresh_token='fixture', _risk_cached=True)))[0])
            self.assertEqual(self.wire.calls, 0)
            with mock.patch.object(accounts.wb2api, 'read_account_file_any', return_value=self.raw):
                with self.assertRaises(HTTPException):
                    asyncio.run(accounts.account_set_disabled('workbuddy-fixture.json', {'disabled': False}))
            asyncio.run(accounts.account_full_pause('workbuddy-fixture.json', dict(body, paused=False)))
        self.assertFalse(task_gate.paused(self.directory, self.uid))
        self.assertFalse(accounts._checkin_block_reason({'manual_disabled': True}, single=True))
        self.assertTrue(accounts._checkin_block_reason(
            {'manual_disabled': True, 'manual_reason': task_gate.REASON}, single=True))
        replies = [httpx.Response(200, json={'code': 0, 'data': {'active': True, 'today_checked_in': False}}),
                   httpx.Response(200, json={'code': 0})]
        with mock.patch.object(self.wire, 'post', side_effect=replies) as post:
            self.assertEqual(asyncio.run(tencent.checkin(self.auth))[0], 0)
            self.assertEqual(post.await_count, 2)
            self.assertIn('checkin-activity-status', post.await_args_list[0].args[0])
            self.assertIn('daily-checkin', post.await_args_list[1].args[0])
        self.assertEqual(self.feedback[-1]['result'], 'success')

    def test_pause_protects_cooling_state_and_moves(self):
        task_gate.remember(self.directory, self.uid, True)
        state = Path(self.tmp) / 'fixture-state.json'
        value = {'accounts': {self.uid: {'manual_disabled': True, 'manual_reason': task_gate.REASON}}}
        state.write_text(json.dumps(value), encoding='utf8')
        wb = accounts.wb2api
        with mock.patch.object(wb, 'read_account_file_any', return_value=self.raw), \
                mock.patch.object(wb, 'upstream_state_file', return_value=state), \
                mock.patch.object(wb, '_set_upstream_running') as stop:
            with self.assertRaises(HTTPException):
                asyncio.run(accounts.account_force_cooling('workbuddy-fixture.json', {'duration_seconds': 120}))
            stop.assert_not_called()
            with self.assertRaises(ValueError):
                wb.set_account_cooling_state(self.uid, '2099-01-01T00:00:00+00:00')
            self.assertEqual(json.loads(state.read_bytes()), value)
        dst = Path(self.tmp) / 'other'
        dst.mkdir()
        src = self.directory / 'workbuddy-fixture.json'
        src.write_text(json.dumps(self.raw), encoding='utf8')
        with mock.patch.object(accounts, '_group', side_effect=[self.group, dict(
                self.group, id=1, name='other', auth_dir=str(dst))]):
            with self.assertRaises(HTTPException) as result:
                asyncio.run(accounts.account_move(src.name, {'to_upstream_id': 1}))
            self.assertEqual(result.exception.status_code, 409)
            self.assertTrue(src.is_file())
            self.assertFalse((dst / src.name).exists())

    def test_retry_after_http_date_and_cancel_release(self):
        self.wire.text = '{"retry_policy":{"retry_after":38700}}'
        self.wire.headers.clear()
        asyncio.run(tencent.fetch_credits(self.auth))
        self.assertEqual(self.feedback[-1]['wait'], 38700)
        self.wire.text = ''
        self.wire.headers['retry-after'] = formatdate(time.time() + 7200, usegmt=True)
        asyncio.run(tencent.fetch_credits(self.auth))
        self.assertTrue(7199 <= self.feedback[-1]['wait'] <= 7200)
        self.wire.post = mock.AsyncMock(side_effect=asyncio.CancelledError)
        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(tencent.checkin(self.auth))
        self.assertEqual(self.feedback[-1]['result'], 'failed')


class SharedPoolTest(Fixture):
    def setUp(self):
        super().setUp()
        import os
        from server import upstreamsvc
        from server.services import accountcache
        self.enterContext(mock.patch.dict(os.environ, WB_SHARED_AUTH_DIR='', WB_SHARED_GROUP_ID=''))
        self.env = os.environ
        self.svc = upstreamsvc
        self.a = Path(self.tmp).resolve() / 'first'
        self.b = self.a.with_name('second')
        self.a.mkdir()
        self.b.mkdir()
        self.enterContext(mock.patch.object(config, 'AUTH_DIR', self.a))
        self.enterContext(mock.patch.object(config, 'WB2API_BASE', 'http://127.0.0.1:12345'))
        self.group = upstreamsvc.create_upstream('second', config.WB2API_BASE, auth_dir=str(self.b))
        self.gid = self.group['id']
        self.addCleanup(accountcache.clear)
        for directory, uid in ((self.a, 'one'), (self.b, 'two')):
            tencent.write_auth_file(dict(uid=uid, access_token='fixture', expires_at=int(time.time())+3600), directory)
        self.status = dict(connected=True, fork_runtime=dict(shared_pool=True, coordination=True),
                           accounts=[dict(uid=x, credits=i, disabled=False, manual_disabled=False,
                                          cooling=False, realm='cn') for i, x in enumerate(('one', 'two'), 1)])
        self.enterContext(mock.patch.object(accounts.wb2api, 'get_status', return_value=self.status))
        self.env['WB_SHARED_AUTH_DIR'] = str(self.b)
        self.env['WB_SHARED_GROUP_ID'] = str(self.gid)

    def test_opt_in_and_routing(self):
        s = self.svc
        key = {'upstream_id': self.gid}
        self.assertFalse(s.uses_local_group_pool(self.group))
        for item in [self.key, key, {}]:
            self.assertTrue(s.resolve_for_key(item)['is_default'])
        self.assertTrue(s.uses_local_group_pool(dict(self.group, id=self.gid + 1)))
        self.assertTrue(s.uses_local_group_pool(dict(self.group, api_key='other')))
        self.env['WB_SHARED_AUTH_DIR'] = str(self.a)
        with self.assertRaises(s.UpstreamUnavailable):
            s.resolve_for_key(key)
        self.env['WB_SHARED_AUTH_DIR'] = ''
        self.assertEqual(s.resolve_for_key(key)['id'], self.gid)
        self.assertTrue(s.uses_local_group_pool(self.group))

    def test_separate_management_one_pool(self):
        from server.routers import balance
        from server.services import creditqueue
        for gid, uid in ((None, 'one'), (self.gid, 'two')):
            listing = asyncio.run(accounts.list_accounts(gid, {}))
            self.assertTrue(listing['shared_pool'] and listing['full_pause_supported'])
            self.assertFalse(listing['local_group_pool'])
            self.assertEqual([a['uid'] for a in listing['accounts'] if a['in_pool']], [uid])
        self.assertEqual(set(balance._local_members(str(self.a), 'cn')), {'one', 'two'})
        with mock.patch.object(balance, '_pool_cache', {}):
            self.assertEqual(asyncio.run(balance._pool_credits(self.key, 'cn')), 3)
        [(group, reason)] = creditqueue._groups()
        self.assertTrue(group['is_default'] and not reason)
        async def read():
            cycle = creditqueue._Round(group, creditqueue._plan(), False, None)
            with mock.patch.object(cycle, 'check'):
                return await cycle.read()
        both = asyncio.run(read())
        self.assertEqual(set(both), {'one', 'two'})
        self.assertEqual(both['two']['_shared_dir'], str(self.b))
        self.assertFalse(creditqueue._same_identity(both['one'], dict(both['one'], _shared_dir=str(self.b))))

    def test_queue_rechecks_the_credential_in_the_shared_directory(self):
        asyncio.run(self._check_shared_queue())

    async def _check_shared_queue(self):
        from server.services import creditqueue
        [(group, _)] = creditqueue._groups()
        cycle = creditqueue._Round(group, creditqueue._plan(), False, mock.AsyncMock())
        with mock.patch.object(cycle, 'check'), mock.patch.object(
                credits, 'get_credits', return_value=(True, 10, '', False, None, [])) as query:
            cycle.accounts = await cycle.read()
            account = cycle.accounts['two']
            self.assertTrue(await cycle.balance(account))
            auth = query.await_args.args[0]
            self.assertEqual(Path(auth['_risk_auth_dir']), self.b)
            self.assertTrue(auth['_strict_credits'])
            cycle.check_sessions(cycle.accounts, {'two'})
            path = self.b / account['file']
            path.write_bytes(path.read_bytes() + b' ')
            with self.assertRaises(creditqueue._Pause):
                cycle.check_sessions(cycle.accounts, {'two'})
            with self.assertRaises(creditqueue._Pause):
                await cycle.balance(account)
            query.assert_awaited_once()

    def test_group_protection_and_duplicate(self):
        from server.routers import upstreams
        for patch in [dict(auth_dir=str(self.a)), dict(enabled=False), dict(api_key='other'),
                      dict(base_url='http://127.0.0.1:6789'), dict(container='other')]:
            with self.assertRaises(ValueError):
                self.svc.update_upstream(self.gid, patch)
        self.assertEqual(self.svc.update_upstream(self.gid, {'name': 'renamed'})['name'], 'renamed')
        with self.assertRaises(ValueError):
            self.svc.create_upstream('third', config.WB2API_BASE, auth_dir=str(self.b))
        with self.assertRaises(HTTPException) as raised:
            upstreams.delete_upstream(self.gid, None, {})
        self.assertEqual(raised.exception.status_code, 409)
        path = tencent.find_auth_file_for_uid('two', self.b)
        path.rename(path.with_suffix('.json.disabled'))
        with self.assertRaisesRegex(ValueError, '共享池'):
            tencent.write_auth_file({'uid': 'two'}, self.a)
        self.assertIsNone(tencent.find_auth_file_for_uid('two', self.a))

    def test_login_alert_transient_and_recoverable(self):
        from server.custom import shared_pool
        import hashlib
        shared_pool.initialize()
        f = self.b / '.shared-login-holds'
        credits.note_session_failure('two', self.b)
        self.assertEqual(json.loads(f.read_bytes()), {})
        credits.note_session_failure('two', self.b)
        self.assertEqual(list(json.loads(f.read_bytes())), [hashlib.sha256(b'two').hexdigest()])
        self.status['accounts'][1].update(disabled=True, disabled_reason='manager:needs_relogin')
        row = asyncio.run(accounts.list_accounts(self.gid, {}))['accounts'][0]
        self.assertTrue(row['needs_relogin'] and not row['disabled'])
        credits.clear_session_dead('two', self.b)
        self.assertEqual(json.loads(f.read_bytes()), {})
        self.env['WB_SHARED_GROUP_ID'] = '999'
        with self.assertRaises(ValueError):
            shared_pool.initialize()

    def test_cooling_uses_selected_directory(self):
        with mock.patch.object(accounts.wb2api, 'force_clear_account_cooling',
                               return_value=(True, '', {})) as clear:
            name = tencent.find_auth_file_for_uid('two', self.b).name
            bound = asyncio.run(accounts.account_clear_cooling(name, self.gid, {}))
            self.assertTrue(bound['ok'])
            clear.assert_awaited_once_with('two')
            with self.assertRaises(HTTPException):
                asyncio.run(accounts.account_clear_cooling(name, None, {}))
            self.assertEqual(clear.await_count, 1)

    def test_risk_events_keep_source(self):
        with mock.patch.object(accountrisk, 'classify_task', return_value=('token_refresh', 429)), \
                mock.patch.object(accountrisk, 'pause_refresh') as pause:
            asyncio.run(accountrisk.handle_tasks([dict(uid='two', ts=int(time.time())+1)], self.a))
            self.assertEqual(pause.await_args.args, ('two', self.b))
        with mock.patch.object(accountrisk, 'observe_pause') as observe:
            asyncio.run(accountrisk.paused_targets(self.a))
            self.assertEqual([c.args[1]['uid'] for c in observe.call_args_list], ['one'])
