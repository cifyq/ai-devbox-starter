#!/usr/bin/env python3
"""Verify merge recovery through the Studio API, PostgreSQL queue, and a fixture broker."""
import pathlib
import subprocess
import time
import unittest
import urllib.error
from unittest.mock import patch

import control_plane as studio
from control_plane import edge, graph, node


REVIEWED = 'a' * 40
TARGET = 'b' * 40
CORRECTED = 'c' * 40
NEXT_TARGET = 'd' * 40
PRIOR_CORRECTION = 'e' * 40
OLD_PR = 'https://github.com/fixture/project/pull/21'
NEW_PR = 'https://github.com/fixture/project/pull/22'
BRIEF = 'Keep the public contract and verify the requested behavior.'


class ConflictBroker(studio.Runner):
    calls = []

    def repair_fixture(self, payload, scenario):
        kind = payload['node']['type']
        run_id = payload['runId']
        repair = payload.get('repair')
        snapshot = CORRECTED if repair else REVIEWED
        if scenario == 'prior-review-repair' and repair and repair['expectedSnapshot'] in (REVIEWED, PRIOR_CORRECTION):
            snapshot = PRIOR_CORRECTION
        if kind == 'council':
            council_snapshot = 'f' * 40 if scenario == 'prior-review-repair' else REVIEWED
            return 'succeeded', {'snapshot': council_snapshot, 'decision': 'Preserve the workflow contract.'}
        if kind == 'coder':
            if repair and scenario == 'resume' and any(grant['secret'] == 'expired-coder' for grant in payload['connections']):
                return 'waiting_connection', {'aliases': ['coder'], 'summary': 'Connect the coder to continue.'}
            if repair and scenario == 'noop':
                return 'failed', {'changed': False, 'snapshot': TARGET, 'summary': 'The correction had no changes.'}
            if repair and scenario == 'stale-coder':
                snapshot = REVIEWED
            return 'succeeded', {'snapshot': snapshot, 'changed': True}
        if kind == 'test':
            if repair and scenario == 'stale-test':
                snapshot = REVIEWED
            return 'succeeded', {'snapshot': snapshot, 'exitCode': 0}
        if kind == 'reviewer':
            if scenario == 'prior-review-repair' and not repair:
                return 'failed', {'snapshot': REVIEWED, 'verdict': 'request_changes', 'findings': ['Correct the contract.']}
            if repair and scenario == 'stale-review':
                snapshot = REVIEWED
            verdict = 'request_changes' if scenario == 'invalid-approval' else 'approve'
            return 'succeeded', {'snapshot': snapshot, 'verdict': verdict, 'findings': []}
        if kind != 'deliver' or payload['node']['id'] != 'deliver':
            return 'succeeded', {'summary': 'Independent step completed.'}

        delivery_calls = [call for call in self.calls if call['runId'] == run_id and call['node']['id'] == 'deliver']
        if len(delivery_calls) == 1:
            if scenario in ('blocked', 'pending-initial'):
                status, state = ('failed', 'blocked') if scenario == 'blocked' else ('succeeded', 'pending')
                return status, self.receipt(REVIEWED, OLD_PR, state)
            reviewed = PRIOR_CORRECTION if scenario == 'prior-review-repair' else REVIEWED
            return 'failed', {
                **self.receipt(reviewed, OLD_PR, 'blocked'),
                'summary': 'The target moved since the source was captured.',
                'errorCode': 'merge_target_changed',
                'targetSnapshot': {'invalid-target': 'refs/heads/main', 'unchanged-target': REVIEWED}.get(scenario, TARGET),
            }
        if scenario == 'second-drift' or scenario == 'resume':
            return 'failed', {
                **self.receipt(CORRECTED, NEW_PR, 'blocked'),
                'errorCode': 'merge_target_changed', 'targetSnapshot': NEXT_TARGET,
            }
        if scenario == 'approval-on-retry':
            return 'waiting_approval', self.receipt(CORRECTED, NEW_PR, 'blocked')
        return 'succeeded', self.receipt(CORRECTED, NEW_PR, 'pending' if scenario == 'pending' else 'merged')

    @staticmethod
    def receipt(snapshot, url, state):
        return {'snapshot': snapshot, 'mergeState': state, 'pullRequestUrl': url,
                'artifacts': [{'type': 'link', 'name': 'pull-request', 'content': url}]}


class ConflictRecovery(unittest.TestCase):
    request = studio.ControlPlane.request
    stop = staticmethod(studio.ControlPlane.stop)
    publish = studio.ControlPlane.publish
    wait_for = studio.ControlPlane.wait_for
    profile_connection = studio.ControlPlane.profile_connection

    @classmethod
    def setUpClass(cls):
        launch = subprocess.Popen

        def track(args, **kwargs):
            server = launch(args, **kwargs)
            if args == cls.command:
                cls.server = server
            return server

        with patch.object(studio, 'Runner', ConflictBroker), patch.object(studio.subprocess, 'Popen', side_effect=track):
            studio.ControlPlane.setUpClass.__func__(cls)
        status, body = cls.admin.call('/api/auth/accept', 'POST', {
            'token': cls.invite, 'password': 'studio-fixture-password-long',
        })
        if status != 200:
            raise RuntimeError(f'Could not create the Studio test administrator: {body}')

    def begin(self, scenario, *, mode='merge-pr', gate=None, expired=False, local=False):
        source = {'kind': 'local', 'location': 'approved'} if local else {
            'kind': 'git', 'location': 'https://github.com/fixture/project', 'ref': 'refs/heads/main',
        }
        resource = self.request(self.admin, 201, '/api/projects', 'POST', {'name': scenario, 'source': source})
        project = f'/api/projects/{resource["id"]}'
        nodes = [node('trigger'), node('initial-hook', 'http', {'url': 'http://fixture.test:8080/start'}),
                 node('council', config={'mode': 'codex-only', 'connections': {'codex': 'design-council'}}),
                 node('coder', config={'connection': 'coder', 'taskBrief': BRIEF}),
                 node('test-a', 'test', {'recipe': 'project'}), node('test-b', 'test', {'command': ['check']}),
                 node('reviewer'), node('deliver', config={'mode': mode, 'connection': 'delivery', 'base': 'main'})]
        if gate is not None:
            nodes.insert(-1, gate)
        ids = [item['id'] for item in nodes]
        flow, _ = self.publish(project, graph(nodes, *(edge(left, right) for left, right in zip(ids, ids[1:]))))
        bindings = {
            'design-council': self.profile_connection(project, 'Council', 'codex')['id'],
            'coder': self.profile_connection(project, 'Coder', 'codex', secret='expired-coder' if expired else 'live-coder')['id'],
            'delivery': self.profile_connection(project, 'Delivery', 'github')['id'],
        }
        run = self.request(self.admin, 201, project + '/runs', 'POST', {
            'flowId': flow['id'], 'input': {'reviewRepairFixture': scenario, 'task': BRIEF}, 'connectionIds': bindings,
        })
        return project, run['id']

    def calls(self, run_id):
        return [call for call in ConflictBroker.calls if call['runId'] == run_id]

    def test_exact_verification_and_delivery_receipts(self):
        for scenario, merge_state in [('merged', 'merged'), ('pending', 'pending')]:
            with self.subTest(merge_state=merge_state):
                project, run_id = self.begin(scenario)
                run = self.wait_for(project, run_id, 'succeeded')
                calls = self.calls(run_id)
                self.assertEqual(['initial-hook', 'council', 'coder', 'test-a', 'test-b', 'reviewer', 'deliver',
                                  'coder', 'test-a', 'test-b', 'reviewer', 'deliver'], [call['node']['id'] for call in calls])
                coder, test_a, test_b, reviewer, delivery = calls[-5:]
                conflict = {'reviewedSnapshot': REVIEWED, 'targetSnapshot': TARGET}
                self.assertEqual(conflict, coder['repair']['mergeConflict'])
                self.assertEqual(TARGET, coder['repair']['expectedSnapshot'])
                self.assertEqual(BRIEF, coder['node']['config']['taskBrief'])
                self.assertEqual(BRIEF, coder['input']['task'])
                self.assertEqual('project', coder['verificationMode'])
                self.assertEqual('Preserve the workflow contract.', coder['previous']['council']['output']['decision'])
                self.assertEqual(TARGET, coder['previous']['deliver']['output']['targetSnapshot'])
                self.assertEqual(OLD_PR, coder['previous']['deliver']['output']['pullRequestUrl'])
                self.assertNotIn('artifacts', coder['previous']['deliver']['output'])
                self.assertNotIn('test-a', test_a['previous'])
                self.assertNotIn('test-b', test_a['previous'])
                self.assertNotIn('test-b', test_b['previous'])
                self.assertNotIn('reviewer', reviewer['previous'])
                for call in (test_a, test_b, reviewer):
                    self.assertEqual(CORRECTED, call['repair']['expectedSnapshot'])
                    self.assertEqual(CORRECTED, call['previous']['coder']['output']['snapshot'])
                self.assertEqual(conflict, reviewer['repair']['mergeConflict'])
                self.assertNotIn('mergeConflict', test_a['repair'])
                self.assertNotIn('repair', delivery)
                self.assertFalse(delivery['approved'])
                for step_id in ('coder', 'test-a', 'test-b', 'reviewer'):
                    self.assertEqual(CORRECTED, delivery['previous'][step_id]['output']['snapshot'])
                receipt = run['steps']['deliver']
                self.assertEqual('merge-conflict', receipt['repairKind'])
                self.assertEqual('approved', receipt['repairState'])
                self.assertNotIn('repairCheckpoint', receipt)
                self.assertEqual(merge_state, receipt['output']['mergeState'])
                self.assertEqual(NEW_PR, receipt['output']['pullRequestUrl'])
                self.assertEqual(OLD_PR, receipt['repairHistory'][4]['output']['artifacts'][0]['content'])
                self.assertEqual(NEW_PR, receipt['repairHistory'][-1]['output']['artifacts'][0]['content'])
                self.assertEqual([0] * 5 + [1] * 5, [item['round'] for item in receipt['repairHistory']])

    def test_prior_review_correction_history_survives_merge_recovery(self):
        project, run_id = self.begin('prior-review-repair')
        run = self.wait_for(project, run_id, 'succeeded')
        reviewer = run['steps']['reviewer']
        self.assertEqual(CORRECTED, reviewer['output']['snapshot'])
        self.assertEqual(PRIOR_CORRECTION, reviewer['repairHistory'][-1]['output']['snapshot'])
        self.assertEqual(['Correct the contract.'], reviewer['repairHistory'][3]['output']['findings'])
        delivery = run['steps']['deliver']
        self.assertEqual(PRIOR_CORRECTION, delivery['repairHistory'][4]['output']['snapshot'])
        self.assertEqual(CORRECTED, delivery['repairHistory'][-1]['output']['snapshot'])

    def test_terminal_results_do_not_dispatch_more_repair_steps(self):
        cases = {
            'invalid-target': (0, 'valid reviewed and target snapshots'),
            'unchanged-target': (0, 'valid reviewed and target snapshots'),
            'invalid-approval': (0, 'independent approval'),
            'noop': (1, 'produced no new changes'),
            'stale-coder': (1, 'expected snapshot'),
            'stale-test': (2, 'expected snapshot'),
            'stale-review': (4, 'expected snapshot'),
            'approval-on-retry': (4, 'could not finish automatic merge correction'),
            'blocked': (0, 'workflow step failed'),
        }
        for scenario, (repair_calls, detail) in cases.items():
            with self.subTest(scenario=scenario):
                project, run_id = self.begin(scenario)
                run = self.wait_for(project, run_id, 'failed')
                self.assertIn(detail, run['error'])
                calls = self.calls(run_id)
                self.assertEqual(repair_calls, sum('repair' in call for call in calls))
                self.assertEqual(2 if scenario == 'approval-on-retry' else 1, sum(call['node']['id'] == 'deliver' for call in calls))
                self.assertIsNone(run['pendingNodeId'])

    def test_completed_approval_gate_and_http_effect_are_barriers(self):
        for gate in (node('approval'), node('webhook', 'http', {'url': 'http://fixture.test:8080/announce'}),
                     node('selection', 'condition', {'source': 'reviewer', 'path': 'verdict', 'operator': 'equals', 'value': 'approve'})):
            with self.subTest(gate=gate['id']):
                project, run_id = self.begin('barrier', gate=gate)
                if gate['type'] == 'approval':
                    self.wait_for(project, run_id, 'waiting_approval')
                    self.request(self.admin, 200, f'{project}/runs/{run_id}/approve', 'POST', {'nodeId': gate['id'], 'approved': True})
                run = self.wait_for(project, run_id, 'failed')
                self.assertIn(f'invalidate the completed {gate["id"]} step', run['error'])
                self.assertEqual('succeeded', run['steps'][gate['id']]['status'])
                self.assertEqual(OLD_PR, run['steps']['deliver']['output']['pullRequestUrl'])
                self.assertFalse(any('repair' in call for call in self.calls(run_id)))

    def test_other_delivery_modes_and_non_git_sources_do_not_repair(self):
        for mode, local in [('draft-pr', False), ('merge-pr', True)]:
            with self.subTest(mode=mode, local=local):
                project, run_id = self.begin('no-automatic-merge', mode=mode, local=local)
                run = self.wait_for(project, run_id, 'failed')
                self.assertEqual('merge_target_changed', run['steps']['deliver']['output']['errorCode'])
                self.assertNotIn('repairHistory', run['steps']['deliver'])
                self.assertFalse(any('repair' in call for call in self.calls(run_id)))

    def test_initial_ci_pending_is_successful_without_repair(self):
        project, run_id = self.begin('pending-initial')
        run = self.wait_for(project, run_id, 'succeeded')
        delivery = run['steps']['deliver']
        self.assertEqual('pending', delivery['output']['mergeState'])
        self.assertNotIn('repairHistory', delivery)
        self.assertEqual(1, sum(call['node']['id'] == 'deliver' for call in self.calls(run_id)))

    def test_restart_resumes_persisted_repair_and_second_drift_exhausts_it(self):
        project, run_id = self.begin('resume', expired=True)
        waiting = self.wait_for(project, run_id, 'waiting_connection')
        self.assertEqual('coder', waiting['pendingNodeId'])
        delivery = waiting['steps']['deliver']
        self.assertEqual('active', delivery['repairState'])
        self.assertNotIn('repairCheckpoint', delivery)
        self.assertEqual(OLD_PR, delivery['output']['pullRequestUrl'])

        self.stop(self.server)
        log_path = pathlib.Path(self.env['STUDIO_LOCAL_SOURCE_ROOT']) / 'studio-restarted.log'
        with log_path.open('w') as log:
            server = subprocess.Popen(self.command, env=self.env, stdout=log, stderr=subprocess.STDOUT)
        self.addClassCleanup(self.stop, server)
        for _ in range(50):
            try:
                if self.anonymous.call('/healthz')[0] == 200:
                    break
            except urllib.error.URLError:
                pass
            time.sleep(.1)
        else:
            self.fail(log_path.read_text())

        live = self.profile_connection(project, 'Reconnected coder', 'codex', secret='live-coder')['id']
        self.request(self.admin, 200, f'{project}/runs/{run_id}/resume', 'POST', {'connectionIds': {'coder': live}})
        run = self.wait_for(project, run_id, 'failed')
        self.assertIn('target changed again', run['error'])
        delivery = run['steps']['deliver']
        self.assertEqual('exhausted', delivery['repairState'])
        self.assertEqual(NEXT_TARGET, delivery['output']['targetSnapshot'])
        self.assertEqual(OLD_PR, delivery['repairHistory'][4]['output']['pullRequestUrl'])
        self.assertEqual(NEW_PR, delivery['repairHistory'][-1]['output']['pullRequestUrl'])
        calls = self.calls(run_id)
        self.assertEqual(2, sum(call['node']['id'] == 'deliver' for call in calls))
        coder_calls = [call for call in calls if call['node']['id'] == 'coder' and 'repair' in call]
        self.assertEqual([1, 1], [call['repair']['round'] for call in coder_calls])
        self.assertEqual(coder_calls[0]['repair'], coder_calls[1]['repair'])


if __name__ == '__main__':
    unittest.main()
