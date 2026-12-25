#!/usr/bin/env python3
"""Exercise signed GitHub issues through Studio's API, database, and runner dispatch."""
from concurrent.futures import ThreadPoolExecutor
import copy
import hashlib
import hmac
import json
import os
import unittest
from unittest.mock import patch
import uuid

import control_plane as studio


REPOSITORY = 'FixtureOrg/IssueTasks'
SOURCE = {'kind': 'git', 'location': f'https://github.com/{REPOSITORY.lower()}.git', 'ref': 'main'}
SNAPSHOT = 'a' * 40


class IssueRunner(studio.Runner):
    calls = []

    def do_POST(self):
        if self.headers.get('Authorization') != 'Bearer ' + self.shared_token:
            self.send_error(401)
            return
        if self.path != '/execute':
            self.send_error(404)
            return
        payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.calls.append(payload)
        node = payload['node']
        output = {'snapshot': SNAPSHOT}
        if node['type'] == 'test':
            output['exitCode'] = 0
        if node['type'] == 'reviewer':
            output['verdict'] = 'approve'
        if node['type'] == 'deliver':
            previous = payload['previous']
            if (node['config']['mode'] != 'draft-pr' or payload['approved'] or previous['test']['output']['exitCode'] != 0 or
                    previous['reviewer']['output']['verdict'] != 'approve' or
                    any(previous[step]['output']['snapshot'] != SNAPSHOT for step in ('coder', 'test', 'reviewer'))):
                self.write_json({'status': 'failed', 'output': {'summary': 'Reviewed draft prerequisites were not met.'}})
                return
            output.update(draft=True, pullRequestUrl=f'https://github.com/{REPOSITORY}/pull/62')
        self.write_json({'status': 'succeeded', 'output': output})


class GitHubIssueWorkflow(unittest.TestCase):
    stop = staticmethod(studio.ControlPlane.stop)
    request = studio.ControlPlane.request
    project = studio.ControlPlane.project
    wait_for = studio.ControlPlane.wait_for

    @classmethod
    def setUpClass(cls):
        IssueRunner.calls.clear()
        with patch.object(studio, 'Runner', IssueRunner), patch.dict(os.environ, {
                'STUDIO_PUBLIC_URL': os.environ.get('STUDIO_TEST_PUBLIC_URL', ''),
                'STUDIO_TRUSTED_PROXY': '127.0.0.1'}):
            studio.ControlPlane.setUpClass.__func__(cls)
        status, result = cls.admin.call('/api/auth/accept', 'POST', {
            'token': cls.invite, 'password': 'fixture-github-issues-password',
        })
        if status != 200:
            raise RuntimeError(f'Could not sign into the Studio fixture: {result}')

    def flow(self, project, definition, connections=None, publish=True):
        flow = self.request(self.admin, 201, project + '/flows', 'POST', {
            'name': 'GitHub issue workflow', 'graph': definition, 'connectionIds': connections or {},
        })
        path = f'{project}/flows/{flow["id"]}'
        if publish:
            flow = self.request(self.admin, 200, path + '/publish', 'POST', {'revision': flow['revision']})
        return flow, path

    def trigger(self, project, flow, status=201, provider='github', **filters):
        secret = uuid.uuid4().hex
        result = self.request(self.admin, status, project + '/triggers', 'POST', {
            'flowId': flow['id'], 'name': 'Fixture event', 'provider': provider, 'filter': filters, 'secret': secret,
        })
        return result, secret

    def hook(self, trigger, secret, event, delivery='issue-created', github_event='issues', signed=True):
        raw = json.dumps(event, ensure_ascii=False).encode()
        headers = {'X-GitHub-Event': github_event, 'X-GitHub-Delivery': delivery}
        if signed:
            headers['X-Hub-Signature-256'] = 'sha256=' + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        return self.anonymous.call(trigger['url'], 'POST', raw=raw, headers=headers)

    def connection(self, project, name, provider, scope='project'):
        return self.request(self.admin, 201, project + '/connections', 'POST', {
            'name': name, 'provider': provider, 'scope': scope, 'secret': 'fixture-' + name,
        })['id']

    @staticmethod
    def event(number=37, repo=REPOSITORY, body='## Beklenen sonuç\n\nKeep the existing route.\n- Add a fixture.'):
        owner, name = repo.split('/')
        web = f'https://github.com/{repo}'
        api = f'https://api.github.com/repos/{repo}'
        return {
            'action': 'opened',
            'issue': {'number': number, 'title': 'Fix the Turkish sonuç label', 'body': body, 'state': 'open',
                      'author_association': 'MEMBER',
                      'html_url': f'{web}/issues/{number}', 'url': f'{api}/issues/{number}', 'repository_url': api},
            'repository': {'id': 4701, 'full_name': repo, 'name': name, 'owner': {'login': owner}, 'html_url': web, 'url': api},
            'sender': {'login': 'reporter'},
            'githubIssue': {'repository': 'injected/other', 'issueNumber': 1000},
            'task': 'Injected top-level title',
        }

    @staticmethod
    def starting_node(**config):
        return studio.node('trigger', config={'githubIssueTask': True, 'repository': SOURCE, **config})

    def test_signed_issue_runs_coder_test_reviewer_and_draft_once(self):
        project = self.project()
        codex = self.connection(project, 'project-coder', 'codex')
        personal = self.connection(project, 'personal-checkout', 'github', 'personal')
        self.request(self.admin, 200, project + '/connection-defaults', 'PUT', {
            'scope': 'personal', 'bindings': {'github-read': personal},
        })
        self.request(self.admin, 200, project + '/connection-defaults', 'PUT', {
            'scope': 'project', 'bindings': {'codex': codex},
        })
        reviewer = self.connection(project, 'project-reviewer', 'claude')
        writer = self.connection(project, 'project-delivery', 'github')
        steps = [self.starting_node(), studio.node('coder', config={'agent': 'codex', 'execution': 'agent', 'interaction': 'autonomous'}), studio.node('test'),
                 studio.node('reviewer', config={'agent': 'claude'}), studio.node('deliver', config={'mode': 'draft-pr'})]
        graph = studio.graph(steps, *(studio.edge(before['id'], after['id']) for before, after in zip(steps, steps[1:])))
        flow, _ = self.flow(project, graph, {'claude': reviewer, 'delivery': writer})
        self.assertNotIn('repositoryConnection', flow['graph']['nodes'][0]['config'])
        self.trigger(project, flow, 400, provider='task')
        self.trigger(project, flow, 400, event='reopened')
        self.trigger(project, flow, 400, repository='fixtureorg/elsewhere')
        trigger, secret = self.trigger(project, flow, repository=REPOSITORY.upper())
        self.assertEqual(REPOSITORY.lower(), trigger['filter']['repository'])

        event = self.event()
        self.assertEqual(401, self.hook(trigger, secret, event, signed=False)[0])
        self.assertEqual(401, self.hook(trigger, 'different-signing-secret', event)[0])
        self.request(self.admin, 409, project + '/runs', 'POST', {'flowId': flow['id'], 'input': event})
        self.assertEqual(204, self.hook(trigger, secret, event, github_event='pull_request')[0])
        self.assertEqual(204, self.hook(trigger, secret, self.event(repo='different/IssueTasks'))[0])
        malformed = [
            {**event, 'action': 'reopened'}, {**event, 'number': 38}, {**event, 'number': None},
            {**event, 'issue': {**event['issue'], 'number': {'unexpected': 37}}},
            {**event, 'issue': {**event['issue'], 'number': '37'}},
            {**event, 'issue': {**event['issue'], 'body': ['Malformed body']}},
            {**event, 'issue': {**event['issue'], 'html_url': f'https://github.com/{REPOSITORY}/issues/38'}},
            {**event, 'issue': {**event['issue'], 'repository_url': 'https://api.github.com/repos/different/IssueTasks'}},
            {**event, 'issue': {**event['issue'], 'pull_request': {}}},
        ]
        for invalid in malformed:
            with self.subTest(invalid=invalid):
                self.assertEqual(204, self.hook(trigger, secret, invalid)[0])
        for association in ('NONE', 'CONTRIBUTOR', 'FIRST_TIMER', 'FIRST_TIME_CONTRIBUTOR', 'MANNEQUIN', 'UNKNOWN', 'member', None, ['MEMBER']):
            with self.subTest(association=association):
                untrusted = {**event, 'author_association': 'OWNER', 'issue': {**event['issue'], 'author_association': association}}
                self.assertEqual(204, self.hook(trigger, secret, untrusted)[0])
        no_association = copy.deepcopy(event)
        del no_association['issue']['author_association']
        self.assertEqual(204, self.hook(trigger, secret, no_association)[0])
        self.assertEqual([], self.request(self.admin, 200, project + '/runs'))

        status, delivery = self.hook(trigger, secret, event)
        self.assertEqual(202, status, delivery)
        run = self.wait_for(project, delivery['runId'], 'succeeded')
        expected_input = {'repository': REPOSITORY, 'issueNumber': 37, 'task': event['issue']['title'],
                          'description': event['issue']['body']}
        identity = {'repository': REPOSITORY, 'issueNumber': 37}
        self.assertEqual(event, run['input'])
        self.assertEqual(SOURCE, run['source'])
        self.assertEqual({'githubIssue': identity, 'provider': 'github', 'eventId': 'issue-created', 'triggerId': trigger['id']}, run['trigger'])
        self.assertEqual(expected_input, run['steps']['trigger']['output'])
        actual = [call for call in IssueRunner.calls if call['runId'] == run['id']]
        self.assertEqual(['coder', 'test', 'reviewer', 'deliver'], [call['node']['type'] for call in actual])
        self.assertEqual([[codex], [], [reviewer], [writer]], [[grant['id'] for grant in call['connections']] for call in actual])
        for call in actual:
            self.assertEqual(expected_input, call['input'])
            self.assertEqual(identity, call['githubIssue'])
            self.assertEqual(SOURCE, call['source'])
        # An issue-started run never gives the issue text to an agent-mode coder.
        self.assertEqual('prompt', actual[0]['node']['config']['execution'])
        self.assertEqual('intake', run['steps']['coder']['output']['executionDowngraded'])
        self.assertTrue(run['steps']['deliver']['output']['draft'])
        self.assertEqual(f'https://github.com/{REPOSITORY}/pull/62', run['steps']['deliver']['output']['pullRequestUrl'])
        self.request(self.admin, 409, f'{project}/runs/{run["id"]}/restart', 'POST', {'requestId': str(uuid.uuid4())})

        with ThreadPoolExecutor(max_workers=3) as pool:
            attempts = [pool.submit(self.hook, trigger, secret, replay, delivery_id) for replay, delivery_id in (
                (event, 'issue-created'), (event, 'new-delivery-id'), (self.event(body='Edited afterwards.'), 'changed-payload'),
            )]
            for attempt in attempts:
                self.assertEqual((200, {'runId': run['id'], 'duplicate': True}), attempt.result())
        self.assertEqual([run['id']], [record['id'] for record in self.request(self.admin, 200, project + '/runs')])
        self.assertEqual(actual, [call for call in IssueRunner.calls if call['runId'] == run['id']])

        status, delivery = self.hook(trigger, secret, self.event(number=38, body=None), 'second-issue')
        self.assertEqual(202, status, delivery)
        second = self.wait_for(project, delivery['runId'], 'succeeded')
        self.assertEqual('', second['steps']['trigger']['output']['description'])

    def test_existing_triggers_cannot_bypass_marker_and_child_drops_issue_identity(self):
        project = self.project()
        child, _ = self.flow(project, studio.graph([studio.node('trigger'), studio.node('test')], studio.edge('trigger', 'test')))
        flow, path = self.flow(project, studio.graph([studio.node('trigger')]))
        legacy, secret = self.trigger(project, flow)
        synthetic, synthetic_secret = self.trigger(project, flow, provider='generic')
        task, _ = self.trigger(project, flow, provider='task')
        definition = studio.graph([self.starting_node(), studio.node('invoke', 'subflow', {
            'flowId': child['id'], 'version': 1, 'inputs': {'description': {'from': 'trigger', 'path': 'description'}},
        })], studio.edge('trigger', 'invoke'))
        draft = self.request(self.admin, 200, path + '/draft', 'PUT', {'revision': flow['revision'], 'graph': definition})
        self.request(self.admin, 200, path + '/publish', 'POST', {'revision': draft['revision']})

        event = self.event()
        self.request(self.anonymous, 204, synthetic['url'], 'POST', event, headers={
            'Authorization': 'Bearer ' + synthetic_secret, 'X-Studio-Event-Id': 'synthetic-event',
        })
        self.request(self.admin, 409, f'{project}/triggers/{task["id"]}/fire', 'POST', {'eventId': 'manual', 'input': event})
        self.assertEqual(204, self.hook(legacy, secret, self.event(repo='fixtureorg/another'))[0])
        self.assertEqual([], self.request(self.admin, 200, project + '/runs'))

        status, delivery = self.hook(legacy, secret, event)
        self.assertEqual(202, status, delivery)
        run = self.wait_for(project, delivery['runId'], 'succeeded')
        child_run = run['steps']['invoke']['output']['runId']
        call, = [entry for entry in IssueRunner.calls if entry['runId'] == child_run]
        self.assertNotIn('githubIssue', call)
        self.assertEqual({'description': event['issue']['body']}, call['input'])

        caller = copy.deepcopy(definition)
        caller['nodes'][0] = studio.node('trigger')
        caller['nodes'][1]['config'].update(flowId=flow['id'], version=2)
        pending, caller_path = self.flow(project, caller, publish=False)
        self.request(self.admin, 400, caller_path + '/publish', 'POST', {'revision': pending['revision']})

    def test_issue_restart_is_linear_and_keeps_the_verified_input_and_checkout(self):
        project = self.project()
        steps = [self.starting_node(), studio.node('coder', config={'agent': 'codex'}), studio.node('test'),
                 studio.node('reviewer', config={'agent': 'claude'}), studio.node('deliver', config={'mode': 'draft-pr'})]
        definition = studio.graph(steps, *(studio.edge(before['id'], after['id']) for before, after in zip(steps, steps[1:])))
        reviewer = self.connection(project, 'project-reviewer', 'claude')
        writer = self.connection(project, 'project-delivery', 'github')
        flow, path = self.flow(project, definition, {'claude': reviewer, 'delivery': writer})
        trigger, secret = self.trigger(project, flow)
        event = self.event()
        status, delivery = self.hook(trigger, secret, event)
        self.assertEqual(202, status, delivery)
        run = self.wait_for(project, delivery['runId'], 'waiting_connection')
        self.request(self.admin, 200, f'{project}/runs/{run["id"]}/cancel', 'POST')

        other_source = {**SOURCE, 'location': 'https://github.com/fixtureorg/replacement.git'}
        definition['nodes'][0]['config']['repository'] = other_source
        draft = self.request(self.admin, 200, path + '/draft', 'PUT', {'revision': flow['revision'], 'graph': definition})
        self.request(self.admin, 200, path + '/publish', 'POST', {'revision': draft['revision']})
        self.assertEqual(204, self.hook(trigger, secret, self.event(number=38), 'new-issue-after-source-change')[0])
        restart_path = f'{project}/runs/{run["id"]}/restart'
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(self.admin.call, restart_path, 'POST', {
                'requestId': str(uuid.uuid4()), 'input': self.event(number=99), 'source': other_source,
            }) for _ in range(2)]
            results = sorted((attempt.result() for attempt in attempts), key=lambda result: result[0])
        (existing_status, existing), (created_status, restarted) = results
        self.assertEqual((200, 201), (existing_status, created_status))
        self.assertEqual(existing['id'], restarted['id'])
        self.assertEqual(1, restarted['version'])
        self.assertEqual(SOURCE, restarted['source'])
        self.assertEqual(event, restarted['input'])
        self.assertEqual(run['trigger'], restarted['trigger'])
        self.assertIsNone(restarted['requestedBy'])
        self.wait_for(project, restarted['id'], 'waiting_connection')
        self.request(self.admin, 200, f'{project}/runs/{restarted["id"]}/cancel', 'POST')

        last = self.request(self.admin, 201, f'{project}/runs/{restarted["id"]}/restart', 'POST', {'requestId': str(uuid.uuid4())})
        self.assertEqual(restarted['id'], last['parentRunId'])
        self.assertIsNone(last['requestedBy'])
        self.wait_for(project, last['id'], 'waiting_connection')
        shared = self.connection(project, 'restarted-coder', 'codex')
        self.request(self.admin, 200, f'{project}/runs/{last["id"]}/resume', 'POST', {'connectionIds': {'codex': shared}})
        completed = self.wait_for(project, last['id'], 'succeeded')
        self.assertTrue(completed['steps']['deliver']['output']['draft'])
        calls = [entry for entry in IssueRunner.calls if entry['runId'] == last['id']]
        self.assertEqual(['coder', 'test', 'reviewer', 'deliver'], [call['node']['id'] for call in calls])
        self.assertEqual([shared], [grant['id'] for grant in calls[0]['connections']])
        for call in calls:
            self.assertEqual(SOURCE, call['source'])
            self.assertEqual({'repository': REPOSITORY, 'issueNumber': 37}, call['githubIssue'])
            self.assertEqual(event['issue']['body'], call['input']['description'])

        for source_run, child in ((run, restarted), (restarted, last)):
            path = f'{project}/runs/{source_run["id"]}'
            receipt = self.request(self.admin, 200, path + '/restart', 'POST', {'requestId': str(uuid.uuid4())})
            self.assertEqual(child['id'], receipt['id'])
            self.assertFalse(self.request(self.admin, 200, path)['capabilities']['canRestart'])
        self.request(self.admin, 409, f'{project}/runs/{last["id"]}/restart', 'POST', {'requestId': str(uuid.uuid4())})
        self.assertEqual({run['id'], restarted['id'], last['id']},
                         {record['id'] for record in self.request(self.admin, 200, project + '/runs')})

    def test_issue_restart_cannot_resume_with_owners_personal_connection(self):
        project = self.project()
        definition = studio.graph([self.starting_node(), studio.node('coder', config={'agent': 'codex'})],
                                  studio.edge('trigger', 'coder'))
        flow, _ = self.flow(project, definition)
        trigger, secret = self.trigger(project, flow)
        status, delivery = self.hook(trigger, secret, self.event())
        self.assertEqual(202, status, delivery)
        run = self.wait_for(project, delivery['runId'], 'waiting_connection')
        self.request(self.admin, 200, f'{project}/runs/{run["id"]}/cancel', 'POST')
        restarted = self.request(self.admin, 201, f'{project}/runs/{run["id"]}/restart', 'POST', {'requestId': str(uuid.uuid4())})
        self.wait_for(project, restarted['id'], 'waiting_connection')

        resume_path = f'{project}/runs/{restarted["id"]}/resume'
        personal = self.connection(project, 'personal-coder', 'codex', 'personal')
        error = self.request(self.admin, 400, resume_path, 'POST', {'connectionIds': {'codex': personal}})
        self.assertIn('project connections', error['error'])
        shared = self.connection(project, 'project-coder', 'codex')
        self.request(self.admin, 200, resume_path, 'POST', {'connectionIds': {'codex': shared}})
        completed = self.wait_for(project, restarted['id'], 'succeeded')
        self.assertIsNone(completed['requestedBy'])
        call, = [entry for entry in IssueRunner.calls if entry['runId'] == restarted['id']]
        self.assertEqual([(shared, 'project')], [(grant['id'], grant['scope']) for grant in call['connections']])

    def test_duplicate_registrations_and_new_hooks_share_one_issue_run_per_workflow(self):
        project = self.project()
        definition = studio.graph([self.starting_node()])
        flow, _ = self.flow(project, definition)
        triggers = [self.trigger(project, flow) for _ in range(2)]
        event = self.event()
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(self.hook, trigger, secret, event, f'delivery-{index}')
                        for index, (trigger, secret) in enumerate(triggers)]
            results = sorted((attempt.result() for attempt in attempts), key=lambda result: result[0])
        (existing_status, existing), (created_status, created) = results
        self.assertEqual((200, 202), (existing_status, created_status))
        run_id = created['runId']
        self.assertEqual({'runId': run_id, 'duplicate': True}, existing)
        self.wait_for(project, run_id, 'succeeded')

        for trigger, _ in triggers:
            self.request(self.admin, 204, f'{project}/triggers/{trigger["id"]}', 'DELETE')
        new_trigger, new_secret = self.trigger(project, flow)
        self.assertEqual((200, {'runId': run_id, 'duplicate': True}),
                         self.hook(new_trigger, new_secret, self.event(body='Issue content now differs.'), 'new-hook'))
        self.assertEqual([run_id], [record['id'] for record in self.request(self.admin, 200, project + '/runs')])

        independent, _ = self.flow(project, definition)
        independent_trigger, independent_secret = self.trigger(project, independent)
        status, delivery = self.hook(independent_trigger, independent_secret, event, 'another-workflow')
        self.assertEqual(202, status, delivery)
        self.assertNotEqual(run_id, delivery['runId'])

    def test_published_issue_readiness_uses_compatible_registrations_and_accepted_deliveries(self):
        project = self.project()
        manual = studio.graph([studio.node('trigger')])
        issue = studio.graph([self.starting_node()])
        flow, path = self.flow(project, manual)
        old_hook, _ = self.trigger(project, flow, repository='fixtureorg/old')
        self.trigger(project, flow, event='reopened', repository=REPOSITORY)
        internal, _ = self.trigger(project, flow, provider='task')
        draft = self.request(self.admin, 200, path + '/draft', 'PUT', {'revision': flow['revision'], 'graph': issue})
        self.assertNotIn('githubIssueIntake', self.request(self.admin, 200, path))
        self.request(self.admin, 200, path + '/publish', 'POST', {'revision': draft['revision']})

        def intake():
            returned = self.request(self.admin, 200, path)['githubIssueIntake']
            listed = next(row for row in self.request(self.admin, 200, project + '/flows') if row['id'] == flow['id'])
            self.assertEqual(returned, listed['githubIssueIntake'])
            return returned

        self.assertEqual({'version': 2, 'repository': REPOSITORY.lower(), 'triggerCount': 0, 'repositoryMismatch': True}, intake())
        first, secret = self.trigger(project, flow, repository=REPOSITORY.upper())
        second, second_secret = self.trigger(project, flow, event='opened')
        self.assertEqual(2, intake()['triggerCount'])
        self.assertEqual(401, self.hook(first, secret, self.event(), signed=False)[0])
        self.assertEqual(204, self.hook(first, secret, self.event(repo='fixtureorg/elsewhere'))[0])
        self.assertNotIn('lastAcceptedAt', intake())

        status, delivery = self.hook(first, secret, self.event(body='fixture-private-issue-body'))
        self.assertEqual(202, status, delivery)
        run = self.wait_for(project, delivery['runId'], 'succeeded')
        self.assertEqual(run['createdAt'], intake()['lastAcceptedAt'])
        self.assertEqual(200, self.hook(second, second_secret, self.event(), delivery='duplicate-through-another-hook')[0])

        triggers = self.request(self.admin, 200, project + '/triggers')
        by_id = {trigger['id']: trigger for trigger in triggers}
        self.assertEqual(run['createdAt'], by_id[first['id']]['lastAcceptedAt'])
        for trigger in (old_hook, second, internal):
            self.assertNotIn('lastAcceptedAt', by_id[trigger['id']])
        self.assertNotIn('githubWebhookUrl', by_id[internal['id']])
        for prohibited in (secret, second_secret, 'fixture-private-issue-body', 'issue-created', 'duplicate-through-another-hook'):
            self.assertNotIn(prohibited, json.dumps([triggers, intake()]))

        edit = self.request(self.admin, 200, path + '/draft', 'PUT', {'revision': draft['revision'], 'graph': manual})
        self.assertEqual(2, intake()['version'])
        self.assertEqual(run['createdAt'], intake()['lastAcceptedAt'])
        issue['nodes'][0]['config']['repository'] = {**SOURCE, 'location': 'https://github.com/fixtureorg/replacement.git'}
        edit = self.request(self.admin, 200, path + '/draft', 'PUT', {'revision': edit['revision'], 'graph': issue})
        self.request(self.admin, 200, path + '/publish', 'POST', {'revision': edit['revision']})
        self.assertEqual({'version': 3, 'repository': 'fixtureorg/replacement', 'triggerCount': 0, 'repositoryMismatch': True}, intake())
        self.request(self.anonymous, 401, project + '/flows')
        self.request(self.anonymous, 401, project + '/triggers')
        invited = self.request(self.admin, 201, '/api/users/invite', 'POST', {'username': 'trigger-reader'})
        self.request(self.member, 200, '/api/auth/accept', 'POST', {'token': invited['token'], 'password': 'fixture-trigger-reader-password'})
        self.request(self.member, 404, project + '/flows')
        self.request(self.member, 404, project + '/triggers')
        self.request(self.admin, 200, project + '/members', 'POST', {'username': 'trigger-reader', 'role': 'member'})
        self.assertEqual(intake(), self.request(self.member, 200, path)['githubIssueIntake'])
        self.assertEqual(triggers, self.request(self.member, 200, project + '/triggers'))

    def test_webhook_address_prefers_configured_public_https_or_uses_deployed_origin(self):
        project = self.project()
        flow, _ = self.flow(project, studio.graph([self.starting_node()]))
        hook, _ = self.trigger(project, flow)
        expected = os.environ.get('STUDIO_TEST_EXPECT_PUBLIC_URL', '').rstrip('/')
        self.assertEqual(f'{expected}{hook["url"]}' if expected else None, hook.get('githubWebhookUrl'))
        for proxy_host in ('studio.example.com:8443', '192.168.10.2', 'localhost', 'devbox.internal'):
            with self.subTest(proxy_host=proxy_host):
                result, = self.request(self.admin, 200, project + '/triggers', headers={
                    'Host': proxy_host, 'X-Forwarded-Proto': 'https',
                })
                origin = expected or ('https://' + proxy_host if proxy_host.startswith('studio.example.com') else '')
                self.assertEqual(f'{origin}{hook["url"]}' if origin else None, result.get('githubWebhookUrl'))


if __name__ == '__main__':
    unittest.main()
