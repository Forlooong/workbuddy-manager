"""Reproduce group billing warnings and safe partial sums with synthetic accounts."""
import asyncio
import json
import time
from unittest import mock

import httpx

from server import db, config
from server.custom import pool_balance
from server.routers import accounts
from server.services import credits, tencent, wb2api
from server.tests.test_session_dead import _IsolatedDb


class BillingReviewTest(_IsolatedDb):
    def setUp(self):
        super().setUp()
        credits.invalidate()
        self.addCleanup(credits.invalidate)
        from pathlib import Path
        self.enterContext(mock.patch.object(config, 'AUTH_DIR', Path(self._tmp.name)))
        self.expiry = int(time.time()) + 86400
        self.rows = [{'uid': 'fixture'+str(i), 'file': f'workbuddy-{i}.json'} for i in range(10)]
        for row in self.rows:
            (config.AUTH_DIR / row['file']).write_text(json.dumps(self.read(row['file'], None)))
        self.uid = self.rows[0]['uid']
        self.calls = 0
        self.fault = 'gateway'
        self.enterContext(mock.patch.object(config, 'CREDITS_CONCURRENCY', 1))
        self.enterContext(mock.patch.object(accounts, '_group', return_value={}))
        self.enterContext(mock.patch.object(accounts, '_require_dir', return_value=config.AUTH_DIR))
        self.enterContext(mock.patch.object(wb2api, 'list_auth_accounts', side_effect=lambda *_: self.rows))
        self.enterContext(mock.patch.object(wb2api, 'read_account_file', self.read))
        self.enterContext(mock.patch.object(tencent, '_account_http_client', self.client))
        self.enterContext(mock.patch('server.custom.task_gate.exchange', return_value=None))

    def read(self, name, directory):
        k = next(a['uid'] for a in self.rows if a['file'] == name)
        return {'account': {'uid': k}, 'auth': {'accessToken': 'test-only', 'refreshToken': 'fixture', 'realm': 'cn',
                'expiresAt': self.expiry}}

    def client(self, auth, *args, **kw):
        session = mock.AsyncMock()
        session.__aenter__.return_value = session

        async def respond(*_, **kwargs):
            self.calls += 1
            if self.fault == 'ok' or auth['uid'] == 'fixture9':
                return httpx.Response(200, json={'code': 0, 'data': {'Accounts': [{'CapacityRemain': 37}]}})
            if self.fault == 'gateway':
                return httpx.Response(401, text='<html>APISIX do-not-store</html>',
                                      headers={'Content-Type': 'text/html'})
            if self.fault == 'network':
                raise httpx.ReadTimeout('do-not-store')
            return httpx.Response(self.fault[0], json=self.fault[1])
        session.post.side_effect = respond
        return session

    def query(self, *, force=False, single=False):
        return asyncio.run(accounts.refresh_all_credits(
            force=force, upstream_id=None, file=self.rows[0]['file'] if single else None,
            user={'role': 'admin'}))

    def status(self, uid=None):
        return wb2api.merge_pool_status([{'uid': uid or self.uid}], {'accounts': []})[0]

    def test_dashboard_does_not_convert_gateway_denials_to_relogin(self):
        self.query()
        self.query()
        rows = wb2api.merge_pool_status([dict(a) for a in self.rows], {'accounts': []})
        self.assertEqual(sum(a['needs_relogin'] for a in rows), 0)
        self.assertEqual(sum(bool(a.get('session_review')) for a in rows), 9)
        self.assertEqual(self.calls, 10)
        self.assertEqual(len(credits.held_since()), 9)
        self.query(force=True)
        self.assertEqual(self.calls, 11)
        self.fault = 'ok'
        self.assertEqual(self.query(single=True, force=True)['succeeded'], 1)
        self.assertEqual(self.calls, 12)
        self.assertFalse(self.status()['session_review'])
        self.assertEqual(len(credits.held_since()), 8)

    def test_legacy_hold_retains_deadline_and_skips_auto(self):
        since = time.time() - 1097
        credits._save_session_dead({self.uid: {'at': since, 'n': 2}})
        self.assertFalse(self.status()['needs_relogin'])
        self.assertTrue(self.status()['session_review'])
        self.assertEqual(credits.held_since()[self.uid], since)
        self.fault = 'ok'
        self.assertEqual(self.query()['succeeded'], 9)
        self.assertEqual(self.calls, 9)

    def test_explicit_and_temporary(self):
        self.rows = self.rows[:1]
        now = time.time() - 4 * 61
        with mock.patch('time.time', return_value=now) as clock:
            for fault in ((503, {'code': 12153}), (429, {'code': 12153}),
                          (403, {'code': 11140, 'msg': 'rate limit'}), 'network'):
                self.fault = fault
                before = self.calls
                self.query(force=True, single=True)
                self.assertEqual(self.calls, before + 1)
                self.assertFalse(self.status()['needs_relogin'])
                self.assertFalse(self.status().get('session_review'))
                if fault != 'network' and fault[0] == 429:
                    self.query(force=True, single=True)
                    self.assertEqual(self.calls, before + 1)
                clock.return_value += 61
            self.fault = (401, {'code': 12153, 'msg': 'do-not-store'})
            self.query(force=True, single=True)
            self.assertFalse(self.status()['needs_relogin'])
            self.query(force=True, single=True)
            self.assertEqual(self.calls, 6)
        self.assertTrue(self.status()['needs_relogin'])
        self.assertFalse(self.status()['session_review'])
        self.assertNotIn('do-not-store', str(db.get_setting('billing_diagnostics_v1')))

    def test_ban_needs_context(self):
        self.rows = self.rows[:1]
        self.fault = (403, {'code': 11140, 'msg': 'request illegal do-not-store'})
        self.query(force=True, single=True)
        row = self.status()
        self.assertTrue(row.get('session_restricted'))
        self.assertFalse(row['needs_relogin'])
        self.assertNotIn('do-not-store', json.dumps(row))

    def test_old_hold_preserved_until_single_verification(self):
        import hashlib
        from server.custom import shared_pool
        from pathlib import Path
        since = time.time() - 387
        key = hashlib.sha256(self.uid.encode()).hexdigest()
        folder = Path(self._tmp.name)
        with mock.patch.object(shared_pool, '_paths', return_value=(folder, folder)):
            credits._save_session_dead({self.uid: {'at': since, 'n': 2}})
            target = folder / '.shared-login-holds'
            original = target.read_bytes()
            self.assertEqual(json.loads(original), {key: int(since + 7 * 86400)})
            self.query(force=True, single=True)
            self.assertEqual(target.read_bytes(), original)
            self.assertTrue(self.status()['session_review'])
            self.fault = (401, {'code': 12153})
            self.query(force=True, single=True)
            self.assertTrue(self.status()['session_review'])
            self.query(force=True, single=True)
            self.assertTrue(self.status()['needs_relogin'])
            self.assertEqual(target.read_bytes(), original)
            self.fault = 'ok'
            self.query(force=True, single=True)
            self.assertEqual(json.loads(target.read_bytes()), {})
            self.assertEqual(self.status()['billing_events'][-1]['kind'], 'recovered')

    def test_short_gateway_deadline_and_shared_legacy_ownership(self):
        import hashlib
        from server.custom import shared_pool
        peer = config.AUTH_DIR / 'peer'
        peer.mkdir()
        since = time.time() - 3600
        with (mock.patch.object(shared_pool, '_paths', return_value=(config.AUTH_DIR, peer)),
              mock.patch.object(wb2api, 'list_auth_accounts',
                                side_effect=lambda p: [{'uid': 'legacy'}] if p == peer else self.rows)):
            credits._save_session_dead({'legacy': {'at': since, 'n': 2}})
            self.assertEqual(credits.held_since(peer), {'legacy': since})
            self.assertFalse(credits.held_since(config.AUTH_DIR))
            now = time.time()
            with mock.patch('time.time', return_value=now) as clock:
                credits.note_session_failure(self.uid, config.AUTH_DIR, kind='gateway')
                path = peer / '.shared-login-holds'
                key = hashlib.sha256(self.uid.encode()).hexdigest()
                self.assertEqual(json.loads(path.read_bytes())[key], int(now + 300))
                clock.return_value += 299
                credits.note_session_failure(self.uid, config.AUTH_DIR, kind='gateway')
                self.assertEqual(credits.held_since(config.AUTH_DIR)[self.uid], now)
                clock.return_value += 2
                self.assertNotIn(self.uid, credits.held_since(config.AUTH_DIR))
                shared_pool.sync_holds()
                self.assertNotIn(key, json.loads(path.read_bytes()))
                self.assertEqual(credits.held_since(peer), {'legacy': since})
                self.assertFalse(credits.session_dead_since(all_scopes=True))

    def test_automatic_snapshot_throttle_and_pause(self):
        self.rows = self.rows[:1]
        self.fault = (200, {'code': 0, 'data': {'Accounts': [{'CapacityRemain': 9.5}]}})
        self.query()
        credits._cache.clear()
        again = self.query()
        self.assertTrue(again['meta'][self.uid]['cached'])
        self.assertEqual(again['credits'][self.uid], 9.5)
        self.assertEqual(self.calls, 1)
        with mock.patch('server.custom.task_gate.paused', return_value=True):
            self.assertEqual(self.query()['succeeded'], 0)
            self.assertEqual(self.query(force=True, single=True)['succeeded'], 0)
        self.assertEqual(self.calls, 1)
        self.fault = 'network'
        self.query(force=True)
        self.assertEqual(self.query()['succeeded'], 0)
        self.assertEqual(self.calls, 2)
        self.assertNotIn('do-not-store', str(self.status()['billing_events']))
        with mock.patch('time.time', return_value=time.time()+301):
            self.query()
        self.assertEqual(self.calls, 3)

    def test_snapshot_and_short_cache_cannot_cross_scope(self):
        self.rows = self.rows[:1]
        self.fault = 'ok'
        self.query()
        auth = accounts._auth_dict(self.read(self.rows[0]['file'], None))
        auth.update(_credit_source='dashboard', enterprise_id='different')
        self.assertFalse(asyncio.run(credits.get_credits(auth))[3])
        self.assertEqual(self.calls, 2)

    def test_slow_sibling_preserves_completed_balance(self):
        self.rows = self.rows[:2]
        stopped = []
        async def simulate(auth, **kwargs):
            if auth['uid'] == self.uid:
                return True, 5, '', False, None, []
            try:
                await asyncio.Event().wait()
            finally:
                stopped.append(True)

        async def request(group_id, *, budget, **kwargs):
            return await accounts.query_account_credits(group_id, budget=.1, **kwargs)

        with mock.patch.object(credits, 'get_credits', simulate):
            data = asyncio.run(pool_balance.collect(
                [{'id': 1, 'auth_dir': 'fixture'}], request, partial=True))
        self.assertEqual(stopped, [True])
        self.assertEqual(data, dict(partial=True, remaining=5, unit='积分',
                                    covered=1, total=2, incomplete_groups=0))

    def test_renew_generic_and_rejected_are_different(self):
        from server.services import renew
        name = self.rows[0]['file']
        auth = renew._account_payload(self.read(name, None))
        def renew_fixture():
            return asyncio.run(renew._refresh_and_write(name, None, auth))
        self.assertFalse(renew_fixture()[0])
        self.assertTrue(self.status()['session_review'])
        self.assertEqual(self.status()['billing_events'][-1]['source'], 'renew')
        self.fault = (400, {'error': 'invalid_grant', 'message': 'do-not-store'})
        self.assertTrue(renew_fixture()[2]['refresh_skipped'])
        self.assertEqual(self.calls, 1)
        with (mock.patch('time.time', return_value=time.time() + 61),
              mock.patch.object(renew, '_refresh_clock', return_value=renew._refresh_clock() + 61)):
            self.assertFalse(renew_fixture()[0])
            self.assertFalse(self.status()['needs_relogin'])
            self.assertFalse(renew_fixture()[0])
            self.assertEqual(self.calls, 3)
            self.assertTrue(self.status()['needs_relogin'])
            self.assertEqual(self.status()['billing_events'][-1]['code'], 'invalid_grant')
        self.assertNotIn('do-not-store', str(db.get_setting('billing_diagnostics_v1')))

    def test_bounded_diagnostics_no_response_or_identifiers(self):
        from server.custom import billing_observation as audit
        for step in range(6):
            audit.remember(self.uid, 'dashboard', 'gateway',
                           {'code': 'not-a-code', 'http': 401, 'body': 'do-not-store'})
        records = audit.recent(self.uid)
        self.assertEqual(len(records), 4)
        self.assertEqual(set(records[0]), {'at', 'source', 'kind', 'http'})
        saved = str(db.get_setting(audit._KEY))
        self.assertNotIn(self.uid, saved)
        self.assertNotIn('do-not-store', saved)
        with mock.patch('time.time', return_value=time.time()+7*86400+1):
            self.assertEqual(audit.recent(self.uid), [])

    def test_review_prevents_automatic_work_and_forbids_ambiguous_names(self):
        from fastapi import HTTPException
        self.rows = self.rows[:1]
        asyncio.run(accounts.refresh_all_credits(force=False, dashboard=True,
                    upstream_id=None, file=None, user={'role': 'viewer'}))
        self.assertEqual(self.status()['billing_events'][0]['source'], 'dashboard')
        self.assertTrue(accounts._checkin_block_reason(self.status(), single=True))
        self.rows.append(dict(self.rows[0], uid='second'))
        with self.assertRaises(HTTPException) as raised:
            self.query(force=True, single=True)
        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(self.calls, 1)
