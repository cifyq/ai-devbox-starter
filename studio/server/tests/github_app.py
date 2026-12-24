#!/usr/bin/env python3
"""Exercise GitHub App browser setup with disposable Studio, PostgreSQL, and GitHub fixtures."""
import base64
import concurrent.futures
import datetime
import itertools
import json
import pathlib
import ssl
import subprocess
import tempfile
import threading
import unittest
import uuid
from http.server import ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlparse

import control_plane as studio
import github_source as source_fixture


REVISION = source_fixture.REVISION
CONTENTS_READ = {'contents': 'read', 'metadata': 'read'}


class FixtureGitHub(source_fixture.GitHub):
    calls = []
    registrations = {}
    installers = {}
    installations = {}
    issued = {}
    ids = itertools.count(1000)

    def body(self):
        if self.headers.get('Transfer-Encoding', '').lower() == 'chunked':
            raw = bytearray()
            while size := int(self.rfile.readline().split(b';', 1)[0], 16):
                raw.extend(self.rfile.read(size))
                self.rfile.readline()
            self.rfile.readline()
            return json.loads(raw) if raw else None
        length = int(self.headers.get('Content-Length', '0'))
        return json.loads(self.rfile.read(length)) if length else None

    def record(self, data=None):
        self.calls.append({'method': self.command, 'path': self.path, 'authorization': self.headers.get('Authorization'), 'data': data})

    def app_id(self):
        token = self.headers.get('Authorization', '').removeprefix('Bearer ')
        parts = token.split('.')
        if len(parts) == 3:
            try:
                header, claims = (json.loads(base64.urlsafe_b64decode(part + '=' * (-len(part) % 4))) for part in parts[:2])
                now = datetime.datetime.now(datetime.timezone.utc).timestamp()
                if header.get('alg') == 'RS256' and claims['iat'] < now < claims['exp'] and claims['exp'] < now + 600:
                    return int(claims['iss'])
            except (ValueError, KeyError):
                return None
        return None

    def do_POST(self):
        data = self.body()
        self.record(data)
        _, *route = self.path.split('/')
        if len(route) == 3 and route[0] == 'app-manifests' and route[2] == 'conversions':
            registration = self.registrations.pop(route[1], None)
            if registration is None or self.headers.get('Authorization'):
                self.reply(404, {})
                return
            self.pause(registration)
            response = registration['response']
            self.installers[response['slug']] = response['id']
            self.reply(201, response)
            return

        app_id = self.app_id()
        installation = self.installations.get(app_id)
        if not installation or route != ['app', 'installations', str(installation['id']), 'access_tokens']:
            self.reply(404, {})
            return
        if data != {'repositories': [installation['repository']], 'permissions': {'contents': 'read'}}:
            self.reply(422, {})
            return
        repository = f"{installation['owner']}/{installation['repository']}"
        token = f'ghs_{app_id}_{next(self.ids)}_' + 'x' * installation.get('token_length', 24)
        self.issued[token] = repository
        expiration = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1)
        self.reply(201, {
            'token': token, 'expires_at': expiration.isoformat(),
            'permissions': installation.get('token_permissions', CONTENTS_READ),
            'repositories': [{'full_name': repo} for repo in installation.get('allowed_repositories', [repository])],
        })

    def do_GET(self):
        self.record()
        _, _, owner, repo, *route = unquote(self.path).split('/')
        if route == ['installation']:
            app_id = self.app_id()
            installation = self.installations.get(app_id)
            if installation is None or (owner, repo) != (installation['owner'], installation['repository']):
                self.reply(404, {})
                return
            self.pause(installation)
            self.reply(200, {
                'id': installation['id'], 'app_id': app_id,
                'account': {'login': installation.get('response_owner', owner)},
                'repository_selection': installation.get('repository_selection', 'selected'),
                'permissions': installation.get('permissions', CONTENTS_READ),
            })
            return

        token = self.headers.get('Authorization', '').removeprefix('Bearer ')
        if self.issued.get(token) != f'{owner}/{repo}':
            self.reply(404, {})
        elif not route:
            self.reply(200, {'full_name': f'{owner}/{repo}', 'default_branch': 'main'})
        elif route[:2] == ['git', 'ref']:
            self.reference('/'.join(route[2:]))
        elif route[0] == 'commits':
            self.commit('/'.join(route[1:]), token)
        else:
            self.reply(404, {})

    @staticmethod
    def pause(item):
        if 'pause' in item:
            entered, release = item['pause']
            entered.set()
            release.wait(5)


class Proxy(source_fixture.Proxy):
    def do_CONNECT(self):
        if self.path != 'api.github.com:443':
            self.send_error(403)
            return
        self.send_response(200)
        self.end_headers()
        with self.server.tls.wrap_socket(self.connection, server_side=True) as connection:
            FixtureGitHub(connection, self.client_address, self.server)


class GitHubAppFixture(unittest.TestCase):
    request = studio.ControlPlane.request
    stop = staticmethod(studio.ControlPlane.stop)
    publish = studio.ControlPlane.publish
    wait_for = studio.ControlPlane.wait_for
    member_as_owner = studio.ControlPlane.member_as_owner

    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        root = pathlib.Path(folder.name)
        cert, key = root / 'fixture.crt', root / 'fixture.key'
        subprocess.run([
            'openssl', 'req', '-new', '-x509', '-nodes', '-days', '1', '-newkey', 'rsa:2048',
            '-subj', '/CN=api.github.com', '-addext', 'subjectAltName=DNS:api.github.com',
            '-keyout', str(key), '-out', str(cert),
        ], check=True, capture_output=True)
        cls.pem = subprocess.run(['openssl', 'genpkey', '-algorithm', 'RSA', '-pkeyopt', 'rsa_keygen_bits:2048'],
                                 check=True, capture_output=True, text=True).stdout
        proxy = ThreadingHTTPServer(('127.0.0.1', 0), Proxy)
        proxy.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        proxy.tls.load_cert_chain(cert, key)
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        cls.addClassCleanup(proxy.server_close)
        cls.addClassCleanup(proxy.shutdown)
        proxy_url = f'http://127.0.0.1:{proxy.server_port}'
        with patch.dict('os.environ', {
            'HTTPS_PROXY': proxy_url, 'https_proxy': proxy_url, 'SSL_CERT_FILE': str(cert),
            'NO_PROXY': '127.0.0.1,localhost', 'no_proxy': '127.0.0.1,localhost',
            'STUDIO_GIT_HOSTS': 'github.com,dev.azure.com',
        }):
            studio.ControlPlane.setUpClass.__func__(cls)

        password = 'studio-fixture-password-long'
        status, _ = cls.admin.call('/api/auth/accept', 'POST', {'token': cls.invite, 'password': password})
        if status != 200:
            raise RuntimeError('Could not create Studio test administrator.')
        status, invite = cls.admin.call('/api/users/invite', 'POST', {'username': 'member'})
        if status != 201:
            raise RuntimeError('Could not invite Studio test member.')
        status, _ = cls.member.call('/api/auth/accept', 'POST', {'token': invite['token'], 'password': password})
        if status != 200:
            raise RuntimeError('Could not create Studio test member.')

    def project_for(self, repository='private', ref=None, owner='org'):
        source = {'kind': 'git', 'location': f'https://github.com/{owner}/{repository}.git', 'ref': ref}
        result = self.request(self.admin, 201, '/api/projects', 'POST', {'name': 'Fixture GitHub App project', 'source': source})
        return '/api/projects/' + result['id'], result['source']

    def add_member(self, project):
        return self.request(self.admin, 200, project + '/members', 'POST', {'username': 'member', 'role': 'member'})['id']

    def start(self, project, source, owner_type='organization', client=None):
        return self.request(client or self.admin, 200, project + '/github-source/app/start', 'POST',
                            {'source': source, 'ownerType': owner_type})

    @staticmethod
    def state(started):
        return parse_qs(urlparse(started['action']).query)['state'][0]

    def code(self, owner='org', owner_type='Organization', **overrides):
        code = uuid.uuid4().hex
        app_id = next(FixtureGitHub.ids)
        FixtureGitHub.registrations[code] = {'response': {
            'id': app_id, 'slug': f'studio-fixture-{app_id}', 'pem': self.pem,
            'owner': {'login': owner, 'type': owner_type}, 'events': [], 'permissions': CONTENTS_READ,
            'client_id': 'fixture-client-id', 'client_secret': 'fixture-client-secret', 'webhook_secret': 'fixture-webhook-secret',
            **overrides,
        }}
        return code

    def register(self, project, source, owner_type='organization', client=None):
        started = self.start(project, source, owner_type, client)
        owner = urlparse(source['location']).path.split('/')[1]
        code = self.code(owner, 'User' if owner_type == 'personal' else 'Organization')
        converted = self.request(client or self.admin, 200, project + '/github-source/app/convert', 'POST',
                                 {'state': self.state(started), 'code': code})
        self.assertEqual({'installUrl', 'canReset'}, set(converted))
        return converted['installUrl']

    def install(self, install_url, repository='private', owner='org', installation_id=None, **overrides):
        app_id = FixtureGitHub.installers[urlparse(install_url).path.split('/')[2]]
        installation_id = installation_id or next(FixtureGitHub.ids)
        FixtureGitHub.installations[app_id] = {'owner': owner, 'repository': repository, 'id': installation_id, **overrides}
        return installation_id

    def finish(self, project, source, client=None, expected=200):
        return self.request(client or self.admin, expected, project + '/github-source/app/finish', 'POST', {'source': source})


class GitHubAppSetup(GitHubAppFixture):
    def test_private_manifest_install_and_persist_exact_repository_and_ref(self):
        project, source = self.project_for(owner='Octocat', ref='feature/new')
        self.add_member(project)
        app = project + '/github-source/app'
        self.request(self.anonymous, 401, app)
        self.request(self.admin, 403, app + '/start', 'POST', {'source': source, 'ownerType': 'personal'},
                     headers={'Origin': 'https://github.com', 'Sec-Fetch-Site': 'cross-site'})
        self.request(self.admin, 400, app + '/start', 'POST', {'source': source, 'ownerType': 'personal'},
                     headers={'Host': 'example.com'})
        started = self.start(project, source, 'personal')
        self.assertEqual('https://github.com/settings/apps/new', started['action'].split('?')[0])
        manifest = started['manifest']
        self.assertEqual({'contents': 'read'}, manifest['default_permissions'])
        self.assertEqual([], manifest['default_events'])
        self.assertIs(manifest['public'], False)
        self.assertIs(manifest['request_oauth_on_install'], False)
        self.assertIs(manifest['hook_attributes']['active'], False)
        self.assertEqual('example.com', urlparse(manifest['hook_attributes']['url']).hostname)
        self.assertEqual('https://github.com/octocat/private', manifest['url'])
        self.assertEqual(self.url + '/github-app/return/' + project.split('/')[-1], manifest['redirect_url'])
        self.assertEqual(self.url + '/github-app/installed/' + project.split('/')[-1], manifest['setup_url'])
        converted = self.request(self.admin, 200, app + '/convert', 'POST', {
            'state': self.state(started), 'code': self.code('Octocat', 'User'),
        })
        url = converted['installUrl']
        self.assertEqual({'installUrl': url, 'canReset': True}, self.request(self.admin, 200, app))
        self.assertEqual(converted, self.start(project, source, 'personal'))
        self.assertEqual({'installUrl': None}, self.request(self.member, 200, app))
        self.finish(project, source, self.member, expected=400)
        self.finish(project, source, expected=400)
        installation_id = self.install(url, owner='octocat', repository_selection='all')
        before = len(FixtureGitHub.calls)
        proof = self.request(self.admin, 200, app + '/finish', 'POST', {'source': source, 'installation_id': 9, 'installationId': 9})
        self.assertEqual({'revision': REVISION, 'repository': 'octocat/private'}, {k: v for k, v in proof.items() if k != 'connectionId'})
        calls = FixtureGitHub.calls[before:]
        self.assertEqual('/repos/octocat/private/installation', calls[0]['path'])
        self.assertEqual(f'/app/installations/{installation_id}/access_tokens', calls[1]['path'])
        self.assertEqual({'repositories': ['private'], 'permissions': {'contents': 'read'}}, calls[1]['data'])
        self.assertIn('/repos/octocat/private/git/ref/heads%2Ffeature%2Fnew', [call['path'] for call in calls])
        connection = self.request(self.admin, 200, project + '/connections')[0]
        self.assertEqual((proof['connectionId'], 'personal', 'github_app', None),
                         (connection['id'], connection['scope'], connection['authMode'], connection['endpoint']))
        self.assertNotIn('secret', connection)
        self.assertEqual([], self.request(self.member, 200, project + '/connections'))
        self.assertEqual({'installUrl': url}, self.request(self.admin, 200, app))
        self.assertEqual(proof['connectionId'], self.finish(project, source)['connectionId'])
        self.assertEqual(proof['connectionId'], self.request(self.admin, 200, project + '/github-source')['connectionId'])
        self.request(self.admin, 409, app + '/reset', 'POST', {'source': source, 'installUrl': url})
        self.request(self.admin, 204, project + '/connections/' + proof['connectionId'], 'DELETE')
        self.assertEqual({'installUrl': None}, self.request(self.admin, 200, app))
        self.assertIsNone(self.request(self.admin, 200, project + '/github-source')['connectionId'])
        self.finish(project, source, expected=400)

    def test_state_bound_to_actor_project_and_exact_source_and_redeemed_once(self):
        project, source = self.project_for()
        other, _ = self.project_for()
        self.add_member(project)
        app = project + '/github-source/app'
        superseded = self.state(self.start(project, source))
        latest = self.start(project, source)
        state = self.state(latest)
        self.assertEqual('https://github.com/organizations/org/settings/apps/new', latest['action'].split('?')[0])
        self.assertNotEqual(superseded, state)
        self.assertEqual(43, len(state))
        code = self.code()
        before = len(FixtureGitHub.calls)
        for client, path, rejected in ((self.admin, app, superseded), (self.member, app, state),
                                       (self.admin, other + '/github-source/app', state)):
            self.request(client, 409, path + '/convert', 'POST', {'state': rejected, 'code': code})
        new_source = self.request(self.admin, 200, project + '/source', 'PUT', {**source, 'ref': 'feature/new'})['source']
        self.request(self.admin, 409, app + '/convert', 'POST', {'state': state, 'code': code})
        self.request(self.admin, 409, app + '/start', 'POST', {'source': source, 'ownerType': 'organization'})
        self.assertEqual(before, len(FixtureGitHub.calls))
        state = self.state(self.start(project, new_source))
        accepted = self.request(self.admin, 200, app + '/convert', 'POST', {'state': state, 'code': code})
        self.assertEqual(accepted, self.request(self.admin, 200, app))
        self.request(self.admin, 409, app + '/convert', 'POST', {'state': state, 'code': self.code()})
        self.assertEqual([f'/app-manifests/{code}/conversions'], [call['path'] for call in FixtureGitHub.calls[before:]])

    def test_conversion_lease_excludes_duplicates_and_removed_member_cannot_finish(self):
        project, source = self.project_for()
        member_id = self.add_member(project)
        state = self.state(self.start(project, source, client=self.member))
        app = project + '/github-source/app'
        code = self.code()
        entered, release = threading.Event(), threading.Event()
        FixtureGitHub.registrations[code]['pause'] = (entered, release)
        arguments = {'state': state, 'code': code}
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.member.call, app + '/convert', 'POST', arguments)
            try:
                self.assertTrue(entered.wait(4))
                self.request(self.member, 409, app + '/convert', 'POST', arguments)
                self.request(self.member, 409, app + '/start', 'POST', {'source': source, 'ownerType': 'organization'})
                self.request(self.admin, 204, project + '/members/' + member_id, 'DELETE')
                self.add_member(project)
            finally:
                release.set()
            status, body = pending.result(timeout=6)
        self.assertEqual(409, status, body)
        self.assertEqual({'installUrl': None}, self.request(self.member, 200, app))
        url = self.register(project, source, client=self.member)
        self.install(url)
        self.finish(project, source, self.member)
        self.request(self.admin, 204, project + '/members/' + member_id, 'DELETE')
        self.add_member(project)
        self.assertEqual({'installUrl': None}, self.request(self.member, 200, app))
        self.assertEqual([], self.request(self.member, 200, project + '/connections'))

    def test_rejects_wrong_account_and_permissions_and_resets_only_expected_pending_app(self):
        project, source = self.project_for()
        app = project + '/github-source/app'
        for expected, code in ((400, self.code('other-owner')), (400, self.code(owner_type='User')),
                               (502, self.code(permissions={'contents': 'write'})), (502, self.code(pem='invalid'))):
            state = self.state(self.start(project, source))
            error = self.request(self.admin, expected, app + '/convert', 'POST', {'state': state, 'code': code})
            self.assertNotIn(code, json.dumps(error))
            self.assertNotIn('fixture-client-secret', json.dumps(error))
            self.assertEqual({'installUrl': None}, self.request(self.admin, 200, app))

        previous = self.register(project, source)
        self.request(self.admin, 204, app + '/reset', 'POST', {'source': source, 'installUrl': previous})
        self.assertEqual({'installUrl': None}, self.request(self.admin, 200, app))
        url = self.register(project, source)
        self.assertNotEqual(previous, url)
        self.request(self.admin, 409, app + '/reset', 'POST', {'source': source, 'installUrl': previous})
        self.install(url, response_owner='other-owner')
        self.finish(project, source, expected=400)
        self.install(url, permissions={'contents': 'read', 'issues': 'write'})
        self.finish(project, source, expected=400)
        self.install(url, allowed_repositories=['org/private', 'org/other'])
        self.finish(project, source, expected=502)
        self.install(url, token_permissions={'contents': 'write'})
        self.finish(project, source, expected=502)
        self.assertEqual([], self.request(self.admin, 200, project + '/connections'))
        self.assertIsNone(self.request(self.admin, 200, project + '/github-source')['connectionId'])

    def test_finish_revalidates_source_after_github_and_keeps_app_for_same_repo(self):
        project, source = self.project_for()
        url = self.register(project, source)
        entered, release = threading.Event(), threading.Event()
        self.install(url, pause=(entered, release))
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.admin.call, project + '/github-source/app/finish', 'POST', {'source': source})
            try:
                self.assertTrue(entered.wait(4))
                new_source = self.request(self.admin, 200, project + '/source', 'PUT', {**source, 'ref': 'feature/new'})['source']
            finally:
                release.set()
            status, body = pending.result(timeout=6)
        self.assertEqual(409, status, body)
        self.assertEqual([], self.request(self.admin, 200, project + '/connections'))
        self.assertEqual({'installUrl': url, 'canReset': True}, self.start(project, new_source))
        self.assertEqual(REVISION, self.finish(project, new_source)['revision'])

    def test_disconnect_during_finish_retires_credentials_without_restoring_grant(self):
        project, source = self.project_for()
        url = self.register(project, source)
        self.install(url)
        connection_id = self.finish(project, source)['connectionId']
        entered, release = threading.Event(), threading.Event()
        self.install(url, pause=(entered, release))
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.admin.call, project + '/github-source/app/finish', 'POST', {'source': source})
            try:
                self.assertTrue(entered.wait(4))
                self.request(self.admin, 204, project + '/connections/' + connection_id, 'DELETE')
            finally:
                release.set()
            status, body = pending.result(timeout=6)
        self.assertEqual(409, status, body)
        self.assertEqual({'installUrl': None}, self.request(self.admin, 200, project + '/github-source/app'))
        self.assertEqual([], self.request(self.admin, 200, project + '/connections'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
