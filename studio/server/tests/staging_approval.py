#!/usr/bin/env python3
"""Verify correction gate instances, decisions and pre-test barriers through the Studio API."""
import json
import unittest
import uuid
from unittest.mock import patch

import control_plane as studio
from control_plane import edge, graph, node
import core_integrity


REVIEWED = ['a' * 40, 'c' * 40, 'e' * 40]
MERGED = ['b' * 40, 'd' * 40, 'f' * 40]


class StagingRunner(studio.Runner):
    calls = []

    def do_POST(self):
        if self.path != '/execute' or self.headers.get('Authorization') != 'Bearer ' + self.shared_token:
            self.send_error(401)
            return
        call = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.calls.append(call)
        kind = call['node']['type']
        cycle = (call.get('stagingCorrection') or {}).get('cycle', 0)
        status, output = 'succeeded', {'snapshot': REVIEWED[cycle], 'summary': kind}
        if kind == 'coder':
            output['changed'] = True
        elif kind == 'reviewer':
            output.update(verdict='approve', findings=[])
        elif kind == 'deliver':
            output.update(mergeState='merged', mergeSnapshot=MERGED[cycle], targetRef='refs/heads/main',
                          pullRequestUrl=f'https://github.com/fixture/project/pull/{21 + cycle}')
        elif kind == 'staging-probe':
            revision = call['node']['config']['revision']
            passed = revision == MERGED[2]
            status = 'succeeded' if passed else 'failed'
            output = {'summary': 'Fixture staging check.', 'revision': revision, 'checks': [{'id': 'health', 'kind': 'http', 'passed': passed,
                       **({} if passed else {'failureKind': 'assertion'})}]}
        self.write_json({'status': status, 'output': output})


class StagingApproval(unittest.TestCase):
    request = core_integrity.CoreIntegrity.request
    stop = staticmethod(core_integrity.CoreIntegrity.stop)
    wait_for = core_integrity.CoreIntegrity.wait_for
    project = core_integrity.CoreIntegrity.project
    publish = core_integrity.CoreIntegrity.publish
    connection = core_integrity.CoreIntegrity.connection
    start = core_integrity.CoreIntegrity.start
    staging = core_integrity.CoreIntegrity.staging
    sql = staticmethod(core_integrity.CoreIntegrity.sql)

    @classmethod
    def setUpClass(cls):
        with patch.object(studio, 'Runner', StagingRunner):
            studio.ControlPlane.setUpClass.__func__(cls)
        status, _ = cls.admin.call('/api/auth/accept', 'POST', {'token': cls.invite, 'password': 'fixture-only-password'})
        if status != 200:
            raise RuntimeError('Could not authenticate the fixture administrator.')

    def setup_workflow(self, early=False):
        project = self.project(git=True)
        delivery = self.connection(project, 'github')
        pipeline = self.request(self.admin, 201, f'{project}/integrations/resources', 'POST', {
            'name': 'Fixture pipeline', 'kind': 'pipeline', 'provider': 'github', 'connectionId': delivery,
            'config': {'repository': 'fixture/project', 'workflow': 'staging.yml', 'ref': 'refs/heads/main'},
        })['id']
        nodes = [node('trigger'), node('coder')]
        if early:
            nodes.append(node('early', 'approval'))
        nodes.extend([
            node('test'), node('reviewer'), node('deliver', config={'mode': 'merge-pr'}),
            node('merged', 'condition', {'source': 'deliver', 'path': 'mergeState', 'operator': 'equals', 'value': 'merged'}),
            node('gate', 'approval'),
            node('deploy', 'action', {'action': 'pipeline.run', 'version': 1, 'resourceId': pipeline, 'inputs': {
                'revision': {'from': 'deliver', 'path': 'mergeSnapshot'}, 'ref': {'from': 'deliver', 'path': 'targetRef'},
            }}),
            node('verify', 'action', {'action': 'staging.verify', 'version': 1, 'resourceId': self.staging(project),
                'inputs': {'revision': {'from': 'deploy', 'path': 'revision'}}, 'repairOnFailure': True}),
        ])
        edges = [edge(left['id'], right['id'], 'true') if left['type'] in ('condition', 'approval')
                 else edge(left['id'], right['id']) for left, right in zip(nodes, nodes[1:])]
        flow = self.publish(project, graph(nodes, *edges), {'delivery': delivery})
        run = self.start(project, flow)
        return project, pipeline, run

    def seed_deployment(self, run, pipeline, cycle):
        revision = MERGED[cycle]
        # Acknowledge a provider fixture receipt before releasing each gate. No provider request is sent.
        self.sql(f"""INSERT INTO studio_action_operations
            (run_id,node_id,attempt,operation_id,stage,action,action_version,resource_id,inputs,receipt,output,
                correction_cycle,cycle_attempt)
            VALUES('{run}','deploy',{cycle + 1},'{uuid.uuid4()}','succeeded','pipeline.run',1,'{pipeline}',
                '{{"revision":"{revision}","ref":"refs/heads/main"}}',
                '{{"runId":31415,"revision":"{revision}","ref":"refs/heads/main"}}',
                '{{"runId":31415,"revision":"{revision}","conclusion":"success"}}',{cycle},1);""")

    def approve(self, project, run, expected=200, **fields):
        return self.request(self.admin, expected, f'{project}/runs/{run}/approve', 'POST',
                            {'nodeId': 'gate', 'approved': True, **fields})

    def test_gate_token_is_bound_to_the_current_correction_snapshot(self):
        project, pipeline, run = self.setup_workflow()
        initial = self.wait_for(project, run, 'waiting_approval')
        self.assertNotIn('gateToken', initial['steps']['gate'].get('output', {}))
        self.seed_deployment(run, pipeline, 0)
        self.approve(project, run)

        first = self.wait_for(project, run, 'waiting_approval')['steps']['gate']['output']
        self.assertEqual((1, MERGED[1]), (first['stagingCorrectionCycle'], first['snapshot']))
        self.approve(project, run, 409)
        self.approve(project, run, 409, gateToken='wrong-instance')
        self.assertEqual(first, self.wait_for(project, run, 'waiting_approval')['steps']['gate']['output'])
        self.seed_deployment(run, pipeline, 1)
        decision = self.approve(project, run, gateToken=first['gateToken'])['approvals']['gate']
        self.assertEqual((first['gateToken'], MERGED[1], 1), (decision['gateToken'], decision['snapshot'], decision['stagingCorrectionCycle']))

        second = self.wait_for(project, run, 'waiting_approval')['steps']['gate']['output']
        self.assertEqual((2, MERGED[2]), (second['stagingCorrectionCycle'], second['snapshot']))
        self.assertNotEqual(first['gateToken'], second['gateToken'])
        self.approve(project, run, 409, gateToken=first['gateToken'])
        self.assertEqual(second, self.wait_for(project, run, 'waiting_approval')['steps']['gate']['output'])
        self.seed_deployment(run, pipeline, 2)
        self.approve(project, run, gateToken=second['gateToken'])
        final = self.wait_for(project, run, 'succeeded')
        self.assertEqual('approved', final['steps']['verify']['repairState'])
        self.assertEqual(MERGED[2], final['steps']['verify']['output']['revision'])

    def test_correction_cannot_run_tests_ahead_of_their_original_gate(self):
        project, pipeline, run = self.setup_workflow(early=True)
        first = self.wait_for(project, run, 'waiting_approval')
        self.assertEqual('early', first['pendingNodeId'])
        self.assertFalse(any(call['runId'] == run and call['node']['type'] == 'test' for call in StagingRunner.calls))
        self.approve(project, run, nodeId='early')
        self.wait_for(project, run, 'waiting_approval')
        self.seed_deployment(run, pipeline, 0)
        self.approve(project, run)
        failed = self.wait_for(project, run, 'failed')
        self.assertIn('early', failed['error'])
        self.assertFalse(any(call['runId'] == run and call.get('stagingCorrection') for call in StagingRunner.calls))


if __name__ == '__main__':
    unittest.main()
