"""A review-correction coder that cannot implement the findings pauses the run on its reviewer and asks the owner."""
import json
import unittest
import uuid
from unittest.mock import patch

import control_plane
from control_plane import edge, graph, node

PASSWORD = 'fixture-repair-ask-password'
ORIGINAL = 'a' * 40
CORRECTED = 'b' * 40
TARGET = 'c' * 40
PR = 'https://github.com/fixture/project/pull/9'
FINDINGS = ['Fix A\nspans two lines', 'Fix B']
REASON = 'The schema\nlives outside the repository  ‮ and cannot be read.'


class RepairRunner(control_plane.Runner):
    calls = []
    script = []      # what each correction coder dispatch does, in order; an empty list means it fixes the code
    scenario = 'review'
    asks = []        # questions the first coder dispatch asks, in order

    def do_POST(self):
        if self.path != '/execute' or self.headers.get('Authorization') != 'Bearer ' + self.shared_token:
            self.send_error(401)
            return
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.calls.append(request)
        self.write_json(self.respond(request))

    @staticmethod
    def has_review(request):
        """Recorded approval, or an owner override that names exactly the delivered snapshot."""
        review = request['previous'].get('reviewer', {}).get('output', {})
        delivered = request['previous']['coder']['output']['snapshot']
        override = request.get('reviewOverride')
        if override is not None:
            return override['snapshot'] == delivered and override['decision'] == 'skip_findings'
        return review.get('verdict') == 'approve' and review.get('findings') == []

    def respond(self, request):
        kind, repair = request['node']['type'], request.get('repair')
        snapshot = repair['expectedSnapshot'] if repair else ORIGINAL
        if kind == 'coder' and repair:
            step = self.script.pop(0) if self.script else 'fix'
            cannot = {'snapshot': snapshot, 'changed': False, 'errorCode': 'coder_cannot_implement', 'reason': REASON,
                      'summary': 'The coder could not implement the findings.'}
            if step == 'cannot-effects':
                return {'status': 'failed', 'output': {**cannot, 'mcpCalls': [{'server': 'docs', 'name': 'read', 'isError': False}]}}
            if step == 'cannot-moved':
                return {'status': 'failed', 'output': {**cannot, 'snapshot': CORRECTED}}
            if step == 'cannot':
                return {'status': 'failed', 'output': cannot}
            return {'status': 'succeeded', 'output': {'snapshot': CORRECTED, 'changed': True, 'summary': 'Fixed.'}}
        if kind == 'coder' and self.asks:
            return {'status': 'waiting_approval', 'output': {
                'summary': 'Needs an answer.', 'artifacts': [], 'kind': 'clarification', 'clarification': self.asks.pop(0),
                'snapshot': ORIGINAL, 'cli': 'codex', 'changed': False}}
        if kind == 'coder':
            return {'status': 'succeeded', 'output': {'snapshot': snapshot, 'changed': True}}
        if kind == 'test':
            if self.scenario == 'test' and not repair:
                return {'status': 'failed', 'output': {'snapshot': snapshot, 'exitCode': 1, 'summary': 'Test failed.'}}
            return {'status': 'succeeded', 'output': {'snapshot': snapshot, 'exitCode': 0}}
        if kind == 'reviewer':
            if not repair and self.scenario == 'review':
                return {'status': 'failed', 'output': {'snapshot': snapshot, 'verdict': 'request_changes', 'findings': FINDINGS}}
            return {'status': 'succeeded', 'output': {'snapshot': snapshot, 'verdict': 'approve', 'findings': []}}
        if kind == 'deliver' and not self.has_review(request):
            return {'status': 'failed', 'output': {'summary': 'No review evidence for this snapshot.'}}
        if kind == 'deliver' and request['node']['config']['mode'] == 'merge-pr':
            first = sum(call['node']['id'] == 'deliver' for call in self.calls if call['runId'] == request['runId']) == 1
            receipt = {'snapshot': ORIGINAL, 'pullRequestUrl': PR, 'mergeState': 'blocked',
                       'artifacts': [{'type': 'link', 'name': 'pull-request', 'content': PR}]}
            return {'status': 'failed', 'output': {**receipt, 'errorCode': 'merge_target_changed', 'targetSnapshot': TARGET}} if first else \
                {'status': 'succeeded', 'output': {**receipt, 'snapshot': request['previous']['coder']['output']['snapshot'], 'mergeState': 'merged'}}
        if not request['approved']:
            return {'status': 'waiting_approval', 'output': {'summary': 'Approve the reviewed snapshot for publication.'}}
        return {'status': 'succeeded', 'output': {'snapshot': snapshot, 'pullRequestUrl': PR}}


class RepairClarifications(unittest.TestCase):
    request = control_plane.ControlPlane.request
    start = control_plane.ControlPlane.start
    stop = staticmethod(control_plane.ControlPlane.stop)
    publish = control_plane.ControlPlane.publish
    wait_for = control_plane.ControlPlane.wait_for
    profile_connection = control_plane.ControlPlane.profile_connection

    @classmethod
    def setUpClass(cls):
        with patch.object(control_plane, 'Runner', RepairRunner):
            control_plane.ControlPlane.setUpClass.__func__(cls)
        cls.admin.call('/api/auth/accept', 'POST', {'token': cls.invite, 'password': PASSWORD})
        invited = cls.admin.call('/api/users/invite', 'POST', {'username': 'member'})[1]
        cls.member.call('/api/auth/accept', 'POST', {'token': invited['token'], 'password': PASSWORD})

    def begin(self, *script, scenario='review', asks=(), expected='waiting_approval', mode='approved-pr', body=None):
        source = {'kind': 'git', 'location': 'https://github.com/fixture/project', 'ref': 'refs/heads/main'} \
            if mode == 'merge-pr' else {'kind': 'local', 'location': 'approved'}
        project = self.request(self.admin, 201, '/api/projects', 'POST', {'name': 'Repair ask', 'source': source})
        project = f'/api/projects/{project["id"]}'
        self.request(self.admin, 200, project + '/members', 'POST', {'username': 'member', 'role': 'member'})
        nodes = [node('trigger'), node('coder'), node('test', config={'recipe': 'project'} if scenario == 'test' else {}), node('reviewer'),
                 node('deliver', config={'mode': mode, 'connection': 'delivery', **({'base': 'main'} if mode == 'merge-pr' else {}), **({'body': body} if body else {})})]
        ids = [item['id'] for item in nodes]
        flow, _ = self.publish(project, graph(nodes, *(edge(left, right) for left, right in zip(ids, ids[1:]))))
        RepairRunner.calls.clear()
        RepairRunner.script[:] = list(script)
        RepairRunner.asks[:] = list(asks)
        RepairRunner.scenario = scenario
        delivery = self.profile_connection(project, 'Delivery', 'github')['id']
        run = self.request(self.admin, 201, project + '/runs', 'POST', {
            'flowId': flow['id'], 'input': {'task': 'Repair ask'}, 'connectionIds': {'delivery': delivery}})
        return project, run, self.wait_for(project, run['id'], expected)

    @staticmethod
    def answer(gate, **changes):
        return {'requestId': str(uuid.uuid4()), 'nodeId': 'reviewer', 'gateToken': gate['gateToken'], 'round': gate['round'], **changes}

    @staticmethod
    def dispatches(run, node_id):
        return [call for call in RepairRunner.calls if call['runId'] == run['id'] and call['node']['id'] == node_id]

    def test_gate_explanation_redispatch_and_guards(self):
        project, run, waiting = self.begin('cannot', 'fix')
        path = f'{project}/runs/{run["id"]}'
        reviewer = waiting['steps']['reviewer']
        gate = reviewer['output']
        # RQ-1: the gate lives on the reviewer and keeps the coder step succeeded; the failed report is in the repair history.
        self.assertEqual(('reviewer', 'waiting_approval', 'active', 'succeeded'),
                         (waiting['pendingNodeId'], reviewer['status'], reviewer['repairState'], waiting['steps']['coder']['status']))
        self.assertEqual(('clarification', 'repair_cannot_implement', 1, 1, 'coder', ORIGINAL, 1, 2),
                         (gate['kind'], gate['questionSource'], gate['correctionRound'], gate['round'], gate['coderId'],
                          gate['snapshot'], gate['round'], gate['maxRounds']))
        self.assertEqual(['skip-finding', 'explain'], [option['id'] for option in gate['clarification']['options']])
        self.assertTrue(gate['clarification']['allowFreeText'])
        self.assertEqual(['Fix A spans two lines', 'Fix B'], gate['findings'])
        self.assertEqual('Kodlayıcı inceleme düzeltmesini (düzeltme turu 1) yapamadı: The schema lives outside the repository and cannot be read. Nasıl ilerleyelim?',
                         gate['clarification']['question'])
        failed = reviewer['repairHistory'][-1]
        self.assertEqual((1, 'coder', 'failed', 'coder_cannot_implement'), (failed['round'], failed['type'], failed['status'], failed['output']['errorCode']))
        self.assertEqual('clarification', self.request(self.admin, 200, f'{project}/runs')[0]['outcome']['reason'])

        # RQ-6: guards.
        self.request(self.member, 403, path + '/answer', 'POST', self.answer(gate, text='x'))
        self.request(self.admin, 409, path + '/answer', 'POST', self.answer(gate, text='x', gateToken=str(uuid.uuid4())))
        self.request(self.admin, 409, path + '/answer', 'POST', self.answer(gate, text='x', round=2))
        self.request(self.admin, 409, path + '/approve', 'POST', {'nodeId': 'reviewer', 'approved': True})
        # RQ-3: an explanation needs text.
        self.request(self.admin, 400, path + '/answer', 'POST', self.answer(gate, optionId='explain'))
        self.request(self.admin, 400, path + '/answer', 'POST', self.answer(gate))
        self.request(self.admin, 400, path + '/answer', 'POST', self.answer(gate, optionId='nope', text='x'))
        self.assertEqual(2, len(self.dispatches(run, 'coder')))

        body = self.answer(gate, text='  Read the schema from docs/schema.sql.  ')
        answered = self.request(self.admin, 200, path + '/answer', 'POST', body)
        self.request(self.admin, 200, path + '/answer', 'POST', body)
        self.request(self.admin, 409, path + '/answer', 'POST', {**body, 'text': 'different'})
        self.assertEqual([('reviewer', 1, 'explain')], [(item['nodeId'], item['round'], item['answer']['optionId']) for item in answered['clarifications']])
        self.assertEqual('Fix A spans two lines', answered['clarifications'][0]['question']['findings'][0])
        finished = self.wait_for(project, run['id'], 'waiting_approval')
        self.assertEqual('deliver', finished['pendingNodeId'])
        coders = self.dispatches(run, 'coder')
        self.assertEqual(3, len(coders))
        first, second = coders[1:]
        self.assertEqual(first['repair'], second['repair'])
        self.assertEqual(1, second['repair']['round'])
        self.assertNotIn('repairClarification', first)
        self.assertEqual({'correctionRound': 1, 'answers': [{
            'round': 1, 'question': gate['clarification']['question'], 'findings': ['Fix A spans two lines', 'Fix B'],
            'answer': {'optionId': 'explain', 'label': 'Açıklayacağım', 'text': 'Read the schema from docs/schema.sql.'}}]},
            second['repairClarification'])
        self.assertEqual('approved', finished['steps']['reviewer']['repairState'])
        self.assertNotIn('skippedFindings', finished['steps']['reviewer']['output'])
        # The explanation never reaches the reviewer, tests or delivery.
        for other in ('test', 'reviewer', 'deliver'):
            self.assertTrue(all('repairClarification' not in call for call in self.dispatches(run, other)))
        self.assertNotIn('body', self.dispatches(run, 'deliver')[0]['node']['config'])

    def test_skip_continues_with_the_unchanged_verdict_and_names_findings_in_the_pull_request(self):
        project, run, waiting = self.begin('cannot')
        path = f'{project}/runs/{run["id"]}'
        gate = waiting['steps']['reviewer']['output']
        before = len(RepairRunner.calls)
        skip = self.answer(gate, optionId='skip-finding', text='  Known gap.  ')
        self.request(self.admin, 200, path + '/answer', 'POST', skip)
        finished = self.wait_for(project, run['id'], 'waiting_approval')
        self.request(self.admin, 200, path + '/answer', 'POST', skip)
        self.request(self.admin, 409, path + '/answer', 'POST', {**skip, 'optionId': 'explain'})
        self.assertEqual('deliver', finished['pendingNodeId'])
        # RQ-4: no coder, test or reviewer dispatch; only delivery followed.
        self.assertEqual(['deliver'], [call['node']['id'] for call in RepairRunner.calls[before:]])
        reviewer = finished['steps']['reviewer']
        output = reviewer['output']
        self.assertEqual(('succeeded', 'skipped', 'request_changes', ORIGINAL), (reviewer['status'], reviewer['repairState'], output['verdict'], output['snapshot']))
        self.assertEqual(FINDINGS, output['skippedFindings'])
        self.assertEqual(FINDINGS, output['findings'])
        decision = output['ownerDecision']
        self.assertEqual(('skip_findings', 'studio-admin', 1, 1, 'Known gap.'),
                         (decision['decision'], decision['actor'], decision['correctionRound'], decision['clarificationRound'], decision['note']))
        self.assertTrue(decision['actorId'] and decision['decidedAt'])
        self.assertEqual(str, type(decision['actorId']))
        self.assertRegex(decision['decidedAt'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)$')
        uuid.UUID(decision['actorId'])
        body = self.dispatches(run, 'deliver')[0]['node']['config']['body']
        self.assertEqual(f'Reviewed Studio snapshot `{ORIGINAL}`.\n\nSkipped review findings (project owner decision in Studio):\n'
                         '- Fix A spans two lines\n- Fix B', body)
        # The runner receives the owner decision for exactly the delivered snapshot; no approval is synthesized.
        override = self.dispatches(run, 'deliver')[0]['reviewOverride']
        self.assertEqual({'reviewerId', 'snapshot', 'decision', 'actorId', 'decidedAt', 'skippedFindings'}, set(override))
        self.assertEqual(('reviewer', ORIGINAL, 'skip_findings', ['Fix A spans two lines', 'Fix B']),
                         (override['reviewerId'], override['snapshot'], override['decision'], override['skippedFindings']))
        self.assertEqual((decision['actorId'], decision['decidedAt']), (override['actorId'], override['decidedAt']))
        self.assertEqual(len(RepairRunner.calls), before + 1)
        self.request(self.admin, 200, path + '/approve', 'POST', {'nodeId': 'deliver', 'approved': True})
        self.wait_for(project, run['id'], 'succeeded')
        self.assertEqual(override, self.dispatches(run, 'deliver')[1]['reviewOverride'])

    def test_skip_pull_request_body_is_capped_and_merge_delivery_uses_the_override(self):
        header = '\n\nSkipped review findings (project owner decision in Studio):'
        first = '\n- Fix A spans two lines'
        original = 'x' * (16_384 - len(header) - len(first) - 2)
        project, run, waiting = self.begin('cannot', body=original)
        gate = waiting['steps']['reviewer']['output']
        self.request(self.admin, 200, f'{project}/runs/{run["id"]}/answer', 'POST', self.answer(gate, optionId='skip-finding'))
        self.wait_for(project, run['id'], 'waiting_approval')
        body = self.dispatches(run, 'deliver')[0]['node']['config']['body']
        self.assertEqual(original + header + first, body)
        self.assertLessEqual(len(body), 16_384)
        # A merge-target change after a skip is not corrected (no independent approval exists); delivery itself used the override.
        project, run, waiting = self.begin('cannot', mode='merge-pr')
        gate = waiting['steps']['reviewer']['output']
        self.request(self.admin, 200, f'{project}/runs/{run["id"]}/answer', 'POST', self.answer(gate, optionId='skip-finding'))
        failed = self.wait_for(project, run['id'], 'failed')
        self.assertEqual('skip_findings', self.dispatches(run, 'deliver')[0]['reviewOverride']['decision'])
        self.assertEqual(1, len(self.dispatches(run, 'deliver')))
        self.assertEqual(2, len(self.dispatches(run, 'coder')))
        self.assertIn('Automatic merge correction needs', failed['error'])

    def test_cancel_while_gated_ends_the_run_without_another_dispatch(self):
        project, run, waiting = self.begin('cannot')
        before = len(RepairRunner.calls)
        self.assertEqual('canceled', self.request(self.admin, 200, f'{project}/runs/{run["id"]}/cancel', 'POST')['status'])
        self.assertEqual(before, len(RepairRunner.calls))

    def test_test_origin_round_offers_only_an_explanation(self):
        project, run, waiting = self.begin('cannot', scenario='test')
        path = f'{project}/runs/{run["id"]}'
        gate = waiting['steps']['reviewer']['output']
        # RQ-2: no reviewer findings exist, so skipping is not offered or accepted.
        self.assertEqual(['explain'], [option['id'] for option in gate['clarification']['options']])
        self.request(self.admin, 400, path + '/answer', 'POST', self.answer(gate, optionId='skip-finding'))
        # RQ-6: cancel ends the waiting gate.
        self.assertEqual('canceled', self.request(self.admin, 200, path + '/cancel', 'POST')['status'])

    def test_ineligible_reports_stop_as_before(self):
        for script, label in (('cannot-effects', 'recorded effects'), ('cannot-moved', 'moved snapshot')):
            with self.subTest(label):
                project, run, failed = self.begin(script, expected='failed')
                self.assertEqual('stopped', failed['steps']['reviewer']['repairState'])
                self.assertIn('could not finish review correction round 1', failed['error'])
                self.assertEqual([], failed['clarifications'])
        # A merge-conflict correction is not a review correction: the same report stops the run.
        project, run, failed = self.begin('cannot', scenario='approved', mode='merge-pr', expected='failed')
        self.assertEqual('stopped', failed['steps']['deliver']['repairState'])
        self.assertEqual([], failed['clarifications'])
        self.assertTrue(any(call.get('repair', {}).get('mergeConflict') for call in self.dispatches(run, 'coder')))

    def test_two_repair_questions_per_reviewer_and_first_dispatch_questions_do_not_count(self):
        ask = {'question': 'Which style?', 'allowFreeText': False, 'options': [{'id': 'plain', 'label': 'Plain', 'description': ''}]}
        project, run, waiting = self.begin('cannot', 'cannot', 'cannot', asks=[ask])
        path = f'{project}/runs/{run["id"]}'
        question = waiting['steps']['coder']['output']
        self.assertEqual('coder', waiting['pendingNodeId'])
        self.request(self.admin, 200, path + '/answer', 'POST', {
            'requestId': str(uuid.uuid4()), 'nodeId': 'coder', 'gateToken': question['gateToken'], 'round': 1, 'optionId': 'plain'})
        gate = self.wait_for(project, run['id'], 'waiting_approval')['steps']['reviewer']['output']
        self.assertEqual((1, 'reviewer'), (gate['round'], self.request(self.admin, 200, path)['pendingNodeId']))
        self.request(self.admin, 200, path + '/answer', 'POST', self.answer(gate, text='First hint'))
        second = self.wait_for(project, run['id'], 'waiting_approval')['steps']['reviewer']['output']
        self.assertEqual((2, 1), (second['round'], second['correctionRound']))
        self.assertNotEqual(gate['gateToken'], second['gateToken'])
        self.request(self.admin, 200, path + '/answer', 'POST', self.answer(second, text='Second hint'))
        failed = self.wait_for(project, run['id'], 'failed')
        self.assertIn('could not finish review correction round 1', failed['error'])
        self.assertEqual('stopped', failed['steps']['reviewer']['repairState'])
        coders = [call for call in self.dispatches(run, 'coder') if call.get('repair')]
        self.assertEqual(3, len(coders))
        self.assertEqual(['First hint', 'Second hint'], [item['answer']['text'] for item in coders[2]['repairClarification']['answers']])
        self.assertEqual([1, 2], [item['round'] for item in coders[2]['repairClarification']['answers']])
        self.assertEqual(['coder', 'reviewer', 'reviewer'], [item['nodeId'] for item in failed['clarifications']])


if __name__ == '__main__':
    unittest.main()
