"""Project context record API and the frozen per-run projectContext sent in agent step bodies."""
import json
import os
import shlex
import subprocess
import unittest
import uuid
from unittest.mock import patch

import control_plane
from control_plane import edge, graph, node

PASSWORD = 'fixture-context-password'


class ContextRunner(control_plane.Runner):
    calls = []
    during_staff = None
    fail_staff_once = False

    def do_POST(self):
        if self.path != '/execute' or self.headers.get('Authorization') != 'Bearer ' + self.shared_token:
            self.send_error(401)
            return
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.calls.append(request)
        kind = request['node']['type']
        if kind == 'staff' and ContextRunner.during_staff:
            ContextRunner.during_staff()
        if kind == 'staff' and ContextRunner.fail_staff_once:
            ContextRunner.fail_staff_once = False
            self.write_json({'status': 'failed', 'output': {'summary': 'fixture failure'}})
            return
        output = {'summary': kind, 'text': kind + ' handoff'} if kind == 'staff' else {'summary': kind}
        self.write_json({'status': 'succeeded', 'output': output})


class ProjectContextApi(unittest.TestCase):
    request = control_plane.ControlPlane.request
    start = control_plane.ControlPlane.start
    stop = staticmethod(control_plane.ControlPlane.stop)
    wait_for = control_plane.ControlPlane.wait_for
    member_as_owner = control_plane.ControlPlane.member_as_owner

    @classmethod
    def setUpClass(cls):
        with patch.object(control_plane, 'Runner', ContextRunner):
            control_plane.ControlPlane.setUpClass.__func__(cls)
        cls.admin.call('/api/auth/accept', 'POST', {'token': cls.invite, 'password': PASSWORD})
        invited = cls.admin.call('/api/users/invite', 'POST', {'username': 'member'})[1]
        cls.member.call('/api/auth/accept', 'POST', {'token': invited['token'], 'password': PASSWORD})

    def new_project(self):
        project = self.request(self.admin, 201, '/api/projects', 'POST', {'name': 'Context', 'source': {'kind': 'empty'}})
        self.request(self.admin, 200, f'/api/projects/{project["id"]}/members', 'POST', {'username': 'member', 'role': 'member'})
        return f'/api/projects/{project["id"]}'

    @staticmethod
    def update(revision, **values):
        return {'revision': revision, 'language': 'dotnet', 'framework': 'ASP.NET Core', 'frameworkVersion': '10',
                'stackLocked': True, 'buildCommand': 'dotnet build', 'testCommand': 'dotnet test', 'conventions': 'Use records.', **values}

    def test_record_permissions_validation_and_revisions(self):
        context = self.new_project() + '/context'
        fresh = self.request(self.member, 200, context)
        self.assertEqual((None, False, 'detected', 1), (fresh['language'], fresh['stackLocked'], fresh['source'], fresh['revision']))
        self.request(self.member, 403, context, 'PUT', self.update(1))
        self.request(self.admin, 400, context, 'PUT', {**self.update(1), 'revision': None})
        self.request(self.admin, 400, context, 'PUT', self.update(1, language='cobol'))
        self.request(self.admin, 400, context, 'PUT', self.update(1, conventions='é' * 2049))
        self.request(self.admin, 400, context, 'PUT', self.update(1, buildCommand='a\nb'))
        self.request(self.admin, 400, context, 'PUT', self.update(1, conventions='bell\x07'))
        self.request(self.admin, 400, context, 'PUT', self.update(1, framework='é' * 41))
        self.request(self.admin, 400, context, 'PUT', self.update(1, language=None, stackLocked=True))
        saved = self.request(self.admin, 200, context, 'PUT', self.update(1))
        self.assertEqual(('manual', 2, 'dotnet', True, 'studio-admin'), (saved['source'], saved['revision'], saved['language'],
                                                                              saved['stackLocked'], saved['updatedBy']))
        self.request(self.admin, 409, context, 'PUT', self.update(1, language='python'))
        cleared = self.request(self.admin, 200, context, 'PUT', self.update(2, language=None, stackLocked=False))
        self.assertEqual((None, 3), (cleared['language'], cleared['revision']))
        self.request(self.anonymous, 401, context)

    def test_agent_steps_get_one_frozen_context_and_other_steps_none(self):
        project = self.new_project()
        context = project + '/context'
        model = self.request(self.admin, 201, project + '/connections', 'POST', {
            'name': 'Model', 'scope': 'project', 'provider': 'codex', 'secret': 'fixture-only-model-key'})
        profile = self.request(self.admin, 201, project + '/agent-profiles', 'POST', {
            'name': 'lead', 'role': 'staff', 'roleTitle': 'Lead', 'agent': 'codex', 'model': 'fixture-model', 'connectionId': model['id']})
        definition = graph([node('trigger'), node('lead', 'staff', {'profileId': profile['id'], 'profileRevision': profile['revision'],
                                                                     'prompt': 'Prepare.'}),
                            node('council', config={'mode': 'codex-only', 'connections': {'codex': 'codex'}}), node('coder', config={'agent': 'codex'}), node('reviewer', config={'agent': 'codex'}), node('test')],
                           edge('trigger', 'lead'), edge('lead', 'council'), edge('council', 'coder'),
                           edge('coder', 'reviewer'), edge('reviewer', 'test'))
        flow = self.request(self.admin, 201, project + '/flows', 'POST', {
            'name': 'Context flow', 'graph': definition, 'connectionIds': {'codex': model['id']}})
        self.request(self.admin, 200, f'{project}/flows/{flow["id"]}/publish', 'POST', {'revision': flow['revision']})
        self.request(self.admin, 200, context, 'PUT', self.update(1))

        # The record changes after the first dispatch; the rest of the run must still see the frozen copy.
        ContextRunner.during_staff = lambda: self.admin.call(context, 'PUT', self.update(2, language='python', stackLocked=False))
        ContextRunner.calls.clear()
        first = self.start(project, flow, {'title': 'First'})
        self.wait_for(project, first['id'], 'succeeded')
        bodies = {call['node']['id']: call for call in ContextRunner.calls}
        self.assertNotIn('projectContext', bodies['test'])
        sent = [bodies[name]['projectContext'] for name in ('lead', 'council', 'coder', 'reviewer')]
        for copy in sent[1:]:
            self.assertEqual(sent[0], copy)
        self.assertEqual({'version': 1, 'record': {
            'stack': {'language': 'dotnet', 'framework': 'ASP.NET Core', 'version': '10', 'locked': True},
            'buildCommand': 'dotnet build', 'testCommand': 'dotnet test', 'conventions': 'Use records.', 'source': 'manual',
            'updatedAt': sent[0]['record']['updatedAt']}, 'memory': {'mode': 'none', 'entries': []}}, sent[0])
        self.assertRegex(sent[0]['record']['updatedAt'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')

        ContextRunner.during_staff = None
        ContextRunner.calls.clear()
        second = self.start(project, flow, {'title': 'Second'})
        self.wait_for(project, second['id'], 'succeeded')
        self.assertEqual(('python', False), tuple(ContextRunner.calls[0]['projectContext']['record']['stack'][key]
                                                  for key in ('language', 'locked')))

    def test_step_retry_reuses_the_frozen_context_after_the_record_changes(self):
        project = self.new_project()
        context = project + '/context'
        model = self.request(self.admin, 201, project + '/connections', 'POST', {
            'name': 'Model', 'scope': 'project', 'provider': 'codex', 'secret': 'fixture-only-model-key'})
        profile = self.request(self.admin, 201, project + '/agent-profiles', 'POST', {
            'name': 'lead', 'role': 'staff', 'roleTitle': 'Lead', 'agent': 'codex', 'model': 'fixture-model', 'connectionId': model['id']})
        flow = self.request(self.admin, 201, project + '/flows', 'POST', {
            'name': 'Retry flow', 'connectionIds': {'codex': model['id']},
            'graph': graph([node('trigger'), node('lead', 'staff', {'profileId': profile['id'], 'profileRevision': profile['revision'],
                                                                    'prompt': 'Prepare.'})], edge('trigger', 'lead'))})
        self.request(self.admin, 200, f'{project}/flows/{flow["id"]}/publish', 'POST', {'revision': flow['revision']})
        self.request(self.admin, 200, context, 'PUT', self.update(1))
        ContextRunner.calls.clear()
        ContextRunner.fail_staff_once = True
        run = self.start(project, flow, {'title': 'Retry'})
        self.wait_for(project, run['id'], 'failed')
        self.request(self.admin, 200, context, 'PUT', self.update(2, language='python', stackLocked=False, conventions='Changed.'))
        self.request(self.admin, 200, f'{project}/runs/{run["id"]}/retry', 'POST', {'nodeId': 'lead', 'requestId': str(uuid.uuid4())})
        self.wait_for(project, run['id'], 'succeeded')
        sent = [call['projectContext'] for call in ContextRunner.calls]
        self.assertEqual(2, len(sent))
        self.assertEqual(sent[0], sent[1])
        self.assertEqual(('dotnet', True), (sent[1]['record']['stack']['language'], sent[1]['record']['stack']['locked']))

    def coder_flow(self, project):
        model = self.request(self.admin, 201, project + '/connections', 'POST', {
            'name': 'Model', 'scope': 'project', 'provider': 'codex', 'secret': 'fixture-only-model-key'})
        flow = self.request(self.admin, 201, project + '/flows', 'POST', {
            'name': 'Coder flow', 'graph': graph([node('trigger'), node('coder', config={'agent': 'codex'})], edge('trigger', 'coder')),
            'connectionIds': {'codex': model['id']}})
        self.request(self.admin, 200, f'{project}/flows/{flow["id"]}/publish', 'POST', {'revision': flow['revision']})
        return flow

    def test_escape_heavy_conventions_run_and_oversized_context_fails_clearly(self):
        project = self.new_project()
        context = project + '/context'
        flow = self.coder_flow(project)
        # Quotes cost two bytes each in the runner's measure; the accepted record must still dispatch.
        self.request(self.admin, 200, context, 'PUT', self.update(1, conventions='"' * 4096))
        ContextRunner.calls.clear()
        run = self.start(project, flow, {'title': 'Quotes'})
        self.wait_for(project, run['id'], 'succeeded')
        self.assertEqual('"' * 4096, ContextRunner.calls[0]['projectContext']['record']['conventions'])

        # A record that bypassed the API limits (control characters cost six bytes each) fails the step, not the run state.
        config = dict(part.split('=', 1) for part in os.environ['STUDIO_TEST_DATABASE'].split(';') if part)
        override = os.environ.get('STUDIO_TEST_PSQL_COMMAND')
        psql = shlex.split(override) if override else ['psql', '-h', config['Host'], '-p', config.get('Port', '5432'), '-U', config['Username']]
        subprocess.run([*psql, '-d', config['Database'], '-qXAt', '-v', 'ON_ERROR_STOP=1', '-v', f'project={uuid.UUID(project.split("/")[-1])}'],
                       input="UPDATE studio_project_context SET conventions=repeat(chr(1),4096) WHERE project_id=:'project';",
                       env={**os.environ, 'PGPASSWORD': config.get('Password', '')}, text=True, capture_output=True, check=True)
        ContextRunner.calls.clear()
        run = self.start(project, flow, {'title': 'Too large'})
        failed = self.wait_for(project, run['id'], 'failed')
        self.assertEqual('project_context_too_large', failed['steps']['coder']['output']['errorCode'])
        self.assertEqual([], ContextRunner.calls)


if __name__ == '__main__':
    unittest.main()
