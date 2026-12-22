import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from broker import Broker
from common import JobError, outcome
import job
import repository
import roles


class StagingCorrection(unittest.TestCase):
    base = 'a' * 40
    previous = 'b' * 40

    def setUp(self):
        with patch.dict(os.environ, {'STUDIO_RUNNER_TOKEN': 'F' * 32, 'STUDIO_JOB_IMAGE': 'fixture'}, clear=True):
            with patch('broker.docker', return_value=subprocess.CompletedProcess([], 0, b'sha256:' + b'0' * 64, b'')):
                self.broker = Broker()

    def request(self, cycle, role='coder'):
        if role == 'deliver':
            node = {'id': 'delivery', 'type': role, 'config': {'mode': 'merge-pr', 'connection': 'git', 'base': 'main'}}
        else:
            node = {'id': 'build', 'type': role, 'config': {'agent': 'codex', 'connection': 'model', 'prompt': 'Keep the accepted contract.'}}
        request = {
            'projectId': 'project', 'runId': 'run', 'node': node,
            'source': {'kind': 'git', 'location': 'https://github.com/fixture/repo', 'ref': self.base},
            'connections': [{'name': 'model', 'provider': 'codex', 'secret': 'fixture-codex-token'},
                            {'name': 'git', 'provider': 'github', 'secret': 'fixture-git-token'}],
            'stagingCorrection': {'cycle': cycle, 'baseSnapshot': self.base},
        }
        if role != 'deliver':
            request['repair'] = {'round': cycle, 'coderId': 'build', 'reviewerId': 'review',
                                 'expectedSnapshot': self.base, 'findings': ['Correct the staging assertion.']}
        return request

    def test_cycles_use_separate_checkout_and_recheck_requires_existing_volume(self):
        with patch.object(self.broker, 'ensure_source', return_value=None) as ensure, patch.object(
            self.broker, 'job', return_value=outcome('succeeded', 'fixture'),
        ) as invoke:
            for cycle in (1, 2):
                self.assertEqual('succeeded', self.broker.execute(self.request(cycle))['status'])
                expected = self.broker.volume_name('project', f'run\0staging\0{cycle}')
                self.assertEqual(expected, ensure.call_args.args[0])
                self.assertEqual(expected, invoke.call_args.kwargs['volume'])
                self.assertNotEqual(expected, self.broker.volume_name('project', 'run'))
                self.assertEqual(self.base, invoke.call_args.args[0]['source']['ref'])
            recheck = dict(self.request(2, 'deliver'), recheckMerge=True)
            self.assertEqual('succeeded', self.broker.execute(recheck)['status'])
            self.assertFalse(ensure.call_args.kwargs['allow_create'])
            self.assertFalse(invoke.call_args.kwargs['writable'])
            self.assertTrue(invoke.call_args.args[0]['recheckMerge'])

    def test_invalid_cycle_or_unpinned_source_never_mounts_a_checkout(self):
        with patch.object(self.broker, 'ensure_source') as ensure:
            for scenario in ('wrong-sha', 'over-budget', 'wrong-step'):
                with self.subTest(scenario=scenario):
                    request = self.request(1)
                    if scenario == 'wrong-sha':
                        request['source']['ref'] = self.previous
                    elif scenario == 'over-budget':
                        request['stagingCorrection']['cycle'] = 3
                    else:
                        request['repair']['expectedSnapshot'] = self.previous
                    with self.assertRaisesRegex(JobError, 'pinned merged Git snapshot'):
                        self.broker.execute(request)
            ensure.assert_not_called()

    def test_no_code_change_is_rejected_in_staging_correction(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / 'state'
            state.mkdir()
            with patch.multiple(repository, STATE=state, BARE=state / 'repository.git'):
                source = {'kind': 'empty', 'location': ''}
                deployed = repository.capture_source({'source': source}, io.BytesIO(), root)
                request = dict(self.request(1), source=source, previous={})
                request['stagingCorrection']['baseSnapshot'] = deployed
                request['repair']['expectedSnapshot'] = deployed
                with patch.object(roles, 'invoke_role', return_value=('{"no_code_change":"none"}', [])) as invoke:
                    result = job.dispatch(request, io.BytesIO(), root)
                self.assertEqual('failed', result['status'])
                self.assertFalse(result['output']['changed'])
                self.assertEqual(deployed, repository.snapshot())
                self.assertIn('new diff', invoke.call_args.args[1])
