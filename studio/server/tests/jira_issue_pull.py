#!/usr/bin/env python3
"""Start runs from a Jira issue key pulled in the panel, against a faked api.atlassian.com."""
import json
import unittest
import uuid

import control_plane as studio
import jira_task_workflow as base
from jira_task_workflow import Atlassian, JiraRunner

PASSWORD = 'fixture-jira-pull-password'


class JiraIssuePull(unittest.TestCase):
    request = studio.ControlPlane.request
    stop = staticmethod(studio.ControlPlane.stop)
    wait_for = studio.ControlPlane.wait_for
    project = base.JiraTaskWorkflow.project
    connection = base.JiraTaskWorkflow.connection
    resource = base.JiraTaskWorkflow.resource
    flow = base.JiraTaskWorkflow.flow
    trigger = base.JiraTaskWorkflow.trigger
    hook = base.JiraTaskWorkflow.hook
    event = staticmethod(base.JiraTaskWorkflow.event)
    dispatched = staticmethod(base.JiraTaskWorkflow.dispatched)
    write_back_flow = base.JiraTaskWorkflow.write_back_flow

    @classmethod
    def setUpClass(cls):
        base.JiraTaskWorkflow.setUpClass.__func__(cls)
        invite = cls.admin.call('/api/users/invite', 'POST', {'username': 'member'})[1]
        assert cls.member.call('/api/auth/accept', 'POST', {'token': invite['token'], 'password': PASSWORD})[0] == 200

    def setUp(self):
        Atlassian.accessible = None
        JiraRunner.failing.clear()

    def prepare(self):
        project = self.project()
        self.request(self.admin, 200, project + '/members', 'POST', {'username': 'member', 'role': 'member'})
        resource = self.resource(project)
        return project, resource, self.write_back_flow(project, resource)

    def preview(self, project, flow, key, status=200, client=None):
        return self.request(client or self.admin, status, f'{project}/flows/{flow["id"]}/jira-issues/{key}')

    def start(self, project, flow, key, status=201, request_id=None, client=None, **extra):
        body = {'flowId': flow['id'], 'key': key, 'requestId': request_id or str(uuid.uuid4()), **extra}
        return self.request(client or self.admin, status, project + '/runs/jira', 'POST', body)

    @staticmethod
    def pulls():
        return [entry for entry in Atlassian.log if 'fields=summary' in entry[1]]

    def test_preview_start_input_contract_idempotency_and_write_back(self):
        project, resource, flow = self.prepare()
        Atlassian.issue('OPS-7', id='10042', fields={
            'summary': 'Pull the şehir label', 'issuetype': {'name': 'Story'}, 'priority': {'name': 'High'}, 'labels': ['backend'],
            'description': {'type': 'doc', 'version': 1, 'content': [{'type': 'paragraph', 'content': [{'type': 'text', 'text': 'From Jira.'}]}]},
            'reporter': {'accountId': 'r1', 'emailAddress': 'reporter@example.com'}, 'assignee': {'accountId': 'a1'},
            'user': {'displayName': 'x' * 3000}, 'customfield_10001': {'value': 'secret'}})
        self.preview(project, flow, 'OPS-7', 403, self.member)
        self.start(project, flow, 'OPS-7', 403, client=self.member)
        self.assertEqual([], self.pulls())

        preview = self.preview(project, flow, 'OPS-7')
        self.assertEqual({'key': 'OPS-7', 'title': 'Pull the şehir label', 'issueType': 'Story', 'status': 'In Progress',
                          'url': base.SITE + '/browse/OPS-7', 'resourceId': resource, 'projectKey': 'OPS', 'activeRuns': []}, preview)

        request_id = str(uuid.uuid4())
        created = self.start(project, flow, 'OPS-7', request_id=request_id, expectedVersion=flow['publishedVersion'])
        reads = len(self.pulls())
        again = self.start(project, flow, 'OPS-7', 200, request_id=request_id)
        self.assertEqual(created['id'], again['id'])
        self.assertEqual(reads, len(self.pulls()), 'the repeated request id must not read Jira again')
        self.assertEqual([created['id']], [item['id'] for item in self.request(self.admin, 200, project + '/runs')])

        expected_input = {'webhookEvent': 'studio:jira_issue_pulled', 'issue': {
            'id': '10042', 'key': 'OPS-7', 'self': f'https://api.atlassian.com/ex/jira/{base.CLOUD}/rest/api/3/issue/10042',
            'fields': {'summary': 'Pull the şehir label', 'description': 'From Jira.', 'labels': ['backend'], 'project': {'key': 'OPS'},
                       'issuetype': {'name': 'Story'}, 'priority': {'name': 'High'}, 'status': {'name': 'In Progress'}}}}
        self.assertEqual(expected_input, created['input'])
        for hidden in ('reporter', 'assignee', 'user', 'customfield', 'secret', 'emailAddress'):
            self.assertNotIn(hidden, json.dumps(created['input']))
        self.assertEqual({'provider': 'jira', 'intake': 'pull', 'eventId': 'pull:' + request_id,
                          'taskIdentity': {'resourceId': resource, 'taskId': 'OPS-7'}}, created['trigger'])
        self.assertIsNotNone(created['requestedBy'])

        run = self.wait_for(project, created['id'], 'succeeded')
        calls = self.dispatched(run['id'])
        expected_agent = {'provider': 'jira', 'taskId': 'OPS-7', 'task': 'Pull the şehir label', 'description': 'From Jira.',
                          'issueType': 'Story', 'priority': 'High', 'labels': ['backend']}
        for kind in ('council', 'coder', 'test', 'reviewer'):
            self.assertEqual(expected_agent, calls[kind]['input'])
        self.assertEqual({'provider': 'jira', 'key': 'OPS-7'}, calls['deliver']['trackerTask'])
        self.assertEqual('OPS-7', run['steps']['trigger']['output']['taskId'])
        self.assertEqual(1, len(Atlassian.comments_on('OPS-7')))
        self.assertIn(base.PULL_REQUEST, json.dumps(Atlassian.comments_on('OPS-7')[0]['body']))
        self.assertEqual('In Review', Atlassian.issues['OPS-7']['status'])

    def test_errors_map_to_statuses_without_unneeded_calls(self):
        project, resource, flow = self.prepare()
        Atlassian.log.clear()
        for key in ('ops-7', 'OPS-0', 'OPS-7/../x', 'OPS-', ' OPS-7', ''):
            with self.subTest(key=key):
                message = self.start(project, flow, key, 400)['error']
                self.assertIn('Jira görev numarası', message)
        self.assertEqual('Bu akış yalnızca OPS projesindeki görevleri alabilir.', self.start(project, flow, 'ABC-1', 400)['error'])
        self.assertEqual([], Atlassian.log)

        Atlassian.issue('OPS-31', http_status=404)
        Atlassian.issue('OPS-32', http_status=401)
        Atlassian.issue('OPS-33', http_status=403)
        Atlassian.issue('OPS-34', returned_key='OPS-35')
        Atlassian.issue('OPS-36', fields={'project': {'key': 'XYZ'}})
        Atlassian.issue('OPS-37', http_status=503)
        Atlassian.issue('OPS-38')
        Atlassian.issue('OPS-39', drop=True)
        Atlassian.issue('OPS-40', fields={'project': 'OPS'})
        self.assertIn('OPS-31 bulunamadı', self.start(project, flow, 'OPS-31', 404)['error'])
        self.assertIn('yeniden bağlayın', self.start(project, flow, 'OPS-32', 409)['error'])
        self.assertIn('okuma izni', self.start(project, flow, 'OPS-33', 409)['error'])
        self.assertIn('OPS-35 olarak döndürdü', self.start(project, flow, 'OPS-34', 409)['error'])
        self.start(project, flow, 'OPS-36', 409)
        self.assertIn('ulaşılamıyor', self.start(project, flow, 'OPS-37', 502)['error'])
        self.assertIn('ulaşılamıyor', self.preview(project, flow, 'OPS-37', 502)['error'])
        self.assertIn('ulaşılamıyor', self.start(project, flow, 'OPS-39', 502)['error'])
        self.start(project, flow, 'OPS-40', 409)
        Atlassian.accessible = []
        self.assertIn('Jira sitesine erişemiyor', self.start(project, flow, 'OPS-38', 409)['error'])
        self.assertIn('Jira sitesine erişemiyor', self.preview(project, flow, 'OPS-38', 409)['error'])
        Atlassian.accessible = None
        self.assertEqual([], self.request(self.admin, 200, project + '/runs'))

        # A revoked Jira grant asks for a reconnect and never reaches Jira.
        revoked_project = self.project()
        connection = self.connection(revoked_project, 'jira', base.TOKEN)
        revoked_resource = self.resource(revoked_project, connection)
        revoked_flow = self.write_back_flow(revoked_project, revoked_resource)
        self.request(self.admin, 204, f'{revoked_project}/connections/{connection}', 'DELETE')
        Atlassian.log.clear()
        self.assertIn('yeniden bağlayın', self.start(revoked_project, revoked_flow, 'OPS-38', 409)['error'])
        self.assertEqual([], Atlassian.log)

    def test_active_runs_confirmation_finished_runs_and_flow_shape(self):
        project, resource, flow = self.prepare()
        Atlassian.issue('OPS-41')
        first = self.start(project, flow, 'OPS-41')
        self.wait_for(project, first['id'], 'succeeded')
        # A finished run does not block another start.
        second = self.start(project, flow, 'OPS-41')
        self.wait_for(project, second['id'], 'succeeded')

        # A flow that pauses keeps its run active, whether it was started by a webhook or by a pull.
        waiting = self.flow(project, [base.studio.node('trigger'), base.studio.node('approval'), base.studio.node('comment', 'action', {
            'action': 'task.comment', 'version': 1, 'resourceId': resource,
            'inputs': {'taskId': {'from': 'trigger', 'path': 'taskId'}, 'text': 'Waiting'}})])
        hook, secret = self.trigger(project, waiting, resource)
        Atlassian.issue('OPS-42')
        webhook = self.wait_for(project, self.hook(hook, secret, self.event('OPS-42'), 'active')['runId'], 'waiting_approval')
        listed = self.preview(project, waiting, 'OPS-42')['activeRuns']
        self.assertEqual([(webhook['id'], 'waiting_approval')], [(item['id'], item['status']) for item in listed])
        blocked = self.start(project, waiting, 'OPS-42', 409)
        self.assertIn('OPS-42 için devam eden bir çalıştırma var', blocked['error'])
        confirmed = self.start(project, waiting, 'OPS-42', allowActive=True)
        self.assertEqual(2, len(self.preview(project, waiting, 'OPS-42')['activeRuns']))
        pulled_only = self.start(project, waiting, 'OPS-42', 409)
        self.assertEqual(2, len([item for item in self.request(self.admin, 200, project + '/runs')
                                 if item['id'] in (webhook['id'], confirmed['id'])]))
        self.assertIn('devam eden', pulled_only['error'])

        # A restart of an active pulled run is still active, a replayed request id returns the original run, and a reused id for another key or flow is refused.
        Atlassian.issue('OPS-43')
        request_id = str(uuid.uuid4())
        original = self.start(project, waiting, 'OPS-43', request_id=request_id)
        self.wait_for(project, original['id'], 'waiting_approval')
        self.request(self.admin, 200, f'{project}/runs/{original["id"]}/cancel', 'POST')
        restarted = self.request(self.admin, 201, f'{project}/runs/{original["id"]}/restart', 'POST', {'requestId': str(uuid.uuid4())})
        self.assertEqual(original['id'], restarted['parentRunId'])
        self.wait_for(project, restarted['id'], 'waiting_approval')
        self.assertEqual([restarted['id']], [item['id'] for item in self.preview(project, waiting, 'OPS-43')['activeRuns']])
        self.start(project, waiting, 'OPS-43', 409)
        self.assertEqual(original['id'], self.start(project, waiting, 'OPS-43', 200, request_id=request_id)['id'])
        self.start(project, waiting, 'OPS-42', 409, request_id=request_id)
        self.start(project, flow, 'OPS-43', 409, request_id=request_id)

        # A stale version, or a flow without exactly one shared Jira write-back resource, is a conflict.
        self.assertIn('Yayımlanan akış değişti', self.start(project, flow, 'OPS-41', 409, expectedVersion=flow['publishedVersion'] + 1)['error'])
        no_writeback = self.flow(project, [base.studio.node('trigger'), base.studio.node('coder', config={'agent': 'codex', 'connection': 'coder'})])
        self.preview(project, no_writeback, 'OPS-41', 409)
        self.start(project, no_writeback, 'OPS-41', 409)
        other = self.request(self.admin, 201, project + '/integrations/resources', 'POST', {
            'name': 'Second Jira', 'kind': 'task', 'provider': 'jira', 'connectionId': self.connection(project, 'jira', base.TOKEN),
            'config': {'cloudId': base.CLOUD, 'projectKey': 'OPS', 'siteUrl': base.SITE, 'statusMap': {'done': 'Done'}}})['id']
        two = self.flow(project, [base.studio.node('trigger'), base.studio.node('comment', 'action', {
            'action': 'task.comment', 'version': 1, 'resourceId': resource, 'inputs': {'taskId': {'from': 'trigger', 'path': 'taskId'}}}),
            base.studio.node('status', 'action', {'action': 'task.update', 'version': 1, 'resourceId': other,
                                                  'inputs': {'taskId': {'from': 'trigger', 'path': 'taskId'}, 'status': 'done'}})])
        self.start(project, two, 'OPS-41', 409)
        personal_connection = self.request(self.admin, 201, project + '/connections', 'POST', {
            'name': 'personal jira', 'provider': 'jira', 'scope': 'personal', 'secret': base.TOKEN})['id']
        personal = self.request(self.admin, 201, project + '/integrations/resources', 'POST', {
            'name': 'Personal Jira', 'kind': 'task', 'provider': 'jira', 'connectionId': personal_connection,
            'config': {'cloudId': base.CLOUD, 'projectKey': 'OPS', 'siteUrl': base.SITE, 'statusMap': {'done': 'Done'}}})['id']
        mine = self.flow(project, [base.studio.node('trigger'), base.studio.node('status', 'action', {
            'action': 'task.update', 'version': 1, 'resourceId': personal,
            'inputs': {'taskId': {'from': 'trigger', 'path': 'taskId'}, 'status': 'done'}})])
        self.preview(project, mine, 'OPS-41', 409)

    def test_restart_reuses_the_stored_issue_without_reading_jira(self):
        project, resource, flow = self.prepare()
        Atlassian.issue('OPS-51', fields={'summary': 'Restart me'})
        JiraRunner.failing.add('reviewer')
        pulled = self.start(project, flow, 'OPS-51')
        failed = self.wait_for(project, pulled['id'], 'failed')
        self.assertEqual([], Atlassian.comments_on('OPS-51'))
        JiraRunner.failing.clear()
        Atlassian.issues['OPS-51']['fields']['summary'] = 'Changed in Jira afterwards'
        pulls = len(self.pulls())
        restart = self.request(self.admin, 201, f'{project}/runs/{pulled["id"]}/restart', 'POST', {'requestId': str(uuid.uuid4())})
        self.assertEqual(failed['input'], restart['input'])
        self.assertEqual(failed['trigger'], restart['trigger'])
        run = self.wait_for(project, restart['id'], 'succeeded')
        self.assertEqual(pulls, len(self.pulls()))
        self.assertEqual('Restart me', self.dispatched(run['id'])['coder']['input']['task'])
        self.assertEqual({'provider': 'jira', 'key': 'OPS-51'}, self.dispatched(run['id'])['deliver']['trackerTask'])
        self.assertEqual(1, len(Atlassian.comments_on('OPS-51')))
        self.assertEqual('In Review', Atlassian.issues['OPS-51']['status'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
