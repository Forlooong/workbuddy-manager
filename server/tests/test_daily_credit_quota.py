"""Daily quotas use the Beijing calendar and durable accounting, without upstream calls."""
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import config, db, keysvc, security
from server.routers import accounts, anthropic, gateway, keys, poolbalance, responses


def epoch(iso):
    return int(datetime.fromisoformat(iso.replace('Z', '+00:00')).timestamp())


class DailyCreditQuotaTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.original_db = config.DB_PATH
        config.DB_PATH = Path(self.tmp.name) / 'quota.db'
        db._conn = None
        db.connect()
        self.app = FastAPI()
        for router in (gateway.router, anthropic.router, responses.router, keys.router, poolbalance.router):
            self.app.include_router(router)
        self.app.dependency_overrides[security.require_admin] = lambda: {'username': 'admin', 'role': 'admin'}
        self.app.dependency_overrides[security.current_user] = lambda: {'username': 'admin', 'role': 'admin'}
        self.client = TestClient(self.app)

    def tearDown(self):
        self.client.close()
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self.original_db
        self.tmp.cleanup()

    def key(self, name='test', **kw):
        return keysvc.create_key(name=name, realm='cn', daily_quota_credit=kw.pop('daily_quota_credit', 37.5), **kw)

    def test_daily_limit_is_per_key_and_reads_fresh_accounting(self):
        first, second = self.key('first'), self.key('second')
        keysvc.touch(first, '127.0.0.1', 100, 37)
        self.assertIsNone(keysvc.validate(first, '127.0.0.1', 'm'))
        keysvc.touch(first, '127.0.0.1', 100, .5)
        rejection = keysvc.validate(first, '127.0.0.1', 'm')
        self.assertEqual(rejection.status, 429)
        self.assertEqual(rejection.code, 'daily_credit_quota_exhausted')
        self.assertIsNone(keysvc.validate(second, '127.0.0.1', 'm'))

    def test_beijing_midnight_resumes_without_erasing_history(self):
        before = epoch('2026-11-06T15:59:59Z')
        after = epoch('2026-11-06T16:00:00Z')
        key = self.key()
        keysvc.touch(key, '127.0.0.1', 10, 37.5, ts=before)
        with mock.patch.object(keysvc.time, 'time', return_value=before):
            reason = keysvc.validate(key, '127.0.0.1', 'm')
            self.assertEqual(reason.retry_after, 1)
        with mock.patch.object(keysvc.time, 'time', return_value=after):
            self.assertIsNone(keysvc.validate(key, '127.0.0.1', 'm'))
            fresh = keysvc.resolve(key['key'])
            self.assertEqual(fresh['daily_used_credit'], 0)
            self.assertEqual(fresh['used_credit'], 37.5)
        self.assertEqual(keysvc.daily_credit_used(key['id'], '2026-11-06'), 37.5)

    def test_reset_and_log_deletion_do_not_restore_daily_budget(self):
        key = self.key()
        keysvc.touch(key, '127.0.0.1', 50, 37.5)
        keysvc.reset_usage(key['id'])
        db.execute('DELETE FROM request_logs')
        db.execute('DELETE FROM usage_daily')
        reason = keysvc.validate(keysvc.resolve(key['key']), '127.0.0.1', 'm')
        self.assertEqual(reason.code, 'daily_credit_quota_exhausted')

    def test_restart_keeps_usage_and_bootstrap_seeds_existing_days_once(self):
        key = self.key()
        today = keysvc.daily_credit_period()[0]
        db.execute('INSERT INTO usage_daily(day,key_id,model,credit) VALUES(?,?,?,?)', (today, key['id'], 'm', 19.25))
        db.execute("DELETE FROM settings WHERE key='daily_credit_seeded_v1'")
        db._migrate(db.connect())
        db.connect().commit()
        self.assertEqual(keysvc.daily_credit_used(key['id']), 19.25)
        keysvc.touch(key, '127.0.0.1', 0, .75)
        db._conn.close()
        db._conn = None
        db.connect()
        self.assertEqual(keysvc.daily_credit_used(key['id']), 20)

    def test_upgrading_legacy_db_preserves_key_and_adds_limit(self):
        key = self.key()
        db.execute('ALTER TABLE api_keys DROP COLUMN daily_quota_credit')
        db._conn.close()
        db._conn = None
        db.connect()
        fresh = keysvc.resolve(key['key'])
        self.assertEqual(fresh['id'], key['id'])
        self.assertEqual(fresh['daily_quota_credit'], 0)

    def test_cumulative_limits_still_apply_independently(self):
        key = self.key(quota_credit=10)
        keysvc.touch(key, '127.0.0.1', 0, 10)
        reason = keysvc.validate(keysvc.resolve(key['key']), '127.0.0.1', 'm')
        self.assertEqual(reason.code, 'credit_quota_exhausted')

    def test_parallel_completion_accounting_has_no_lost_updates(self):
        key = self.key()
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda _: keysvc.touch(key, '127.0.0.1', 1, .25), range(80)))
        fresh = keysvc.resolve(key['key'])
        self.assertEqual(fresh['daily_used_credit'], 20)
        self.assertEqual(fresh['used_credit'], 20)
        self.assertEqual(fresh['used_tokens'], 80)

    def test_all_protocols_reject_before_upstream_and_report_reset(self):
        key = self.key()
        gateway._record(key, '127.0.0.1', 'm', 'm', 200, 1, 1, 1, None, None, True, usage={'credit': 37.5})
        headers = {'Authorization': 'Bearer ' + key['key']}
        with mock.patch.object(config, 'http_client', side_effect=AssertionError('upstream must not run')):
            for path, body in [
                ('/v1/chat/completions', {'model': 'm', 'messages': []}),
                ('/v1/responses', {'model': 'm', 'input': 'test'}),
                ('/v1/messages', {'model': 'm', 'max_tokens': 1, 'messages': [{'role': 'user', 'content': 'test'}]}),
            ]:
                with self.subTest(path=path):
                    response = self.client.post(path, json=body, headers=headers)
                    self.assertEqual(response.status_code, 429, response.text)
                    self.assertGreater(int(response.headers['retry-after']), 0)
                    self.assertIn('北京时间', response.text)
            usage = self.client.get('/v1/usage', headers=headers)
            self.assertEqual(usage.status_code, 200)
            self.assertEqual(usage.json()['daily_credits']['used'], 37.5)
            self.assertEqual(usage.json()['daily_credits']['remaining'], 0)

    def test_manager_can_create_edit_and_validate_daily_limit(self):
        response = self.client.post('/api/keys', json={'name': 'managed', 'daily_quota_credit': 37.5})
        self.assertEqual(response.status_code, 200, response.text)
        ident = response.json()['id']
        response = self.client.patch(f'/api/keys/{ident}', json={'daily_quota_credit': 48.25})
        self.assertEqual(response.json()['daily_quota_credit'], 48.25)
        for bad in [-1, 'NaN', 'Infinity']:
            response = self.client.patch(f'/api/keys/{ident}', json={'daily_quota_credit': bad})
            self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self.client.patch(f'/api/keys/{ident}', json={'daily_quota_credit': 0}).json()['daily_quota_credit'], 0)

    def test_ledger_failure_rolls_back_entire_charge(self):
        key = self.key()
        db.execute("""CREATE TRIGGER reject_daily BEFORE INSERT ON api_key_daily_credit
                      BEGIN SELECT RAISE(ABORT, 'test rollback'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            keysvc.touch(key, '127.0.0.1', 50, 2.5)
        fresh = keysvc.resolve(key['key'])
        for field in ('daily_used_credit', 'used_credit', 'used_tokens'):
            self.assertEqual(fresh[field], 0)
        self.assertIsNone(db.query_one('SELECT * FROM api_key_ips WHERE key_id=?', (key['id'],)))

    def pool_fixture(self):
        from server import upstreamsvc
        from pathlib import Path
        groups = [{'id': i, 'auth_dir': str(i)} for i in (1, 2)]
        self.enterContext(mock.patch.object(accounts.accountrisk, 'batch_status', return_value={}))
        self.enterContext(mock.patch.object(upstreamsvc, 'uses_local_group_pool', return_value=False))
        self.enterContext(mock.patch.object(upstreamsvc, 'list_upstreams', return_value=groups))
        self.enterContext(mock.patch.object(accounts, '_group', side_effect=lambda i: groups[i-1]))
        self.enterContext(mock.patch.object(accounts, '_require_dir', side_effect=lambda g: Path(g['auth_dir'])))
        files = {i: {'a': 'shared', 'b': str(i)} for i in (1, 2)}
        self.enterContext(mock.patch.object(accounts.wb2api, 'list_auth_accounts',
            side_effect=lambda i: [{'uid': uid, 'file': name} for name, uid in files[int(i.name)].items()]))
        self.enterContext(mock.patch.object(accounts.wb2api, 'read_account_file',
            side_effect=lambda name, i: {'account': {'uid': files[int(i.name)][name]}}))
        credits = self.enterContext(mock.patch.object(accounts.creditsvc, 'get_credits',
            new_callable=mock.AsyncMock, return_value=(True, 4.25, '', True, 1, [])))
        poolbalance.invalidate()
        self.addCleanup(poolbalance.invalidate)
        self.enterContext(mock.patch.object(poolbalance, '_cached', None))
        self.enterContext(mock.patch.object(poolbalance, '_cached_at', 0))
        return groups, credits

    def test_pool_cache_never_bypasses_auth_and_deduplicates(self):
        headers = {'Authorization': 'Bearer ' + self.key()['key']}
        _, credits = self.pool_fixture()
        path = '/v1/pool-balance'
        for _ in range(2):
            response = self.client.get(path, headers=headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {'remaining': 12.75, 'unit': '积分'})
        self.assertEqual(self.client.get(path).status_code, 401)
        with mock.patch.object(gateway, '_global_ip_blocked', return_value=True):
            self.assertEqual(self.client.get(path, headers=headers).status_code, 403)
        self.assertEqual(credits.await_count, 4)
        self.assertTrue(all(call.kwargs['force'] is False for call in credits.await_args_list))
        poolbalance._cached_at -= 301
        self.assertEqual(self.client.get(path, headers=headers).status_code, 200)
        self.assertEqual(credits.await_count, 8)

    def test_pool_never_returns_partial_or_invalid_total(self):
        headers = {'Authorization': 'Bearer ' + self.key()['key']}
        groups, credits = self.pool_fixture()

        def assert_unavailable():
            # A 503 before the first group's balance lookup must not pass this test.
            credits.reset_mock()
            self.assertEqual(self.client.get('/v1/pool-balance', headers=headers).status_code, 503)
            self.assertCountEqual(
                [call.args[0]['uid'] for call in credits.await_args_list], ['shared', '1'])

        for value in (None, -1, True, float('nan'), float('inf')):
            with self.subTest(value=value):
                credits.return_value = (True, value, '', True, 1, [])
                assert_unavailable()
        credits.return_value = (True, 1, '', True, 1, [])
        with self.subTest(reason='unmanaged group'), mock.patch.dict(groups[-1], auth_dir=None):
            assert_unavailable()
        with self.subTest(reason='timeout'):
            credits.side_effect = TimeoutError
            assert_unavailable()

    def test_partial_pool_requires_opt_in_and_read_permission(self):
        headers = {'Authorization': 'Bearer ' + self.key()['key']}
        _, lookup = self.pool_fixture()
        path = '/v1/pool-balance'
        async def partial(auth, **kwargs):
            if auth['uid'] == '1':
                return False, None, 'do-not-expose', False, None, []
            return True, 4.25, '', True, 5, []
        lookup.side_effect = partial
        self.assertEqual(self.client.get(path, headers=headers).status_code, 503)
        response = self.client.get(path+'?partial=true', headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'remaining': 8.5, 'unit': '积分', 'partial': True,
                                          'covered': 2, 'total': 3, 'incomplete_groups': 0})
        self.assertEqual(self.client.get(path+'?partial=true').status_code, 401)
        self.assertEqual(self.client.get(path, headers=headers).status_code, 503)
        poolbalance.invalidate()
        lookup.side_effect = None
        lookup.return_value = (False, None, '', False, None, [])
        self.assertEqual(self.client.get(path+'?partial=true', headers=headers).status_code, 503)

    def test_unlimited_still_tracks_and_key_removal_clears_day(self):
        key = self.key(daily_quota_credit=0)
        keysvc.touch(key, '127.0.0.1', 1, 8.125)
        response = self.client.get('/v1/usage', headers={'Authorization': 'Bearer ' + key['key']})
        self.assertEqual(response.json()['daily_credits'], {
            'limit': None, 'remaining': None, 'used': 8.125,
            'reset_at': keysvc.daily_credit_period()[1], 'timezone': 'Asia/Shanghai',
        })
        self.assertTrue(keysvc.delete_key(key['id']))
        self.assertEqual(keysvc.daily_credit_used(key['id']), 0)

    def test_daily_period_does_not_follow_host_timezone(self):
        day, reset_at = keysvc.daily_credit_period(epoch('2026-12-31T16:30:00Z'))
        self.assertEqual(day, '2027-01-01')
        self.assertEqual(reset_at, epoch('2027-01-01T16:00:00Z'))


if __name__ == '__main__':
    unittest.main()
