from copy import deepcopy
import json
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from telepiplex_plugin_sdk import FeatureError
from telepiplex_rename.jobs import RenameJobStore
from telepiplex_rename.service import RenameFeature


def test_job_lookup_and_updates_do_not_requery_each_record(tmp_path):
    store = RenameJobStore(tmp_path / 'jobs.db')
    for job in ('a', 'b', 'c'):
        store.claim(job)
    with patch.object(store, 'get', side_effect=AssertionError('unnecessary job reload')):
        for job in ('a', 'b', 'c'):
            saved = store.update(job, 'awaiting_metadata', {'metadata_callback_token': 'token' if job == 'b' else 'ambiguous'})
            assert saved['job_id'] == job
        assert store.update('missing', 'failed', {}) is None
        assert {row['job_id'] for row in store.resumable()} == {'a', 'b', 'c'}
        assert store.find_awaiting_metadata('b')['job_id'] == 'b'
        assert store.find_awaiting_metadata('token')['job_id'] == 'b'
        assert store.find_awaiting_metadata('ambiguous') is None


def test_job_file_details_are_stored_once_and_read_in_both_views(tmp_path):
    store = RenameJobStore(tmp_path / 'jobs.db')
    files = [{'path': '/TV/a.mkv'}]
    result = {'file_results': {'files': files}, 'event_payload': {'organization_result': {'files': deepcopy(files)}}}
    original = deepcopy(result)
    store.claim('a')
    store.update('a', 'processed', result)
    assert result == original
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT result_json FROM rename_jobs").fetchone()[0].count('/TV/a.mkv') == 1
        db.execute("INSERT INTO rename_jobs VALUES ('old', 'processed', ?, 1)", (json.dumps(original),))
    assert all(row['result'] == original for row in store.resumable())
    restored = store.get('a')['result']
    restored['file_results']['files'][0]['path'] = '/changed'
    assert restored['event_payload'] == original['event_payload']
    store.update('old', 'completed', restored)
    assert store.get('old')['result'] == restored


class TerminalReceiptTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.host = SimpleNamespace(report_operation=AsyncMock(), seal_operation_segment=AsyncMock(return_value={'accepted': True}))
        self.feature = RenameFeature(config={}, host=self.host)
        operation = self.feature._new_operation({'chat_id': 10, 'user_id': 1}, state='running',
            stage='organizing', status_text='整理中', control='cancel', kind='organization')
        self.op = operation['operation_id']
        self.outcome = {'organized': True, 'final_path': '/TV/Show'}
        self.feature._prepare_terminal_outcome('job', self.outcome, self.op)
        self.receipt = dict(accepted=True, operation_id=self.op, revision=2, state='completed')
        self.host.report_operation.return_value = self.receipt

    async def test_wrong_host_state_cannot_be_replaced_with_local_success(self):
        self.receipt['state'] = 'failed'
        with self.assertRaises(FeatureError) as raised:
            await self.feature._finish_operation('job', self.outcome, self.op)
        self.assertEqual(raised.exception.code, 'terminal_response_conflict')
        self.host.seal_operation_segment.assert_not_awaited()
        self.assertFalse(self.outcome.get('terminal_report_delivered'))

    async def test_recovery_matches_host_receipt_and_seals_only_owned_revision(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path

        snapshot = dict(operation_id=self.op, owner_plugin_id='rename', revision=2, state='completed',
                        active_segment=dict(owner_plugin_id='rename', role='rename', business_revision=2))
        for change in ({}, {'owner_plugin_id': 'search'}, {'revision': 3}, {'state': 'failed'},
                       {'operation_id': 'other'}, {'active_segment': {'role': 'download'}}):
            with self.subTest(change=change), TemporaryDirectory() as directory:
                self.host.seal_operation_segment.reset_mock()
                self.host.get_operation_snapshot = AsyncMock(return_value={**snapshot, **change})
                store = RenameJobStore(Path(directory) / 'jobs.db')
                store.claim('job')
                store.update('job', 'processed', {
                    **self.outcome, 'terminal_report_delivered': True,
                    'event_payload': {'operation_id': self.op},
                })
                feature = RenameFeature(config={}, host=self.host, jobs=store)
                await feature._resume_durable_job(store.get('job'))
                self.host.report_operation.assert_not_awaited()
                if change:
                    self.host.seal_operation_segment.assert_not_awaited()
                    self.assertNotEqual(store.get('job')['state'], 'completed')
                else:
                    self.host.seal_operation_segment.assert_awaited_once()
                    self.assertEqual(store.get('job')['state'], 'completed')

    async def test_conflicting_seal_segment_is_not_accepted(self):
        self.host.seal_operation_segment.return_value = {'accepted': True, 'segment': {'state': 'failed'}}
        with self.assertRaises(FeatureError) as raised:
            await self.feature._finish_operation('job', self.outcome, self.op)
        self.assertEqual(raised.exception.code, 'stage_seal_failed')
        self.assertFalse(self.outcome['terminal_stage_sealed'])

    async def test_bad_persisted_receipt_rejected_before_host_effects(self):
        self.outcome['terminal_operation_report']['details']['effect_receipt'] = {}
        with self.assertRaises(FeatureError):
            await self.feature._finish_operation('job', self.outcome, self.op)
        self.host.report_operation.assert_not_awaited()
        self.host.seal_operation_segment.assert_not_awaited()

    async def test_single_final_write_and_release_of_idle_finish_lock(self):
        jobs = self.feature.jobs = Mock()
        jobs.get.return_value = {'state': 'processed', 'result': self.outcome}
        await self.feature._finish_operation('job', self.outcome, self.op)
        writes = [call.args[1] for call in jobs.update.call_args_list]
        self.assertEqual(writes.count('completed'), 1)
        self.assertTrue(self.outcome['terminal_stage_sealed'])
        self.assertFalse(self.feature._finish_locks)

    async def test_lookup_does_not_scan_all_operations(self):
        class Operations(dict):
            def items(self):
                raise AssertionError('point lookup must not scan all operations')
        self.feature.operations = Operations(self.feature.operations)
        self.assertEqual(await self.feature.operation_snapshot({'operation_id': self.op}), {'operations': []})
        self.feature.operations[self.op]['state'] = 'running'
        self.assertEqual((await self.feature.operation_snapshot({'operation_id': self.op}))['operations'][0]['operation_id'], self.op)
