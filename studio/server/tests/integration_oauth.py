#!/usr/bin/env python3
"""Exercise browser OAuth, isolated grants, refresh rotation and discovery via local TLS fixtures."""
import concurrent.futures
import http.cookiejar
import json
import pathlib
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

import control_plane as studio
import github_source as source_fixture


TENANT = '34a63590-820a-4652-9fef-5e5c801fcba7'
CLOUD = '70ab4de0-4611-4c10-91b1-c7798c592489'
TEAM = '46e7356a-93da-4e32-8b70-5327e00ad9bc'
PROVIDERS = ('github', 'azure-devops', 'jira', 'teams', 'slack')
HOSTS = ['github.com', 'api.github.com', 'login.microsoftonline.com', 'graph.microsoft.com',
         'app.vssps.visualstudio.com', 'dev.azure.com', 'auth.atlassian.com', 'api.atlassian.com', 'slack.com']


class Cloud(source_fixture.GitHub):
    calls = []
    lock = threading.Lock()
    refresh_faults = []
    large_graph_pages = False

    def do_POST(self):
        if self.headers.get('Transfer-Encoding', '').lower() == 'chunked':
            data = bytearray()
            while size := int(self.rfile.readline().split(b';', 1)[0], 16):
                data.extend(self.rfile.read(size))
                self.rfile.readline()
            self.rfile.readline()
            raw = bytes(data)
        else:
            raw = self.rfile.read(int(self.headers.get('Content-Length', 0)))
        if self.headers.get('Content-Type', '').startswith('application/json'):
            form = json.loads(raw)
        else:
            form = {key: values[0] for key, values in parse_qs(raw.decode()).items()}
        host = self.headers['Host']
        provider = form.get('client_id', '').removeprefix('fixture-client-')
        endpoints = {'github': ('github.com', '/login/oauth/access_token'), 'jira': ('auth.atlassian.com', '/oauth/token'),
                     'slack': ('slack.com', '/api/oauth.v2.access'),
                     'azure-devops': ('login.microsoftonline.com', f'/{TENANT}/oauth2/v2.0/token'),
                     'teams': ('login.microsoftonline.com', f'/{TENANT}/oauth2/v2.0/token')}
        with self.lock:
            self.calls.append((host, self.path, form))
        if endpoints.get(provider) != (host, self.path) or form.get('client_secret') != 'fixture-secret-' + provider:
            self.reply(400, {'error': 'unexpected_client'})
            return
        refresh = form.get('grant_type') == 'refresh_token'
        if refresh:
            if form.get('refresh_token') != 'fixture-refresh-github-first' or provider != 'github':
                self.reply(400, {'error': 'invalid_refresh_token'})
                return
            with self.lock:
                fault = self.refresh_faults.pop(0) if self.refresh_faults else None
            if fault == 'network':
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', '1000')
                self.end_headers()
                self.wfile.write(b'{')
                self.connection.shutdown(socket.SHUT_WR)
                return
            if fault == 'invalid_grant':
                self.reply(400, {'error': 'invalid_grant'})
                return
            if fault in (429, 503):
                self.reply(fault, {'error': 'temporarily_unavailable'})
                return
        elif form.get('code') != 'proof-' + provider or not form.get('redirect_uri', '').endswith('/callback/' + provider):
            self.reply(400, {'error': 'invalid_grant'})
            return
        elif provider in ('github', 'teams', 'azure-devops') and len(form.get('code_verifier', '')) != 43:
            self.reply(400, {'error': 'missing_proof'})
            return
        prefix = 'ghu_' if provider == 'github' else 'xoxe.xoxb-' if provider == 'slack' else ''
        marker = 'rotated' if refresh else 'first'
        self.reply(200, {'ok': True, 'access_token': f'{prefix}fixture-access-{provider}-{marker}',
                         'refresh_token': f'fixture-refresh-{provider}-{marker}',
                         'token_type': 'bot' if provider == 'slack' else 'Bearer',
                         'expires_in': 1 if provider == 'github' and not refresh else 3600})

    def do_GET(self):
        address = urlsplit('https://' + self.headers['Host'] + self.path)
        query = parse_qs(address.query)
        host, path = address.hostname, address.path
        token = self.headers.get('Authorization')
        with self.lock:
            self.calls.append((host, self.path, token))
        routes = {
            ('api.github.com', '/user/repos'): ('ghu_fixture-access-github-rotated', [
                {'full_name': 'fixture/review', 'default_branch': 'release'},
            ]),
            ('api.github.com', '/repos/fixture/review/actions/workflows'): ('ghu_fixture-access-github-rotated', {
                'workflows': [{'id': 987, 'name': 'Release'}],
            }),
            ('app.vssps.visualstudio.com', '/_apis/profile/profiles/me'): ('fixture-access-azure-devops-first', {'id': TENANT}),
            ('app.vssps.visualstudio.com', '/_apis/accounts'): ('fixture-access-azure-devops-first', {'value': [{'accountName': 'fixture'}]}),
            ('dev.azure.com', '/fixture/_apis/projects'): ('fixture-access-azure-devops-first', {'value': [{'id': TEAM, 'name': 'Infra'}]}),
            ('dev.azure.com', '/fixture/Infra/_apis/git/repositories'): ('fixture-access-azure-devops-first', {
                'value': [{'id': TEAM, 'name': 'Repo', 'defaultBranch': 'refs/heads/main'}],
            }),
            ('dev.azure.com', '/fixture/Infra/_apis/pipelines'): ('fixture-access-azure-devops-first', {'value': [{'id': 12, 'name': 'Delivery'}]}),
            ('api.atlassian.com', '/oauth/token/accessible-resources'): ('fixture-access-jira-first', [
                {'id': CLOUD, 'url': 'https://fixture.atlassian.net', 'name': 'Fixture'},
                {'id': TEAM, 'url': 'https://untrusted.invalid', 'name': 'Unsafe'},
            ]),
            ('api.atlassian.com', f'/ex/jira/{CLOUD}/rest/api/3/project/search'): ('fixture-access-jira-first', {
                'values': [{'key': 'OPS', 'name': 'Operations'}], 'isLast': True,
            }),
            ('api.atlassian.com', f'/ex/jira/{CLOUD}/rest/api/3/issue/OPS-7/transitions'): ('fixture-access-jira-first', {
                'transitions': [{'id': '31', 'name': 'Resolve', 'to': {'name': 'Done'}}],
            }),
            ('graph.microsoft.com', '/v1.0/me/joinedTeams'): ('fixture-access-teams-first', {
                'value': [{'id': TEAM, 'displayName': 'Ops'}],
            }),
            ('graph.microsoft.com', f'/v1.0/teams/{TEAM}/channels'): ('fixture-access-teams-first', {
                'value': [{'id': '19:c@thread.tacv2', 'displayName': 'Incidents'}],
            }),
            ('graph.microsoft.com', '/v1.0/me/chats'): ('fixture-access-teams-first', {
                'value': [{'id': '19:ops@thread.v2', 'topic': 'Operations'}],
            }),
            ('slack.com', '/api/conversations.list'): ('xoxe.xoxb-fixture-access-slack-first', {
                'ok': True, 'channels': [{'id': 'C12345', 'name': 'new-delivery'}],
                'response_metadata': {'next_cursor': 'fixture-slack-page-2' if 'cursor' not in query else ''},
            }),
        }
        expected, body = routes.get((host, path), ('', {'error': 'unknown_fixture_route'}))
        if token != 'Bearer ' + expected or not expected:
            self.reply(401, {})
            return
        headers = None
        if self.large_graph_pages and host == 'graph.microsoft.com' and (path.endswith('/joinedTeams') or path.endswith('/channels')):
            if '$skiptoken' in query:
                ids = range(31, 58)
                body = {}
            else:
                ids = range(1, 31)
                body = {'@odata.nextLink': 'https://graph.microsoft.com' + path + '?%24skiptoken=fixture-next'}
            body['value'] = [{'id': f'46e7356a-93da-4e32-8b70-{identifier:012d}' if path.endswith('/joinedTeams') else f'C{identifier:04d}',
                              'displayName': f'Resource {identifier}'} for identifier in ids]
        if path == '/user/repos':
            headers = {'Link': '<https://api.github.com/user/repos?page=2>; rel="next"' if query.get('page') == ['1'] else
                       '<https://invalid.example/user/repos?page=3>; rel="next"'}
        self.reply(200, body, headers)


class Proxy(source_fixture.Proxy):
    def do_CONNECT(self):
        if self.path not in {host + ':443' for host in HOSTS}:
            self.send_error(403)
            return
        self.send_response(200)
        self.end_headers()
        with self.server.tls.wrap_socket(self.connection, server_side=True) as connection:
            Cloud(connection, self.client_address, self.server)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args):
        return None


class IntegrationOAuth(unittest.TestCase):
    request = studio.ControlPlane.request
    stop = staticmethod(studio.ControlPlane.stop)

    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        directory = pathlib.Path(temporary.name)
        cert, key = directory / 'fixture.crt', directory / 'fixture.key'
        subprocess.run(['openssl', 'req', '-new', '-x509', '-nodes', '-days', '1', '-newkey', 'rsa:2048',
                        '-subj', '/CN=github.com', '-addext', 'subjectAltName=' + ','.join('DNS:' + host for host in HOSTS),
                        '-keyout', str(key), '-out', str(cert)], check=True, capture_output=True)
        proxy = ThreadingHTTPServer(('127.0.0.1', 0), Proxy)
        proxy.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        proxy.tls.load_cert_chain(cert, key)
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        cls.addClassCleanup(proxy.server_close)
        cls.addClassCleanup(proxy.shutdown)
        origin = f'http://127.0.0.1:{proxy.server_port}'
        with patch.dict('os.environ', {'HTTPS_PROXY': origin, 'https_proxy': origin, 'SSL_CERT_FILE': str(cert),
                                      'NO_PROXY': '127.0.0.1,localhost', 'no_proxy': '127.0.0.1,localhost'}):
            studio.ControlPlane.setUpClass.__func__(cls)
        password = 'fixture-password-characters'
        assert cls.admin.call('/api/auth/accept', 'POST', {'token': cls.invite, 'password': password})[0] == 200
        invite = cls.admin.call('/api/users/invite', 'POST', {'username': 'member'})[1]
        assert cls.member.call('/api/auth/accept', 'POST', {'token': invite['token'], 'password': password})[0] == 200

    def project(self):
        result = self.request(self.admin, 201, '/api/projects', 'POST', {'name': 'Fixture', 'source': {'kind': 'empty'}})
        self.request(self.admin, 200, f'/api/projects/{result["id"]}/members', 'POST', {'username': 'member', 'role': 'member'})
        return f'/api/projects/{result["id"]}'

    def callback(self, client, provider, state, code=None, include_proof=True):
        jar = next(handler.cookiejar for handler in client.opener.handlers if isinstance(handler, urllib.request.HTTPCookieProcessor))
        proof_jar = http.cookiejar.CookieJar()
        if include_proof:
            for cookie in jar:
                if cookie.name.startswith('studio.oauth.'):
                    proof_jar.set_cookie(cookie)
        opener = urllib.request.build_opener(NoRedirect, urllib.request.HTTPCookieProcessor(proof_jar))
        query = urlencode({'state': state, 'code': code or 'proof-' + provider})
        path = f'{self.url}/api/integrations/oauth/callback/{provider}?{query}'
        try:
            return opener.open(path, timeout=5)
        except urllib.error.HTTPError as error:
            return error

    def start_login(self, project, provider, client=None, scope='personal'):
        login = self.request(client or self.admin, 200, f'{project}/integrations/login/{provider}', 'POST', {'scope': scope})
        return urlsplit(login['authorizationUrl'])

    def discover(self, project, connection, kind, context=None, cursor=None, client=None, status=200):
        return self.request(client or self.admin, status, project + '/integrations/discover', 'POST', {
            'connectionId': connection, 'kind': kind, 'context': context or {}, 'cursor': cursor,
        })

    def test_link_each_provider_and_discover_with_bounded_context_and_cursor(self):
        project = self.project()
        other = self.project()
        apps = '/api/integrations/oauth/apps'
        self.request(self.member, 403, apps)
        self.request(self.member, 403, apps + '/github', 'PUT', {'clientId': 'other', 'clientSecret': 'other'})
        available = self.request(self.admin, 200, apps)
        self.assertEqual(set(PROVIDERS), {app['provider'] for app in available})
        for app in available:
            provider = app['provider']
            fields = {'clientId': 'fixture-client-' + provider, 'clientSecret': 'fixture-secret-' + provider,
                      'redirectUri': app['redirectUri']}
            if provider in ('teams', 'azure-devops'):
                fields['tenantId'] = TENANT
            self.request(self.admin, 400, f'{apps}/{provider}', 'PUT', {**fields, 'redirectUri': 'https://other.invalid/wrong'})
            self.assertTrue(self.request(self.admin, 200, f'{apps}/{provider}', 'PUT', fields)['configured'])

        self.assertTrue(all(entry['configured'] for entry in self.request(self.member, 200, project + '/integrations/providers')))
        self.request(self.member, 403, project + '/integrations/login/github', 'POST', {'scope': 'project'})
        connections = {}
        for provider, host in zip(PROVIDERS, ('github.com', 'login.microsoftonline.com', 'auth.atlassian.com', 'login.microsoftonline.com', 'slack.com')):
            authorization = self.start_login(project, provider)
            self.assertEqual(host, authorization.hostname)
            query = parse_qs(authorization.query)
            self.assertNotIn('client_secret', query)
            self.assertEqual('code_challenge' in query, provider in ('github', 'teams', 'azure-devops'))
            if provider == 'azure-devops':
                self.assertIn('499b84ac-1321-427f-aa17-267ca6975798/user_impersonation', query['scope'][0])
            if provider == 'teams':
                self.assertIn('https://graph.microsoft.com/ChannelMessage.Send', query['scope'][0])
            state = query['state'][0]
            with self.callback(self.admin, provider, state, include_proof=False) as denied:
                self.assertEqual(400, denied.status)
            with self.callback(self.admin, provider, state) as complete:
                self.assertEqual(302, complete.status)
                self.assertIn('oauth=linked', complete.headers['Location'])
                self.assertEqual('no-referrer', complete.headers['Referrer-Policy'])
            with self.callback(self.admin, provider, state) as repeated:
                self.assertEqual(400, repeated.status)

            grants = self.request(self.admin, 200, project + '/connections')
            entry = next(item for item in grants if item['provider'] == provider)
            self.assertEqual(('oauth', 'personal'), (entry['authMode'], entry['scope']))
            self.assertNotIn('secret', entry)
            connections[provider] = entry['id']

        self.assertEqual([], self.request(self.member, 200, project + '/connections'))
        self.discover(project, connections['github'], 'repositories', client=self.member, status=400)
        self.discover(other, connections['github'], 'repositories', status=400)
        self.discover(project, connections['github'], 'workflows', {'repository': 'https://wrong.invalid/repo'}, status=400)
        Cloud.refresh_faults = [429, 503, 'network']
        for remaining in (2, 1, 0):
            self.discover(project, connections['github'], 'repositories', status=409)
            self.assertEqual(remaining, len(Cloud.refresh_faults))
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            pages = list(pool.map(lambda _: self.discover(project, connections['github'], 'repositories'), range(4)))
        self.assertTrue(all(page['hasMore'] and page['items'][0]['config']['ref'] == 'refs/heads/release' for page in pages))
        refreshes = [request for _, path, request in Cloud.calls if path == '/login/oauth/access_token' and
                     isinstance(request, dict) and request.get('grant_type') == 'refresh_token']
        self.assertEqual(['fixture-refresh-github-first'] * 4, [request['refresh_token'] for request in refreshes])
        cursor = pages[0]['nextCursor']
        self.assertFalse(self.discover(project, connections['github'], 'repositories', cursor=cursor)['hasMore'])
        self.discover(project, connections['github'], 'workflows', {'repository': 'fixture/review'}, cursor=cursor, status=400)
        self.discover(project, connections['github'], 'repositories', cursor=cursor[:-2] + 'xx', status=400)

        selections = (
            ('github', 'workflows', {'repository': 'fixture/review'}, {'workflow': '987', 'repository': 'fixture/review'}),
            ('azure-devops', 'organizations', {}, {'organization': 'fixture'}),
            ('azure-devops', 'projects', {'organization': 'fixture'}, {'project': 'Infra', 'organization': 'fixture'}),
            ('azure-devops', 'repositories', {'organization': 'fixture', 'project': 'Infra'},
             {'project': 'Infra', 'organization': 'fixture', 'repository': 'Repo', 'ref': 'refs/heads/main'}),
            ('azure-devops', 'workflows', {'organization': 'fixture', 'project': 'Infra'},
             {'project': 'Infra', 'organization': 'fixture', 'pipelineId': 12}),
            ('jira', 'sites', {}, {'cloudId': CLOUD, 'siteUrl': 'https://fixture.atlassian.net'}),
            ('jira', 'projects', {'cloudId': CLOUD}, {'cloudId': CLOUD, 'projectKey': 'OPS'}),
            ('jira', 'transitions', {'cloudId': CLOUD, 'issueKey': 'OPS-7'}, {'status': 'Done', 'transitionId': '31'}),
            ('teams', 'teams', {}, {'teamId': TEAM}),
            ('teams', 'channels', {'teamId': TEAM}, {'teamId': TEAM, 'channelId': '19:c@thread.tacv2'}),
            ('teams', 'chats', {}, {'chatId': '19:ops@thread.v2'}),
            ('slack', 'channels', {}, {'channelId': 'C12345'}),
        )
        for provider, kind, context, expected in selections:
            with self.subTest(provider=provider, kind=kind):
                page = self.discover(project, connections[provider], kind, context)
                self.assertEqual([expected], [item['config'] for item in page['items']])
                if provider == 'slack':
                    self.assertFalse(self.discover(project, connections[provider], kind, cursor=page['nextCursor'])['hasMore'])

        with patch.object(Cloud, 'large_graph_pages', True):
            for kind, parent in (('teams', {}), ('channels', {'teamId': TEAM})):
                with self.subTest(kind=kind, pagination='Graph oversized pages'):
                    seen = []
                    cursor = None
                    for size, has_more in ((25, True), (5, True), (25, True), (2, False)):
                        page = self.discover(project, connections['teams'], kind, context=parent, cursor=cursor)
                        self.assertEqual((size, has_more), (len(page['items']), page['hasMore']))
                        seen.extend(item['label'] for item in page['items'])
                        cursor = page.get('nextCursor')
                    self.assertEqual([f'Resource {identifier}' for identifier in range(1, 58)], seen)

        other_login = self.start_login(other, 'github')
        with self.callback(self.admin, 'github', parse_qs(other_login.query)['state'][0]) as complete:
            self.assertIn('oauth=linked', complete.headers['Location'])
        rejected_id = self.request(self.admin, 200, other + '/connections')[0]['id']
        Cloud.refresh_faults = ['invalid_grant', 'network']
        self.discover(other, rejected_id, 'repositories', status=409)
        self.discover(other, rejected_id, 'repositories', status=409)
        self.assertEqual(['network'], Cloud.refresh_faults, 'explicit revocation should persist without resubmitting the refresh token')

        flow = {'name': 'Reject mixed grant modes', 'graph': studio.graph([studio.node('trigger')]),
                'connectionIds': {'source': connections['github']}}
        self.request(self.admin, 400, project + '/flows', 'POST', flow)
        self.request(self.admin, 204, apps + '/github', 'DELETE')
        self.discover(project, connections['github'], 'repositories', status=409)
        log = pathlib.Path(self.env['STUDIO_LOCAL_SOURCE_ROOT'], 'studio.log').read_text()
        for secret in ('fixture-secret-github', 'fixture-refresh-github', 'proof-github', 'ghu_fixture-access'):
            self.assertNotIn(secret, log)


if __name__ == '__main__':
    unittest.main(verbosity=2)
