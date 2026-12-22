#!/usr/bin/env python3
"""Verify GitHub issue webhook setup and signed intake using local Studio and GitHub fixtures.

Run the private shared OAuth case alone with STUDIO_TEST_AUTOMATION_SINGLE_POOL=1
and -k test_refreshes_shared_oauth_grant_before_registering_private_repo to require
registration and OAuth refresh to share a one-connection pool.
"""
from concurrent.futures import ThreadPoolExecutor
import itertools
import json
import os
import threading
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import control_plane as studio
import github_issue_workflow as issues
import integration_oauth as oauth


ORIGIN = 'https://studio.example.com:8443'
REPOSITORY = issues.REPOSITORY.lower()
SECRET_IN_RESPONSE = 'private-provider-diagnostic-token'


class Cloud(oauth.Cloud):
    calls = []
    hooks = {}
    writes = []
    ids = itertools.count(1000)
    fail_create_after_commit = False
    on_create = None
    on_refresh = None
    deny_hooks = False

    def reply(self, status, body, headers=None):
        if isinstance(body, dict) and 'access_token' in body:
            if body['access_token'].endswith('-rotated') and (callback := type(self).on_refresh) is not None:
                callback()
            body = {**body, 'access_token': body['access_token'].replace('-', '_')}
        super().reply(status, body, headers)

    def route(self):
        expected = 'Bearer ghu_fixture_access_github_rotated'
        if self.headers.get('Host') != 'api.github.com' or self.headers.get('Authorization') != expected:
            self.reply(403, {'error': SECRET_IN_RESPONSE})
            return None
        route = urlsplit(self.path).path.removeprefix('/repos/').split('/')
        if len(route) < 2:
            self.reply(404, {})
            return None
        repository = '/'.join(route[:2])
        if self.deny_hooks and route[2:3] == ['hooks']:
            self.reply(403, {'error': SECRET_IN_RESPONSE})
            return None
        return repository, route[2:]

    def do_GET(self):
        with self.lock:
            self.calls.append((self.headers['Host'], self.path, self.headers.get('Authorization')))
        if (target := self.route()) is None:
            return
        repository, path = target
        if not path:
            self.reply(200, {'full_name': repository, 'private': repository.endswith('/private'),
                             'clone_url': f'https://github.com/{repository}.git'})
        elif path == ['hooks']:
            with self.lock:
                listing = [self.masked(item) for item in self.hooks.get(repository, {}).values()]
            self.reply(200, listing)
        else:
            self.reply(404, {})

    def do_POST(self):
        if self.headers['Host'] == 'github.com':
            return super().do_POST()
        self.write_hook('POST')

    def do_PATCH(self):
        self.write_hook('PATCH')

    def write_hook(self, method):
        if (target := self.route()) is None:
            return
        repository, path = target
        if path[:1] != ['hooks'] or len(path) != (1 if method == 'POST' else 2):
            self.reply(404, {})
            return
        if self.headers.get('Transfer-Encoding', '').lower() == 'chunked':
            raw = bytearray()
            while size := int(self.rfile.readline().split(b';', 1)[0], 16):
                raw.extend(self.rfile.read(size))
                self.rfile.readline()
            self.rfile.readline()
        else:
            raw = self.rfile.read(int(self.headers['Content-Length']))
        payload = json.loads(raw)
        with self.lock:
            self.writes.append((method, repository, payload))
            hook_id = next(self.ids) if method == 'POST' else int(path[1])
            hook = {'id': hook_id, 'name': 'web', **payload}
            self.hooks.setdefault(repository, {})[hook_id] = hook
            fail = method == 'POST' and self.fail_create_after_commit
            callback = type(self).on_create if method == 'POST' else None
        if callback is not None:
            callback(hook)
        if fail:
            self.reply(503, {'error': SECRET_IN_RESPONSE})
        else:
            self.reply(201 if method == 'POST' else 200, self.masked(hook))

    @staticmethod
    def masked(hook):
        return {**hook, 'config': {**hook['config'], 'secret': '********'}}


class GitHubAutomation(unittest.TestCase):
    request = studio.ControlPlane.request
    stop = staticmethod(studio.ControlPlane.stop)
    wait_for = studio.ControlPlane.wait_for
    flow = issues.GitHubIssueWorkflow.flow
    event = staticmethod(issues.GitHubIssueWorkflow.event)
    hook = issues.GitHubIssueWorkflow.hook
    trigger = issues.GitHubIssueWorkflow.trigger
    connection = issues.GitHubIssueWorkflow.connection
    start_login = oauth.IntegrationOAuth.start_login
    callback = oauth.IntegrationOAuth.callback

    @classmethod
    def setUpClass(cls):
        env = {'STUDIO_PUBLIC_URL': '' if os.environ.get('STUDIO_TEST_AUTOMATION_NO_ORIGIN') else ORIGIN,
               'STUDIO_TRUSTED_PROXY': '127.0.0.1'}
        if os.environ.get('STUDIO_TEST_AUTOMATION_SINGLE_POOL') and (database := os.environ.get('STUDIO_TEST_DATABASE')):
            env['STUDIO_TEST_DATABASE'] = f'{database.rstrip(";")};Maximum Pool Size=1;Timeout=2'
        cls.enterClassContext(patch.object(oauth, 'Cloud', Cloud))
        with patch.object(studio, 'Runner', issues.IssueRunner), patch.dict(os.environ, env):
            oauth.IntegrationOAuth.setUpClass.__func__(cls)
        request = {'clientId': 'fixture-client-github', 'clientSecret': 'fixture-secret-github'}
        status, response = cls.admin.call('/api/integrations/oauth/apps/github', 'PUT', request)
        if status != 200:
            raise RuntimeError(f'Could not register the test GitHub App: {response}')

    def setUp(self):
        Cloud.calls.clear()
        Cloud.hooks.clear()
        Cloud.writes.clear()
        Cloud.on_create = None
        Cloud.on_refresh = None
        Cloud.deny_hooks = False
        Cloud.fail_create_after_commit = False

    def project(self, repository=REPOSITORY):
        result = self.request(self.admin, 201, '/api/projects', 'POST', {
            'name': 'GitHub issue automation fixture',
            'source': {'kind': 'git', 'location': f'https://github.com/{repository}.git', 'ref': 'main'},
        })
        return '/api/projects/' + result['id']

    def connect(self, project, scope='personal', client=None):
        client = client or self.admin
        authorization = self.start_login(project, 'github', client=client, scope=scope)
        with self.callback(client, 'github', parse_qs(authorization.query)['state'][0]) as linked:
            self.assertEqual(302, linked.status)
            self.assertIn('oauth=linked', linked.headers['Location'])

    @staticmethod
    def definition(*steps):
        nodes = [studio.node('trigger', config={'githubIssueTask': True}), *steps]
        return studio.graph(nodes, *(studio.edge(left['id'], right['id']) for left, right in zip(nodes, nodes[1:])))

    def enable(self, path, repository=REPOSITORY, version=1, repair=False, **kwargs):
        return self.request(self.admin, 200, path + '/github-automation', 'POST',
                            {'publishedVersion': version, 'repository': repository, **({'repair': True} if repair else {})}, **kwargs)

    def status(self, path, client=None, **kwargs):
        return self.request(client or self.admin, 200, path + '/github-automation', **kwargs)

    @unittest.skipUnless(os.environ.get('STUDIO_TEST_AUTOMATION_NO_ORIGIN'), 'requires the server without a configured public URL')
    def test_requires_configured_https_origin_even_with_forwarded_host(self):
        project = self.project()
        _, path = self.flow(project, self.definition())
        self.connect(project)
        before = len(Cloud.calls)
        headers = {'Host': 'forwarded.example.net', 'X-Forwarded-Proto': 'https'}
        for result in (self.status(path, headers=headers), self.enable(path, headers=headers)):
            self.assertEqual(('blocked', 'publicUrl'), (result['state'], result['action']))
        self.assertEqual(before, len(Cloud.calls))
        self.assertEqual([], Cloud.writes)
        self.assertEqual([], self.request(self.admin, 200, project + '/triggers'))

    @unittest.skipIf(os.environ.get('STUDIO_TEST_AUTOMATION_NO_ORIGIN'), 'requires a configured public URL')
    def test_concurrent_post_reconciles_lost_ack_and_reports_first_signed_issue(self):
        project = self.project()
        flow, path = self.flow(project, self.definition())
        self.connect(project)
        before = len(Cloud.calls)
        self.assertEqual({'state': 'ready', 'repository': REPOSITORY}, self.status(path))
        self.assertEqual(before, len(Cloud.calls))  # No provider query or OAuth refresh on GET.
        self.request(self.anonymous, 401, path + '/github-automation')
        self.request(self.member, 404, path + '/github-automation')
        self.request(self.admin, 404, self.project() + '/flows/' + flow['id'] + '/github-automation')
        self.request(self.admin, 200, project + '/members', 'POST', {'username': 'member', 'role': 'member'})
        self.request(self.member, 403, path + '/github-automation', 'POST',
                     {'publishedVersion': 1, 'repository': REPOSITORY})
        self.assertEqual(before, len(Cloud.calls))

        pings = []
        Cloud.on_create = lambda hook: pings.append(self.hook(
            {'url': urlsplit(hook['config']['url']).path}, hook['config']['secret'], {'zen': 'test'},
            github_event='ping'))
        Cloud.fail_create_after_commit = True
        result = self.enable(path, headers={'Host': 'forwarded.example.net', 'X-Forwarded-Proto': 'https'})
        self.assertEqual('ready', result['state'])
        self.assertNotIn(SECRET_IN_RESPONSE, json.dumps(result))
        self.assertEqual([(204, None)], pings)
        self.assertEqual([], self.request(self.admin, 200, project + '/runs'))
        self.assertEqual([], self.request(self.admin, 200, project + '/triggers'))
        self.assertEqual('ready', self.status(path)['state'])
        first_write, = Cloud.writes
        secret = first_write[2]['config']['secret']
        callback = first_write[2]['config']['url']
        self.assertRegex(secret, r'^[0-9a-f]{64}$')
        self.assertTrue(callback.startswith(ORIGIN + '/api/hooks/'))
        self.assertEqual(['issues'], first_write[2]['events'])

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [pool.submit(self.enable, path) for _ in range(2)]
            self.assertEqual(['registered', 'registered'], [outcome.result()['state'] for outcome in outcomes])
        self.assertEqual(['POST', 'PATCH'], [method for method, _, _ in Cloud.writes])
        self.assertEqual({'active': True, 'events': ['issues'], 'config': first_write[2]['config']}, Cloud.writes[1][2])
        self.assertEqual('registered', self.status(path, self.member)['state'])
        self.assertNotIn('canRepair', self.status(path, self.member))
        trigger, = self.request(self.admin, 200, project + '/triggers')
        self.assertEqual(callback, trigger['githubWebhookUrl'])
        self.assertTrue(trigger['managedByStudio'])
        self.assertNotIn(secret, json.dumps(trigger))
        self.trigger(project, flow, status=409)
        self.request(self.admin, 409, f'{project}/triggers/{trigger["id"]}', 'DELETE')
        self.assertEqual(401, self.hook(trigger, secret, self.event(), signed=False)[0])
        self.assertEqual(204, self.hook(trigger, secret, self.event(repo='fixtureorg/other'))[0])
        self.assertEqual(204, self.hook(trigger, secret, {**self.event(), 'action': 'reopened'})[0])
        untrusted = self.event()
        untrusted['issue']['author_association'] = 'NONE'
        self.assertEqual((204, None), self.hook(trigger, secret, untrusted))
        self.assertIsNone(self.request(self.admin, 200, project + '/triggers')[0].get('lastAcceptedAt'))
        self.assertEqual([], self.request(self.admin, 200, project + '/runs'))
        self.assertEqual('registered', self.status(path)['state'])

        status, delivery = self.hook(trigger, secret, self.event(number=37))
        self.assertEqual(202, status)
        run = self.wait_for(project, delivery['runId'], 'succeeded')
        self.assertEqual({'state': 'received', 'repository': REPOSITORY, 'lastAcceptedAt': run['createdAt'],
                          'firstIssueNumber': 37, 'runId': run['id']}, self.status(path, self.member))
        self.assertEqual((200, {'runId': run['id'], 'duplicate': True}),
                         self.hook(trigger, secret, self.event(number=37, body='Changed afterwards'), delivery='duplicate'))
        status, next_delivery = self.hook(trigger, secret, self.event(number=3), delivery='second')
        self.assertEqual(202, status)
        next_run = self.wait_for(project, next_delivery['runId'], 'succeeded')
        self.assertEqual(next_run['createdAt'], self.status(path)['lastAcceptedAt'])
        self.assertEqual(37, self.status(path)['firstIssueNumber'])

        updated = self.request(self.admin, 200, path + '/draft', 'PUT', {
            'revision': flow['revision'], 'graph': self.definition(studio.node('transform', config={'value': 'changed'})),
        })
        self.request(self.admin, 200, path + '/publish', 'POST', {'revision': updated['revision']})
        before = len(Cloud.calls)
        self.assertEqual('workflow', self.enable(path)['action'])
        self.assertEqual(before, len(Cloud.calls))

        self.request(self.admin, 200, project + '/source', 'PUT',
                     {'kind': 'git', 'location': 'https://github.com/fixtureorg/replacement.git', 'ref': 'main'})
        before = len(Cloud.calls)
        self.assertEqual('workflow', self.enable(path, version=2)['action'])
        self.assertEqual(before, len(Cloud.calls))
        self.assertEqual(204, self.hook(trigger, secret, self.event(number=38), delivery='after-repoint')[0])
        self.assertEqual(204, self.hook(trigger, secret, self.event(number=38, repo='fixtureorg/replacement'),
                                        delivery='foreign-new-source')[0])

    @unittest.skipIf(os.environ.get('STUDIO_TEST_AUTOMATION_NO_ORIGIN'), 'requires a configured public URL')
    def test_signed_issue_racing_ambiguous_provider_ack_is_retained(self):
        project = self.project()
        flow, path = self.flow(project, self.definition())
        self.connect(project)
        deliveries = []
        Cloud.on_create = lambda hook: deliveries.append(self.hook(
            {'url': urlsplit(hook['config']['url']).path}, hook['config']['secret'], self.event(number=29)))
        Cloud.fail_create_after_commit = True
        result = self.enable(path)
        status, delivery = deliveries[0]
        self.assertEqual(202, status)
        self.assertEqual(('received', 29, delivery['runId']),
                         (result['state'], result['firstIssueNumber'], result['runId']))
        self.assertEqual(result, self.status(path))
        registered, = self.request(self.admin, 200, project + '/triggers')
        self.assertTrue(registered['managedByStudio'])
        self.trigger(project, flow, status=409)

    @unittest.skipIf(os.environ.get('STUDIO_TEST_AUTOMATION_NO_ORIGIN'), 'requires a configured public URL')
    def test_manual_filters_and_project_runtime_blockers(self):
        project = self.project()
        person = self.connection(project, 'personal-codex', 'codex', scope='personal')
        _, path = self.flow(project, self.definition(studio.node('coder', config={'agent': 'codex'})), {'codex': person})
        self.connect(project)
        before = len(Cloud.calls)
        self.assertEqual('workflow', self.status(path)['action'])
        self.assertEqual('workflow', self.enable(path)['action'])
        self.assertEqual(before, len(Cloud.calls))
        self.assertEqual([], Cloud.writes)

        private_project = self.project('fixtureorg/private')
        self.connect(private_project)
        _, private_path = self.flow(private_project, self.definition())
        self.assertEqual('ready', self.status(private_path)['state'])
        self.assertEqual('workflow', self.enable(private_path, 'fixtureorg/private')['action'])
        self.assertEqual([], Cloud.writes)

        flow, manual_path = self.flow(project, self.definition())
        trigger, secret = self.trigger(project, flow, label='triage')
        self.assertEqual('triggers', self.status(manual_path)['action'])
        count = len(Cloud.calls)
        self.assertEqual('triggers', self.enable(manual_path)['action'])
        self.assertEqual(count, len(Cloud.calls))
        self.assertEqual(204, self.hook(trigger, secret, self.event())[0])
        event = self.event()
        event['issue']['labels'] = [{'name': 'triage'}]
        status, delivery = self.hook(trigger, secret, event)
        self.assertEqual(202, status)
        receipt = self.status(manual_path)
        self.assertEqual(('received', 37, delivery['runId']),
                         (receipt['state'], receipt['firstIssueNumber'], receipt['runId']))
        self.assertIn('mevcut bir GitHub tetikleyicisi', receipt['reason'])
        self.assertNotIn('canRepair', receipt)
        self.assertEqual('triggers', self.enable(manual_path, repair=True)['action'])
        self.assertEqual(count, len(Cloud.calls))
        self.assertEqual([trigger['id']], [row['id'] for row in self.request(self.admin, 200, project + '/triggers')])

    @unittest.skipIf(os.environ.get('STUDIO_TEST_AUTOMATION_NO_ORIGIN'), 'requires a configured public URL')
    def test_repairs_disabled_and_deleted_remote_hook_with_original_identity(self):
        project = self.project()
        _, path = self.flow(project, self.definition())
        self.connect(project)
        self.assertEqual('triggers', self.enable(path, repair=True)['action'])
        self.assertEqual([], Cloud.writes)
        self.assertTrue(self.enable(path)['canRepair'])
        original, = Cloud.hooks[REPOSITORY].values()
        secret = original['config']['secret']
        callback = original['config']['url']
        Cloud.hooks[REPOSITORY][original['id']] = {
            **original, 'active': False, 'events': ['push'], 'config': {**original['config'], 'secret': 'provider-changed-secret'},
        }
        repaired = self.enable(path, repair=True)
        self.assertEqual(('registered', True), (repaired['state'], repaired['canRepair']))
        self.assertEqual(original, Cloud.hooks[REPOSITORY][original['id']])
        trigger, = self.request(self.admin, 200, project + '/triggers')
        status, delivery = self.hook(trigger, secret, self.event())
        self.assertEqual(202, status)
        self.wait_for(project, delivery['runId'], 'succeeded')

        del Cloud.hooks[REPOSITORY][original['id']]
        Cloud.deny_hooks = True
        failed = self.enable(path, repair=True)
        self.assertEqual(('blocked', 'connections'), (failed['state'], failed['action']))
        self.assertIn('Webhooks', failed['reason'])
        self.assertNotIn(SECRET_IN_RESPONSE, json.dumps(failed))
        self.assertNotIn('canRepair', failed)
        self.assertNotIn('runId', failed)
        before = len(Cloud.calls)
        self.assertTrue(self.status(path)['canRepair'])
        self.assertEqual(before, len(Cloud.calls))

        Cloud.deny_hooks = False
        repaired = self.enable(path, repair=True)
        self.assertEqual(('received', True, delivery['runId']),
                         (repaired['state'], repaired['canRepair'], repaired['runId']))
        recreated, = Cloud.hooks[REPOSITORY].values()
        self.assertNotEqual(original['id'], recreated['id'])
        self.assertEqual(original['config'], recreated['config'])
        present, = self.request(self.admin, 200, project + '/triggers')
        self.assertEqual((trigger['id'], callback), (present['id'], present['githubWebhookUrl']))
        self.assertEqual((200, {'runId': delivery['runId'], 'duplicate': True}), self.hook(present, secret, self.event()))
        self.assertEqual(202, self.hook(present, secret, self.event(number=38), delivery='after-repair')[0])
        self.assertEqual(['POST', 'PATCH', 'POST'], [call[0] for call in Cloud.writes])

    @unittest.skipIf(os.environ.get('STUDIO_TEST_AUTOMATION_NO_ORIGIN'), 'requires a configured public URL')
    def test_refreshes_shared_oauth_grant_before_registering_private_repo(self):
        repository = 'fixtureorg/private'
        project = self.project(repository)
        self.connect(project, scope='project')
        connection, = self.request(self.admin, 200, project + '/connections')
        grant = self.request(self.admin, 201, project + '/integrations/resources', 'POST', {
            'name': 'Private repository read access', 'provider': 'github', 'kind': 'repository', 'connectionId': connection['id'],
            'config': {'repository': repository, 'purposes': ['checkout']},
        })
        graph = self.definition(studio.node('test'))
        graph['nodes'][0]['config']['repositoryGrantId'] = grant['id']
        _, path = self.flow(project, graph)
        before = len(Cloud.calls)
        self.assertEqual('ready', self.status(path)['state'])
        self.assertEqual(before, len(Cloud.calls))
        self.assertEqual('registered', self.enable(path, repository)['state'])
        calls_since_setup = Cloud.calls[before:]
        self.assertEqual('refresh_token', calls_since_setup[0][2]['grant_type'])
        self.assertEqual(('api.github.com', f'/repos/{repository}'), calls_since_setup[1][:2])
        trigger, = self.request(self.admin, 200, project + '/triggers')
        recorded, = Cloud.hooks[repository].values()
        status, delivery = self.hook(trigger, recorded['config']['secret'], self.event(repo=repository))
        self.assertEqual(202, status)
        self.wait_for(project, delivery['runId'], 'succeeded')

    @unittest.skipIf(os.environ.get('STUDIO_TEST_AUTOMATION_NO_ORIGIN'), 'requires a configured public URL')
    def test_source_change_during_token_refresh_stops_registration(self):
        project = self.project()
        self.connect(project)
        _, path = self.flow(project, self.definition())
        refreshing, resume = threading.Event(), threading.Event()

        def pause_refresh():
            refreshing.set()
            resume.wait(4)

        Cloud.on_refresh = pause_refresh
        with ThreadPoolExecutor(max_workers=1) as pool:
            attempt = pool.submit(self.enable, path)
            try:
                self.assertTrue(refreshing.wait(3))
                self.request(self.admin, 200, project + '/source', 'PUT', {
                    'kind': 'git', 'location': f'https://github.com/{REPOSITORY}.git', 'ref': 'release',
                })
            finally:
                resume.set()
            self.assertEqual('workflow', attempt.result()['action'])
        self.assertEqual([], Cloud.writes)
        self.assertFalse(any(host == 'api.github.com' for host, _, _ in Cloud.calls))
        self.assertEqual('registered', self.enable(path)['state'])


if __name__ == '__main__':
    unittest.main()
