#!/usr/bin/env python3
"""Verify task identity comes from the authenticated provider and registered project."""
import base64
import copy
import hashlib
import hmac
import json
import secrets
import unittest

import control_plane as studio
import integration_oauth


class TaskOrigin(unittest.TestCase):
    request = studio.ControlPlane.request
    stop = staticmethod(studio.ControlPlane.stop)
    publish = studio.ControlPlane.publish
    wait_for = studio.ControlPlane.wait_for
    project = integration_oauth.IntegrationOAuth.project

    @classmethod
    def setUpClass(cls):
        studio.ControlPlane.setUpClass.__func__(cls)
        password = 'fixture-password-characters'
        assert cls.admin.call('/api/auth/accept', 'POST', {'token': cls.invite, 'password': password})[0] == 200
        invite = cls.admin.call('/api/users/invite', 'POST', {'username': 'member'})[1]
        assert cls.member.call('/api/auth/accept', 'POST', {'token': invite['token'], 'password': password})[0] == 200

    def resource(self, project, provider, config, scope='project'):
        connection = self.request(self.admin, 201, project + '/connections', 'POST', {
            'name': f'{provider} {scope} task account', 'provider': provider, 'secret': 'fixture-connection', 'scope': scope,
        })
        return self.request(self.admin, 201, project + '/integrations/resources', 'POST', {
            'name': f'{provider} {scope} task', 'kind': 'task', 'provider': provider, 'connectionId': connection['id'],
            'config': {**config, 'statusMap': {'in_progress': 'Working', 'done': 'Done'}},
        })['id']

    def trigger(self, project, flow, provider, resource, event=None, status=201):
        secret = secrets.token_urlsafe(24)
        hook = self.request(self.admin, status, project + '/triggers', 'POST', {
            'name': provider, 'provider': provider, 'flowId': flow['id'], 'secret': secret,
            'taskResourceId': resource, 'filter': {'event': event} if event else {},
        })
        return hook, secret

    def deliver(self, expected, hook, secret, payload, event_id='delivery-1'):
        raw = json.dumps(payload).encode()
        signature = 'sha256=' + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        provider = hook['provider']
        headers = {
            'github': {'X-Hub-Signature-256': signature, 'X-GitHub-Delivery': event_id, 'X-GitHub-Event': 'issues'},
            'jira': {'X-Hub-Signature': signature, 'X-Atlassian-Webhook-Identifier': event_id},
            'azure': {'Authorization': 'Basic ' + base64.b64encode(f'studio:{secret}'.encode()).decode()},
        }[provider]
        return self.request(self.anonymous, expected, hook['url'], 'POST', raw=raw, headers=headers)

    def test_task_identity_rejects_unregistered_origins_and_normalizes_authorized_tasks(self):
        project, other = self.project(), self.project()
        flow, _ = self.publish(project, studio.graph([studio.node('trigger')]))
        github = self.resource(project, 'github', {'repository': 'owner/project'})
        personal = self.resource(project, 'github', {'repository': 'owner/project'}, 'personal')
        cross_project = self.resource(other, 'github', {'repository': 'owner/project'})
        azure = self.resource(project, 'azure-devops', {'organization': 'testorg', 'project': 'Infra'})
        jira = self.resource(project, 'jira', {'cloudId': '70ab4de0-4611-4c10-91b1-c7798c592489',
                                             'projectKey': 'OPS', 'siteUrl': 'https://fixture.atlassian.net'})
        for resource in (cross_project, personal, azure):
            self.trigger(project, flow, 'github', resource, status=400)
        self.trigger(project, flow, 'task', github, status=400)

        github_hook, github_secret = self.trigger(project, flow, 'github', github)
        github_task = {'action': 'opened', 'repository': {'full_name': 'Owner/Project'},
                       'issue': {'number': 7, 'author_association': 'COLLABORATOR'}, 'taskId': 'forged'}
        self.deliver(204, github_hook, github_secret, {**github_task, 'repository': {'full_name': 'other/project'}})
        self.deliver(204, github_hook, github_secret, {**github_task, 'issue': {**github_task['issue'], 'pull_request': {}}})
        self.deliver(401, github_hook, 'bad-secret', github_task)

        jira_hook, jira_secret = self.trigger(project, flow, 'jira', jira, 'jira:issue_updated')
        jira_task = {'webhookEvent': 'jira:issue_updated', 'issue': {'id': '9912', 'key': 'OPS-7',
                     'self': 'https://fixture.atlassian.net/rest/api/3/issue/9912', 'fields': {'project': {'key': 'OPS'}}}}
        wrong_site = copy.deepcopy(jira_task)
        wrong_site['issue']['self'] = 'https://other.atlassian.net/rest/api/3/issue/9912'
        self.deliver(204, jira_hook, jira_secret, wrong_site)
        wrong_issue_id = copy.deepcopy(jira_task)
        wrong_issue_id['issue']['self'] = 'https://fixture.atlassian.net/rest/api/3/issue/9913'
        self.deliver(204, jira_hook, jira_secret, wrong_issue_id)

        azure_hook, azure_secret = self.trigger(project, flow, 'azure', azure, 'workitem.updated')
        azure_task = {'id': 'event-7', 'eventType': 'workitem.updated', 'resource': {'id': 42, 'workItemId': 7, 'rev': 42,
                      'url': 'https://dev.azure.com/testorg/_apis/wit/workItems/7/updates/42',
                      'revision': {'id': 7, 'rev': 42, 'fields': {'System.TeamProject': 'Infra'}}}}
        wrong_org = copy.deepcopy(azure_task)
        wrong_org['resource']['url'] = 'https://dev.azure.com/otherorg/_apis/wit/workItems/7/updates/42'
        self.deliver(204, azure_hook, azure_secret, wrong_org)
        wrong_id = copy.deepcopy(azure_task)
        wrong_id['resource']['revision']['id'] = 8
        self.deliver(204, azure_hook, azure_secret, wrong_id)
        for hook, secret, payload, resource, expected_id in (
            (github_hook, github_secret, github_task, github, '7'),
            (jira_hook, jira_secret, jira_task, jira, 'OPS-7'),
            (azure_hook, azure_secret, azure_task, azure, '7'),
        ):
            with self.subTest(provider=hook['provider']):
                self.assertEqual(resource, hook['taskResourceId'])
                delivery = self.deliver(202, hook, secret, payload)
                duplicate = self.deliver(200, hook, secret, payload)
                self.assertEqual(delivery['runId'], duplicate['runId'])
                run = self.wait_for(project, delivery['runId'], 'succeeded')
                self.assertEqual(payload, run['input'])
                self.assertEqual({'resourceId': resource, 'taskId': expected_id}, run['trigger']['taskIdentity'])
                self.assertEqual({**payload, 'taskId': expected_id}, run['steps']['trigger']['output'])

        self.request(self.admin, 204, project + '/integrations/resources/' + github, 'DELETE')
        self.deliver(204, github_hook, github_secret, github_task, 'after-revocation')
        self.assertEqual(github, next(hook['taskResourceId'] for hook in self.request(self.admin, 200, project + '/triggers')
                                     if hook['provider'] == 'github'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
