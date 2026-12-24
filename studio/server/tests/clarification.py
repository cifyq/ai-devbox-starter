"""A coder step can pause the run with a question, an owner answers it, and the same step continues."""
import json
import unittest
import uuid
from unittest.mock import patch

import control_plane
from control_plane import edge, graph, node

PASSWORD = 'fixture-clarification-password'
SNAPSHOT = 'a' * 40


def question(**changes):
    asked = {'question': 'Depoda Python kodu yok. Nasıl ilerleyeyim?', 'allowFreeText': False,
             'options': [{'id': 'scaffold', 'label': 'Yeni proje', 'description': ''},
                         {'id': 'point', 'label': 'Kodun yerini belirteceğim', 'description': 'Yolu yazın'}]}
    return {**asked, **changes}


class AskingRunner(control_plane.Runner):
    calls = []
    reviewer_mode = None
    asks = []  # clarification payloads to return in order; an empty list lets the coder finish

    def do_POST(self):
        if self.path != '/execute' or self.headers.get('Authorization') != 'Bearer ' + self.shared_token:
            self.send_error(401)
            return
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.calls.append(request)
        kind = request['node']['type']
        asking = {'summary': 'The coder needs an answer before continuing.', 'artifacts': [], 'kind': 'clarification',
                  'clarification': question(), 'snapshot': SNAPSHOT, 'cli': 'codex', 'changed': False}
        if kind == 'coder' and request.get('repair'):
            self.write_json({'status': 'waiting_approval', 'output': asking})
            return
        if kind == 'reviewer' and self.reviewer_mode == 'ask':
            self.write_json({'status': 'waiting_approval', 'output': asking})
            return
        if kind == 'reviewer' and self.reviewer_mode == 'changes':
            self.write_json({'status': 'failed', 'output': {'summary': 'Changes needed.', 'snapshot': SNAPSHOT,
                                                            'verdict': 'request_changes', 'findings': ['Fix it.']}})
            return
        if kind == 'coder' and self.asks:
            asked = self.asks.pop(0)
            if '_raw' in asked:
                self.write_json({'status': 'waiting_approval', 'output': asked['_raw']})
                return
            self.write_json({'status': 'waiting_approval', 'output': {
                'summary': 'The coder needs an answer before continuing.', 'artifacts': [], 'kind': 'clarification',
                'clarification': asked, 'snapshot': SNAPSHOT, 'cli': 'codex', 'changed': False}})
            return
        self.write_json({'status': 'succeeded', 'output': {'summary': kind, 'snapshot': SNAPSHOT, 'changed': True}})


class Clarifications(unittest.TestCase):
    request = control_plane.ControlPlane.request
    start = control_plane.ControlPlane.start
    stop = staticmethod(control_plane.ControlPlane.stop)
    wait_for = control_plane.ControlPlane.wait_for

    @classmethod
    def setUpClass(cls):
        with patch.object(control_plane, 'Runner', AskingRunner):
            control_plane.ControlPlane.setUpClass.__func__(cls)
        cls.admin.call('/api/auth/accept', 'POST', {'token': cls.invite, 'password': PASSWORD})
        invited = cls.admin.call('/api/users/invite', 'POST', {'username': 'member'})[1]
        cls.member.call('/api/auth/accept', 'POST', {'token': invited['token'], 'password': PASSWORD})

    def paused_run(self, *asks, expected='waiting_approval', reviewer=None):
        project = self.request(self.admin, 201, '/api/projects', 'POST', {'name': 'Ask', 'source': {'kind': 'empty'}})
        project = f'/api/projects/{project["id"]}'
        self.request(self.admin, 200, project + '/members', 'POST', {'username': 'member', 'role': 'member'})
        model = self.request(self.admin, 201, project + '/connections', 'POST', {
            'name': 'Model', 'scope': 'project', 'provider': 'codex', 'secret': 'fixture-only-model-key'})
        flow = self.request(self.admin, 201, project + '/flows', 'POST', {
            'name': 'Ask flow', 'connectionIds': {'codex': model['id']},
            'graph': graph([node('trigger'), node('coder', config={'agent': 'codex'}), *([node('test'), node('reviewer', config={'agent': 'codex'})] if reviewer else [])],
                           edge('trigger', 'coder'), *([edge('coder', 'test'), edge('test', 'reviewer')] if reviewer else []))})
        self.request(self.admin, 200, f'{project}/flows/{flow["id"]}/publish', 'POST', {'revision': flow['revision']})
        AskingRunner.calls.clear()
        AskingRunner.asks[:] = list(asks)
        AskingRunner.reviewer_mode = reviewer
        run = self.start(project, flow, {'title': 'Ask'})
        return project, flow, run, self.wait_for(project, run['id'], expected)

    @staticmethod
    def answer(gate, **changes):
        return {'requestId': str(uuid.uuid4()), 'nodeId': 'coder', 'gateToken': gate['gateToken'], 'round': gate['round'],
                'optionId': 'scaffold', **changes}

    def test_pause_permissions_stale_gates_answer_and_round_limit(self):
        project, _, run, waiting = self.paused_run(question(), question(question='Hangi çatı?', allowFreeText=True, options=[]), question())
        path = f'{project}/runs/{run["id"]}'
        gate = waiting['steps']['coder']['output']
        # The retained snapshot is internal (hidden from the API); the re-dispatch below proves it was kept.
        self.assertEqual(('coder', 'clarification', 1, 2, SNAPSHOT),
                         (waiting['pendingNodeId'], gate['kind'], gate['round'], gate['maxRounds'], gate['snapshot']))
        self.assertEqual({'allowed': True, 'round': 1, 'maxRounds': 2, 'answers': []}, AskingRunner.calls[0]['clarification'])
        listed = self.request(self.admin, 200, f'{project}/runs')[0]
        self.assertEqual('clarification', listed['outcome']['reason'])

        # Permissions, stale gates, validation and the approve guard.
        self.request(self.member, 403, path + '/answer', 'POST', self.answer(gate))
        self.request(self.admin, 409, path + '/answer', 'POST', self.answer(gate, gateToken=str(uuid.uuid4())))
        self.request(self.admin, 409, path + '/answer', 'POST', self.answer(gate, round=2))
        self.request(self.admin, 409, path + '/answer', 'POST', self.answer(gate, nodeId='trigger'))
        self.request(self.admin, 400, path + '/answer', 'POST', self.answer(gate, optionId='nope'))
        self.request(self.admin, 400, path + '/answer', 'POST', self.answer(gate, optionId=None))
        self.request(self.admin, 400, path + '/answer', 'POST', self.answer(gate, text='free'))
        self.request(self.admin, 409, path + '/approve', 'POST', {'nodeId': 'coder', 'approved': True})

        # Answer, idempotent replay and the re-dispatch of the same step on the same snapshot.
        body = self.answer(gate)
        answered = self.request(self.admin, 200, path + '/answer', 'POST', body)
        self.assertEqual(['scaffold'], [item['answer']['optionId'] for item in answered['clarifications']])
        self.request(self.admin, 200, path + '/answer', 'POST', body)
        self.request(self.admin, 409, path + '/answer', 'POST', {**body, 'optionId': 'point'})
        second = self.wait_for(project, run['id'], 'waiting_approval')
        self.assertEqual(2, len(AskingRunner.calls))
        redispatch = AskingRunner.calls[1]
        self.assertEqual(SNAPSHOT, redispatch['expectedRetainedSnapshot'])
        self.assertEqual(question()['question'], redispatch['clarification']['answers'][0]['question'])
        self.assertEqual({'optionId': 'scaffold', 'label': 'Yeni proje'}, redispatch['clarification']['answers'][0]['answer'])
        self.assertEqual((True, 2), (redispatch['clarification']['allowed'], redispatch['clarification']['round']))

        # Round 2 takes free text; after it asking is no longer allowed and a third question is invalid.
        gate = second['steps']['coder']['output']
        self.assertEqual(2, gate['round'])
        self.request(self.admin, 409, path + '/answer', 'POST', {**body, 'round': 2, 'gateToken': gate['gateToken']})
        self.request(self.admin, 400, path + '/answer', 'POST', self.answer(gate, optionId=None, text='x' * 2001))
        self.request(self.admin, 400, path + '/answer', 'POST', self.answer(gate, optionId=None, text='   '))
        # Surrounding whitespace is trimmed before the length check; length counts code points and ZWJ emoji are allowed.
        typed = '\U0001F600' * 1990 + '\U0001F468\u200d\U0001F469'
        self.request(self.admin, 200, path + '/answer', 'POST', self.answer(gate, optionId=None, text='  ' + typed + ' ' * 2500))
        failed = self.wait_for(project, run['id'], 'failed')
        self.assertFalse(AskingRunner.calls[2]['clarification']['allowed'])
        self.assertEqual(2, len(AskingRunner.calls[2]['clarification']['answers']))
        self.assertEqual('clarification_invalid', failed['steps']['coder']['output']['errorCode'])
        self.assertEqual({'text': typed}, failed['clarifications'][1]['answer'])
        self.assertEqual(typed, AskingRunner.calls[2]['clarification']['answers'][1]['answer']['text'])

    def test_reference_branch_fields_branch_options_and_converted_question(self):
        extra = {'referenceBranch': {'id': 'branch-1', 'name': 'python-src', 'revision': 'b' * 40},
                 'branchSearch': {'status': 'ok', 'branches': 2, 'truncated': False}}
        branches = question(question='Hangi dal?', options=[{'id': 'branch-1', 'label': 'python-src', 'description': ''},
                                                          {'id': 'branch-2', 'label': 'legacy', 'description': ''}])
        converted = question(question='Kodlayıcı görevi bu haliyle uygulayamadı: kod yok. Nasıl ilerleyelim?', allowFreeText=True,
                             options=[{'id': 'show-code', 'label': 'Kodun yerini göstereceğim', 'description': 'Dalı yazın.'},
                                      {'id': 'start-fresh', 'label': 'Sıfırdan oluştur', 'description': 'Baştan uygula.'}])
        for asked, label, option in ((branches, 'python-src', 'branch-1'), (converted, 'Sıfırdan oluştur', 'start-fresh')):
            output = {'summary': 'Needs input.', 'artifacts': [], 'kind': 'clarification', 'clarification': asked, 'snapshot': SNAPSHOT,
                      'cli': 'codex', 'changed': False, **extra, 'questionSource': 'cannot_implement', 'reason': 'kod yok'}
            project, _, run, waiting = self.paused_run({'_raw': output})
            stored = self.request(self.admin, 200, f'{project}/runs/{run["id"]}')['steps']['coder']['output']
            self.assertEqual((extra['referenceBranch'], extra['branchSearch'], 'cannot_implement', 'kod yok'),
                             (stored['referenceBranch'], stored['branchSearch'], stored['questionSource'], stored['reason']))
            gate = waiting['steps']['coder']['output']
            self.request(self.admin, 200, f'{project}/runs/{run["id"]}/answer', 'POST', self.answer(gate, optionId=option))
            self.wait_for(project, run['id'], 'succeeded')
            sent = AskingRunner.calls[1]['clarification']['answers'][0]['answer']
            self.assertEqual({'optionId': option, 'label': label}, sent)

    def test_invalid_shapes_fail_and_cancel_ends_a_waiting_question(self):
        option = question()['options'][0]
        for bad in (question(extra=1), question(options=[option, option]), question(question='a\nb'), question(options=[]),
                    question(options=[{**option, 'id': 'Bad Id'}]), question(options=[option] * 5), question(question='a\u202eb'), question(question='   '),
                    question(options=[{**option, 'label': '\u200b'}]), {'_raw': ['not', 'an', 'object']}, {'_raw': {'kind': ['x']}}):
            _, _, _, failed = self.paused_run(bad, expected='failed')
            self.assertEqual('clarification_invalid', failed['steps']['coder']['output']['errorCode'], bad)
        # A reviewer cannot ask, and a review-correction coder dispatch is told not to ask.
        _, _, _, failed = self.paused_run(reviewer='ask', expected='failed')
        self.assertEqual('clarification_invalid', failed['steps']['reviewer']['output']['errorCode'])
        _, _, _, failed = self.paused_run(reviewer='changes', expected='failed')
        repair_calls = [call for call in AskingRunner.calls if call.get('repair')]
        self.assertTrue(repair_calls)
        self.assertFalse(repair_calls[0]['clarification']['allowed'])
        self.assertEqual('clarification_invalid', failed['steps']['reviewer']['repairHistory'][-1]['output']['errorCode'])
        project, _, run, waiting = self.paused_run(question())
        canceled = self.request(self.admin, 200, f'{project}/runs/{run["id"]}/cancel', 'POST')
        self.assertEqual('canceled', canceled['status'])


if __name__ == '__main__':
    unittest.main()
