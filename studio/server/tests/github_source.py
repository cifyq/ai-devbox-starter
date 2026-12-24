#!/usr/bin/env python3
"""Test GitHub source setup with disposable Studio, PostgreSQL, and GitHub fixtures."""
import concurrent.futures
import contextlib
import json
import pathlib
import ssl
import subprocess
import tempfile
import threading
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import unquote

import control_plane as studio


REVISION = '0123456789abcdef0123456789abcdef01234567'
TAG_REVISION = '7a' * 20
TAG_OBJECT = 'b1' * 20
LITERAL_REFS = {
    'heads/feature/new': ('commit', REVISION),
    'heads/ab01ded': ('commit', REVISION),
    'tags/deadbee': ('commit', REVISION),
    'heads/release/v1': ('commit', REVISION),
    'tags/release/v1': ('tag', TAG_OBJECT),
    'pull/21/head': ('commit', REVISION),
    'remotes/staging/HEAD': ('commit', REVISION),
}
READ_TOKEN = 'fixture-repository-read'
WAIT_TOKEN = 'fixture-with-delayed-response'


class GitHub(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        _, _, owner, repo, *route = unquote(self.path).split('/')
        token = self.headers.get('Authorization')
        with Proxy.call_lock:
            Proxy.calls.append((self.path, token))
        if self.headers.get('Host') != 'api.github.com' or self.headers.get('X-GitHub-Api-Version') != '2026-03-10':
            self.reply(400, {})
        elif repo == 'moved':
            self.reply(301, {}, {'Location': 'https://api.github.com/repos/org/other'})
        elif repo == 'limited':
            self.reply(403, {}, {'X-RateLimit-Remaining': '0'})
        elif repo == 'offline':
            self.reply(503, {})
        elif token == 'Bearer expired-fixture':
            self.reply(401, {})
        elif repo != 'public' and token not in (f'Bearer {READ_TOKEN}', f'Bearer {WAIT_TOKEN}'):
            self.reply(404, {})
        elif not route:
            self.reply(200, {'full_name': f'{owner}/{repo}', 'default_branch': 'main'})
        elif repo == 'empty':
            self.reply(409, {'message': 'Git Repository is empty.'})
        elif repo == 'metadata-only':
            self.reply(403, {})
        elif route[:2] == ['git', 'ref']:
            self.reference('/'.join(route[2:]))
        elif route[0] == 'commits':
            self.commit('/'.join(route[1:]), token)
        else:
            self.reply(404, {})

    def reference(self, reference):
        selected = LITERAL_REFS.get(reference)
        if selected is None:
            self.reply(404, {})
            return
        kind, sha = selected
        self.reply(200, {'ref': f'refs/{reference}', 'object': {'sha': sha, 'type': kind}})

    def commit(self, reference, token):
        if self.headers.get('Accept') != 'application/vnd.github.sha':
            self.reply(400, {})
        elif reference == 'refs/tags/release/v1':
            self.reply(200, TAG_REVISION)
        elif reference in ('heads/main', REVISION[:7]) or reference.lower() == REVISION:
            # GitHub's commit endpoint accepts an abbreviated SHA even when no
            # literal Git ref has that name. The Studio check must reject it.
            if token == f'Bearer {WAIT_TOKEN}':
                Proxy.entered.set()
                Proxy.release.wait(5)
            self.reply(200, REVISION)
        else:
            self.reply(404, {})

    def reply(self, status, body, headers=None):
        raw = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'text/plain' if isinstance(body, str) else 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(raw)


class Proxy(BaseHTTPRequestHandler):
    calls = []
    call_lock = threading.Lock()
    entered, release = threading.Event(), threading.Event()

    def log_message(self, *_args):
        pass

    def do_CONNECT(self):
        if self.path != 'api.github.com:443':
            self.send_error(403)
            return
        self.send_response(200)
        self.end_headers()
        with self.server.tls.wrap_socket(self.connection, server_side=True) as connection:
            GitHub(connection, self.client_address, self.server)


class GitHubSource(unittest.TestCase):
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

    def project_for(self, repository='private', ref=None):
        source = {'kind': 'git', 'location': f'https://github.com/org/{repository}.git', 'ref': ref}
        project = self.request(self.admin, 201, '/api/projects', 'POST', {'name': 'GitHub project', 'source': source})
        return '/api/projects/' + project['id'], project['source']

    def connection(self, project, token=READ_TOKEN, provider='github', name='Repository read'):
        return self.request(self.admin, 201, project + '/connections', 'POST', {
            'name': name, 'provider': provider, 'scope': 'personal', 'secret': token,
        })['id']

    def check(self, project, source, connection=None, *, status=200, save=False, client=None):
        return self.request(client or self.admin, status, project + ('/github-source' if save else '/github-source/check'),
                            'PUT' if save else 'POST', {'source': source, 'connectionId': connection})

    def test_verify_save_and_pin_choice_on_existing_published_flow(self):
        project, source = self.project_for()
        github_source = project + '/github-source'
        endpoint = project + '/runs'
        first = self.connection(project)
        second = self.connection(project, name='Replacement key')
        definition = studio.graph([studio.node('trigger'), studio.node('test', config={
            'recipe': 'weatherforecast', 'sourceConnection': '',
        })],
                                  studio.edge('trigger', 'test'))
        flow, _ = self.publish(project, definition)
        self.request(self.admin, 200, project + '/members', 'POST', {'username': 'member', 'role': 'member'})
        self.request(self.anonymous, 401, github_source)
        self.assertEqual({'source': source, 'connectionId': None}, self.request(self.admin, 200, github_source))
        self.assertIn('GitHub bağlantısı seçin', self.check(project, source, status=400)['error'])
        self.assertIn('bağlantısı kullanılamıyor', self.check(project, source, first, status=400, client=self.member)['error'])
        wrong_provider = self.connection(project, provider='claude', name='Model connection')
        self.assertIn('bağlantısı kullanılamıyor', self.check(project, source, wrong_provider, status=400)['error'])
        proof = {'repository': 'org/private', 'revision': REVISION}
        self.assertEqual(proof, self.check(project, source, first))
        self.assertIsNone(self.request(self.admin, 200, github_source)['connectionId'])
        self.assertEqual(proof, self.check(project, source, first, save=True))
        self.assertEqual(first, self.request(self.admin, 200, github_source)['connectionId'])
        self.assertIsNone(self.request(self.member, 200, github_source)['connectionId'])

        def dispatch(client):
            with self.member_as_owner(project) if client is self.member else contextlib.nullcontext():
                run = self.request(client, 201, endpoint, 'POST', {'flowId': flow['id'], 'expectedVersion': 1})
            self.wait_for(project, run['id'], 'succeeded', client=client)
            return run

        def payload(run):
            self.assertEqual(1, run['version'])
            self.assertNotIn('githubSourceConnectionId', run)
            self.assertNotIn(READ_TOKEN, json.dumps(run))
            self.assertEqual({}, run['connectionIds'])
            return next(call for call in studio.Runner.calls if call['runId'] == run['id'])

        first_run = dispatch(self.admin)
        self.assertIsNone(payload(dispatch(self.member))['githubSource'])
        request = payload(first_run)
        self.assertNotIn('sourceConnection', request['node']['config'])
        self.assertEqual([], request['connections'])
        self.assertEqual(first, request['githubSource']['connection']['id'])
        self.check(project, source, second, save=True)
        self.assertEqual(second, payload(dispatch(self.admin))['githubSource']['connection']['id'])
        restarted = self.request(self.admin, 201, endpoint + '/' + first_run['id'] + '/restart', 'POST',
                                 {'requestId': str(uuid.uuid4())})
        self.wait_for(project, restarted['id'], 'succeeded')
        self.assertEqual(first, payload(restarted)['githubSource']['connection']['id'])
        self.request(self.admin, 204, project + '/connections/' + second, 'DELETE')
        self.assertIsNone(self.request(self.admin, 200, github_source)['connectionId'])

    def test_checks_refs_access_provider_failures_and_redirects(self):
        cases = [
            ('private', 'wrong', READ_TOKEN, 400, 'bulunamadı'),
            ('private', None, 'expired-fixture', 400, 'süresi dolmuş'),
            ('private', None, 'cannot-see-private', 400, 'göstermedi'),
            ('empty', None, READ_TOKEN, 400, 'boş'),
            ('metadata-only', None, READ_TOKEN, 400, 'Contents'),
            ('limited', None, READ_TOKEN, 429, 'istek sınırına'),
            ('offline', None, READ_TOKEN, 502, 'yanıt vermedi'),
            ('moved', None, READ_TOKEN, 400, 'yönlendirdi'),
        ]
        for repo, ref, token, status, detail in cases:
            with self.subTest(repo=repo, ref=ref, status=status):
                project, source = self.project_for(repo, ref)
                key = self.connection(project, token)
                before = len(Proxy.calls)
                failure = self.check(project, source, key, status=status)['error']
                self.assertIn(detail, failure)
                self.assertNotIn(token, failure)
                if repo == 'moved':
                    self.assertEqual([('/repos/org/moved', f'Bearer {token}')], Proxy.calls[before:])

        project, source = self.project_for('public', 'feature/new')
        key = self.connection(project)
        self.check(project, source, key, save=True)
        self.assertEqual(key, self.request(self.admin, 200, project + '/github-source')['connectionId'])
        self.assertEqual({'repository': 'org/public', 'revision': REVISION}, self.check(project, source, save=True))
        self.assertIsNone(self.request(self.admin, 200, project + '/github-source')['connectionId'])
        self.assertIn(('/repos/org/public/git/ref/heads%2Ffeature%2Fnew', None), Proxy.calls)

    def test_requires_an_exact_git_ref_or_full_sha(self):
        cases = [
            (None, REVISION), ('HEAD', REVISION), ('feature/new', REVISION),
            ('heads/feature/new', REVISION), ('refs/heads/feature/new', REVISION),
            ('ab01ded', REVISION), ('deadbee', REVISION),
            ('release/v1', TAG_REVISION), ('tags/release/v1', TAG_REVISION),
            ('heads/release/v1', REVISION), ('refs/tags/release/v1', TAG_REVISION),
            ('pull/21/head', REVISION), ('refs/pull/21/head', REVISION),
            ('staging', REVISION), (REVISION, REVISION), (REVISION.upper(), REVISION),
        ]
        for ref, revision in cases:
            with self.subTest(ref=ref):
                project, source = self.project_for('public', ref)
                self.assertEqual({'repository': 'org/public', 'revision': revision}, self.check(project, source))
        project, source = self.project_for('public', REVISION[:7])
        before = len(Proxy.calls)
        failure = self.check(project, source, status=400)['error']
        self.assertIn('tam SHA', failure)
        self.assertNotIn((f'/repos/org/public/commits/{REVISION[:7]}', None), Proxy.calls[before:])

    def test_save_rejects_stale_source_after_network_check(self):
        project, source = self.project_for()
        key = self.connection(project, WAIT_TOKEN)
        Proxy.entered.clear()
        Proxy.release.clear()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.admin.call, project + '/github-source', 'PUT', {'source': source, 'connectionId': key})
            try:
                self.assertTrue(Proxy.entered.wait(4))
                updated = self.request(self.admin, 200, project + '/source', 'PUT', {**source, 'ref': 'feature/new'})
            finally:
                Proxy.release.set()
            status, result = future.result(timeout=6)
        self.assertEqual(409, status, result)
        self.assertEqual({'source': updated['source'], 'connectionId': None}, self.request(self.admin, 200, project + '/github-source'))
        before = len(Proxy.calls)
        self.check(project, source, key, status=409)
        self.assertEqual(before, len(Proxy.calls))


if __name__ == '__main__':
    unittest.main(verbosity=2)
