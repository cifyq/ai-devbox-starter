"""Coder execution/interaction config: validation, autonomous review corrections, the pull request section and unchanged ask payloads."""
import json
import unittest
import uuid
from unittest.mock import patch

import control_plane
import repair_clarification
from control_plane import edge, graph, node
from repair_clarification import RepairRunner, ORIGINAL

AUTONOMOUS = {'execution': 'agent', 'agent': 'codex', 'connection': 'model', 'interaction': 'autonomous'}
PASSWORD = 'fixture-agent-execution-password'
AUTO_TEXT = ('Proje sahibi otomatik modda: bulguyu en iyi bildiğin şekilde, görevin amacına uygun biçimde uygula. '
             'Uygulayamadığın kısmı raporla.')


class AgentRunner(RepairRunner):
    extra = {}   # merged into the first (non-repair) coder output

    def respond(self, request):
        result = super().respond(request)
        if request['node']['type'] == 'coder' and not request.get('repair') and result['status'] == 'succeeded':
            result['output'] = {**result['output'], **self.extra}
        return result


class AgentExecution(unittest.TestCase):
    request = control_plane.ControlPlane.request
    start = control_plane.ControlPlane.start
    stop = staticmethod(control_plane.ControlPlane.stop)
    publish = control_plane.ControlPlane.publish
    wait_for = control_plane.ControlPlane.wait_for
    profile_connection = control_plane.ControlPlane.profile_connection

    @classmethod
    def setUpClass(cls):
        with patch.object(control_plane, 'Runner', AgentRunner):
            control_plane.ControlPlane.setUpClass.__func__(cls)
        cls.admin.call('/api/auth/accept', 'POST', {'token': cls.invite, 'password': PASSWORD})

    def project(self):
        created = self.request(self.admin, 201, '/api/projects', 'POST', {'name': 'Agent ' + uuid.uuid4().hex[:6], 'source': {'kind': 'local', 'location': 'approved'}})
        return f'/api/projects/{created["id"]}'

    def begin(self, coder, *script, scenario='review', expected='waiting_approval', extra=None, body=None):
        project = self.project()
        nodes = [node('trigger'), node('coder', config=coder), node('test'), node('reviewer'),
                 node('deliver', config={'mode': 'approved-pr', 'connection': 'delivery', **({'body': body} if body else {})})]
        ids = [item['id'] for item in nodes]
        flow, _ = self.publish(project, graph(nodes, *(edge(a, b) for a, b in zip(ids, ids[1:]))))
        AgentRunner.calls.clear()
        AgentRunner.script[:] = list(script)
        AgentRunner.asks[:] = []
        AgentRunner.scenario = scenario
        AgentRunner.extra = extra or {}
        bindings = {'delivery': self.profile_connection(project, 'Delivery', 'github')['id']}
        if 'agent' in coder:
            bindings['model'] = self.profile_connection(project, 'Model', coder['agent'])['id']
        run = self.request(self.admin, 201, project + '/runs', 'POST', {
            'flowId': flow['id'], 'input': {'task': 'Agent'}, 'connectionIds': bindings})
        return project, run, self.wait_for(project, run['id'], expected)

    @staticmethod
    def coders(run):
        return [call for call in AgentRunner.calls if call['runId'] == run['id'] and call['node']['id'] == 'coder']

    def test_coder_config_validation(self):
        project = self.project()
        valid = {'agent': 'codex', 'execution': 'agent', 'interaction': 'autonomous', 'agentLimits': {'timeoutSeconds': 120, 'maxBudgetUsd': 50}}
        cases = [
            (201, valid), (201, {'interaction': 'ask'}), (201, {'execution': 'prompt', 'agent': 'codex'}),
            (400, {**valid, 'interaction': 'ask'}), (201, {'agent': 'codex', 'execution': 'agent'}),
            (400, {**valid, 'execution': 'both'}), (400, {**valid, 'interaction': 'maybe'}),
            (400, {**valid, 'agent': 'opencode'}), (400, {'execution': 'agent'}),
            (400, {**valid, 'profileId': str(uuid.uuid4()), 'profileRevision': 1}),
            (400, {**valid, 'agentLimits': {'timeoutSeconds': 119}}), (400, {**valid, 'agentLimits': {'timeoutSeconds': 1501}}),
            (400, {**valid, 'agentLimits': {'maxBudgetUsd': 0.4}}), (400, {**valid, 'agentLimits': {'maxBudgetUsd': 51}}),
            (400, {**valid, 'agentLimits': {'turns': 3}}), (400, {'execution': 'prompt', 'agentLimits': {'timeoutSeconds': 300}}),
        ]
        for status, coder in cases:
            with self.subTest(coder=coder):
                nodes = [node('trigger'), node('coder', config=coder)]
                self.publish_status(project, graph(nodes, edge('trigger', 'coder')), status)
        self.publish_status(project, graph([node('trigger', config={'execution': 'agent'})]), 400)

    def publish_status(self, project, definition, status):
        flow = self.request(self.admin, 201, project + '/flows', 'POST', {'name': 'Validation', 'graph': definition})
        self.request(self.admin, 200 if status == 201 else status, f'{project}/flows/{flow["id"]}/publish', 'POST', {'revision': flow['revision']})

    def test_autonomous_correction_explains_once_and_never_skips(self):
        project, run, finished = self.begin(AUTONOMOUS, 'cannot', 'fix')
        self.assertEqual('deliver', finished['pendingNodeId'])
        coders = self.coders(run)
        self.assertEqual(3, len(coders))
        self.assertFalse(coders[0]['clarification']['allowed'])
        self.assertEqual(AUTONOMOUS, coders[0]['node']['config'])
        answers = coders[2]['repairClarification']['answers']
        self.assertEqual(['explain', AUTO_TEXT], [answers[0]['answer']['optionId'], answers[0]['answer']['text']])
        # The agent reads its context from the dispatch: findings of the round and the automatic explain, never anything for the first dispatch.
        self.assertNotIn('agentContext', coders[0])
        context = coders[2]['agentContext']
        self.assertEqual({'findings.json', 'answers.json'}, set(context))
        self.assertEqual(['Fix A spans two lines', 'Fix B'], json.loads(context['findings.json'])['findings'])
        self.assertEqual(AUTO_TEXT, json.loads(context['answers.json'])['repairClarification']['answers'][0]['answer']['text'])
        stored = finished['clarifications']
        self.assertEqual([('reviewer', 1, 'explain', True)], [(i['nodeId'], i['round'], i['answer']['optionId'], i['answer'].get('auto')) for i in stored])
        self.assertEqual('repair_cannot_implement', stored[0]['question']['source'])
        self.assertEqual(['explain'], [option['id'] for option in stored[0]['question']['options']])
        reviewer = finished['steps']['reviewer']
        self.assertEqual('approved', reviewer['repairState'])
        self.assertNotIn('skippedFindings', reviewer['output'])
        # The automatic answer is never a skip: the delivery carries no skipped-findings section or owner override.
        deliver = [call for call in AgentRunner.calls if call['runId'] == run['id'] and call['node']['id'] == 'deliver'][0]
        self.assertNotIn('reviewOverride', deliver)
        self.assertNotIn('body', deliver['node']['config'])

    def test_agent_execution_without_interaction_is_autonomous(self):
        project, run, finished = self.begin({'execution': 'agent', 'agent': 'codex', 'connection': 'model'}, 'cannot', 'fix')
        self.assertEqual('deliver', finished['pendingNodeId'])
        coders = self.coders(run)
        self.assertFalse(coders[0]['clarification']['allowed'])
        self.assertEqual([('reviewer', True)], [(i['nodeId'], i['answer'].get('auto')) for i in finished['clarifications']])

    def test_second_cannot_implement_stops_and_is_not_trusted_as_a_skip(self):
        project, run, failed = self.begin(AUTONOMOUS, 'cannot', 'cannot', expected='failed')
        self.assertEqual('stopped', failed['steps']['reviewer']['repairState'])
        self.assertIn('could not finish review correction round 1', failed['error'])
        self.assertEqual(1, len(failed['clarifications']))
        self.assertEqual(3, len(self.coders(run)))

    def test_ask_and_absent_config_still_ask_the_owner(self):
        for coder in ({}, {'interaction': 'ask'}):
            with self.subTest(coder=coder):
                project, run, waiting = self.begin(coder, 'cannot')
                self.assertEqual('reviewer', waiting['pendingNodeId'])
                self.assertEqual([], waiting['clarifications'])
                first = self.coders(run)[0]
                self.assertEqual(coder, first['node']['config'])
                self.assertTrue(first['clarification']['allowed'])
                self.assertTrue(all('agentContext' not in call for call in self.coders(run)))
                self.assertEqual(['skip-finding', 'explain'], [o['id'] for o in waiting['steps']['reviewer']['output']['clarification']['options']])

    def test_pull_request_lists_unsupported_operations_from_coder_outputs(self):
        extra = {'unsupportedOperations': [{'operation': 'Delete remote branches', 'report': 'x'}, {'operation': 'Delete remote branches', 'report': 'y'},
                                           {'operation': 'o' * 400, 'report': 'z'}],
                 'notImplemented': 'Rotate the\nsigning key'}
        project, run, finished = self.begin(AUTONOMOUS, extra=extra, scenario='approved', body='Original body.')
        deliver = [call for call in AgentRunner.calls if call['runId'] == run['id'] and call['node']['id'] == 'deliver'][0]
        self.assertEqual('Original body.\n\nNot implemented (unsupported by Studio):\n- Delete remote branches\n- ' + 'o' * 300 +
                         '\n- Rotate the signing key', deliver['node']['config']['body'])
        # With only unsupported operations and no configured body, the default body names the delivered coder snapshot.
        project, run, finished = self.begin(AUTONOMOUS, extra={'notImplemented': 'Rotate the key'}, scenario='approved')
        deliver = [call for call in AgentRunner.calls if call['runId'] == run['id'] and call['node']['id'] == 'deliver'][0]
        self.assertEqual(f'Reviewed Studio snapshot `{ORIGINAL}`.\n\nNot implemented (unsupported by Studio):\n- Rotate the key', deliver['node']['config']['body'])
        # Without reported operations the delivery body is untouched.
        project, run, finished = self.begin({}, scenario='approved')
        deliver = [call for call in AgentRunner.calls if call['runId'] == run['id'] and call['node']['id'] == 'deliver'][0]
        self.assertNotIn('body', deliver['node']['config'])


if __name__ == '__main__':
    unittest.main()
