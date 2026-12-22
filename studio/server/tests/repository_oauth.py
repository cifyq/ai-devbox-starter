#!/usr/bin/env python3
"""Exercise registered repository grants through Studio's published workflow and broker wire."""
import json
import threading
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import control_plane as studio
import integration_oauth as oauth


class Cloud(oauth.Cloud):
    pause_repository = None
    azure_repository_metadata = {}

    def do_GET(self):
        address = urlsplit('https://' + self.headers['Host'] + self.path)
        auth = self.headers.get('Authorization')
        routes = {
            ('api.github.com', '/repos/fixture/review'): (
                'Bearer ghu_fixture-access-github-rotated',
                {'full_name': 'Fixture/Review', 'clone_url': 'https://github.com/Fixture/Review.git', 'permissions': {'push': True}},
            ),
            ('api.github.com', '/repos/fixture/.github'): (
                'Bearer ghu_fixture-access-github-rotated',
                {'full_name': 'Fixture/.github', 'clone_url': 'https://github.com/Fixture/.github.git', 'permissions': {'push': True}},
            ),
            ('dev.azure.com', '/fixture/Build%20Area/_apis/git/repositories/Private%20Repo'): (
                'Bearer fixture-access-azure-devops-first',
                {'name': 'Private Repo', 'project': {'name': 'Build Area'}, 'remoteUrl':
                    'https://dev.azure.com/fixture/Build%20Area/_git/Private%20Repo'},
            ),
        }
        routes.update({('dev.azure.com', path): ('Bearer fixture-access-azure-devops-first', metadata)
                       for path, metadata in self.azure_repository_metadata.items()})
        if (entry := routes.get((address.hostname, address.path))) is not None:
            with self.lock:
                self.calls.append((address.hostname, self.path, auth))
            if self.pause_repository is not None:
                entered, resume = self.pause_repository
                entered.set()
                resume.wait(5)
            self.reply(200 if auth == entry[0] else 401, entry[1] if auth == entry[0] else {})
            return
        super().do_GET()


class Runner(studio.Runner):
    calls = []

    def do_POST(self):
        if self.path != '/execute' or self.headers.get('Authorization') != 'Bearer ' + self.shared_token:
            self.send_error(401)
            return
        dispatched = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.calls.append(dispatched)
        checkout = (dispatched.get('repositoryCheckout') or {}).get('connection')
        delivery = (dispatched.get('repositoryDelivery') or {}).get('connection')
        output = {'summary': (checkout or delivery or {}).get('secret', 'Fixture response'), 'snapshot': 'a' * 40,
                  'verdict': 'approve', 'findings': []}
        awaiting = dispatched['node']['config'].get('mode') == 'approved-pr' and not dispatched['approved']
        self.write_json({'status': 'waiting_approval' if awaiting else 'succeeded', 'output': output})


class RepositoryOAuthApi(unittest.TestCase):
    request = studio.ControlPlane.request
    stop = staticmethod(studio.ControlPlane.stop)
    wait_for = studio.ControlPlane.wait_for
    project = oauth.IntegrationOAuth.project
    start_login = oauth.IntegrationOAuth.start_login
    callback = oauth.IntegrationOAuth.callback

    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(patch.object(oauth, 'Cloud', Cloud))
        cls.enterClassContext(patch.object(studio, 'Runner', Runner))
        oauth.IntegrationOAuth.setUpClass.__func__(cls)

    def connect(self, project, provider, scope):
        app = next(row for row in self.request(self.admin, 200, '/api/integrations/oauth/apps') if row['provider'] == provider)
        config = {'clientId': 'fixture-client-' + provider, 'clientSecret': 'fixture-secret-' + provider,
                  'redirectUri': app['redirectUri']}
        if provider == 'azure-devops':
            config['tenantId'] = oauth.TENANT
        self.request(self.admin, 200, '/api/integrations/oauth/apps/' + provider, 'PUT', config)
        authorization = self.start_login(project, provider, scope=scope)
        with self.callback(self.admin, provider, parse_qs(authorization.query)['state'][0]) as linked:
            self.assertEqual(302, linked.status)
        return next(item for item in self.request(self.admin, 200, project + '/connections') if item['provider'] == provider)

    def flow(self, project, trigger, delivery, model, expected=201, bindings=None):
        definition = studio.graph([
            studio.node('trigger', config=trigger), studio.node('coder', config={'agent': 'codex', 'connection': 'model'}),
            studio.node('test'), studio.node('reviewer', config={'agent': 'codex', 'connection': 'model'}),
            studio.node('deliver', config=delivery),
        ], *[studio.edge(left, right) for left, right in zip(
            ('trigger', 'coder', 'test', 'reviewer'), ('coder', 'test', 'reviewer', 'deliver'))])
        flow = self.request(self.admin, expected, project + '/flows', 'POST', {
            'name': 'OAuth development', 'graph': definition, 'connectionIds': {'model': model, **(bindings or {})}})
        if expected == 201:
            return self.request(self.admin, 200, f'{project}/flows/{flow["id"]}/publish', 'POST', {'revision': flow['revision']})
        return flow

    def model(self, project):
        return self.request(self.admin, 201, project + '/connections', 'POST', {
            'provider': 'codex', 'name': 'model', 'scope': 'project', 'secret': 'fixture-only-model-token'})['id']

    def test_personal_github_grant_normal_run_uses_purpose_envelopes_and_webhook_is_denied(self):
        project = self.project()
        other = self.project()
        model = self.model(project)
        connection = self.connect(project, 'github', 'personal')
        body = {'name': 'GitHub development', 'provider': 'github', 'kind': 'repository', 'connectionId': connection['id'],
                'config': {'repository': 'Fixture/Review', 'purposes': ['checkout', 'pull-request']}}
        grant = self.request(self.admin, 201, project + '/integrations/resources', 'POST', body)
        self.assertEqual('https://github.com/fixture/review.git', grant['source']['location'])
        self.assertEqual([], self.request(self.member, 200, project + '/integrations/resources'))
        self.request(self.admin, 400, other + '/integrations/resources', 'POST', body)
        self.flow(other, {'repositoryGrantId': grant['id']}, {'mode': 'draft-pr'}, self.model(other), expected=409)
        self.flow(project, {'repositoryGrantId': grant['id'], 'repository': {
            'kind': 'git', 'location': 'https://github.com/fixture/another.git'}}, {'mode': 'draft-pr'}, model, expected=400)

        flow = self.flow(project, {'repositoryGrantId': grant['id'], 'repositoryRef': 'refs/heads/release'},
                         {'mode': 'draft-pr'}, model)
        Runner.calls.clear()
        started = self.request(self.admin, 201, project + '/runs', 'POST', {'flowId': flow['id']})
        run = self.wait_for(project, started['id'], 'succeeded')
        by_type = {call['node']['type']: call for call in Runner.calls}
        checkout = by_type['coder']['repositoryCheckout']['connection']
        self.assertEqual('repository-checkout', checkout['name'])
        self.assertEqual('refs/heads/release', by_type['coder']['source']['ref'])
        self.assertTrue(all(item['provider'] == 'codex' for item in by_type['coder']['connections']))
        self.assertNotIn('repositoryDelivery', by_type['coder'])
        self.assertIsNone(by_type['reviewer']['repositoryCheckout']['connection'])
        publication = by_type['deliver']['repositoryDelivery']['connection']
        self.assertEqual('repository-pull-request', publication['name'])
        self.assertEqual(checkout['id'], publication['id'])
        self.assertEqual([], by_type['deliver']['connections'])
        self.assertNotIn(checkout['secret'], json.dumps(run))

        hook = self.request(self.admin, 201, project + '/triggers', 'POST', {
            'flowId': flow['id'], 'name': 'OAuth fixture webhook', 'provider': 'generic', 'secret': 'fixture-webhook-secret'})
        count = len(Runner.calls)
        fired = self.request(self.anonymous, 202, hook['url'], 'POST', {'attempt': 1}, headers={
            'Authorization': 'Bearer fixture-webhook-secret', 'X-Studio-Event-Id': 'private-grant-webhook'})
        paused = self.wait_for(project, fired['runId'], 'waiting_connection')
        self.assertEqual('delivery_grant_required', paused['steps']['coder']['output']['errorCode'])
        self.assertEqual('checkout', paused['steps']['coder']['output']['purpose'])
        self.assertEqual(count, len(Runner.calls))

        entered, resume = threading.Event(), threading.Event()
        Cloud.pause_repository = (entered, resume)
        try:
            interrupted = self.request(self.admin, 201, project + '/runs', 'POST', {'flowId': flow['id']})
            self.assertTrue(entered.wait(4))
            self.request(self.admin, 204, project + '/integrations/resources/' + grant['id'], 'DELETE')
        finally:
            resume.set()
            Cloud.pause_repository = None
        withheld = self.wait_for(project, interrupted['id'], 'failed')
        self.assertEqual('git_access_denied', withheld['steps']['coder']['output']['errorCode'])
        self.assertEqual(count, len(Runner.calls))

    def test_revoked_explicit_writer_blocks_without_coder_and_cannot_be_replaced_by_named_key(self):
        project = self.project()
        model = self.model(project)
        connection = self.connect(project, 'github', 'project')
        grant = self.request(self.admin, 201, project + '/integrations/resources', 'POST', {
            'name': 'Pinned writer', 'provider': 'github', 'kind': 'repository', 'connectionId': connection['id'],
            'config': {'repository': 'Fixture/Review', 'purposes': ['pull-request']},
        })
        alternate = self.request(self.admin, 201, project + '/connections', 'POST', {
            'provider': 'github', 'name': 'Named writer', 'scope': 'project', 'secret': 'fixture-unused-writer',
        })['id']
        source = {'kind': 'git', 'location': 'https://github.com/fixture/review.git'}
        flow = self.flow(project, {'repository': source}, {'mode': 'draft-pr', 'repositoryGrantId': grant['id']}, model)
        path = f'{project}/flows/{flow["id"]}/published'
        self.assertNotIn('repositoryGrantRequired', self.request(self.admin, 200, path))
        self.request(self.admin, 204, project + '/integrations/resources/' + grant['id'], 'DELETE')
        preflight = self.request(self.admin, 200, path)
        self.assertEqual([{'nodeId': 'deliver', 'purpose': 'pull-request', 'provider': 'github'}], preflight['repositoryGrantRequired'])
        self.assertEqual([], preflight['deliveryConnections'])
        started = self.request(self.admin, 201, project + '/runs', 'POST', {
            'flowId': flow['id'], 'connectionIds': {'delivery': alternate},
        })
        self.assertEqual(('waiting_connection', 'deliver'), (started['status'], started['pendingNodeId']))
        evidence = started['steps']['deliver']['output']
        self.assertEqual(('delivery_grant_required', [], 'pull-request'),
                         (evidence['errorCode'], evidence['aliases'], evidence['purpose']))
        resume = self.request(self.admin, 200, f'{project}/runs/{started["id"]}/resume', 'POST', {
            'connectionIds': {'delivery': alternate},
        })
        self.assertEqual('waiting_connection', resume['status'])
        self.assertFalse(any(call['runId'] == started['id'] for call in Runner.calls))

    def test_issue_publication_rejects_personal_repository_grant(self):
        project = self.project()
        model = self.model(project)
        personal = self.connect(project, 'github', 'personal')
        grant = self.request(self.admin, 201, project + '/integrations/resources', 'POST', {
            'name': 'Personal writer', 'provider': 'github', 'kind': 'repository', 'connectionId': personal['id'],
            'config': {'repository': 'Fixture/Review', 'purposes': ['pull-request']},
        })
        source = {'kind': 'git', 'location': 'https://github.com/fixture/review.git'}
        steps = [studio.node('trigger', config={'repository': source, 'githubIssueTask': True}),
                 studio.node('coder', config={'agent': 'codex'}), studio.node('test'), studio.node('reviewer', config={'agent': 'codex'}),
                 studio.node('deliver', config={'mode': 'draft-pr', 'repositoryGrantId': grant['id']})]
        graph = studio.graph(steps, *(studio.edge(before['id'], after['id']) for before, after in zip(steps, steps[1:])))
        draft = self.request(self.admin, 201, project + '/flows', 'POST', {
            'name': 'Issue source', 'graph': graph, 'connectionIds': {'codex': model},
        })
        error = self.request(self.admin, 409, f'{project}/flows/{draft["id"]}/publish', 'POST', {'revision': draft['revision']})
        self.assertIn('project pull-request grant', error['error'])

    def test_azure_project_checkout_and_separate_writer_require_their_exact_purpose(self):
        project = self.project()
        model = self.model(project)
        connection = self.connect(project, 'azure-devops', 'project')

        def grant(name, purpose):
            return self.request(self.admin, 201, project + '/integrations/resources', 'POST', {
                'name': name, 'provider': 'azure-devops', 'kind': 'repository', 'connectionId': connection['id'],
                'config': {'organization': 'fixture', 'project': 'Build Area', 'repository': 'Private Repo',
                           'purposes': [purpose]}})

        read = grant('Azure Checkout', 'checkout')
        write = grant('Azure Publication', 'pull-request')
        result = self.request(self.admin, 200, project + '/source', 'PUT', {
            'kind': 'git', 'repositoryGrantId': read['id'], 'ref': 'refs/heads/main'})
        url = 'https://dev.azure.com/fixture/Build%20Area/_git/Private%20Repo'
        self.assertEqual(url, result['source']['location'])
        self.assertEqual(read['id'], result['source']['repositoryGrantId'])
        self.flow(project, {}, {'mode': 'draft-pr', 'repositoryGrantId': read['id']}, model, expected=409)
        flow = self.flow(project, {}, {'mode': 'approved-pr', 'repositoryGrantId': write['id']}, model)
        Runner.calls.clear()
        started = self.request(self.admin, 201, project + '/runs', 'POST', {'flowId': flow['id']})
        self.wait_for(project, started['id'], 'waiting_approval')
        self.assertIsNone(Runner.calls[-1]['repositoryDelivery']['connection'])
        self.request(self.admin, 200, f'{project}/runs/{started["id"]}/approve', 'POST', {'nodeId': 'deliver', 'approved': True})
        self.wait_for(project, started['id'], 'succeeded')
        self.assertEqual([url], list({call['source']['location'] for call in Runner.calls}))
        self.assertEqual('azure-devops', Runner.calls[0]['repositoryCheckout']['connection']['provider'])
        self.assertEqual('oauth', Runner.calls[-1]['repositoryDelivery']['connection']['authMode'])
        self.assertIn(('dev.azure.com', '/fixture/Build%20Area/_apis/git/repositories/Private%20Repo?api-version=7.1',
                       'Bearer fixture-access-azure-devops-first'), Cloud.calls)

        legacy = self.request(self.admin, 201, project + '/connections', 'POST', {
            'provider': 'azure-devops', 'name': 'legacy-checkout', 'scope': 'project', 'secret': 'fixture-only-legacy-pat'})
        fallback = self.flow(project, {'repositoryConnection': 'legacy-checkout'},
                             {'mode': 'draft-pr', 'repositoryGrantId': write['id']}, model,
                             bindings={'legacy-checkout': legacy['id']})
        Runner.calls.clear()
        started = self.request(self.admin, 201, project + '/runs', 'POST', {'flowId': fallback['id']})
        self.wait_for(project, started['id'], 'succeeded')
        self.assertNotIn('repositoryCheckout', Runner.calls[0])
        self.assertEqual('legacy-checkout', Runner.calls[0]['node']['config']['sourceConnection'])
        self.assertIn('fixture-only-legacy-pat', [item['secret'] for item in Runner.calls[0]['connections']])
        self.assertEqual('repository-pull-request', Runner.calls[-1]['repositoryDelivery']['connection']['name'])

    def test_azure_short_provider_url_is_only_valid_for_the_registered_default_repository(self):
        project = self.project()
        model = self.model(project)
        connection = self.connect(project, 'azure-devops', 'project')

        def published_flow(name, repository):
            grant = self.request(self.admin, 201, project + '/integrations/resources', 'POST', {
                'name': name, 'provider': 'azure-devops', 'kind': 'repository', 'connectionId': connection['id'],
                'config': {'organization': 'fixture', 'project': name, 'repository': repository,
                           'purposes': ['checkout', 'pull-request']}})
            return self.flow(project, {'repositoryGrantId': grant['id']}, {'mode': 'draft-pr'}, model)

        def start(flow, expected):
            Runner.calls.clear()
            started = self.request(self.admin, 201, project + '/runs', 'POST', {'flowId': flow['id']})
            return self.wait_for(project, started['id'], expected)

        default = published_flow('TestGit', 'TestGit')
        other = published_flow('OtherProject', 'TestGit')
        short = 'https://dev.azure.com/fixture/_git/TestGit'
        canonical = 'https://dev.azure.com/fixture/TestGit/_git/TestGit'
        endpoint = '/fixture/TestGit/_apis/git/repositories/TestGit'
        metadata = {'name': 'TestGit', 'project': {'name': 'TestGit'}, 'remoteUrl': short}
        responses = {endpoint: metadata, '/fixture/OtherProject/_apis/git/repositories/TestGit': {
            **metadata, 'project': {'name': 'OtherProject'}}}
        with patch.object(Cloud, 'azure_repository_metadata', responses):
            start(default, 'succeeded')
            self.assertEqual({canonical}, {call['source']['location'] for call in Runner.calls})
            self.assertEqual(canonical, Runner.calls[0]['repositoryCheckout']['location'])
            self.assertEqual(canonical, Runner.calls[-1]['repositoryDelivery']['location'])
            cases = [
                ('default name required', other, metadata),
                ('organization', default, {**metadata, 'remoteUrl': 'https://dev.azure.com/other/_git/TestGit'}),
                ('project metadata', default, {**metadata, 'project': {'name': 'OtherProject'}}),
                ('repository metadata', default, {**metadata, 'name': 'OtherRepo'}),
                ('repository URL', default, {**metadata, 'remoteUrl': 'https://dev.azure.com/fixture/_git/OtherRepo'}),
            ]
            for label, flow, observed in cases:
                with self.subTest(case=label):
                    responses[endpoint] = observed
                    run = start(flow, 'failed')
                    self.assertEqual('git_access_denied', run['steps']['coder']['output']['errorCode'])
                    self.assertEqual([], Runner.calls)

    def test_github_reserved_dot_github_repository_can_checkout_and_publish(self):
        project = self.project()
        connection = self.connect(project, 'github', 'project')
        model = self.model(project)
        body = {'name': 'GitHub account metadata', 'provider': 'github', 'kind': 'repository',
                'connectionId': connection['id'], 'config': {'purposes': ['checkout', 'pull-request']}}
        for invalid in ('fixture/.', 'fixture/..', '_fixture/.github', ('a' * 40) + '/.github', 'Korg/.github'):
            with self.subTest(repository=invalid):
                self.request(self.admin, 400, project + '/integrations/resources', 'POST',
                             {**body, 'config': {**body['config'], 'repository': invalid}})

        grant = self.request(self.admin, 201, project + '/integrations/resources', 'POST',
                             {**body, 'config': {**body['config'], 'repository': 'Fixture/.github'}})
        canonical = 'https://github.com/fixture/.github.git'
        self.assertEqual(canonical, grant['source']['location'])
        flow = self.flow(project, {'repositoryGrantId': grant['id']}, {'mode': 'draft-pr'}, model)
        Runner.calls.clear()
        started = self.request(self.admin, 201, project + '/runs', 'POST', {'flowId': flow['id']})
        self.wait_for(project, started['id'], 'succeeded')
        self.assertEqual(canonical, Runner.calls[0]['repositoryCheckout']['location'])
        self.assertEqual(canonical, Runner.calls[-1]['repositoryDelivery']['location'])
        self.assertIn(('api.github.com', '/repos/fixture/.github', 'Bearer ghu_fixture-access-github-rotated'), Cloud.calls)


if __name__ == '__main__':
    unittest.main()
