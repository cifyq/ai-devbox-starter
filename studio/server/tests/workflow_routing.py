#!/usr/bin/env python3
"""Exercise workflow source approval and task routing with local API and runner fixtures."""
import base64
import copy
import hashlib
import hmac
import json
import secrets
import unittest
import uuid

import control_plane as studio
import github_source as github


class WorkflowRouting(unittest.TestCase):
    request = studio.ControlPlane.request
    stop = staticmethod(studio.ControlPlane.stop)
    publish = studio.ControlPlane.publish
    wait_for = studio.ControlPlane.wait_for
    start = studio.ControlPlane.start
    project_for = github.GitHubSource.project_for
    check = github.GitHubSource.check

    @classmethod
    def setUpClass(cls):
        github.GitHubSource.setUpClass.__func__(cls)

    @staticmethod
    def definition(repository=None):
        return studio.graph([studio.node('trigger', config={'repository': repository} if repository else {})])

    def draft(self, status, path, flow, graph, client=None, **changes):
        return self.request(client or self.admin, status, path + '/draft', 'PUT', {
            'revision': flow['revision'], 'graph': graph, **changes,
        })

    def publish_draft(self, status, path, flow, client=None):
        return self.request(client or self.admin, status, path + '/publish', 'POST', {'revision': flow['revision']})

    def connection(self, project, name, provider, scope='project'):
        return self.request(self.admin, 201, project + '/connections', 'POST', {
            'name': name, 'provider': provider, 'scope': scope, 'secret': 'fixture-' + name,
        })['id']

    def trigger(self, project, flow, provider, filter=None, status=201):
        secret = secrets.token_urlsafe(24)
        request = {'flowId': flow['id'], 'name': provider, 'provider': provider, 'secret': secret}
        if filter is not None:
            request['filter'] = filter
        return self.request(self.admin, status, project + '/triggers', 'POST', request), secret

    def hook(self, status, trigger, secret, event, event_id='event-42', github_event='issues'):
        raw = event if isinstance(event, bytes) else json.dumps(event).encode()
        signature = 'sha256=' + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        headers = {
            'github': {'X-Hub-Signature-256': signature, 'X-GitHub-Delivery': event_id, 'X-GitHub-Event': github_event},
            'jira': {'X-Hub-Signature': signature, 'X-Atlassian-Webhook-Identifier': event_id},
            'azure': {'Authorization': 'Basic ' + base64.b64encode(f'studio:{secret}'.encode()).decode()},
        }.get(trigger['provider'], {'Authorization': 'Bearer ' + secret, 'X-Studio-Event-Id': event_id})
        return self.request(self.anonymous, status, trigger['url'], 'POST', raw=raw, headers=headers)

    def test_repository_changes_require_both_permissions_at_save_and_publish(self):
        project, _ = self.project_for()
        self.request(self.admin, 200, project + '/members', 'POST', {'username': 'member', 'role': 'member'})
        source = {'kind': 'git', 'location': 'https://github.com/another/workflow.git', 'ref': 'feature/new'}
        definition = self.definition(source)
        flow, path = self.publish(project, self.definition())
        create_body = {'name': 'Workflow source', 'graph': definition}
        self.request(self.member, 403, project + '/flows', 'POST', create_body)
        self.draft(403, path, flow, definition, self.member)
        self.request(self.admin, 200, project + '/members', 'POST', {'username': 'member', 'role': 'owner'})
        self.request(self.member, 403, project + '/flows', 'POST', create_body)
        self.draft(403, path, flow, definition, self.member)

        approved_draft = self.draft(200, path, flow, definition)
        self.publish_draft(403, path, approved_draft, self.member)
        published = self.publish_draft(200, path, approved_draft)
        self.assertEqual(2, published['publishedVersion'])
        for changed_graph in (self.definition(), self.definition({**source, 'ref': 'other'})):
            self.draft(403, path, published, changed_graph, self.member)

        # A regular member may continue to edit a workflow whose source was already approved, but only an owner publishes it.
        self.request(self.admin, 200, project + '/members', 'POST', {'username': 'member', 'role': 'member'})
        revised = self.draft(200, path, published, definition, self.member, name='Ordinary edit')
        self.publish_draft(403, path, revised, self.member)
        self.assertEqual(3, self.publish_draft(200, path, revised)['publishedVersion'])
        removal = self.draft(200, path, revised, self.definition())
        self.publish_draft(403, path, removal, self.member)
        self.assertEqual(4, self.publish_draft(200, path, removal)['publishedVersion'])

    def test_repository_url_validation_and_canonical_paths(self):
        project, _ = self.project_for()
        invalid = (
            {'kind': 'local', 'location': 'approved'},
            {'kind': 'git', 'location': 'http://github.com/owner/repo.git'},
            {'kind': 'git', 'location': 'https://other.invalid/owner/repo.git'},
            {'kind': 'git', 'location': 'https://user@github.com/owner/repo.git'},
            {'kind': 'git', 'location': 'https://github.com/owner/repo.git?ref=main'},
            {'kind': 'git', 'location': 'https://github.com/owner/something/../repo.git'},
            {'kind': 'git', 'location': 'https://github.com/owner/repo.git', 'ref': '-flag'},
            {'kind': 'git', 'location': 'https://dev.azure.com/org/project'},
            {'kind': 'git', 'location': 'https://dev.azure.com/org/project/_git/repo%2Fencoded'},
            {'kind': 'git', 'location': 'https://dev.azure.com/org/%2e%2e/_git/repo'},
        )
        for source in invalid:
            with self.subTest(source=source):
                self.request(self.admin, 400, project + '/flows', 'POST', {'name': 'Invalid', 'graph': self.definition(source)})
        valid = (
            ('HTTPS://GITHUB.COM/Owner/Repo/', 'https://github.com/Owner/Repo.git'),
            ('https://dev.azure.com/Org/Project%20Name/_git/Repo/', 'https://dev.azure.com/Org/Project%20Name/_git/Repo'),
        )
        for location, canonical in valid:
            source = {'kind': 'git', 'location': location, 'ref': 'main'}
            flow, path = self.publish(project, self.definition(source))
            graph = self.request(self.admin, 200, path + '/published')['graph']
            self.assertEqual({**source, 'location': canonical}, graph['nodes'][0]['config']['repository'])

    def test_dispatch_uses_only_the_published_source_and_preserves_restart_snapshot(self):
        project, project_source = self.project_for()
        private_choice = self.request(self.admin, 201, project + '/connections', 'POST', {
            'name': 'Saved project checkout', 'provider': 'github', 'scope': 'personal', 'secret': github.READ_TOKEN,
        })['id']
        self.check(project, project_source, private_choice, save=True)

        def definition(source=None):
            return studio.graph([studio.node('trigger', config={'repository': source} if source else {}), studio.node('test')],
                                studio.edge('trigger', 'test'))

        flow, path = self.publish(project, definition())
        workflow_source = {'kind': 'git', 'location': 'https://github.com/other/workflow.git', 'ref': 'feature/tasks'}
        draft = self.draft(200, path, flow, definition(workflow_source))
        event = {'repository': {'clone_url': 'https://github.com/event/unapproved-target.git'}, 'source': project_source}
        inherited = self.start(project, flow, event)
        self.wait_for(project, inherited['id'], 'succeeded')
        self.assertEqual(project_source, inherited['source'])
        inherited_call = next(call for call in studio.Runner.calls if call['runId'] == inherited['id'])
        self.assertEqual(private_choice, inherited_call['githubSource']['connection']['id'])
        self.publish_draft(200, path, draft)

        hook, secret = self.trigger(project, flow, 'generic')
        triggered = self.hook(202, hook, secret, event)
        normal = self.start(project, flow, event)
        for run_id in (triggered['runId'], normal['id']):
            completed = self.wait_for(project, run_id, 'succeeded')
            self.assertEqual((2, workflow_source, event), (completed['version'], completed['source'], completed['input']))
            call = next(call for call in studio.Runner.calls if call['runId'] == run_id)
            self.assertEqual(workflow_source, call['source'])
            self.assertEqual([], call['connections'])
            self.assertIsNone(call['githubSource'])

        self.publish_draft(200, path, self.draft(200, path, draft, definition()))
        new_project_source = {'kind': 'git', 'location': 'https://github.com/org/changed.git', 'ref': 'main'}
        self.request(self.admin, 200, project + '/source', 'PUT', new_project_source)
        self.assertEqual(new_project_source, self.start(project, flow)['source'])
        restart = self.request(self.admin, 201, f'{project}/runs/{normal["id"]}/restart', 'POST', {'requestId': str(uuid.uuid4())})
        self.assertEqual((2, workflow_source, normal['id']), (restart['version'], restart['source'], restart['parentRunId']))
        self.wait_for(project, restart['id'], 'succeeded')

    def test_checkout_alias_is_separate_and_node_override_wins(self):
        project, _ = self.project_for()
        source = {'kind': 'git', 'location': 'https://dev.azure.com/Org/Project%20Name/_git/AzRepo', 'ref': 'release'}
        checkout = self.connection(project, 'workflow-read', 'azure-devops')
        explicit = self.connection(project, 'node-read', 'azure-devops')
        model = self.connection(project, 'model', 'codex')
        delivery = self.connection(project, 'merge-writes', 'azure-devops')
        definition = studio.graph([
            studio.node('trigger', config={'repository': source, 'repositoryConnection': 'workflow-read'}),
            studio.node('coder', config={'agent': 'codex'}),
            studio.node('test', config={'sourceConnection': 'node-read'}),
            studio.node('reviewer', config={'agent': 'codex'}),
            studio.node('deliver', config={'mode': 'merge-pr'}),
        ], studio.edge('trigger', 'coder'), studio.edge('coder', 'test'), studio.edge('test', 'reviewer'), studio.edge('reviewer', 'deliver'))
        flow = self.request(self.admin, 201, project + '/flows', 'POST', {
            'name': 'Checkout binding', 'graph': definition,
            'connectionIds': {'workflow-read': model, 'node-read': explicit, 'codex': model, 'delivery': delivery},
        })
        self.publish_draft(200, project + '/flows/' + flow['id'], flow)
        run = self.start(project, flow)
        paused = self.wait_for(project, run['id'], 'waiting_connection')
        self.assertEqual(['workflow-read'], paused['steps']['coder']['output']['aliases'])
        self.assertFalse(any(call['runId'] == run['id'] for call in studio.Runner.calls))
        self.request(self.admin, 200, f'{project}/runs/{run["id"]}/resume', 'POST', {'connectionIds': {'workflow-read': checkout}})
        self.wait_for(project, run['id'], 'succeeded')

        actual = {call['node']['id']: call for call in studio.Runner.calls if call['runId'] == run['id']}
        expected = {'coder': ('workflow-read', checkout), 'test': ('node-read', explicit),
                    'reviewer': ('workflow-read', checkout), 'deliver': ('workflow-read', checkout)}
        for step, (alias, identifier) in expected.items():
            call = actual[step]
            self.assertEqual(alias, call['node']['config']['sourceConnection'])
            self.assertEqual(source, call['source'])
            self.assertEqual(identifier, next(grant['id'] for grant in call['connections'] if grant['name'] == alias))
        self.assertEqual('delivery', actual['deliver']['node']['config']['connection'])
        self.assertEqual(delivery, next(grant['id'] for grant in actual['deliver']['connections'] if grant['name'] == 'delivery'))

    def test_github_jira_and_azure_filters_match_supported_event_shapes(self):
        project, _ = self.project_for()
        flow, _ = self.publish(project, self.definition())
        github_event = {
            'action': 'labeled', 'repository': {'full_name': 'org/repo'}, 'label': {'name': 'ready'},
            'issue': {'type': {'name': 'Task'}, 'state': 'open', 'labels': [{'name': 'ready'}, {'name': 'triage'}],
                      'author_association': 'COLLABORATOR'},
        }
        github_filter = {'event': 'labeled', 'repository': 'org/repo', 'type': 'Task', 'state': 'open', 'label': 'ready'}
        hook, secret = self.trigger(project, flow, 'github', github_filter)
        self.assertEqual(github_filter, hook['filter'])
        self.hook(401, hook, 'invalid secret', github_event)
        self.hook(204, hook, secret, github_event, github_event='pull_request')
        self.hook(204, hook, secret, {**github_event, 'label': {'name': 'triage'}})
        self.hook(204, hook, secret, {**github_event, 'repository': 'org/repo'})
        self.hook(204, hook, secret, {**github_event, 'repository': {'full_name': 'Org/repo'}})
        self.hook(400, hook, secret, b'{"action":"closed","action":"labeled"}')
        delivery = self.hook(202, hook, secret, github_event)
        self.assertEqual(delivery['runId'], self.hook(200, hook, secret, github_event, 'different-id')['runId'])
        self.assertEqual(github_event, self.wait_for(project, delivery['runId'], 'succeeded')['input'])
        for action in ('opened', 'reopened', 'labeled'):
            action_hook, action_secret = self.trigger(project, flow, 'github', {**github_filter, 'event': action})
            event = {**github_event, 'action': action}
            untrusted = {**event, 'issue': {**event['issue'], 'author_association': 'CONTRIBUTOR'}}
            self.hook(204, action_hook, action_secret, untrusted)
            self.hook(202, action_hook, action_secret, event)

        jira_event = {
            'webhookEvent': 'jira:issue_updated', 'issue': {'fields': {
                'project': {'key': 'PRJ'}, 'issuetype': {'name': 'Task'}, 'status': {'name': 'Ready'}, 'labels': ['ready'],
            }},
        }
        jira_filter = {'event': 'jira:issue_updated', 'repository': 'PRJ', 'type': 'Task', 'state': 'Ready', 'label': 'ready'}
        jira_hook, jira_secret = self.trigger(project, flow, 'jira', jira_filter)
        self.hook(204, jira_hook, jira_secret, {**jira_event, 'webhookEvent': 'jira:issue_created'})
        self.hook(204, jira_hook, jira_secret, {**jira_event, 'issue': {'fields': ['malformed']}})
        self.hook(202, jira_hook, jira_secret, jira_event)

        azure_event = {
            'id': 'azure-42', 'eventType': 'workitem.updated', 'resource': {
                'fields': {'System.State': {'oldValue': 'New', 'newValue': 'Ready'}, 'System.Tags': {'newValue': 'queue; ready'}},
                'revision': {'fields': {'System.TeamProject': 'PRJ', 'System.WorkItemType': 'Bug', 'System.State': 'New'}},
            },
        }
        azure_filter = {'event': 'workitem.updated', 'repository': 'PRJ', 'type': 'Bug', 'state': 'Ready', 'label': 'ready'}
        azure_hook, azure_secret = self.trigger(project, flow, 'azure', azure_filter)
        cleared = copy.deepcopy(azure_event)
        cleared['resource']['fields']['System.State'] = {'oldValue': 'Ready'}
        cleared['resource']['revision']['fields']['System.State'] = 'Ready'
        self.hook(204, azure_hook, azure_secret, cleared)
        self.hook(202, azure_hook, azure_secret, azure_event)
        created = {'id': 'azure-43', 'eventType': 'workitem.created', 'resource': {'fields': {
            'System.TeamProject': 'PRJ', 'System.WorkItemType': 'Bug', 'System.State': 'Ready', 'System.Tags': 'ready',
        }}}
        create_hook, create_secret = self.trigger(project, flow, 'azure', {**azure_filter, 'event': 'workitem.created'})
        self.hook(202, create_hook, create_secret, created)

    def test_task_and_generic_exact_filters_are_persisted_and_apply_to_fire(self):
        project, project_source = self.project_for()
        source = {**project_source, 'location': 'https://github.com/manual/routed.git'}
        flow, _ = self.publish(project, self.definition(source))
        self.trigger(project, flow, 'github', {'event': 'closed'}, status=400)
        self.trigger(project, flow, 'azure', {'unexpected': 'value'}, status=400)
        self.trigger(project, flow, 'task', {'state': ['Ready']}, status=400)
        filters = {'event': 'queued', 'repository': 'org/task', 'type': 'Bug', 'state': 'Ready', 'label': 'ready'}
        event = {**filters, 'label': 'triage', 'labels': ['ready'], 'source': project_source}
        task, task_secret = self.trigger(project, flow, 'task', filters)
        generic, generic_secret = self.trigger(project, flow, 'generic', filters)
        self.assertTrue(all(trigger['filter'] == filters for trigger in self.request(self.admin, 200, project + '/triggers')))
        for trigger, secret in ((task, task_secret), (generic, generic_secret)):
            self.hook(204, trigger, secret, {**event, 'state': 'ready'})
            self.hook(204, trigger, secret, b'42')
            self.hook(202, trigger, secret, event)
        task_api = f'{project}/triggers/{task["id"]}/fire'
        self.request(self.admin, 204, task_api, 'POST', {'eventId': 'panel', 'input': {**event, 'event': 'skipped'}})
        delivery = self.request(self.admin, 202, task_api, 'POST', {'eventId': 'panel', 'input': event})
        done = self.wait_for(project, delivery['runId'], 'succeeded')
        self.assertEqual((source, event), (done['source'], done['input']))
        self.assertIsNotNone(done['requestedBy'])
        self.assertEqual(delivery['runId'], self.request(self.admin, 200, task_api, 'POST', {'eventId': 'panel', 'input': event})['runId'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
