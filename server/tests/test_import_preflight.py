"""Administrator upload contracts. Only temporary directories and synthetic data."""
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import config, db, security
from server.custom import shared_pool
from server.routers import accounts
from server.services import tencent


class ImportPreflightTest(unittest.TestCase):
    url = '/api/accounts/upload'

    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.directory = base / 'primary'
        self.peer = base / 'secondary'
        self.directory.mkdir()
        self.peer.mkdir()
        self.enterContext(mock.patch.object(config, 'AUTH_DIR', self.directory))
        self.enterContext(mock.patch.object(config, 'DB_PATH', base / 'test.db'))
        self.enterContext(mock.patch.object(db, '_conn', None))
        self.addCleanup(db.connect().close)
        self.admin = {'role': 'admin', 'username': 'operator'}
        self.group = {'id': 1, 'name': 'first', 'auth_dir': str(self.directory), 'is_default': True}
        self.enterContext(mock.patch.object(accounts, '_group', return_value=self.group))
        self.reload = self.enterContext(mock.patch.object(accounts.reload, 'request_reload_or_restart'))
        self.audit = self.enterContext(mock.patch.object(security, 'audit'))
        self.client_factory = self.enterContext(mock.patch.object(config, 'http_client',
                                                                  side_effect=AssertionError('network')))
        self.refresh = self.enterContext(mock.patch.object(tencent, 'refresh_token'))
        app = FastAPI()
        app.include_router(accounts.router)
        app.dependency_overrides[security.require_session_admin] = lambda: self.admin
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.now = int(time.time())
        self.doc = {'uid': 'synthetic-id', 'accessToken': 'secret-access', 'refreshToken': 'secret-refresh',
                    'expiresAt': (self.now + 7200) * 1000, 'refresh_succeeded_at': self.now - 10}
        self.path = self.directory / 'workbuddy-synthetic-id.json'

    def post(self, doc=None, *, ticket='', trusted=False, overwrite=False):
        data = {'confirmation': ticket, 'trusted_source': str(trusted).lower()}
        return self.client.post(self.url, params={'overwrite': overwrite}, data=data,
                                files={'files': ('private-name.json', json.dumps(doc or self.doc))})

    def test_preview_never_writes_or_contacts_upstream(self):
        with (mock.patch.object(db, 'set_setting') as setting,
              mock.patch.object(db, 'record_account_added') as added,
              mock.patch.object(tencent, 'write_auth_file') as write):
            result = self.post(dict(self.doc, trusted_source=True), trusted=True)
            self.assertEqual(result.status_code, 200)
            self.assertTrue(result.json()['preview'])
            self.assertEqual(result.json()['ready'], [{'file': '1.1', 'updated': False}])
            self.assertIn('no-store', result.headers['cache-control'])
            for marker in ('synthetic-id', 'secret-', 'private-name', str(self.directory)):
                self.assertNotIn(marker, result.text)
            ticket = result.json()['confirmation']
            self.assertEqual(self.post(ticket=ticket).status_code, 400)
            self.assertEqual(self.post(ticket='bad', trusted=True).status_code, 409)
            for action in (setting, added, write, self.reload, self.audit, self.client_factory, self.refresh):
                action.assert_not_called()
        self.assertFalse(list(self.directory.iterdir()))

    def test_only_eligible_entries_are_written_once(self):
        rows = [self.doc, dict(self.doc, uid='expired', expiresAt=self.now - 1),
                dict(self.doc, uid='future', refresh_succeeded_at=self.now + 300),
                dict(self.doc, uid='duration', expiresAt=None, expiresIn=3600, refresh_succeeded_at=None),
                dict(self.doc, uid='no-refresh', refreshToken=''),
                dict(self.doc, uid='same'), dict(self.doc, uid='same', accessToken='different'),
                dict(self.doc, uid='conflict', account={'uid': 'other'}),
                dict(self.doc, uid='cn', realm='cn', auth={'realm': 'global'}),
                dict(self.doc, uid='nested', account={'realm': 'global'}, auth={'realm': 'cn'}),
                dict(self.doc, uid='secret', access_token='different'),
                dict(self.doc, uid='bad-time', expiresAt=999999999999999999)]
        preview = self.post(rows).json()
        self.assertEqual(len(preview['rejected']), len(rows) - 1)
        self.assertEqual(len(preview['ready']), 1)
        self.assertFalse(list(self.directory.iterdir()))
        result = self.post(rows, ticket=preview['confirmation'], trusted=True)
        self.assertEqual(len(result.json()['added']), 1)
        self.assertEqual(json.loads(self.path.read_bytes())['auth']['expiresAt'], self.now + 7200)
        self.assertEqual([self.path], list(self.directory.glob('*.json')))
        self.assertEqual(self.post(rows, ticket=preview['confirmation'], trusted=True).status_code, 409)
        self.reload.assert_called_once()
        self.audit.assert_called_once()
        self.client_factory.assert_not_called()
        self.refresh.assert_not_called()

    def test_different_content_operator_group_mode_or_deadline_invalidates_preview(self):
        ticket = self.post().json()['confirmation']
        def rejected(**options):
            self.assertEqual(self.post(ticket=ticket, trusted=True, **options).status_code, 409)
        rejected(doc=dict(self.doc, accessToken='another'))
        rejected(overwrite=True)
        with mock.patch.dict(self.admin, username='second'):
            rejected()
        with mock.patch.dict(self.group, id=2):
            rejected()
        with mock.patch.dict(self.group, auth_dir=str(self.peer)):
            rejected()
        with mock.patch('time.time', return_value=self.now + 310):
            rejected()
        self.assertFalse(list(self.directory.iterdir()))
        self.assertFalse(list(self.peer.iterdir()))
        self.reload.assert_not_called()

    def test_newer_local_session_cannot_be_overwritten(self):
        old = dict(self.doc, refresh_succeeded_at=self.now - 50)
        self.path.write_text(json.dumps(old))
        self.assertFalse(self.post().json()['ready'])
        for doc in (old, dict(old, refresh_succeeded_at=None), dict(self.doc, enterpriseId='other')):
            self.assertFalse(self.post(doc, overwrite=True).json()['ready'])
        ticket = self.post(overwrite=True).json()['confirmation']
        self.assertTrue(ticket)
        rotated = json.dumps(dict(old, accessToken='changed-while-reviewing')).encode()
        self.path.write_bytes(rotated)
        self.assertEqual(self.post(ticket=ticket, overwrite=True, trusted=True).status_code, 409)
        ticket = self.post(overwrite=True).json()['confirmation']
        save = tencent.write_auth_file
        def concurrent(*args, **kwargs):
            self.path.write_bytes(rotated + b' ')
            return save(*args, **kwargs)
        with mock.patch.object(tencent, 'write_auth_file', side_effect=concurrent):
            result = self.post(ticket=ticket, overwrite=True, trusted=True).json()
        self.assertFalse(result['uploaded'])
        self.assertEqual(len(result['rejected']), 1)
        self.assertEqual(self.path.read_bytes(), rotated + b' ')
        self.reload.assert_not_called()

    def test_equivalent_realm_aliases_are_accepted(self):
        doc = dict(self.doc, realm='cn', account={'realm': ' CN '}, auth={'realm': ' '})
        self.assertTrue(self.post(doc).json()['ready'])

    def test_peer_including_disabled_account_is_protected(self):
        target = self.peer / 'workbuddy-legacy.json.disabled'
        target.write_text(json.dumps(self.doc))
        with mock.patch.object(shared_pool, '_paths', return_value=(self.directory, self.peer)):
            result = self.post(overwrite=True)
            self.assertFalse(result.json()['ready'])
            self.assertIn('共享池', result.json()['rejected'][0]['message'])
        self.assertFalse(list(self.directory.iterdir()))

    def test_expiry_during_review_never_admits_an_account(self):
        record = dict(self.doc, expiresAt=self.now + 25)
        ticket = self.post(record).json()['confirmation']
        self.assertTrue(ticket)
        with mock.patch('time.time', return_value=self.now + 26):
            self.assertEqual(self.post(record, ticket=ticket, trusted=True).status_code, 409)
        self.assertFalse(list(self.directory.iterdir()))

    def test_committed_records_are_not_reported_as_failed_when_reload_fails(self):
        ticket = self.post().json()['confirmation']
        self.reload.side_effect = ValueError('private-internal-data')
        with self.assertLogs(accounts.logger, level='WARNING') as logs:
            response = self.post(ticket=ticket, trusted=True)
        self.assertTrue(self.path.is_file())
        self.assertNotIn('private-internal-data', response.text + str(logs.output))
        result = response.json()
        self.assertEqual(result['rejected'] + result['failed'], [])
        self.assertTrue(result['added'][0]['sync_pending'])
        self.assertEqual(self.post(ticket=ticket, trusted=True).status_code, 409)

    def test_disappearing_peer_blocks_writes_only_to_shared_directories(self):
        missing = str(self.peer.parent / 'unmounted')
        ticket = self.post().json()['confirmation']
        with mock.patch.dict(os.environ, WB_SHARED_AUTH_DIR=missing, WB_SHARED_GROUP_ID='1'):
            self.assertEqual(self.post(ticket=ticket, trusted=True).status_code, 409)
            self.assertEqual(self.post().status_code, 409)
            with self.assertRaises(ValueError):
                tencent.write_auth_file({'uid': 'synthetic-id'}, self.directory)
            self.assertEqual(shared_pool.peers(self.peer, for_write=True), ())
        self.assertFalse(list(self.directory.iterdir()))
        self.assertFalse(Path(missing).exists())
