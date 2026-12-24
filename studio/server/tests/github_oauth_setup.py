#!/usr/bin/env python3
"""Verify manifest registration, its session fence, and renewable repository grants."""
from concurrent.futures import ThreadPoolExecutor
import pathlib
import threading
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import control_plane as studio
import core_integrity
import integration_oauth as oauth
import repository_oauth as repository


PERMISSIONS = {'contents': 'write', 'pull_requests': 'write', 'metadata': 'read', 'repository_hooks': 'write'}
INSTALL_URL = 'https://github.com/apps/studio-integration/installations/new'
APP_PATH = '/api/integrations/oauth/apps/github'


class Cloud(repository.Cloud):
    origin = None
    conversions = []
    pause = None

    def do_POST(self):
        path = self.path.split('/')
        if self.headers['Host'] != 'api.github.com' or len(path) != 4 or path[1] != 'app-manifests' or path[3] != 'conversions':
            return super().do_POST()
        code = path[2]
        self.conversions.append(code)
        if self.pause is not None:
            entered, release = self.pause
            entered.set()
            release.wait(8)
        app = {'id': 12, 'slug': 'studio-integration', 'public': False, 'events': [], 'permissions': PERMISSIONS,
               'owner': {'login': 'Fixture', 'type': 'Organization'} if code == 'organization' else {'login': 'fixture-admin', 'type': 'User'},
               'external_url': self.origin, 'client_id': 'fixture-client-github', 'client_secret': 'fixture-secret-github',
               'pem': 'fixture-private-key', 'webhook_secret': 'fixture-webhook-secret'}
        if code == 'broader-permissions':
            app['permissions'] = {**PERMISSIONS, 'issues': 'write'}
        if code == 'wrong-homepage':
            app['external_url'] = 'https://outside.invalid/'
        if code == 'bad-slug':
            app['slug'] = '../outside'
        self.reply(201, app)


class GitHubOAuthSetup(unittest.TestCase):
    request = studio.ControlPlane.request
    stop = staticmethod(studio.ControlPlane.stop)
    project = oauth.IntegrationOAuth.project
    start_login = oauth.IntegrationOAuth.start_login
    callback = oauth.IntegrationOAuth.callback
    discover = oauth.IntegrationOAuth.discover

    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(patch.object(oauth, 'Cloud', Cloud))
        oauth.IntegrationOAuth.setUpClass.__func__(cls)
        Cloud.origin = cls.url + '/'

    def setUp(self):
        self.request(self.admin, 204, APP_PATH, 'DELETE')
        Cloud.conversions.clear()

    def setup(self, project, *, owner='personal', organization=None, client=None, status=200):
        body = {'ownerType': owner}
        if organization is not None:
            body['organization'] = organization
        return self.request(client or self.admin, status, project + '/integrations/github/setup/start', 'POST', body)

    def complete(self, project, state, code='personal', *, client=None, headers=None, status=200):
        return self.request(client or self.admin, status, project + '/integrations/github/setup/complete', 'POST',
                            {'state': state, 'code': code}, headers=headers)

    def github_provider(self, project, *, headers=None):
        providers = self.request(self.admin, 200, project + '/integrations/providers', headers=headers)
        return next(entry for entry in providers if entry['provider'] == 'github')

    @staticmethod
    def state(setup):
        return parse_qs(urlsplit(setup['action']).query)['state'][0]

    def test_fresh_manifest_uses_normal_oauth_and_exact_repository_grant(self):
        project = self.project()
        self.assertFalse(self.github_provider(project)['configured'])
        self.setup(project, client=self.member, status=403)
        self.setup(project, client=self.anonymous, status=401)
        self.setup(project, owner='organization', organization='../other', status=400)
        self.setup(project, owner='personal', organization='Fixture', status=400)
        fresh = self.setup(project, owner='organization', organization='Fixture')
        self.assertEqual('/organizations/Fixture/settings/apps/new', urlsplit(fresh['action']).path)
        manifest = fresh['manifest']
        self.assertEqual(PERMISSIONS, manifest['default_permissions'])
        self.assertEqual([], manifest['default_events'])
        self.assertFalse(manifest['hook_attributes']['active'])
        self.assertFalse(manifest['request_oauth_on_install'])
        self.assertFalse(manifest['public'])
        self.assertEqual([self.url + '/api/integrations/oauth/callback/github'], manifest['callback_urls'])
        identifier = project.rsplit('/', 1)[-1]
        self.assertEqual(f'{self.url}/github-connect/return/{identifier}', manifest['redirect_url'])
        self.assertEqual(f'{self.url}/github-connect/installed', manifest['setup_url'])
        self.assertEqual({'installUrl': INSTALL_URL}, self.complete(project, self.state(fresh), 'organization'))
        self.assertEqual(['organization'], Cloud.conversions)
        self.complete(project, self.state(fresh), 'organization', status=409)
        self.setup(project, status=409)
        self.assertEqual(['organization'], Cloud.conversions)
        self.assertEqual({'provider': 'github', 'configured': True, 'reason': None, 'installUrl': INSTALL_URL}, self.github_provider(project))
        wrong_origin = {'Host': f'localhost:{urlsplit(self.url).port}'}
        other_origin = self.github_provider(project, headers=wrong_origin)
        self.assertFalse(other_origin['configured'])
        self.assertNotIn('installUrl', other_origin)

        for scope in ('personal', 'project'):
            parsed = self.start_login(project, 'github', scope=scope)
            self.assertEqual('github.com', parsed.hostname)
            parameters = parse_qs(parsed.query)
            self.assertEqual(['offline_access'], parameters['scope'])
            self.assertEqual(['fixture-client-github'], parameters['client_id'])
            self.assertNotIn('client_secret', parameters)
            with self.callback(self.admin, 'github', parameters['state'][0]) as linked:
                self.assertEqual(302, linked.status)
                self.assertIn('oauth=linked', linked.headers['Location'])
            connection = next(item for item in self.request(self.admin, 200, project + '/connections') if item['scope'] == scope)
            self.assertEqual(('github', 'oauth'), (connection['provider'], connection['authMode']))
            grant = self.request(self.admin, 201, project + '/integrations/resources', 'POST', {
                'name': f'Fixture repository ({scope})', 'provider': 'github', 'kind': 'repository', 'connectionId': connection['id'],
                'config': {'repository': 'Fixture/Review', 'purposes': ['checkout', 'pull-request']},
            })
            self.assertEqual('https://github.com/fixture/review.git', grant['source']['location'])
            if scope == 'project':
                self.assertIsNone(grant['ownerId'])
            else:
                self.assertEqual(self.request(self.admin, 200, '/api/auth/me')['id'], grant['ownerId'])

        durable = core_integrity.CoreIntegrity.sql("""
            SELECT github_slug,position(convert_to('fixture-secret-github','UTF8') in client_secret) > 0
            FROM studio_oauth_apps WHERE provider='github';
            """)
        self.assertEqual('studio-integration|f', durable)
        log = pathlib.Path(self.env['STUDIO_LOCAL_SOURCE_ROOT'], 'studio.log').read_text()
        for secret in ('fixture-secret-github', 'fixture-private-key', 'fixture-webhook-secret', self.state(fresh)):
            self.assertNotIn(secret, log)

        self.request(self.admin, 200, APP_PATH, 'PUT', {'clientId': 'replacement', 'clientSecret': 'replacement-secret'})
        self.assertNotIn('installUrl', self.github_provider(project))

    def test_setup_binds_to_the_initiating_project_origin_and_session_and_rejects_invalid_apps(self):
        project, other = self.project(), self.project()
        other_session = studio.Client(self.url)
        self.request(other_session, 200, '/api/auth/login', 'POST', {
            'username': 'studio-admin', 'password': 'fixture-password-characters',
        })
        first = self.state(self.setup(project))
        self.complete(other, first, status=409)
        self.complete(project, first, client=self.member, status=403)
        self.complete(project, first, client=other_session, status=409)
        self.complete(project, first, headers={'Host': f'localhost:{urlsplit(self.url).port}'}, status=409)
        self.complete(project, first, code='invalid/code', status=400)
        self.assertEqual([], Cloud.conversions)

        expired = self.state(self.setup(project))
        self.complete(project, first, status=409)
        core_integrity.CoreIntegrity.sql("UPDATE studio_github_oauth_setups SET expires_at=now()-interval '1 minute';")
        self.complete(project, expired, status=409)
        self.assertEqual([], Cloud.conversions)

        wrong_org = self.state(self.setup(project, owner='organization', organization='Different'))
        self.complete(project, wrong_org, 'organization', status=400)
        for code in ('broader-permissions', 'wrong-homepage', 'bad-slug'):
            state = self.state(self.setup(project))
            self.complete(project, state, code, status=502)
            self.complete(project, state, code, status=409)
        self.assertEqual(['organization', 'broader-permissions', 'wrong-homepage', 'bad-slug'], Cloud.conversions)
        self.assertFalse(self.github_provider(project)['configured'])

    def test_concurrent_manual_configuration_cannot_be_replaced_by_manifest_completion(self):
        project = self.project()
        state = self.state(self.setup(project))
        entered, release = threading.Event(), threading.Event()
        with patch.object(Cloud, 'pause', (entered, release)), ThreadPoolExecutor(max_workers=1) as workers:
            completion = workers.submit(self.admin.call, project + '/integrations/github/setup/complete', 'POST', {
                'code': 'personal', 'state': state,
            })
            try:
                self.assertTrue(entered.wait(4))
                self.complete(project, state, status=409)
                self.request(self.admin, 200, APP_PATH, 'PUT', {
                    'clientId': 'other-host-app', 'clientSecret': 'other-host-secret',
                    'redirectUri': 'https://configured.example/api/integrations/oauth/callback/github',
                })
            finally:
                release.set()
            self.assertEqual(409, completion.result(timeout=5)[0])
        self.assertEqual(['personal'], Cloud.conversions)
        self.setup(project, status=409)
        provider = self.github_provider(project)
        self.assertFalse(provider['configured'])
        self.assertNotIn('installUrl', provider)
        apps = self.request(self.admin, 200, '/api/integrations/oauth/apps')
        github = next(app for app in apps if app['provider'] == 'github')
        self.assertEqual('other-host-app', github['clientId'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
