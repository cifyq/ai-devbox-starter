"""A coder's unsupported-operation question is stored with its report; the report never goes back to the coder."""
import json
import unittest
import uuid
from unittest.mock import patch

import control_plane
from control_plane import edge, graph, node

PASSWORD = 'fixture-unsupported-password'
SNAPSHOT = 'a' * 40
LONG_REPORT = 'r' * 4001 + '\U0001F600'
LONG_OPERATION = 'o' * 250
REPORT = 'Silinebilecek dallar:\n- old-branch\nOwner must verify.'
OPERATION = 'Uzak dalları sil'
QUESTION = {'question': f'Bu görev Studio\'nun yapamadığı bir işlem istiyor: {OPERATION}. Nasıl ilerleyelim?', 'allowFreeText': True,
            'options': [{'id': 'code-only', 'label': 'Yalnızca kod değişikliği kısmını yap', 'description': 'Desteklenmeyen işlem yapılmaz.'}]}


class UnsupportedRunner(control_plane.Runner):
    calls = []
    asked = False
    long = False

    def do_POST(self):
        if self.path != '/execute' or self.headers.get('Authorization') != 'Bearer ' + self.shared_token:
            self.send_error(401)
            return
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.calls.append(request)
        if request['node']['type'] == 'coder' and not request['clarification']['answers']:
            self.write_json({'status': 'waiting_approval', 'output': {
                'summary': 'The coder needs an answer before continuing.', 'artifacts': [], 'kind': 'clarification',
                'clarification': QUESTION, 'questionSource': 'unsupported_operation', 'operation': LONG_OPERATION if self.long else OPERATION, 'codePart': True,
                'report': LONG_REPORT if self.long else REPORT, 'snapshot': SNAPSHOT, 'cli': 'codex', 'changed': False}})
            return
        self.write_json({'status': 'succeeded', 'output': {'summary': 'done', 'snapshot': SNAPSHOT, 'changed': True}})


class UnsupportedOperation(unittest.TestCase):
    request = control_plane.ControlPlane.request
    start = control_plane.ControlPlane.start
    stop = staticmethod(control_plane.ControlPlane.stop)
    wait_for = control_plane.ControlPlane.wait_for

    @classmethod
    def setUpClass(cls):
        with patch.object(control_plane, 'Runner', UnsupportedRunner):
            control_plane.ControlPlane.setUpClass.__func__(cls)
        cls.admin.call('/api/auth/accept', 'POST', {'token': cls.invite, 'password': PASSWORD})

    def test_gate_is_stored_with_the_report_and_the_next_coder_payload_omits_it(self):
        for long in (False, True):
            with self.subTest(long=long):
                self.check(long)

    def check(self, long):
        UnsupportedRunner.long = long
        project = self.request(self.admin, 201, '/api/projects', 'POST', {'name': 'Unsupported', 'source': {'kind': 'empty'}})
        project = f'/api/projects/{project["id"]}'
        model = self.request(self.admin, 201, project + '/connections', 'POST', {
            'name': 'Model', 'scope': 'project', 'provider': 'codex', 'secret': 'fixture-only-model-key'})
        flow = self.request(self.admin, 201, project + '/flows', 'POST', {
            'name': 'Unsupported flow', 'connectionIds': {'codex': model['id']},
            'graph': graph([node('trigger'), node('coder', config={'agent': 'codex'})], edge('trigger', 'coder'))})
        self.request(self.admin, 200, f'{project}/flows/{flow["id"]}/publish', 'POST', {'revision': flow['revision']})
        UnsupportedRunner.calls.clear()
        run = self.start(project, flow, {'title': 'Unsupported'})
        waiting = self.wait_for(project, run['id'], 'waiting_approval')
        gate = waiting['steps']['coder']['output']
        self.assertEqual(('clarification', 'unsupported_operation', True),
                         (gate['kind'], gate['questionSource'], gate['codePart']))
        answer = {'requestId': str(uuid.uuid4()), 'nodeId': 'coder', 'gateToken': gate['gateToken'], 'round': gate['round'], 'optionId': 'code-only'}
        answered = self.request(self.admin, 200, f'{project}/runs/{run["id"]}/answer', 'POST', answer)
        stored = answered['clarifications'][0]['question']
        if long:
            # TS-3: the stored row is bounded to 200 / 4000 code points while the gate keeps the runner's text.
            self.assertEqual(('unsupported_operation', 'o' * 200, 'r' * 4000), (stored['source'], stored['operation'], stored['report']))
            self.assertEqual((LONG_OPERATION, LONG_REPORT), (gate['operation'], gate['report']))
        else:
            self.assertEqual(('unsupported_operation', OPERATION, REPORT), (stored['source'], stored['operation'], stored['report']))
            self.assertEqual((OPERATION, REPORT), (gate['operation'], gate['report']))
        self.assertEqual(QUESTION['question'], stored['question'])
        self.wait_for(project, run['id'], 'succeeded')
        if long:
            self.assertNotIn('rrrrrrrrrr', json.dumps(UnsupportedRunner.calls[1]))
        sent = UnsupportedRunner.calls[1]['clarification']
        self.assertEqual({'optionId': 'code-only', 'label': QUESTION['options'][0]['label']}, sent['answers'][0]['answer'])
        self.assertEqual({'round', 'question', 'options', 'allowFreeText', 'answer'}, set(sent['answers'][0]))
        self.assertNotIn('report', json.dumps(UnsupportedRunner.calls[1]))
        self.assertNotIn('Owner must verify', json.dumps(UnsupportedRunner.calls[1]))
        UnsupportedRunner.long = False


if __name__ == '__main__':
    unittest.main()
