#!/usr/bin/env python3
"""Verify GitHub deployment registration against a read-only local provider fixture."""
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import control_plane as studio
import integration_oauth as oauth
import repository_oauth as repository


PROPOSAL = {'contents': 'write', 'pull_requests': 'write', 'workflows': 'write'}
DISPATCH = {'actions': 'write'}
REPOSITORY = 'Fixture/Review'
TOKEN = 'Bearer ghu_fixture-access-github-rotated'


class Cloud(repository.Cloud):
    calls = []
    installations = []
    repositories = {}

    def do_GET(self):
        address = urlsplit('https://' + self.headers['Host'] + self.path)
        if address.hostname != 'api.github.com' or not address.path.startswith('/user/installations'):
            return super().do_GET()
        self.calls.append((self.path, self.headers.get('Authorization')))
        query = parse_qs(address.query)
        if self.headers.get('Authorization') != TOKEN:
            return self.reply(401, {})
        if self.headers.get('X-GitHub-Api-Version') != '2026-03-10' or query.get('per_page') != ['25']:
            return self.reply(400, {})
        page = int(query['page'][0])
        if address.path == '/user/installations':
            return self.reply(200, {'installations': self.installations[(page - 1) * 25:page * 25]})
        installation_id = int(address.path.split('/')[3])
        rows = self.repositories[installation_id]
        self.reply(200, {'repositories': rows[(page - 1) * 25:page * 25]})


class GitHubDeploymentPermissions(unittest.TestCase):
    request = studio.ControlPlane.request
    stop = staticmethod(studio.ControlPlane.stop)
    project = oauth.IntegrationOAuth.project
    start_login = oauth.IntegrationOAuth.start_login
    callback = oauth.IntegrationOAuth.callback
    connect = repository.RepositoryOAuthApi.connect

    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(patch.object(oauth, 'Cloud', Cloud))
        oauth.IntegrationOAuth.setUpClass.__func__(cls)

    def setUp(self):
        Cloud.calls.clear()
        Cloud.installations.clear()
        Cloud.repositories.clear()
        self.destination = self.project()
        self.connection = self.connect(self.destination, 'github', 'project')['id']

    def register(self, kind, expected, connection=None, *, name=None):
        config = {'repository': REPOSITORY, 'ref': 'refs/heads/main'}
        if kind == 'deployment':
            config.update(mode='compose', path='compose.yaml', runner='self-hosted', composeProject='stage')
        else:
            config['workflow'] = 'staging.yml'
        return self.request(self.admin, expected, self.destination + '/integrations/resources', 'POST', {
            'name': name or kind, 'kind': kind, 'provider': 'github', 'config': config,
            'connectionId': connection or self.connection,
        })

    @staticmethod
    def installation(permissions, *, identifier=61, account='fixture', suspended_at=None):
        return {'id': identifier, 'account': {'login': account}, 'permissions': permissions, 'suspended_at': suspended_at}

    def test_registration_checks_the_exact_installation_and_repository(self):
        # Both matching rows are on page two. Other repositories can have independent grants.
        Cloud.installations[:] = [self.installation(PROPOSAL, identifier=i + 100, account=f'other{i}') for i in range(25)]
        Cloud.installations.append(self.installation(PROPOSAL))
        Cloud.repositories[61] = [{'full_name': f'Fixture/other{i}', 'permissions': {'push': True}} for i in range(25)]
        Cloud.repositories[61].append({'full_name': REPOSITORY.lower(), 'permissions': {'push': True}})

        self.assertEqual(REPOSITORY, self.register('deployment', 201)['config']['repository'])
        self.assertEqual([
            ('/user/installations?per_page=25&page=1', TOKEN),
            ('/user/installations?per_page=25&page=2', TOKEN),
            ('/user/installations/61/repositories?per_page=25&page=1', TOKEN),
            ('/user/installations/61/repositories?per_page=25&page=2', TOKEN),
        ], [call for call in Cloud.calls if call[0].startswith('/user/installations')])
        error = self.register('pipeline', 400)['error']
        self.assertIn('Actions set to Read and write', error)
        self.assertIn('Permissions & events', error)
        self.assertIn('fine-grained personal access token', error)
        self.assertNotIn(TOKEN, error)
        self.assertEqual(['deployment'], [item['kind'] for item in self.request(
            self.admin, 200, self.destination + '/integrations/resources')])

    def test_proposal_blocks_each_missing_write_permission(self):
        Cloud.repositories[61] = [{'full_name': REPOSITORY, 'permissions': {'push': True}}]
        for missing in PROPOSAL:
            with self.subTest(missing=missing):
                Cloud.installations[:] = [self.installation({**PROPOSAL, missing: 'read'})]
                error = self.register('deployment', 400)['error']
                self.assertIn('Contents, Pull requests and Workflows set to Read and write', error)
        self.assertEqual([], self.request(self.admin, 200, self.destination + '/integrations/resources'))

    def test_dispatch_requires_action_write_access_to_visible_unsuspended_target(self):
        allowed = {**DISPATCH, 'contents': 'read'}
        Cloud.installations[:] = [self.installation(allowed, suspended_at='2026-01-01T00:00:00Z')]
        self.register('pipeline', 400)
        Cloud.installations[:] = [self.installation(allowed)]
        Cloud.repositories[61] = [{'full_name': 'Fixture/Other', 'permissions': {'push': True}}]
        self.register('pipeline', 400)
        Cloud.repositories[61].append({'full_name': REPOSITORY, 'permissions': {'push': False}})
        self.register('pipeline', 400)
        Cloud.repositories[61][-1]['permissions']['push'] = True
        self.assertEqual('pipeline', self.register('pipeline', 201)['kind'])

    def test_dispatch_requires_contents_read_or_write_for_nonpublic_repositories(self):
        target = {'full_name': REPOSITORY, 'permissions': {'push': True}}
        Cloud.repositories[61] = [target]
        Cloud.installations[:] = [self.installation(DISPATCH)]
        for visibility in ('private', 'internal', None):
            with self.subTest(visibility=visibility):
                target['visibility'] = visibility
                error = self.register('pipeline', 400, name=f'pipeline-no-contents-{visibility}')['error']
                self.assertIn('Contents read access or higher', error)
                self.assertIn('fine-grained personal access token', error)
        self.assertEqual([], self.request(self.admin, 200, self.destination + '/integrations/resources'))

        target['visibility'] = 'private'
        for level in ('read', 'write'):
            with self.subTest(contents=level):
                Cloud.installations[:] = [self.installation({**DISPATCH, 'contents': level})]
                self.assertEqual('pipeline', self.register('pipeline', 201, name=f'pipeline-{level}')['kind'])

    def test_public_dispatch_accepts_actions_write_with_public_contents_access(self):
        Cloud.repositories[61] = [{'full_name': REPOSITORY, 'visibility': 'public', 'permissions': {'push': True}}]
        Cloud.installations[:] = [self.installation({'actions': 'read'})]
        self.register('pipeline', 400)
        Cloud.installations[:] = [self.installation(DISPATCH)]
        self.assertEqual('pipeline', self.register('pipeline', 201)['kind'])

    def test_fine_grained_access_key_is_an_explicit_alternative(self):
        connection = self.request(self.admin, 201, self.destination + '/connections', 'POST', {
            'name': 'Staging key', 'scope': 'project', 'provider': 'github', 'secret': 'fixture-key',
        })['id']
        Cloud.calls.clear()
        self.assertEqual(connection, self.register('deployment', 201, connection=connection)['connectionId'])
        self.assertEqual([], Cloud.calls)


if __name__ == '__main__':
    unittest.main()
