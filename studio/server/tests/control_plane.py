#!/usr/bin/env python3
"""Exercise the Studio HTTP API with a disposable PostgreSQL database and a runner fixture."""
import base64
import concurrent.futures
import contextlib
import hashlib
import hmac
import http.client
import http.cookiejar
import json
import os
import pathlib
import secrets
import shlex
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Runner(BaseHTTPRequestHandler):
    calls = []
    device_accounts = {}
    device_calls = []
    device_lock = threading.Lock()
    temporary_forget_failures = set()
    next_device_start_response = None
    delayed_device_start = None
    delayed_forget_ack = None
    plan_calls = []
    plan_response = None
    shared_token = secrets.token_urlsafe(32)
    original_snapshot = 'a' * 40
    first_correction = 'b' * 40
    second_correction = 'c' * 40
    patch_diagnostic = 'The patch does not match the supplied files. Regenerate a complete diff against this snapshot.'
    format_diagnostic = ('The correction response did not match the required format. Return one complete, bounded unified Git diff '
                         'or a JSON object with only a non-empty no_code_change reason for retesting.')
    legacy_format_diagnostic = 'Provide a bounded Git diff or an explicit evidence-only correction reason.'
    initial_format_diagnostic = 'The native coder must return a complete, bounded unified Git diff.'
    evidence_limit = 'Run evidence limit reached after the step finished.'

    def do_POST(self):
        if self.headers.get('Authorization') != 'Bearer ' + self.shared_token:
            self.send_error(401)
            return
        payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.path in ('/accounts/start', '/accounts/status', '/accounts/forget'):
            self.handle_device(payload)
            return
        if self.path == '/plans':
            self.plan_calls.append(payload)
            status, result = Runner.plan_response(payload)
            self.write_json(result, status=status)
            return
        if self.path != '/execute':
            self.send_error(404)
            return
        self.calls.append(payload)
        if payload['node']['config'].get('simulateUncertain'):
            self.send_error(503)
            return
        config = payload['node']['config']
        status = 'succeeded'
        command_input = payload.get('input')
        if isinstance(command_input, dict) and (scenario := command_input.get('startupRepairFixture')):
            status, output = self.startup_fixture(payload, scenario, command_input['snapshots'])
            self.write_json({'status': status, 'output': output})
            return
        if isinstance(command_input, dict) and (scenario := command_input.get('reviewRepairFixture')):
            status, output = self.repair_fixture(payload, scenario)
            self.write_json({'status': status, 'output': output})
            return
        if config.get('connection') == 'planner-agent' and (not config.get('prompt', '').strip() or config.get('model') == ''):
            self.write_json({'status': 'failed', 'output': {'summary': 'Planner role omitted its task or supplied an empty model.'}})
            return
        if payload['node']['type'] == 'mcp-discover':
            output = {'tools': ['library.lookup', 'library.publish']}
        elif payload['node']['type'] == 'council' and config.get('mode') == 'codex-only':
            alias = config['connections']['codex']
            if any(grant['secret'] == 'rejected-council-codex-fixture' for grant in payload['connections']):
                status = 'waiting_connection'
                output = {'summary': 'The selected Codex connection was rejected.', 'aliases': [alias]}
            else:
                output = {'mode': 'codex-only', 'decision': 'Keep the published contract.\n\nVerify the saved aliases.'}
        elif payload['node']['type'] == 'profile-test':
            if any(grant['secret'] == 'rejected-profile-secret' for grant in payload['connections']):
                status = 'waiting_connection'
                output = {'summary': 'The model rejected rejected-profile-secret.'}
            else:
                output = {'tools': {server['name']: server['tools'] for server in config['profile']['mcpServers']}}
        else:
            output = {'summary': 'fixture response', 'input': payload['input'], 'previous': list(payload['previous'])}
            if payload['connections']:
                output['received'] = payload['connections'][0]['secret']
            if config.get('mode') == 'approved-pr' and not payload['approved']:
                status = 'waiting_approval'
            if config.get('profile'):
                if any(grant['secret'] == 'rejected-source-secret' for grant in payload['connections']):
                    status, output = 'waiting_connection', {'summary': 'The source connection was rejected.'}
                elif any(grant['secret'] == 'rejected-profile-secret' for grant in payload['connections']):
                    status, output = 'waiting_connection', {
                        'summary': 'The model rejected rejected-profile-secret.', 'connectionScope': 'profile',
                    }
        self.write_json({'status': status, 'output': output})

    def repair_fixture(self, payload, scenario):
        node = payload['node']
        repair = payload.get('repair')
        snapshot = repair['expectedSnapshot'] if repair else self.original_snapshot
        output = {'snapshot': snapshot, 'summary': 'Saved fixture evidence.'}
        if scenario.startswith('initial-step-retry-'):
            return self.initial_retry_fixture(payload, scenario, output)
        if node['type'] == 'council' and scenario == 'local-council-volume-lost':
            if any(grant['secret'] == 'fixture-rejected' for grant in payload['connections']):
                return 'waiting_connection', {**output, 'councilRun': 'saved-journal', 'aliases': ['codex']}
            if payload.get('reuseLocalSource'):
                return 'failed', {'summary': 'The captured local checkout is unavailable. Start a new run to import the source again.'}
            return 'succeeded', {'snapshot': self.first_correction, 'decision': 'Used the current import.'}
        if node['type'] == 'coder' and not repair and scenario == 'legacy-format-evidence-limit':
            output['artifacts'] = [
                {'type': 'logs', 'name': f'checkout-{index}.log', 'content': 'x' * (380 * 1024)} for index in range(5)
            ]
            return 'succeeded', output
        if node['type'] == 'coder' and repair:
            waits_for_connection = (scenario in ('resume', 'initial-test-resume') or
                                    scenario == 'initial-patch-recovery' and repair['round'] == 2)
            if waits_for_connection and any(grant['secret'] == 'repair-expired' for grant in payload['connections']):
                return 'waiting_connection', {'aliases': ['repair-coder'], 'summary': 'Connection expired.'}
            if scenario == 'format-exhaust' or (scenario == 'format-recovery' and repair['round'] == 1):
                return 'failed', {**output, 'errorCode': 'correction_format_invalid',
                                  'changed': False, 'summary': self.format_diagnostic}
            if scenario == 'legacy-format-evidence-limit' and 'Previous correction format' in payload['previous']:
                return 'succeeded', {
                    **output, 'snapshot': self.first_correction, 'changed': True,
                    'artifacts': [
                        {'type': 'diff', 'name': f'coder-{index}.patch', 'content': 'x' * (380 * 1024)}
                        for index in range(4)
                    ],
                }
            if scenario.startswith('legacy-format') and not any(grant['secret'] == 'replacement-coder-fixture'
                                                                for grant in payload['connections']):
                return 'failed', {'summary': self.legacy_format_diagnostic}
            if scenario == 'patch-exhaust' or (repair['round'] == 1 and
                                               (scenario.startswith('patch-') or scenario == 'initial-patch-recovery')):
                failed_patch = {**output, 'errorCode': 'patch_apply_failed', 'changed': False, 'summary': self.patch_diagnostic}
                if scenario == 'patch-stale':
                    failed_patch['snapshot'] = self.first_correction
                elif scenario == 'patch-invalid-sha':
                    failed_patch['snapshot'] = 'not-a-commit'
                elif scenario == 'patch-generic':
                    failed_patch.pop('errorCode')
                elif scenario == 'patch-missing-changed':
                    failed_patch.pop('changed')
                elif scenario == 'patch-changed':
                    failed_patch['changed'] = True
                elif scenario == 'patch-nonboolean-changed':
                    failed_patch['changed'] = 'false'
                elif scenario == 'patch-inadmissible-success':
                    return 'succeeded', {**failed_patch, 'snapshot': self.first_correction}
                return 'failed', failed_patch
            if scenario == 'noop':
                return 'succeeded', {**output, 'changed': False}
            corrected = self.first_correction if repair['round'] == 1 else self.second_correction
            if repair['round'] > 2:
                corrected = format(repair['round'], '040x')
            return 'succeeded', {**output, 'snapshot': corrected, 'changed': True}
        if node['type'] == 'test':
            if (scenario == 'initial-legacy-unavailable' or scenario == 'retest-legacy-unavailable' and repair):
                return 'failed', {**output, 'errorCode': 'verification_unavailable', 'checks': [
                    {'method': 'GET', 'path': '/weatherforecast', 'status': 200},
                    {'method': 'POST', 'path': '/weatherforecast', 'status': 405},
                ]}
            if not repair and node['id'] != 'test-b' and scenario.startswith('initial-'):
                snapshot = self.second_correction if scenario == 'initial-stale' else snapshot
                detail = {
                    **output, 'snapshot': snapshot, 'exitCode': 1,
                    'verification': [{'id': 'missing-route', 'criterion': 'An unknown route returns HTTP 404.',
                                      'kind': 'dotnet-run', 'path': 'checks/Acceptance.csproj', 'exitCode': 1}],
                    'artifacts': [{'name': 'test.log', 'type': 'logs', 'content': 'Expected HTTP 404, received 200.'}],
                }
                if scenario == 'initial-infrastructure':
                    return 'failed', {**output, 'summary': 'Verification worker did not start.'}
                return 'failed', detail
            if repair and scenario == 'initial-exhaust':
                return 'failed', {**output, 'exitCode': 1}
            if repair and repair['round'] == 1 and scenario == 'test-failure':
                return 'failed', {**output, 'exitCode': 1, 'artifacts': [
                    {'name': 'test.log', 'type': 'logs', 'content': 'Assertion failed: expected HTTP 405'},
                ]}
            if repair and scenario == 'stale-test':
                return 'succeeded', {**output, 'snapshot': self.original_snapshot}
            return 'succeeded', {**output, 'exitCode': 0}
        if node['type'] == 'reviewer':
            if node['id'] == 'old-review':
                return 'succeeded', {**output, 'verdict': 'approve', 'findings': []}
            if repair and scenario in ('initial-profile-review-approve', 'initial-profile-review-reject'):
                output['mcpCalls'] = [{'server': 'Review logs', 'name': 'record', 'isError': False}]
                if scenario == 'initial-profile-review-approve':
                    return 'succeeded', {**output, 'verdict': 'approve', 'findings': []}
                return 'failed', {**output, 'verdict': 'request_changes', 'findings': ['Missing audit evidence.']}
            if not repair and node['id'] == 'last-review' and scenario == 'global-limit':
                output['snapshot'] = self.first_correction
            if not repair or scenario == 'exhaust' or (scenario == 'global-limit' and node['id'] == 'last-review'):
                findings = [] if scenario == 'empty-findings' else ['Verify POST returns HTTP 405 and Allow includes GET.']
                return 'failed', {**output, 'verdict': 'request_changes', 'findings': findings}
            if scenario == 'review-retry' and not any(
                call is not payload and call['runId'] == payload['runId']
                and call['node']['id'] == node['id'] and call.get('repair') == repair for call in self.calls
            ):
                return 'failed', {**output, 'summary': 'The reviewer did not return a valid verdict.'}
            return 'succeeded', {**output, 'verdict': 'approve', 'findings': []}
        if node['type'] == 'deliver' and node['config'].get('mode') == 'approved-pr':
            if not payload['approved']:
                return 'waiting_approval', {'summary': 'Approve the reviewed snapshot for publication.'}
            return 'succeeded', {**output, 'snapshot': payload['previous']['coder']['output']['snapshot'],
                                 'pullRequestUrl': 'https://github.com/fixture/repository/pull/1'}
        return 'succeeded', output

    def initial_retry_fixture(self, payload, scenario, output):
        kind = payload['node']['type']
        never_initialized = scenario == 'initial-step-retry-before-capture'
        failed_coder = never_initialized or scenario == 'initial-step-retry-after-capture'
        target = 'coder' if failed_coder else 'test-a'
        node_id = payload['node']['id']
        if node_id == target:
            attempts = sum(call['runId'] == payload['runId'] and call['node']['id'] == node_id for call in self.calls)
            if attempts == 1:
                if never_initialized:
                    return 'failed', {'summary': 'Git fetch failed before capture.', 'errorCode': 'git_unavailable'}
                if failed_coder:
                    return 'failed', {'summary': self.initial_format_diagnostic, 'artifacts': [], 'cli': 'codex',
                                      'snapshot': self.original_snapshot, 'changed': False}
                return 'failed', {'summary': 'Verification worker did not start.'}
            if not never_initialized and payload.get('expectedRetainedSnapshot') == self.original_snapshot:
                if scenario == 'initial-step-retry-resume' and attempts == 2:
                    return 'waiting_connection', {'summary': 'The verification connection needs to be renewed.'}
                if scenario == 'initial-step-retry-missing':
                    return 'failed', {'summary': 'The retained checkout for this retry is unavailable. Start a new run.'}
                if scenario == 'initial-step-retry-moved':
                    return 'failed', {'summary': 'The retained checkout no longer matches the recorded snapshot.'}
                if scenario == 'initial-step-retry-response-mismatch':
                    return 'succeeded', {**output, 'snapshot': self.second_correction}
        if kind == 'reviewer':
            return 'succeeded', {**output, 'verdict': 'approve', 'findings': []}
        return 'succeeded', output

    def startup_fixture(self, payload, scenario, snapshots):
        base, initial, corrected, final = snapshots
        repair = payload.get('repair')
        kind = payload['node']['type']
        snapshot = repair['expectedSnapshot'] if repair else (corrected if kind == 'deliver' else initial)
        output = {'snapshot': snapshot, 'summary': 'Saved fixture evidence.'}
        if kind == 'council':
            return 'succeeded', {**output, 'snapshot': base, 'decision': 'Keep the WeatherForecast HTTP contract.'}
        if kind == 'coder' and repair:
            return 'succeeded', {**output, 'snapshot': corrected if repair['round'] == 1 else final, 'changed': True}
        if kind == 'test':
            http_checks = [{'method': 'GET', 'path': '/weatherforecast', 'status': 200},
                           {'method': 'POST', 'path': '/weatherforecast', 'status': 405, 'allow': ['GET']}]
            if scenario == 'unavailable' or (scenario == 'retest-unavailable' and repair):
                return 'failed', {**output, 'errorCode': 'verification_unavailable', 'checks': http_checks}
            if not repair or scenario == 'persistent':
                log = ('Release publish output.\n' * 200 +
                       'Unhandled exception. System.DllNotFoundException: Unable to load libSkiaSharp.\n' +
                       f'Startup of {snapshot} aborted.\n')
                return 'failed', {
                    **output, 'summary': 'The published ASP.NET Core application was terminated by signal SIGABRT '
                                         'before it was ready on its isolated HTTP port.',
                    'checks': [{'id': 'weatherforecast-startup', 'kind': 'process-exit', 'passed': False,
                                'returnCode': -6, 'signal': 'SIGABRT'}],
                    'artifacts': [{'name': 'release-publish.log', 'type': 'logs', 'content': log}],
                }
            return 'succeeded', {**output, 'checks': http_checks}
        if kind == 'reviewer':
            return 'succeeded', {**output, 'verdict': 'approve', 'findings': []}
        return 'succeeded', output

    def handle_device(self, payload):
        key = (payload['projectId'], payload['connectionId'])
        provider = payload['provider']
        url = 'https://auth.openai.com/codex/device' if provider == 'codex' else 'https://github.com/login/device'
        with self.device_lock:
            self.device_calls.append((self.path, key, provider))
            delayed = Runner.delayed_device_start if self.path == '/accounts/start' else None
            if delayed is not None:
                Runner.delayed_device_start = None
        if delayed is not None:
            entered, release = delayed
            entered.set()
            release.wait(5)
        with self.device_lock:
            if self.path == '/accounts/start':
                forced = Runner.next_device_start_response
                Runner.next_device_start_response = None
                if forced == 409:
                    self.write_json({'status': 'failed', 'error': 'internal-helper-limit'}, status=409)
                    return
                self.device_accounts.setdefault(key, {'status': 'pending', 'verificationUrl': url, 'userCode': 'DEMO-CODE'})
                if forced == 503:
                    self.send_error(503)
                    return
            if self.path == '/accounts/forget' and key in self.temporary_forget_failures:
                self.temporary_forget_failures.remove(key)
                result = {'status': 'unavailable'}
            else:
                if self.path == '/accounts/forget':
                    self.device_accounts.pop(key, None)
                result = self.device_accounts.get(key, {'status': 'expired'})
            delayed_ack = Runner.delayed_forget_ack if self.path == '/accounts/forget' else None
            if delayed_ack is not None:
                Runner.delayed_forget_ack = None
        if delayed_ack is not None:
            forgotten, acknowledge = delayed_ack
            forgotten.set()
            acknowledge.wait(5)
        if result['status'] == 'unavailable':
            self.send_error(503)
            return
        self.write_json(result)

    def write_json(self, body, status=200):
        response = json.dumps(body).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def log_message(self, *_):
        pass


class Client:
    def __init__(self, base):
        self.base = base
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def call(self, path, method='GET', data=None, headers=None, raw=None):
        headers = dict(headers or {})
        if raw is not None or data is not None:
            headers.setdefault('Content-Type', 'application/json')
        if data is not None:
            raw = json.dumps(data).encode()
        request = urllib.request.Request(self.base + path, method=method, data=raw, headers=headers)
        try:
            response = self.opener.open(request, timeout=5)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            body = response.read()
            return response.code, json.loads(body) if body else None


def node(node_id, kind=None, config=None):
    return {'id': node_id, 'type': kind or node_id, 'label': node_id, 'x': 0, 'y': 0, 'config': config or {}}


def edge(source, target, when=None):
    return {'source': source, 'target': target, **({'when': when} if when else {})}


def graph(nodes, *edges):
    return {'nodes': nodes, 'edges': list(edges)}


class ControlPlane(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        database = os.environ.get('STUDIO_TEST_DATABASE')
        if not database:
            raise RuntimeError('Set STUDIO_TEST_DATABASE to an empty disposable PostgreSQL database.')
        executable = pathlib.Path(os.environ.get('STUDIO_TEST_DLL', pathlib.Path(__file__).parents[1] / 'bin/Debug/net10.0/Studio.Server.dll')).resolve()
        fixture = tempfile.TemporaryDirectory()
        cls.addClassCleanup(fixture.cleanup)
        root = pathlib.Path(fixture.name)
        (root / 'approved').mkdir()
        (root / 'symlink').symlink_to(root / 'approved', target_is_directory=True)
        runner = ThreadingHTTPServer(('127.0.0.1', 0), Runner)
        runner_thread = threading.Thread(target=runner.serve_forever, daemon=True)
        runner_thread.start()
        cls.addClassCleanup(runner.server_close)
        cls.addClassCleanup(runner.shutdown)
        with socket.socket() as port:
            port.bind(('127.0.0.1', 0))
            studio_url = f'http://127.0.0.1:{port.getsockname()[1]}'
        cls.url = studio_url
        cls.admin = Client(studio_url)
        cls.member = Client(studio_url)
        cls.anonymous = Client(studio_url)
        cls.env = {
            **os.environ, 'STUDIO_DATABASE': database, 'STUDIO_ALLOW_HTTP': 'true', 'ASPNETCORE_URLS': studio_url,
            'STUDIO_ENCRYPTION_KEY': base64.b64encode(secrets.token_bytes(32)).decode(),
            'STUDIO_LOCAL_SOURCE_ROOT': str(root), 'STUDIO_RUNNER_URL': f'http://127.0.0.1:{runner.server_port}',
            'STUDIO_RUNNER_TOKEN': Runner.shared_token, 'STUDIO_HTTP_TARGETS': 'http://fixture.test:8080',
        }
        for name in ('STUDIO_DATABASE_FILE', 'STUDIO_ENCRYPTION_KEY_FILE', 'STUDIO_RUNNER_TOKEN_FILE'):
            cls.env.pop(name, None)
        cls.command = ['dotnet', str(executable)]
        bootstrap = subprocess.run([*cls.command, 'bootstrap', 'studio-admin'], env=cls.env, capture_output=True, text=True)
        if bootstrap.returncode != 0:
            raise RuntimeError(bootstrap.stderr)
        cls.invite = bootstrap.stdout.strip()
        log_path = root / 'studio.log'
        with log_path.open('w') as log:
            server = subprocess.Popen(cls.command, env=cls.env, stdout=log, stderr=subprocess.STDOUT)
        cls.addClassCleanup(cls.stop, server)
        for _ in range(50):
            try:
                if cls.anonymous.call('/healthz')[0] == 200:
                    break
            except urllib.error.URLError:
                pass
            if server.poll() is not None:
                raise RuntimeError(log_path.read_text())
            time.sleep(.1)
        else:
            raise RuntimeError(log_path.read_text())

    @staticmethod
    def stop(server):
        if server.poll() is None:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()

    def request(self, client, expected, path, method='GET', data=None, **kwargs):
        status, result = client.call(path, method, data, **kwargs)
        self.assertEqual(expected, status, f'{method} {path}: {result}')
        return result

    def project(self):
        project = self.request(self.admin, 201, '/api/projects', 'POST', {
            'name': 'A checkout', 'source': {'kind': 'local', 'location': 'approved'},
        })
        return f'/api/projects/{project["id"]}'

    def publish(self, project, definition):
        flow = self.request(self.admin, 201, project + '/flows', 'POST', {'name': 'Fixture flow', 'graph': definition})
        path = project + '/flows/' + flow['id']
        published = self.request(self.admin, 200, path + '/publish', 'POST', {'revision': flow['revision']})
        self.assertEqual(1, published['publishedVersion'])
        return flow, path

    @contextlib.contextmanager
    def member_as_owner(self, project):
        # Only owners start runs. Tests about a second user's personal bindings promote that user for the start only.
        self.request(self.admin, 200, project + '/members', 'POST', {'username': 'member', 'role': 'owner'})
        try:
            yield
        finally:
            self.request(self.admin, 200, project + '/members', 'POST', {'username': 'member', 'role': 'member'})

    def start(self, project, flow, input=None, client=None):
        with self.member_as_owner(project) if client is self.member else contextlib.nullcontext():
            return self.request(client or self.admin, 201, project + '/runs', 'POST', {'flowId': flow['id'], 'input': input})

    def wait_for(self, project, run_id, expected, client=None):
        for _ in range(100):
            run = self.request(client or self.admin, 200, f'{project}/runs/{run_id}')
            if run['status'] == expected:
                return run
            if run['status'] in ('succeeded', 'failed', 'canceled', 'interrupted'):
                self.fail(f'Expected {expected}, reached {run["status"]}: {run["error"]}, {run["steps"]}')
            time.sleep(.1)
        self.fail(f'Expected {expected}, last state was {run["status"]}')

    def test_01_invites_scoped_projects_and_sources(self):
        password = 'studio-fixture-password-long'
        self.request(self.anonymous, 401, '/api/projects')
        self.request(self.admin, 403, '/api/auth/accept', 'POST', {'token': self.invite, 'password': password},
                     headers={'Origin': 'https://unrelated.invalid'})
        admin = self.request(self.admin, 200, '/api/auth/accept', 'POST', {'token': self.invite, 'password': password})
        self.assertTrue(admin['isAdmin'])
        self.request(self.anonymous, 400, '/api/auth/accept', 'POST', {'token': self.invite, 'password': password})
        duplicate = subprocess.run([*self.command, 'bootstrap', 'new-admin'], env=self.env, capture_output=True, text=True)
        self.assertEqual(1, duplicate.returncode)
        self.assertIn('already been bootstrapped', duplicate.stderr)
        member_invite = self.request(self.admin, 201, '/api/users/invite', 'POST', {'username': 'member'})
        member = self.request(self.member, 200, '/api/auth/accept', 'POST', {'token': member_invite['token'], 'password': password})
        self.assertFalse(member['isAdmin'])
        self.request(self.member, 204, '/api/auth/logout', 'POST')
        self.request(self.member, 401, '/api/auth/me')
        self.assertEqual(member, self.request(self.member, 200, '/api/auth/login', 'POST', {'username': 'member', 'password': password}))
        self.request(self.member, 403, '/api/projects', 'POST', {'name': 'Private', 'source': {'kind': 'local', 'location': 'approved'}})
        for bad_path in ('../approved', 'symlink', '/tmp'):
            self.request(self.admin, 400, '/api/projects', 'POST', {'name': 'Private', 'source': {'kind': 'local', 'location': bad_path}})
        self.request(self.admin, 400, '/api/projects', 'POST', {'name': 'Private', 'source': {'kind': 'git', 'location': 'https://unapproved.test/a/b'}})
        project = self.project()
        self.request(self.member, 404, project)
        members = project + '/members'
        added = self.request(self.admin, 200, members, 'POST', {'username': 'member', 'role': 'owner', 'createOnly': True})
        self.assertEqual({'id': member['id'], 'username': 'member', 'role': 'owner'}, added)
        for username in ('member', 'MeMbEr'):
            conflict = self.request(self.admin, 409, members, 'POST', {
                'username': username, 'role': 'member', 'createOnly': True,
            })
            self.assertIn('Rolü değiştir', conflict['error'])
            self.assertEqual('owner', self.request(self.member, 200, project)['role'])
        self.request(self.admin, 200, members, 'POST', {'username': 'member', 'role': 'member'})
        self.assertEqual('member', self.request(self.member, 200, project)['role'])
        self.request(self.member, 403, project + '/source', 'PUT', {'kind': 'local', 'location': 'approved'})
        self.request(self.admin, 204, members + '/' + member['id'], 'DELETE')
        self.request(self.member, 404, project)

    def test_02_versions_routing_and_approval(self):
        project = self.project()
        definition = graph([
            node('trigger'), node('choice', 'condition', {'path': 'route', 'operator': 'equals', 'value': 'approval'}),
            node('approval'), node('on-true', 'transform', {'value': 'accepted'}),
            node('on-false', 'transform', {'source': 'approval', 'path': 'approved'}), node('direct', 'transform'),
            node('join', 'transform', {'value': 'joined'}),
        ], edge('trigger', 'choice'), edge('choice', 'approval', 'true'), edge('choice', 'direct', 'false'),
            edge('approval', 'on-true', 'true'), edge('approval', 'on-false', 'false'), edge('on-true', 'join'),
            edge('on-false', 'join'), edge('direct', 'join'))
        flow, path = self.publish(project, definition)
        run = self.start(project, flow, {'route': 'approval'})
        waiting = self.wait_for(project, run['id'], 'waiting_approval')
        self.assertEqual('approval', waiting['pendingNodeId'])
        new_graph = graph([node('trigger')])
        edited = self.request(self.admin, 200, path + '/draft', 'PUT', {'revision': 1, 'graph': new_graph})
        self.request(self.admin, 409, path + '/draft', 'PUT', {'revision': 1, 'graph': definition})
        self.request(self.admin, 409, path + '/publish', 'POST', {'revision': 1})
        new_flow = self.request(self.admin, 200, path + '/publish', 'POST', {'revision': edited['revision']})
        self.assertEqual(2, new_flow['publishedVersion'])
        self.request(self.admin, 200, f'{project}/runs/{run["id"]}/approve', 'POST', {'nodeId': 'approval', 'approved': False, 'input': {'reason': 'fixture'}})
        finished = self.wait_for(project, run['id'], 'succeeded')
        self.assertEqual(1, finished['version'])
        self.assertEqual(definition, finished['graph'])
        self.assertEqual('skipped', finished['steps']['on-true']['status'])
        self.assertEqual('skipped', finished['steps']['direct']['status'])
        self.assertIs(False, finished['steps']['on-false']['output'])
        self.assertEqual('joined', finished['steps']['join']['output'])
        self.assertEqual('studio-admin', finished['approvals']['approval']['actor'])
        self.assertEqual({'reason': 'fixture'}, finished['approvals']['approval']['input'])
        latest = self.start(project, flow)
        self.assertEqual(2, latest['version'])
        self.wait_for(project, latest['id'], 'succeeded')
        cyclic = graph([node('trigger'), node('loop', 'transform')], edge('trigger', 'loop'), edge('loop', 'loop'))
        invalid = self.request(self.admin, 201, project + '/flows', 'POST', {'name': 'Cycle', 'graph': cyclic})
        self.request(self.admin, 400, project + '/flows/' + invalid['id'] + '/publish', 'POST', {'revision': 1})
        bypass = graph([node('trigger'), node('deliver')], edge('trigger', 'deliver'))
        invalid = self.request(self.admin, 201, project + '/flows', 'POST', {'name': 'Bypass', 'graph': bypass})
        self.request(self.admin, 400, project + '/flows/' + invalid['id'] + '/publish', 'POST', {'revision': 1})

    def test_03_connection_resume_redaction_and_interruption(self):
        project = self.project()
        self.request(self.admin, 200, project + '/members', 'POST', {'username': 'member', 'role': 'member'})
        definition = graph([node('trigger'), node('http', config={'connection': 'service'})], edge('trigger', 'http'))
        flow, _ = self.publish(project, definition)
        run = self.start(project, flow, {'request': 'input'})
        waiting = self.wait_for(project, run['id'], 'waiting_connection')
        self.assertEqual(['service'], waiting['steps']['http']['output']['aliases'])
        binding = {'name': 'my-service', 'provider': 'http', 'endpoint': 'http://fixture.test:8080'}
        personal = self.request(self.member, 201, project + '/connections', 'POST', {**binding, 'scope': 'personal', 'secret': 'personal-fixture-secret'})
        self.assertNotIn('secret', personal)
        self.assertEqual([], self.request(self.admin, 200, project + '/connections'))
        self.request(self.admin, 400, f'{project}/runs/{run["id"]}/resume', 'POST', {'connectionIds': {'service': personal['id']}})
        self.request(self.member, 403, f'{project}/runs/{run["id"]}/resume', 'POST', {'connectionIds': {'service': personal['id']}})
        self.request(self.member, 403, project + '/connections', 'POST', {**binding, 'scope': 'project', 'secret': 'shared-fixture-secret'})
        shared = self.request(self.admin, 201, project + '/connections', 'POST', {**binding, 'scope': 'project', 'secret': 'shared-fixture-secret'})
        self.assertNotIn('secret', shared)
        self.request(self.admin, 200, f'{project}/runs/{run["id"]}/resume', 'POST', {'connectionIds': {'service': shared['id']}})
        result = self.wait_for(project, run['id'], 'succeeded')
        self.assertEqual('[redacted]', result['steps']['http']['output']['received'])
        self.assertEqual({'request': 'input'}, result['steps']['http']['output']['input'])
        self.assertEqual(['trigger'], result['steps']['http']['output']['previous'])
        self.assertEqual(shared['id'], Runner.calls[-1]['connections'][0]['id'])
        self.assertEqual('service', Runner.calls[-1]['connections'][0]['name'])
        definition = graph([node('trigger'), node('uncertain', 'http', {'simulateUncertain': True})], edge('trigger', 'uncertain'))
        flow, _ = self.publish(project, definition)
        before = len(Runner.calls)
        run = self.start(project, flow)
        interrupted = self.wait_for(project, run['id'], 'interrupted')
        self.assertEqual('uncertain', interrupted['pendingNodeId'])
        time.sleep(.9)
        self.assertEqual(before + 1, len(Runner.calls))
        restart_path = f'{project}/runs/{run["id"]}/restart'
        self.request(self.admin, 400, restart_path, 'POST', {})
        request = {'requestId': str(uuid.uuid4())}
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(self.admin.call, restart_path, 'POST', request) for _ in range(2)]
            (retry_status, retry), (created_status, restarted) = sorted((attempt.result() for attempt in attempts), key=lambda item: item[0])
        self.assertEqual((200, 201), (retry_status, created_status))
        self.assertEqual(restarted['id'], retry['id'])
        self.assertEqual(run['id'], restarted['parentRunId'])
        self.wait_for(project, restarted['id'], 'interrupted')
        self.assertEqual(before + 2, len(Runner.calls))
        other = self.request(self.admin, 201, restart_path, 'POST', {'requestId': str(uuid.uuid4())})
        self.assertNotEqual(restarted['id'], other['id'])
        self.wait_for(project, other['id'], 'interrupted')
        self.assertEqual(before + 3, len(Runner.calls))

    def test_04_native_webhooks_and_deduplication(self):
        project = self.project()
        flow, _ = self.publish(project, graph([node('trigger')]))
        secret = secrets.token_urlsafe(24)
        providers = {
            'github': {'action': 'opened', 'issue': {'id': 123, 'title': 'Created', 'author_association': 'OWNER'}},
            'jira': {'webhookEvent': 'jira:issue_created', 'issue': {'id': '123', 'key': 'TEST-1'}},
            'azure': {'eventType': 'workitem.created', 'id': 'native-azure-id', 'resource': {'id': 123}},
            'generic': {'task': 'Created'}, 'task': {'task': 'Panel-created'},
        }

        def headers(provider, raw):
            signature = 'sha256=' + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
            if provider == 'github':
                return {'X-Hub-Signature-256': signature, 'X-GitHub-Delivery': 'native-github-id', 'X-GitHub-Event': 'issues'}
            if provider == 'jira':
                return {'X-Hub-Signature': signature, 'X-Atlassian-Webhook-Identifier': 'native-jira-id'}
            if provider == 'azure':
                return {'Authorization': 'Basic ' + base64.b64encode(('studio:' + secret).encode()).decode()}
            return {'Authorization': 'Bearer ' + secret, 'X-Studio-Event-Id': 'native-studio-id'}

        for provider, event in providers.items():
            with self.subTest(provider=provider):
                created = self.request(self.admin, 201, project + '/triggers', 'POST', {
                    'flowId': flow['id'], 'name': provider, 'provider': provider, 'secret': secret,
                })
                self.assertNotIn('secret', created)
                raw = json.dumps(event, ensure_ascii=False).encode()
                delivery_headers = headers(provider, raw)
                self.request(self.anonymous, 401, created['url'], 'POST', raw=raw, headers={'X-Studio-Event-Id': 'invalid'})
                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                    attempts = [pool.submit(Client(self.url).call, created['url'], 'POST', raw=raw, headers=delivery_headers) for _ in range(2)]
                    (duplicate_status, duplicate), (delivery_status, delivery) = sorted((attempt.result() for attempt in attempts), key=lambda item: item[0])
                self.assertEqual((200, 202), (duplicate_status, delivery_status))
                self.assertFalse(delivery['duplicate'])
                self.assertTrue(duplicate['duplicate'])
                self.assertEqual(delivery['runId'], duplicate['runId'])
                if provider in ('github', 'jira'):
                    identity_header = 'X-GitHub-Delivery' if provider == 'github' else 'X-Atlassian-Webhook-Identifier'
                    replay = self.request(self.anonymous, 200, created['url'], 'POST', raw=raw,
                                          headers={**delivery_headers, identity_header: 'rewritten-id'})
                    self.assertEqual(delivery['runId'], replay['runId'])
                ignored = {'github': {'action': 'closed'}, 'jira': {'webhookEvent': 'jira:issue_updated'}, 'azure': {'eventType': 'workitem.updated'}}
                if provider in ignored:
                    ignored_raw = json.dumps({**event, **ignored[provider]}).encode()
                    self.request(self.anonymous, 204, created['url'], 'POST', raw=ignored_raw, headers=headers(provider, ignored_raw))
                result = self.wait_for(project, delivery['runId'], 'succeeded')
                self.assertEqual(event, result['input'])
                self.assertEqual(event, result['steps']['trigger']['output'])
                self.assertEqual(provider, result['trigger']['provider'])
                self.assertIsNone(result['requestedBy'])
                if provider == 'task':
                    fire = self.request(self.admin, 202, f'{project}/triggers/{created["id"]}/fire', 'POST', {'eventId': 'panel-1', 'input': event})
                    self.assertIsNotNone(self.wait_for(project, fire['runId'], 'succeeded')['requestedBy'])

    def test_05_flow_default_scope_and_webhook_grants(self):
        project = self.project()
        self.request(self.admin, 200, project + '/members', 'POST', {'username': 'member', 'role': 'member'})
        definition = graph([node('trigger'), node('http', config={'connection': 'service'})], edge('trigger', 'http'))
        flow, path = self.publish(project, definition)

        def connection(client, name, scope):
            return self.request(client, 201, project + '/connections', 'POST', {
                'name': name, 'scope': scope, 'provider': 'http', 'secret': secrets.token_urlsafe(24),
                'endpoint': 'http://fixture.test:8080',
            })['id']

        shared = connection(self.admin, 'shared', 'project')
        owner = connection(self.admin, 'owner', 'personal')
        member = connection(self.member, 'member', 'personal')
        self.request(self.member, 403, path + '/draft', 'PUT', {'revision': 1, 'graph': definition, 'connectionIds': {'service': shared}})
        self.request(self.admin, 200, path + '/draft', 'PUT', {'revision': 1, 'graph': definition, 'connectionIds': {'service': shared}})
        self.request(self.admin, 200, path + '/draft', 'PUT', {'revision': 2, 'graph': definition, 'connectionIds': {'service': owner}})
        self.request(self.member, 200, path + '/draft', 'PUT', {'revision': 3, 'graph': definition, 'connectionIds': {'service': member}})
        self.assertEqual({'service': owner}, self.request(self.admin, 200, path)['connectionIds'])
        self.assertEqual({'service': member}, self.request(self.member, 200, path)['connectionIds'])
        self.request(self.admin, 200, path + '/publish', 'POST', {'revision': 4})
        for actor, expected in ((self.admin, owner), (self.member, member)):
            run = self.start(project, flow, client=actor)
            self.wait_for(project, run['id'], 'succeeded')
            self.assertEqual(expected, Runner.calls[-1]['connections'][0]['id'])
        trigger_secret = secrets.token_urlsafe(24)
        trigger = self.request(self.admin, 201, project + '/triggers', 'POST', {
            'name': 'Shared grant only', 'provider': 'generic', 'flowId': flow['id'], 'secret': trigger_secret,
        })
        event = self.request(self.anonymous, 202, trigger['url'], 'POST', data={'title': 'External task'}, headers={
            'Authorization': 'Bearer ' + trigger_secret, 'X-Studio-Event-Id': 'external-task',
        })
        self.wait_for(project, event['runId'], 'succeeded')
        self.assertEqual(shared, Runner.calls[-1]['connections'][0]['id'])

    def test_06_delivery_gate_and_explicit_approval(self):
        project = self.project()
        definition = graph([
            node('trigger'), node('gate', 'condition', {'path': 'build', 'operator': 'truthy'}), node('coder'),
            node('test'), node('reviewer'), node('deliver', config={'mode': 'approved-pr', 'connection': 'delivery'}),
        ], edge('trigger', 'gate'), edge('gate', 'coder', 'true'), edge('gate', 'deliver', 'false'),
            edge('coder', 'test'), edge('test', 'reviewer'), edge('reviewer', 'deliver'))
        flow, _ = self.publish(project, definition)
        pr_connection = self.request(self.admin, 201, project + '/connections', 'POST', {
            'name': 'github', 'provider': 'github', 'secret': secrets.token_urlsafe(24), 'scope': 'project',
        })
        start = {'flowId': flow['id'], 'connectionIds': {'delivery': pr_connection['id']}, 'input': {'build': True}}
        before = len(Runner.calls)
        bypass = self.start(project, flow, {'build': False})
        failed = self.wait_for(project, bypass['id'], 'failed')
        self.assertIn('successful coder, test, and reviewer', failed['steps']['deliver']['output']['summary'])
        self.assertEqual(before, len(Runner.calls))
        run = self.request(self.admin, 201, project + '/runs', 'POST', start)
        waiting = self.wait_for(project, run['id'], 'waiting_approval')
        self.assertEqual('deliver', waiting['pendingNodeId'])
        self.assertFalse(Runner.calls[-1]['approved'])
        approved = self.request(self.admin, 200, f'{project}/runs/{run["id"]}/approve', 'POST', {'nodeId': 'deliver', 'approved': True})
        self.assertEqual('studio-admin', approved['approvals']['deliver']['actor'])
        self.wait_for(project, run['id'], 'succeeded')
        self.assertTrue(Runner.calls[-1]['approved'])
        self.assertEqual(['coder', 'test', 'reviewer', 'deliver', 'deliver'], [call['node']['id'] for call in Runner.calls[before:]])
        cancel = self.request(self.admin, 201, project + '/runs', 'POST', start)
        self.wait_for(project, cancel['id'], 'waiting_approval')
        self.request(self.admin, 200, f'{project}/runs/{cancel["id"]}/cancel', 'POST')
        self.wait_for(project, cancel['id'], 'canceled')
        self.request(self.admin, 409, f'{project}/runs/{cancel["id"]}/approve', 'POST', {'nodeId': 'deliver', 'approved': True})

    def test_07_https_forwarding_requires_trusted_proxy(self):
        for trusted in ('', '127.0.0.1'):
            with self.subTest(trusted=bool(trusted)), tempfile.TemporaryFile() as log:
                with socket.socket() as port:
                    port.bind(('127.0.0.1', 0))
                    url = f'http://127.0.0.1:{port.getsockname()[1]}'
                env = {**self.env, 'ASPNETCORE_URLS': url, 'STUDIO_ALLOW_HTTP': 'false', 'STUDIO_TRUSTED_PROXY': trusted}
                server = subprocess.Popen(self.command, env=env, stdout=log, stderr=subprocess.STDOUT)
                try:
                    client = Client(url)
                    for _ in range(50):
                        try:
                            if client.call('/healthz')[0] == 200:
                                break
                        except urllib.error.URLError:
                            pass
                        time.sleep(.1)
                    else:
                        log.seek(0)
                        self.fail(log.read().decode())
                    credentials = {'username': 'studio-admin', 'password': 'studio-fixture-password-long'}
                    self.request(client, 403, '/api/auth/login', 'POST', credentials)
                    request = urllib.request.Request(url + '/api/auth/login', method='POST', data=json.dumps(credentials).encode(), headers={
                        'Content-Type': 'application/json', 'X-Forwarded-Proto': 'https', 'Origin': url.replace('http:', 'https:'),
                    })
                    if not trusted:
                        with self.assertRaises(urllib.error.HTTPError) as failure:
                            urllib.request.urlopen(request, timeout=5)
                        with failure.exception as response:
                            self.assertEqual(403, response.code)
                    else:
                        with urllib.request.urlopen(request, timeout=5) as response:
                            self.assertEqual(200, response.status)
                            self.assertIn('secure', response.headers['Set-Cookie'].lower())
                finally:
                    self.stop(server)

    def test_08_explicit_grants_survive_revocation_without_substitution(self):
        project = self.project()
        self.request(self.admin, 200, project + '/members', 'POST', {'username': 'member', 'role': 'member'})

        def connection(client, scope):
            return self.request(client, 201, project + '/connections', 'POST', {
                'name': 'service', 'scope': scope, 'provider': 'http', 'secret': secrets.token_urlsafe(24),
                'endpoint': 'http://fixture.test:8080',
            })['id']

        original = connection(self.admin, 'project')
        connection(self.member, 'personal')
        definition = graph([node('trigger'), node('approval'), node('http', config={'connection': 'service'})],
                           edge('trigger', 'approval'), edge('approval', 'http'))
        flow, path = self.publish(project, definition)
        before = len(Runner.calls)
        unbound = self.start(project, flow, client=self.member)
        self.wait_for(project, unbound['id'], 'waiting_approval')
        self.request(self.member, 200, f'{project}/runs/{unbound["id"]}/approve', 'POST', {'nodeId': 'approval', 'approved': True})
        waiting = self.wait_for(project, unbound['id'], 'waiting_connection')
        self.assertEqual(['service'], waiting['steps']['http']['output']['aliases'])
        self.assertEqual(before, len(Runner.calls))

        self.request(self.admin, 200, path + '/draft', 'PUT', {'graph': definition, 'revision': 1, 'connectionIds': {'service': original}})
        self.request(self.admin, 200, path + '/publish', 'POST', {'revision': 2})
        running = self.start(project, flow, client=self.member)
        self.wait_for(project, running['id'], 'waiting_approval')
        self.request(self.admin, 204, project + '/connections/' + original, 'DELETE')
        replacement = connection(self.admin, 'project')
        self.assertNotEqual(original, replacement)
        after_revocation = self.start(project, flow, client=self.member)
        trigger_secret = secrets.token_urlsafe(24)
        trigger = self.request(self.admin, 201, project + '/triggers', 'POST', {
            'name': 'Stale binding', 'provider': 'generic', 'flowId': flow['id'], 'secret': trigger_secret,
        })
        event = self.request(self.anonymous, 202, trigger['url'], 'POST', data={'title': 'External task'}, headers={
            'Authorization': 'Bearer ' + trigger_secret, 'X-Studio-Event-Id': 'external-task',
        })
        for run_id in (running['id'], after_revocation['id'], event['runId']):
            self.wait_for(project, run_id, 'waiting_approval')
            self.request(self.admin, 200, f'{project}/runs/{run_id}/approve', 'POST', {'nodeId': 'approval', 'approved': True})
            self.wait_for(project, run_id, 'waiting_connection')
        self.assertEqual(before, len(Runner.calls))
        self.request(self.admin, 200, f'{project}/runs/{running["id"]}/cancel', 'POST')
        restarted = self.request(self.admin, 201, f'{project}/runs/{running["id"]}/restart', 'POST', {'requestId': str(uuid.uuid4())})
        self.wait_for(project, restarted['id'], 'waiting_approval')
        self.request(self.admin, 200, f'{project}/runs/{restarted["id"]}/approve', 'POST', {'nodeId': 'approval', 'approved': True})
        self.wait_for(project, restarted['id'], 'waiting_connection')
        resume = f'{project}/runs/{restarted["id"]}/resume'
        self.request(self.admin, 400, resume, 'POST', {'connectionIds': {'service': original}})
        self.request(self.admin, 200, resume, 'POST', {'connectionIds': {}})
        self.wait_for(project, restarted['id'], 'waiting_connection')
        self.assertEqual(before, len(Runner.calls))
        self.request(self.admin, 200, resume, 'POST', {'connectionIds': {'service': replacement}})
        self.wait_for(project, restarted['id'], 'succeeded')
        self.assertEqual(replacement, Runner.calls[-1]['connections'][0]['id'])

    def test_09_stale_approval_cannot_approve_a_later_node(self):
        project = self.project()
        flow, _ = self.publish(project, graph([node('trigger'), node('first', 'approval'), node('second', 'approval')],
                                             edge('trigger', 'first'), edge('first', 'second')))
        run = self.start(project, flow)
        approve = f'{project}/runs/{run["id"]}/approve'
        first = self.wait_for(project, run['id'], 'waiting_approval')
        self.assertEqual('first', first['pendingNodeId'])
        self.request(self.admin, 400, approve, 'POST', {'approved': True})
        self.request(self.admin, 200, approve, 'POST', {'nodeId': 'first', 'approved': True})
        second = self.wait_for(project, run['id'], 'waiting_approval')
        self.assertEqual('second', second['pendingNodeId'])
        self.request(self.admin, 409, approve, 'POST', {'nodeId': 'first', 'approved': True})
        unchanged = self.wait_for(project, run['id'], 'waiting_approval')
        self.assertEqual('second', unchanged['pendingNodeId'])
        self.assertEqual(['first'], list(unchanged['approvals']))
        self.request(self.admin, 200, approve, 'POST', {'nodeId': 'second', 'approved': True})
        self.wait_for(project, run['id'], 'succeeded')

    def test_10_later_coder_requires_another_test_and_review(self):
        project = self.project()
        nodes = [node('trigger'), node('coder-1', 'coder'), node('test-1', 'test'), node('review-1', 'reviewer'),
                 node('coder-2', 'coder'), node('deliver')]
        edges = [edge(left['id'], right['id']) for left, right in zip(nodes, nodes[1:])]
        for stale_nodes in (nodes, [*nodes[:3], nodes[4], nodes[3], nodes[5]]):
            stale_edges = [edge(left['id'], right['id']) for left, right in zip(stale_nodes, stale_nodes[1:])]
            invalid = self.request(self.admin, 201, project + '/flows', 'POST', {'name': 'Stale checkout', 'graph': graph(stale_nodes, *stale_edges)})
            self.request(self.admin, 400, f'{project}/flows/{invalid["id"]}/publish', 'POST', {'revision': 1})
        flow, _ = self.publish(project, graph(nodes, *edges, edge('review-1', 'deliver')))
        before = len(Runner.calls)
        run = self.start(project, flow)
        failed = self.wait_for(project, run['id'], 'failed')
        self.assertIn('latest successful coder', failed['steps']['deliver']['output']['summary'])
        self.assertEqual(['coder-1', 'test-1', 'review-1', 'coder-2'], [call['node']['id'] for call in Runner.calls[before:]])
        retest = [node('test-2', 'test'), node('review-2', 'reviewer')]
        new_edges = edges[:-1] + [edge('coder-2', 'test-2'), edge('test-2', 'review-2'), edge('review-2', 'deliver')]
        flow, _ = self.publish(project, graph(nodes + retest, *new_edges))
        run = self.start(project, flow)
        self.wait_for(project, run['id'], 'succeeded')
        self.assertEqual(['coder-2', 'test-2', 'review-2', 'deliver'], [call['node']['id'] for call in Runner.calls[-4:]])

    def test_11_http_body_uses_transformed_ancestor_after_approval(self):
        project = self.project()
        transformed = {'outbound': [{'summary': 'transformed', 'ok': True}]}

        def definition(config):
            return graph([node('trigger'), node('transform', config={'value': transformed}), node('approval'), node('http', config=config)],
                         edge('trigger', 'transform'), edge('transform', 'approval'), edge('approval', 'http'))

        config = {'method': 'POST', 'url': 'http://fixture.test:8080/submit', 'bodyFrom': {'source': 'transform', 'path': 'outbound.0'}}
        flow, _ = self.publish(project, definition(config))
        run = self.start(project, flow, {'summary': 'original input'})
        before = len(Runner.calls)
        self.wait_for(project, run['id'], 'waiting_approval')
        self.assertEqual(before, len(Runner.calls))
        self.request(self.admin, 200, f'{project}/runs/{run["id"]}/approve', 'POST', {'nodeId': 'approval', 'approved': True})
        finished = self.wait_for(project, run['id'], 'succeeded')
        self.assertEqual(transformed['outbound'][0], Runner.calls[-1]['node']['config']['body'])
        self.assertEqual(config, finished['graph']['nodes'][-1]['config'])
        for bad in ({**config, 'body': None}, {**config, 'bodyFrom': {'source': 'http'}}):
            draft = self.request(self.admin, 201, project + '/flows', 'POST', {'name': 'Invalid body binding', 'graph': definition(bad)})
            self.request(self.admin, 400, f'{project}/flows/{draft["id"]}/publish', 'POST', {'revision': 1})
        flow, _ = self.publish(project, definition({**config, 'bodyFrom': {'source': 'transform', 'path': 'missing'}}))
        run = self.start(project, flow)
        self.wait_for(project, run['id'], 'waiting_approval')
        before = len(Runner.calls)
        self.request(self.admin, 200, f'{project}/runs/{run["id"]}/approve', 'POST', {'nodeId': 'approval', 'approved': True})
        failed = self.wait_for(project, run['id'], 'failed')
        self.assertIn('body selection is unavailable', failed['steps']['http']['output']['summary'])
        self.assertEqual(before, len(Runner.calls))

    def test_12_start_uses_published_snapshot_when_draft_differs(self):
        project = self.project()
        published_graph = graph([node('trigger')])
        flow, path = self.publish(project, published_graph)
        draft_graph = graph([node('trigger'), node('change', 'transform', {'value': 'new draft'})], edge('trigger', 'change'))
        draft = self.request(self.admin, 200, path + '/draft', 'PUT', {'graph': draft_graph, 'revision': 1})
        self.assertEqual(draft_graph, draft['graph'])
        self.request(self.member, 404, path + '/published')
        self.request(self.admin, 200, project + '/members', 'POST', {'username': 'member', 'role': 'member'})
        current = self.request(self.member, 200, path + '/published')
        self.assertEqual({'version': 1, 'graph': published_graph, 'connectionIds': {},
                          'source': {'kind': 'local', 'location': 'approved', 'ref': None}, 'deliveryConnectionRequired': [],
                          'deliveryConnections': []}, current)
        self.assertEqual(draft_graph, self.request(self.member, 200, path)['graph'])
        request = {'flowId': flow['id'], 'expectedVersion': current['version']}
        with self.member_as_owner(project):
            old_run = self.request(self.member, 201, project + '/runs', 'POST', request)
        completed = self.wait_for(project, old_run['id'], 'succeeded')
        self.assertEqual(published_graph, completed['graph'])
        self.request(self.admin, 200, path + '/publish', 'POST', {'revision': draft['revision']})
        with self.member_as_owner(project):
            self.request(self.member, 409, project + '/runs', 'POST', request)
        current = self.request(self.member, 200, path + '/published')
        self.assertEqual(2, current['version'])
        self.assertEqual(draft_graph, current['graph'])

    def profile_connection(self, project, name, provider, endpoint=None, scope='project', secret='fixture-profile-secret'):
        return self.request(self.admin, 201, project + '/connections', 'POST', {
            'name': name, 'provider': provider, 'scope': scope, 'endpoint': endpoint, 'secret': secret,
        })

    def test_13_agent_profile_scope_crud_and_runner_checks(self):
        project = self.project()
        resource = project + '/agent-profiles'
        self.assertEqual([], self.request(self.admin, 200, resource))
        self.request(self.member, 404, resource)
        self.request(self.admin, 200, project + '/members', 'POST', {'username': 'member', 'role': 'member'})
        model = self.profile_connection(project, 'Claude for the project', 'claude')
        personal = self.profile_connection(project, 'Personal Claude', 'claude', scope='personal')
        github = self.profile_connection(project, 'GitHub MCP', 'mcp', 'https://api.githubcopilot.com')
        self.request(self.admin, 400, project + '/connections', 'POST', {
            'name': 'MCP origin as HTTP', 'provider': 'http', 'scope': 'project', 'secret': 'test-token',
            'endpoint': 'https://api.githubcopilot.com',
        })
        self.request(self.admin, 400, project + '/connections', 'POST', {
            'name': 'MCP origin as model', 'provider': 'claude', 'scope': 'project', 'secret': 'test-token',
            'endpoint': 'https://api.githubcopilot.com',
        })
        server = {'name': 'GitHub', 'url': 'https://api.githubcopilot.com/mcp/', 'connectionId': github['id'], 'tools': ['library.lookup']}
        spec = {
            'name': 'API reviewer', 'role': 'reviewer', 'agent': 'claude', 'instructions': 'Use the supplied skill.',
            'model': 'fixture-claude', 'connectionId': model['id'],
            'skills': [{'name': 'API checks', 'content': '# Verify the failure response'}], 'mcpServers': [server],
        }
        self.request(self.member, 403, resource, 'POST', spec)
        self.request(self.admin, 400, resource, 'POST', {**spec, 'connectionId': personal['id']})
        self.request(self.admin, 400, resource, 'POST', {**spec, 'connectionId': github['id']})
        for url in ('https://unknown.test/mcp', 'https://api.githubcopilot.com/mcp?key=one',
                    'https://learn.microsoft.com/api/mcp'):
            self.request(self.admin, 400, resource, 'POST', {**spec, 'mcpServers': [{**server, 'url': url}]})
        self.request(self.admin, 400, resource, 'POST', {**spec, 'mcpServers': [{**server, 'tools': ['*']}]})
        profile = self.request(self.admin, 201, resource, 'POST', spec)
        path = resource + '/' + profile['id']
        self.assertEqual({**spec, 'id': profile['id'], 'revision': 1}, profile)
        self.assertEqual([profile], self.request(self.member, 200, resource))
        self.assertEqual(profile, self.request(self.member, 200, path))
        self.request(self.member, 403, path, 'PUT', {**spec, 'revision': 1})
        self.request(self.member, 403, path, 'DELETE')
        before = len(Runner.calls)
        self.request(self.member, 403, path + '/test', 'POST', {'revision': 1})
        self.request(self.member, 403, resource + '/discover', 'POST', {'url': 'https://learn.microsoft.com/api/mcp'})
        self.request(self.admin, 400, resource + '/discover', 'POST', {'url': 'https://unknown.test/mcp'})
        self.request(self.admin, 400, resource + '/discover', 'POST', {'url': 'https://learn.microsoft.com/api/mcp', 'connectionId': github['id']})
        self.assertEqual(before, len(Runner.calls))
        discovered = self.request(self.admin, 200, resource + '/discover', 'POST', {'url': 'https://learn.microsoft.com/api/mcp'})
        self.assertEqual({'tools': ['library.lookup', 'library.publish']}, discovered)
        self.assertEqual([], Runner.calls[-1]['connections'])
        self.assertNotIn('source', Runner.calls[-1])
        checked = self.request(self.admin, 200, path + '/test', 'POST', {'revision': 1})
        self.assertEqual({'ok': True, 'tools': {'GitHub': ['library.lookup']}}, checked)
        call = Runner.calls[-1]
        self.assertEqual('profile-test', call['node']['type'])
        self.assertEqual({'profile-model': model['id'], 'profile-mcp-0': github['id']},
                         {grant['name']: grant['id'] for grant in call['connections']})
        self.assertNotIn('profileBindings', call['node']['config'])

        rejected = self.profile_connection(project, 'Rejected key', 'claude', secret='rejected-profile-secret')
        updated = self.request(self.admin, 200, path, 'PUT', {**spec, 'revision': 1, 'connectionId': rejected['id']})
        self.assertEqual(2, updated['revision'])
        self.request(self.admin, 409, path, 'PUT', {**spec, 'revision': 1})
        self.request(self.admin, 409, path + '/test', 'POST', {'revision': 1})
        rejection = self.request(self.admin, 422, path + '/test', 'POST', {'revision': 2})
        self.assertNotIn('rejected-profile-secret', json.dumps(rejection))
        self.request(self.admin, 204, path, 'DELETE')
        self.request(self.admin, 404, path)

    def test_14_profile_snapshot_controls_run_and_ignores_alias_overrides(self):
        project = self.project()
        model = self.profile_connection(project, 'Original model', 'claude', secret='original-model-secret')
        replacement = self.profile_connection(project, 'Other model', 'claude', secret='replacement-model-secret')
        service = self.profile_connection(project, 'Lookup', 'http', 'http://fixture.test:8080', secret='original-mcp-secret')
        spec = {
            'name': 'Initial review profile', 'agent': 'claude', 'role': 'reviewer', 'connectionId': model['id'],
            'model': 'original-model', 'instructions': 'Review without editing.',
            'skills': [{'name': 'Read', 'content': '# Verify evidence'}],
            'mcpServers': [{'name': 'Library', 'url': 'http://fixture.test:8080/mcp', 'connectionId': service['id'], 'tools': ['lookup']}],
        }
        profile = self.request(self.admin, 201, project + '/agent-profiles', 'POST', spec)
        profile_path = project + '/agent-profiles/' + profile['id']
        config = {'prompt': 'Inspect checkout.', 'profileId': profile['id'], 'profileRevision': 1,
                  'agent': 'copilot', 'model': 'untrusted-inline', 'connection': 'untrusted-inline'}
        definition = graph([node('trigger'), node('reviewer', config=config)], edge('trigger', 'reviewer'))
        forged = graph([node('trigger'), node('reviewer', config={**config, 'profileBindings': {'profile-model': replacement['id']}})],
                       edge('trigger', 'reviewer'))
        self.request(self.admin, 400, project + '/flows', 'POST', {'name': 'Forged', 'graph': forged})
        wrong_role = graph([node('trigger'), node('coder', config=config)], edge('trigger', 'coder'))
        wrong = self.request(self.admin, 201, project + '/flows', 'POST', {'name': 'Wrong role', 'graph': wrong_role})
        self.request(self.admin, 400, project + '/flows/' + wrong['id'] + '/publish', 'POST', {'revision': 1})
        other = self.project()
        foreign = self.request(self.admin, 201, other + '/flows', 'POST', {'name': 'Foreign profile', 'graph': definition})
        self.request(self.admin, 409, other + '/flows/' + foreign['id'] + '/publish', 'POST', {'revision': 1})
        flow, flow_path = self.publish(project, definition)
        visible = self.request(self.admin, 200, flow_path + '/published')
        self.assertEqual({'prompt': 'Inspect checkout.', 'profileId': profile['id'], 'profileRevision': 1,
                          'agent': 'claude', 'model': 'original-model', 'profile': {'name': 'Initial review profile'}},
                         visible['graph']['nodes'][1]['config'])
        self.assertEqual(config, self.request(self.admin, 200, flow_path)['graph']['nodes'][1]['config'])

        updated = self.request(self.admin, 200, profile_path, 'PUT', {
            **spec, 'revision': 1, 'name': 'New review profile', 'model': 'new-model', 'connectionId': replacement['id'],
        })
        draft = self.request(self.admin, 200, flow_path + '/draft', 'PUT', {'graph': definition, 'revision': flow['revision']})
        self.request(self.admin, 409, flow_path + '/publish', 'POST', {'revision': draft['revision']})
        self.request(self.admin, 200, project + '/members', 'POST', {'username': 'member', 'role': 'member'})
        with self.member_as_owner(project):
            run = self.request(self.member, 201, project + '/runs', 'POST', {
                'flowId': flow['id'], 'connectionIds': {'profile-model': replacement['id'], 'profile-mcp-0': replacement['id']},
            })
        completed = self.wait_for(project, run['id'], 'succeeded', self.member)
        self.assertEqual(visible['graph'], completed['graph'])
        call = next(call for call in reversed(Runner.calls) if call['runId'] == run['id'])
        self.assertEqual({'profile-model': model['id'], 'profile-mcp-0': service['id']},
                         {grant['name']: grant['id'] for grant in call['connections']})
        self.assertEqual('claude', call['node']['config']['agent'])
        self.assertEqual('original-model', call['node']['config']['model'])
        self.assertEqual(spec['skills'], call['node']['config']['profile']['skills'])
        self.assertEqual(['lookup'], call['node']['config']['profile']['mcpServers'][0]['tools'])
        self.assertNotIn('profileBindings', call['node']['config'])
        self.assertNotIn('original-model-secret', json.dumps(completed))

        config['profileRevision'] = updated['revision']
        fresh = self.request(self.admin, 200, flow_path + '/draft', 'PUT', {'graph': definition, 'revision': draft['revision']})
        self.request(self.admin, 200, flow_path + '/publish', 'POST', {'revision': fresh['revision']})
        self.request(self.admin, 204, profile_path, 'DELETE')
        next_run = self.start(project, flow)
        self.wait_for(project, next_run['id'], 'succeeded')
        call = next(call for call in reversed(Runner.calls) if call['runId'] == next_run['id'])
        self.assertEqual(replacement['id'], next(grant['id'] for grant in call['connections'] if grant['name'] == 'profile-model'))
        self.request(self.admin, 204, project + '/connections/' + replacement['id'], 'DELETE')
        revoked = self.start(project, flow)
        failed = self.wait_for(project, revoked['id'], 'failed')
        self.assertIn('revoked', failed['steps']['reviewer']['output']['summary'])
        self.assertFalse(any(call['runId'] == revoked['id'] for call in Runner.calls))

    def test_15_rejected_profile_with_a_source_binding_requires_republish_but_source_can_resume(self):
        project = self.project()
        rejected_model = self.profile_connection(project, 'Rejected model', 'claude', secret='rejected-profile-secret')
        working_model = self.profile_connection(project, 'Working model', 'claude')
        rejected_source = self.profile_connection(project, 'Rejected Git', 'github', secret='rejected-source-secret')
        working_source = self.profile_connection(project, 'Working Git', 'github')
        for model, source, expected in ((rejected_model, working_source, 'failed'), (working_model, rejected_source, 'waiting_connection')):
            with self.subTest(expected=expected):
                profile = self.request(self.admin, 201, project + '/agent-profiles', 'POST', {
                    'name': model['name'], 'role': 'reviewer', 'agent': 'claude', 'connectionId': model['id'],
                })
                config = {'profileId': profile['id'], 'profileRevision': 1, 'sourceConnection': 'source'}
                definition = graph([node('trigger'), node('reviewer', config=config)], edge('trigger', 'reviewer'))
                flow, _ = self.publish(project, definition)
                run = self.request(self.admin, 201, project + '/runs', 'POST', {
                    'flowId': flow['id'], 'connectionIds': {'source': source['id']},
                })
                response = self.wait_for(project, run['id'], expected)
                run_path = f'{project}/runs/{run["id"]}'
                output = response['steps']['reviewer']['output']
                if expected == 'waiting_connection':
                    self.assertEqual('The source connection was rejected.', output['summary'])
                    self.request(self.admin, 200, run_path + '/resume', 'POST', {'connectionIds': {'source': working_source['id']}})
                    self.wait_for(project, run['id'], 'succeeded')
                else:
                    self.assertIn('republish', output['summary'])
                    self.assertNotIn('rejected-profile-secret', json.dumps(response))
                    self.request(self.admin, 409, run_path + '/resume', 'POST', {'connectionIds': {'source': working_source['id']}})


    def test_16_device_login_is_personal_idempotent_and_usable_as_a_native_grant(self):
        project = self.project()
        logins = project + '/device-logins'
        args = {'provider': 'codex', 'name': 'My ChatGPT'}
        self.request(self.anonymous, 401, logins, 'POST', args)
        self.request(self.member, 404, logins, 'POST', args)
        self.request(self.admin, 400, logins, 'POST', {**args, 'provider': 'claude'})
        self.request(self.admin, 200, project + '/members', 'POST', {'username': 'member', 'role': 'member'})
        pending = self.request(self.member, 201, logins, 'POST', args)
        self.assertEqual('pending', pending['status'])
        self.assertEqual('https://auth.openai.com/codex/device', pending['verificationUrl'])
        self.assertEqual('DEMO-CODE', pending['userCode'])
        self.assertNotIn('connection', pending)
        self.assertEqual([], self.request(self.member, 200, project + '/connections'))
        attempt = logins + '/' + pending['id']
        self.request(self.admin, 404, attempt + '/poll', 'POST')
        self.request(self.admin, 404, attempt, 'DELETE')
        other_project = self.project()
        self.request(self.admin, 200, other_project + '/members', 'POST', {'username': 'member', 'role': 'member'})
        self.request(self.member, 404, other_project + '/device-logins/' + pending['id'] + '/poll', 'POST')
        key = (project.rsplit('/', 1)[-1], pending['id'])
        Runner.device_accounts[key] = {'status': 'unavailable'}
        self.assertEqual('pending', self.request(self.member, 200, attempt + '/poll', 'POST')['status'])
        Runner.device_accounts[key] = {'status': 'connected', 'accessToken': 'secret-from-fixture'}
        def poll():
            return self.request(self.member, 200, attempt + '/poll', 'POST')
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
            future = workers.submit(poll)
            connected = workers.submit(poll)
            self.assertEqual(future.result(), connected.result())
            connected = connected.result()
        self.assertEqual({
            'id': pending['id'], 'name': args['name'], 'provider': 'codex', 'scope': 'personal',
            'endpoint': None, 'authMode': 'device',
        }, connected['connection'])
        self.assertEqual({'id', 'status', 'connection'}, set(connected))
        self.request(self.member, 409, attempt, 'DELETE')
        self.assertEqual([], self.request(self.admin, 200, project + '/connections'))
        self.assertEqual([connected['connection']], self.request(self.member, 200, project + '/connections'))

        definition = graph([node('trigger'), node('reviewer', config={'agent': 'codex', 'connection': 'review-account'})],
                           edge('trigger', 'reviewer'))
        flow, _ = self.publish(project, definition)
        self.request(self.admin, 400, project + '/runs', 'POST', {
            'flowId': flow['id'], 'connectionIds': {'review-account': pending['id']},
        })
        # Even a key with the same bytes as a native handle remains a key.
        literal = self.request(self.member, 201, project + '/connections', 'POST', {
            'name': 'Literal key', 'provider': 'codex', 'scope': 'personal', 'secret': pending['id'],
        })
        self.assertEqual('key', literal['authMode'])
        for connection, mode in ((connected['connection'], 'device'), (literal, 'key')):
            with self.member_as_owner(project):
                run = self.request(self.member, 201, project + '/runs', 'POST', {
                    'flowId': flow['id'], 'connectionIds': {'review-account': connection['id']},
                })
            finished = self.wait_for(project, run['id'], 'succeeded', self.member)
            call = next(call for call in Runner.calls if call['runId'] == run['id'])
            self.assertEqual([{
                'id': connection['id'], 'provider': 'codex', 'name': 'review-account', 'scope': 'personal',
                'endpoint': None, 'secret': pending['id'], 'authMode': mode,
            }], call['connections'])
            self.assertNotIn('secret-from-fixture', json.dumps(finished))
        self.request(self.admin, 404, project + '/connections/' + pending['id'], 'DELETE')
        Runner.temporary_forget_failures.add(key)
        self.request(self.member, 204, project + '/connections/' + pending['id'], 'DELETE')
        self.assertEqual([literal], self.request(self.member, 200, project + '/connections'))
        self.assertEqual('expired', self.request(self.member, 200, attempt + '/poll', 'POST')['status'])
        deadline = time.monotonic() + 16
        while key in Runner.device_accounts and time.monotonic() < deadline:
            time.sleep(.1)
        self.assertNotIn(key, Runner.device_accounts)
        self.assertEqual(2, Runner.device_calls.count(('/accounts/forget', key, 'codex')))

    def test_17_device_login_rejects_untrusted_urls_bounds_pending_attempts_and_releases_cancelled_slots(self):
        project = self.project()
        logins = project + '/device-logins'
        def start(index, status=201):
            return self.request(self.admin, status, logins, 'POST', {'provider': 'copilot', 'name': f'Copilot {index}'})
        pending = [start(index) for index in range(3)]
        start(3, 429)
        attempt = lambda item: logins + '/' + item['id']
        self.request(self.admin, 204, attempt(pending[0]), 'DELETE')
        self.assertEqual('expired', self.request(self.admin, 200, attempt(pending[0]) + '/poll', 'POST')['status'])
        pending[0] = start(3)
        self.assertEqual('https://github.com/login/device', pending[0]['verificationUrl'])
        key = (project.rsplit('/', 1)[-1], pending[0]['id'])
        Runner.device_accounts[key] = {
            'status': 'pending', 'verificationUrl': 'https://invalid.example/login?token=unsafe', 'userCode': 'SHOULD-NOT-LEAK',
        }
        reply = self.request(self.admin, 200, attempt(pending[0]) + '/poll', 'POST')
        self.assertEqual({'id': pending[0]['id'], 'status': 'failed'}, reply)
        self.assertEqual([], self.request(self.admin, 200, project + '/connections'))
        for item in pending:
            self.request(self.admin, 204, attempt(item), 'DELETE')


    def test_18_removing_membership_retires_only_that_members_device_connections(self):
        project = self.project()
        other_project = self.project()
        member_data = {'username': 'member', 'role': 'member'}
        member = self.request(self.admin, 200, project + '/members', 'POST', member_data)
        self.request(self.admin, 200, other_project + '/members', 'POST', member_data)
        legacy = self.request(self.member, 201, project + '/connections', 'POST', {
            'name': 'Member API key', 'provider': 'codex', 'scope': 'personal', 'secret': 'test-key',
        })
        shared = self.request(self.admin, 201, project + '/connections', 'POST', {
            'name': 'Shared API key', 'provider': 'claude', 'scope': 'project', 'secret': 'test-shared-key',
        })

        def start(path, name, provider):
            return self.request(self.member, 201, path + '/device-logins', 'POST', {'name': name, 'provider': provider})

        def authorize(path, login):
            key = (path.rsplit('/', 1)[-1], login['id'])
            Runner.device_accounts[key] = {'status': 'connected'}
            return self.request(self.member, 200, path + '/device-logins/' + login['id'] + '/poll', 'POST')['connection']

        linked = authorize(project, start(project, 'My Codex', 'codex'))
        pending = start(project, 'My Copilot', 'copilot')
        untouched = authorize(other_project, start(other_project, 'Other Codex', 'codex'))
        self.request(self.admin, 204, project + '/members/' + member['id'], 'DELETE')
        self.request(self.member, 404, project + '/device-logins/' + pending['id'] + '/poll', 'POST')
        self.request(self.member, 404, project + '/connections')
        self.request(self.admin, 200, project + '/members', 'POST', member_data)
        visible = self.request(self.member, 200, project + '/connections')
        self.assertCountEqual([shared, legacy], visible)
        for login in (linked, pending):
            reply = self.request(self.member, 200, project + '/device-logins/' + login['id'] + '/poll', 'POST')
            self.assertEqual({'id': login['id'], 'status': 'expired'}, reply)
        self.assertEqual([untouched], self.request(self.member, 200, other_project + '/connections'))

        project_id = project.rsplit('/', 1)[-1]
        retired = {(project_id, linked['id']), (project_id, pending['id'])}
        deadline = time.monotonic() + 16
        while retired.intersection(Runner.device_accounts) and time.monotonic() < deadline:
            time.sleep(.1)
        self.assertFalse(retired.intersection(Runner.device_accounts))
        self.assertIn((other_project.rsplit('/', 1)[-1], untouched['id']), Runner.device_accounts)

    def test_19_disconnect_releases_the_only_database_connection_before_forget(self):
        project = self.project()
        login = self.request(self.admin, 201, project + '/device-logins', 'POST', {
            'name': 'Single pool entry', 'provider': 'codex',
        })
        key = (project.rsplit('/', 1)[-1], login['id'])
        Runner.device_accounts[key] = {'status': 'connected'}
        self.request(self.admin, 200, project + '/device-logins/' + login['id'] + '/poll', 'POST')
        with socket.socket() as port:
            port.bind(('127.0.0.1', 0))
            url = f'http://127.0.0.1:{port.getsockname()[1]}'
        env = {
            **self.env, 'ASPNETCORE_URLS': url,
            'STUDIO_DATABASE': self.env['STUDIO_DATABASE'].rstrip(';') + ';Maximum Pool Size=1;Timeout=2',
        }
        with tempfile.TemporaryFile() as log:
            server = subprocess.Popen(self.command, env=env, stdout=log, stderr=subprocess.STDOUT)
            try:
                client = Client(url)
                for _ in range(50):
                    try:
                        if client.call('/healthz')[0] == 200:
                            break
                    except urllib.error.URLError:
                        pass
                    time.sleep(.1)
                else:
                    log.seek(0)
                    self.fail(log.read().decode())
                self.request(client, 200, '/api/auth/login', 'POST', {
                    'username': 'studio-admin', 'password': 'studio-fixture-password-long',
                })
                self.request(client, 204, project + '/connections/' + login['id'], 'DELETE')
                self.assertEqual([], self.request(client, 200, project + '/connections'))
                self.assertNotIn(key, Runner.device_accounts)
            finally:
                self.stop(server)

    def test_20_runner_capacity_rejection_releases_reservation_but_ambiguous_start_can_recover(self):
        project = self.project()
        logins = project + '/device-logins'
        args = {'provider': 'copilot', 'name': 'Personal Copilot'}
        Runner.next_device_start_response = 409
        response = self.request(self.admin, 429, logins, 'POST', args)
        self.assertNotIn('internal-helper-limit', str(response))

        # A retry may reuse the name. HTTP 503 leaves the attempt pollable because the runner might have started.
        Runner.next_device_start_response = 503
        pending = self.request(self.admin, 201, logins, 'POST', args)
        self.assertEqual({'id', 'status'}, set(pending))
        self.assertEqual('pending', pending['status'])
        attempt = logins + '/' + pending['id']
        status = self.request(self.admin, 200, attempt + '/poll', 'POST')
        self.assertEqual('https://github.com/login/device', status['verificationUrl'])
        self.assertEqual('DEMO-CODE', status['userCode'])
        self.request(self.admin, 204, attempt, 'DELETE')


    def test_21_native_planning_saves_an_editable_unpublished_validated_draft_and_personal_defaults(self):
        project = self.project()
        self.request(self.admin, 200, project + '/members', 'POST', {'username': 'member', 'role': 'member'})
        connection = self.request(self.member, 201, project + '/connections', 'POST', {
            'name': 'Personal Claude', 'provider': 'claude', 'scope': 'personal', 'secret': 'weather-test-key',
        })
        plan = {
            'name': 'WeatherForecast draft',
            'steps': [
                {'type': 'coder', 'label': 'Create API', 'prompt': 'Implement WeatherForecast.', 'command': 'ignored'},
                {'type': 'test', 'label': 'Validate HTTP', 'recipe': 'ignored'},
                {'type': 'reviewer', 'label': 'Review diff', 'prompt': 'Check the tests.'},
                {'type': 'approval', 'label': 'Wait for review', 'prompt': 'Approve delivery?'},
                {'type': 'deliver', 'label': 'Export patch', 'mode': 'ignored'},
            ],
        }
        Runner.plan_response = lambda _: (200, plan)
        path = project + '/flows/generate'
        body = {'brief': 'Create a WeatherForecast .NET API.', 'model': 'fixture-model', 'connectionId': connection['id']}
        before = len(Runner.calls)
        draft = self.request(self.member, 201, path, 'POST', body)
        self.assertEqual(len(Runner.calls), before)
        self.assertIsNone(draft['publishedVersion'])
        self.assertEqual('WeatherForecast draft', draft['name'])
        self.assertEqual({'planner-agent': connection['id']}, draft['connectionIds'])
        self.assertEqual({}, self.request(self.admin, 200, project + '/flows/' + draft['id'])['connectionIds'])
        nodes = draft['graph']['nodes']
        self.assertEqual(['trigger', 'coder', 'test', 'reviewer', 'approval', 'deliver'], [node['type'] for node in nodes])
        self.assertEqual({
            'agent': 'claude', 'execution': 'agent', 'interaction': 'autonomous', 'connection': 'planner-agent', 'model': 'fixture-model', 'prompt': 'Implement WeatherForecast.',
            'taskBrief': body['brief'],
        }, nodes[1]['config'])
        self.assertEqual({'recipe': 'project'}, nodes[2]['config'])
        self.assertEqual({'mode': 'diff'}, nodes[-1]['config'])
        self.assertEqual({'source': 'step-4', 'target': 'step-5', 'when': 'true'}, draft['graph']['edges'][-1])
        call = Runner.plan_calls[-1]
        self.assertEqual(project.rsplit('/', 1)[-1], call['projectId'])
        self.assertEqual(body['brief'], call['brief'])
        self.assertEqual(body['model'], call['model'])
        self.assertEqual(connection['id'], call['connection']['id'])
        self.assertEqual('weather-test-key', call['connection']['secret'])
        self.assertNotIn('weather-test-key', json.dumps(draft))

        shared = self.request(self.admin, 201, project + '/connections', 'POST', {
            'name': 'Shared Codex', 'provider': 'codex', 'scope': 'project', 'secret': 'shared-weather-key',
        })
        body['connectionId'] = shared['id']
        member_draft = self.request(self.member, 201, path, 'POST', body)
        self.assertEqual({'planner-agent': shared['id']}, member_draft['connectionIds'])
        self.assertEqual({}, self.request(self.admin, 200, project + '/flows/' + member_draft['id'])['connectionIds'])
        edited = self.request(self.member, 200, project + '/flows/' + member_draft['id'] + '/draft', 'PUT', {
            'graph': member_draft['graph'], 'revision': member_draft['revision'],
            'connectionIds': {'planner-agent': shared['id']},
        })
        self.request(self.member, 403, project + '/flows/' + member_draft['id'] + '/publish', 'POST', {
            'revision': edited['revision'],
        })
        # Draft bindings are per user, so the owner binds the shared connection before publishing the member's draft.
        owner_edit = self.request(self.admin, 200, project + '/flows/' + member_draft['id'] + '/draft', 'PUT', {
            'graph': edited['graph'], 'revision': edited['revision'], 'connectionIds': {'planner-agent': shared['id']},
        })
        published = self.request(self.admin, 200, project + '/flows/' + member_draft['id'] + '/publish', 'POST', {
            'revision': owner_edit['revision'],
        })
        self.assertEqual({'planner-agent': shared['id']}, published['connectionIds'])
        self.assertEqual({'planner-agent': shared['id']},
                         self.request(self.admin, 200, project + '/flows/' + member_draft['id'] + '/published')['connectionIds'])
        owner_draft = self.request(self.admin, 201, path, 'POST', body)
        self.assertEqual({'planner-agent': shared['id']}, owner_draft['connectionIds'])
        self.assertIsNone(owner_draft['publishedVersion'])

    def test_22_planning_rejects_unauthorized_input_invalid_plans_and_revoked_connections_without_a_draft(self):
        project = self.project()
        self.request(self.admin, 200, project + '/members', 'POST', {'username': 'member', 'role': 'member'})
        personal = self.request(self.admin, 201, project + '/connections', 'POST', {
            'name': 'Private Codex', 'provider': 'codex', 'scope': 'personal', 'secret': 'fixture-planning-secret',
        })
        path = project + '/flows/generate'
        body = {'brief': 'Create a draft', 'connectionId': personal['id']}
        before = len(Runner.plan_calls)
        self.request(self.anonymous, 401, path, 'POST', body)
        self.request(self.member, 400, path, 'POST', body)
        self.request(self.admin, 400, path, 'POST', {**body, 'brief': 'x' * 4001})
        self.request(self.admin, 400, path, 'POST', {**body, 'model': 'x' * 161})
        self.assertEqual(before, len(Runner.plan_calls))

        invalid_steps = [
            [{'type': 'http', 'label': 'Unexpected network request'}],
            [{'type': 'coder', 'label': 'Build'}, {'type': 'deliver', 'label': 'Bypass testing and review'}],
            [{'type': 'deliver', 'label': 'Bypasses validation and review'}],
            [{'type': 'coder', 'label': 'Leaked fixture-planning-secret'}],
        ]
        for steps in invalid_steps:
            Runner.plan_response = lambda _, steps=steps: (200, {'name': 'Invalid', 'steps': steps})
            result = self.request(self.admin, 502, path, 'POST', body)
            self.assertNotIn('fixture-planning-secret', str(result))
        for runner_status, expected in ((400, 400), (422, 422), (409, 429), (504, 504)):
            Runner.plan_response = lambda _, status=runner_status: (status, {'error': 'fixture-planning-secret'})
            result = self.request(self.admin, expected, path, 'POST', body)
            self.assertNotIn('fixture-planning-secret', str(result))

        entered, release = threading.Event(), threading.Event()
        def delayed_plan(_):
            entered.set()
            release.wait(5)
            return 200, {'name': 'Ready after removal', 'steps': [{'type': 'coder', 'label': 'Create files'}]}
        Runner.plan_response = delayed_plan
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as workers:
            pending = workers.submit(self.admin.call, path, 'POST', body)
            try:
                self.assertTrue(entered.wait(3))
                self.request(self.admin, 204, project + '/connections/' + personal['id'], 'DELETE')
            finally:
                release.set()
            self.assertEqual(409, pending.result()[0])
        self.assertEqual([], self.request(self.admin, 200, project + '/flows'))

    def test_23_empty_sources_are_canonical_and_run_history_keeps_the_original_source(self):
        for invalid in ({'kind': 'empty', 'location': 'elsewhere'}, {'kind': 'empty', 'ref': 'main'}):
            self.request(self.admin, 400, '/api/projects', 'POST', {'name': 'Invalid', 'source': invalid})
        empty = self.request(self.admin, 201, '/api/projects', 'POST', {'name': 'Fresh app', 'source': {'kind': 'empty'}})
        source = {'kind': 'empty', 'location': '', 'ref': None}
        self.assertEqual(source, empty['source'])
        project = '/api/projects/' + empty['id']
        flow, _ = self.publish(project, graph([node('trigger')]))
        run = self.start(project, flow)
        self.wait_for(project, run['id'], 'succeeded')
        self.request(self.admin, 200, project + '/source', 'PUT', {'kind': 'local', 'location': 'approved'})
        history = self.request(self.admin, 200, project + '/runs/' + run['id'])
        self.assertEqual(source, history['source'])


    def test_24_generated_git_bindings_are_project_scoped_and_source_credentials_never_reach_the_planner(self):
        item = self.request(self.admin, 201, '/api/projects', 'POST', {
            'name': 'Private Git repo', 'source': {'kind': 'git', 'location': 'https://github.com/acme/repo'},
        })
        project = '/api/projects/' + item['id']
        self.request(self.admin, 200, project + '/members', 'POST', {'username': 'member', 'role': 'member'})

        def connection(client, name, provider, scope):
            return self.request(client, 201, project + '/connections', 'POST', {
                'name': name, 'provider': provider, 'scope': scope, 'secret': name + '-fixture',
            })['id']

        model = connection(self.admin, 'model-grant', 'copilot', 'project')
        github = connection(self.admin, 'git-secret', 'github', 'project')
        azure = connection(self.admin, 'azure-secret', 'azure-devops', 'project')
        private = connection(self.admin, 'private-secret', 'github', 'personal')
        path = project + '/flows/generate'
        body = {'brief': 'Review the checkout and wait for approval.', 'connectionId': model, 'sourceConnectionId': github}
        Runner.plan_response = lambda _: (200, {'name': 'Git-backed flow', 'steps': [
            {'type': 'reviewer', 'label': 'Review'},
            {'type': 'approval', 'label': 'Approve'},
        ]})
        calls = len(Runner.plan_calls)
        for forbidden in (azure, private, str(uuid.uuid4())):
            self.request(self.member, 400, path, 'POST', {**body, 'sourceConnectionId': forbidden})
        self.assertEqual(calls, len(Runner.plan_calls))
        draft = self.request(self.member, 201, path, 'POST', body)
        self.assertEqual({'planner-agent': model, 'source': github}, draft['connectionIds'])
        planned = Runner.plan_calls[-1]
        self.assertEqual({'projectId', 'brief', 'model', 'connection'}, set(planned))
        self.assertEqual(model, planned['connection']['id'])
        self.assertNotIn('git-secret-fixture', json.dumps(planned))
        self.assertNotIn(github, json.dumps(planned))
        nodes = draft['graph']['nodes']
        self.assertEqual('source', nodes[1]['config']['sourceConnection'])
        self.assertNotIn('sourceConnection', nodes[2]['config'])
        self.assertEqual({}, self.request(self.admin, 200, project + '/flows/' + draft['id'])['connectionIds'])

        entered, release = threading.Event(), threading.Event()
        def delayed_plan(_):
            entered.set()
            release.wait(5)
            return 200, {'name': 'Stale Git source', 'steps': [{'type': 'reviewer', 'label': 'Review'}]}
        Runner.plan_response = delayed_plan
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as workers:
            pending = workers.submit(self.member.call, path, 'POST', body)
            try:
                self.assertTrue(entered.wait(3))
                self.request(self.admin, 200, project + '/source', 'PUT', {'kind': 'empty'})
            finally:
                release.set()
            self.assertEqual(409, pending.result()[0])
        self.request(self.member, 400, path, 'POST', body)
        self.assertEqual([draft['id']], [flow['id'] for flow in self.request(self.member, 200, project + '/flows')])



    def test_25_cancellation_fences_an_older_forget_ack_after_a_late_start(self):
        project = self.project()
        logins = project + '/device-logins'
        entered, release = threading.Event(), threading.Event()
        forgotten, acknowledge = threading.Event(), threading.Event()
        Runner.delayed_device_start = (entered, release)
        Runner.delayed_forget_ack = (forgotten, acknowledge)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
            response = workers.submit(self.admin.call, logins, 'POST', {'name': 'Cancelled before start', 'provider': 'codex'})
            try:
                self.assertTrue(entered.wait(3))
                _, key, _ = next(call for call in reversed(Runner.device_calls) if call[0] == '/accounts/start')
                self.assertEqual(project.rsplit('/', 1)[-1], key[0])
                canceled = workers.submit(self.admin.call, logins + '/' + key[1], 'DELETE')
                self.assertTrue(forgotten.wait(3))
                release.set()
                self.assertEqual((201, {'id': key[1], 'status': 'expired'}), response.result())
                self.assertIn(key, Runner.device_accounts)
                acknowledge.set()
                self.assertEqual((204, None), canceled.result())
            finally:
                release.set()
                acknowledge.set()
        self.assertEqual([], self.request(self.admin, 200, project + '/connections'))
        deadline = time.monotonic() + 16
        while key in Runner.device_accounts and time.monotonic() < deadline:
            time.sleep(.1)
        self.assertNotIn(key, Runner.device_accounts)
        self.assertGreaterEqual(Runner.device_calls.count(('/accounts/forget', key, 'codex')), 2)

    def test_26_aborted_start_reconciles_a_late_broker_reply_without_leaving_an_account(self):
        project = self.project()
        logins = project + '/device-logins'
        entered, release = threading.Event(), threading.Event()
        Runner.delayed_device_start = (entered, release)
        request = urllib.request.Request(self.admin.base + logins)
        cookie_handler = next(handler for handler in self.admin.opener.handlers
                              if isinstance(handler, urllib.request.HTTPCookieProcessor))
        cookie_handler.cookiejar.add_cookie_header(request)
        client = http.client.HTTPConnection(self.admin.base.removeprefix('http://'), timeout=5)
        try:
            client.request('POST', logins, json.dumps({'name': 'Abandoned start', 'provider': 'copilot'}),
                           {'Cookie': request.get_header('Cookie'), 'Content-Type': 'application/json'})
            self.assertTrue(entered.wait(3))
            _, key, _ = next(call for call in reversed(Runner.device_calls) if call[0] == '/accounts/start')
            client.sock.shutdown(socket.SHUT_RDWR)
            client.close()
            self.request(self.anonymous, 200, '/healthz')
        finally:
            client.close()
            release.set()
        deadline = time.monotonic() + 16
        while time.monotonic() < deadline:
            if ('/accounts/forget', key, 'copilot') in Runner.device_calls and key not in Runner.device_accounts:
                break
            time.sleep(.1)
        self.assertIn(('/accounts/forget', key, 'copilot'), Runner.device_calls)
        self.assertNotIn(key, Runner.device_accounts)
        final = self.request(self.admin, 200, logins + '/' + key[1] + '/poll', 'POST')
        self.assertEqual({'id': key[1], 'status': 'expired'}, final)

    def test_27_generated_roles_run_with_fallback_prompts_and_project_verification(self):
        project = self.project()
        codex = self.request(self.admin, 201, project + '/connections', 'POST', {
            'name': 'Codex', 'provider': 'codex', 'scope': 'project', 'secret': 'codex-weather-fixture',
        })['id']
        claude = self.request(self.admin, 201, project + '/connections', 'POST', {
            'name': 'Claude', 'provider': 'claude', 'scope': 'project', 'secret': 'claude-weather-fixture',
        })['id']
        supplied_prompt = '🛰️' * 1000
        Runner.plan_response = lambda _: (200, {'name': 'Weather role defaults', 'steps': [
            {'type': 'council', 'label': 'Plan'},
            {'type': 'coder', 'label': 'Build', 'prompt': '  '},
            {'type': 'test', 'label': 'Check the project'},
            {'type': 'reviewer', 'label': 'Review', 'prompt': supplied_prompt},
        ]})
        endpoint = project + '/flows/generate'
        for term in ('WeatherForecast’u', 'CSV dışa aktarmayı', 'Sipariş toplamını'):
            body = {'brief': term + ' hazırla. ' + '☀️' * 1500 + ' Tanımsız rotanın HTTP 404 döndüğünü doğrula.',
                    'connectionId': codex, 'model': ' '}
            flow = self.request(self.admin, 201, endpoint, 'POST', body)
            self.assertIsNone(Runner.plan_calls[-1]['model'])
            nodes = flow['graph']['nodes']
            self.assertEqual('Plan', nodes[1]['config']['prompt'])
            self.assertEqual('Build', nodes[2]['config']['prompt'])
            self.assertNotIn('model', nodes[2]['config'])
            self.assertNotIn('model', nodes[4]['config'])
            self.assertEqual(supplied_prompt, nodes[4]['config']['prompt'])
            self.assertEqual({'recipe': 'project'}, nodes[3]['config'])
            for index in (1, 2, 4):
                self.assertEqual(body['brief'], nodes[index]['config']['taskBrief'])
        flow_path = project + '/flows/' + flow['id']
        self.request(self.admin, 200, flow_path + '/publish', 'POST', {'revision': flow['revision']})
        run = self.request(self.admin, 201, project + '/runs', 'POST', {
            'flowId': flow['id'], 'connectionIds': {'claude': claude},
        })
        self.wait_for(project, run['id'], 'succeeded')
        calls = [call for call in Runner.calls if call['runId'] == run['id']]
        for call in calls:
            node = call['node']
            if node['type'] == 'coder':
                self.assertEqual('project', call['verificationMode'])
            else:
                self.assertNotIn('verificationMode', call)
            if node['type'] in ('council', 'coder', 'reviewer'):
                self.assertTrue(node['config']['prompt'].strip())
                self.assertEqual(body['brief'], node['config']['taskBrief'])
                self.assertNotIn('model', node['config'])

    def test_28_source_changed_mid_planning_rejects_draft_without_a_git_grant(self):
        project = self.project()
        key = self.request(self.admin, 201, project + '/connections', 'POST', {
            'name': 'Provider for moving source', 'provider': 'codex', 'scope': 'project', 'secret': 'move-source-fixture',
        })['id']
        entered, release = threading.Event(), threading.Event()
        def delayed_plan(_):
            entered.set()
            release.wait(5)
            return 200, {'name': 'Planned on stale source', 'steps': [{'type': 'coder', 'label': 'Create files'}]}
        Runner.plan_response = delayed_plan
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as workers:
            pending = workers.submit(self.admin.call, project + '/flows/generate', 'POST',
                                     {'brief': 'Create application', 'connectionId': key})
            try:
                self.assertTrue(entered.wait(3))
                self.request(self.admin, 200, project + '/source', 'PUT', {'kind': 'empty'})
            finally:
                release.set()
            self.assertEqual(409, pending.result()[0])
        self.assertEqual([], self.request(self.admin, 200, project + '/flows'))

    def test_29_solo_council_resumes_with_codex_and_separate_git_read(self):
        project = self.project()
        self.request(self.admin, 200, project + '/source', 'PUT', {
            'kind': 'git', 'location': 'https://github.com/studio-fixture/private',
        })
        credentials = {}
        for name, provider in (('claude-fixture', 'claude'), ('generic-fixture', 'openai'),
                               ('rejected-council-codex-fixture', 'codex'), ('codex-fixture', 'codex'),
                               ('repo-fixture', 'github')):
            credentials[name] = self.request(self.admin, 201, project + '/connections', 'POST', {
                'name': name, 'provider': provider, 'scope': 'project', 'secret': name,
            })['id']
        config = {
            'mode': 'codex-only', 'connection': 'generic-agent', 'sourceConnection': 'repository-read',
            'connections': {'codex': 'design-codex', 'claude': 'design-claude'},
        }
        definition = graph([
            node('trigger'), node('council', config=config),
            node('http', config={'bodyFrom': {'source': 'council', 'path': 'decision'}}),
        ], edge('trigger', 'council'), edge('council', 'http'))
        flow, path = self.publish(project, definition)
        self.assertEqual(definition, self.request(self.admin, 200, path)['graph'])
        run = self.request(self.admin, 201, project + '/runs', 'POST', {
            'flowId': flow['id'], 'connectionIds': {
                'design-codex': credentials['claude-fixture'],
                'design-claude': credentials['claude-fixture'],
                'generic-agent': credentials['generic-fixture'],
            },
        })
        resume = f'{project}/runs/{run["id"]}/resume'
        waiting = self.wait_for(project, run['id'], 'waiting_connection')
        self.assertEqual(['design-codex', 'repository-read'], waiting['steps']['council']['output']['aliases'])
        self.assertFalse(any(call['runId'] == run['id'] for call in Runner.calls))

        self.request(self.admin, 200, resume, 'POST', {'connectionIds': {
            'design-codex': credentials['rejected-council-codex-fixture'],
            'repository-read': credentials['claude-fixture'],
        }})
        waiting = self.wait_for(project, run['id'], 'waiting_connection')
        self.assertEqual(['repository-read'], waiting['steps']['council']['output']['aliases'])
        self.assertFalse(any(call['runId'] == run['id'] for call in Runner.calls))

        self.request(self.admin, 200, resume, 'POST', {'connectionIds': {'repository-read': credentials['repo-fixture']}})
        waiting = self.wait_for(project, run['id'], 'waiting_connection')
        self.assertEqual(['design-codex'], waiting['steps']['council']['output']['aliases'])
        self.request(self.admin, 200, resume, 'POST', {'connectionIds': {'design-codex': credentials['codex-fixture']}})
        result = self.wait_for(project, run['id'], 'succeeded')
        decision = 'Keep the published contract.\n\nVerify the saved aliases.'
        self.assertEqual(decision, result['steps']['council']['output']['decision'])
        first, second, downstream = [call for call in Runner.calls if call['runId'] == run['id']]
        for call, expected_codex_id in ((first, credentials['rejected-council-codex-fixture']),
                                        (second, credentials['codex-fixture'])):
            self.assertEqual({
                'mode': 'codex-only', 'connections': {'codex': 'design-codex'}, 'sourceConnection': 'repository-read',
            }, call['node']['config'])
            self.assertEqual({
                ('design-codex', 'codex', expected_codex_id), ('repository-read', 'github', credentials['repo-fixture']),
            }, {(grant['name'], grant['provider'], grant['id']) for grant in call['connections']})
        self.assertEqual(decision, downstream['node']['config']['body'])
        self.assertEqual(decision, downstream['previous']['council']['output']['decision'])
        self.assertEqual([], downstream['connections'])

    def test_30_council_mode_validation_and_default_aliases(self):
        project = self.project()
        for mode in ('pair', '', None, False, {}):
            with self.subTest(mode=mode):
                definition = graph([node('trigger'), node('council', config={'mode': mode})], edge('trigger', 'council'))
                flow = self.request(self.admin, 201, project + '/flows', 'POST', {'name': 'Mode draft', 'graph': definition})
                path = project + '/flows/' + flow['id']
                error = self.request(self.admin, 400, path + '/publish', 'POST', {'revision': flow['revision']})
                self.assertIn('codex-only', error['error'])
                self.assertEqual(definition, self.request(self.admin, 200, path)['graph'])
        for config, aliases in (({'mode': 'codex-only'}, ['codex']), ({}, ['codex', 'claude'])):
            with self.subTest(config=config):
                definition = graph([node('trigger'), node('council', config=config)], edge('trigger', 'council'))
                flow, _ = self.publish(project, definition)
                self.assertEqual(definition, flow['graph'])
                run = self.start(project, flow)
                waiting = self.wait_for(project, run['id'], 'waiting_connection')
                self.assertEqual(aliases, waiting['steps']['council']['output']['aliases'])

    def repair_flow(self, project, coder_config=None, last_review=False, delivery_config=None,
                    correction_round_limit=None, correction_mode=None):
        nodes = [node('trigger'), node('outside', 'http', {'url': 'http://fixture.test:8080/record'}),
                 node('coder', config=coder_config), node('test-a', 'test'), node('test-b', 'test'), node('reviewer')]
        if last_review:
            nodes.append(node('last-review', 'reviewer'))
        nodes.append(node('deliver', config=delivery_config))
        ordered = [item['id'] for item in nodes]
        definition = graph(nodes, *(edge(left, right) for left, right in zip(ordered, ordered[1:])))
        if correction_round_limit is not None:
            definition['correctionRoundLimit'] = correction_round_limit
        if correction_mode is not None:
            definition['correctionMode'] = correction_mode
        return self.publish(project, definition)[0]

    def repair_calls(self, run):
        return [call for call in Runner.calls if call['runId'] == run['id']]

    def test_31_review_correction_pauses_reuses_the_checkpoint_and_delivers_current_snapshot(self):
        project = self.project()
        flow = self.repair_flow(project, {'connection': 'repair-coder'})
        grants = {secret: self.profile_connection(project, secret, 'codex', secret=secret)['id']
                  for secret in ('repair-expired', 'repair-reconnected')}
        run = self.request(self.admin, 201, project + '/runs', 'POST', {
            'flowId': flow['id'], 'input': {'reviewRepairFixture': 'resume'},
            'connectionIds': {'repair-coder': grants['repair-expired']},
        })
        path = f'{project}/runs/{run["id"]}/resume'
        for _ in range(2):
            waiting = self.wait_for(project, run['id'], 'waiting_connection')
            self.assertEqual('coder', waiting['pendingNodeId'])
            reviewer = waiting['steps']['reviewer']
            self.assertNotIn('repairCheckpoint', reviewer)
            self.assertEqual('active', reviewer['repairState'])
            history = reviewer['repairHistory']
            self.assertEqual(['coder', 'test-a', 'test-b', 'reviewer', 'coder'], [entry['nodeId'] for entry in history])
            self.assertEqual(['repair-coder'], history[-1]['output']['aliases'])
            self.request(self.admin, 200, path, 'POST', {'connectionIds': {'repair-coder': grants['repair-expired']}})

        self.wait_for(project, run['id'], 'waiting_connection')
        self.request(self.admin, 200, path, 'POST', {'connectionIds': {'repair-coder': grants['repair-reconnected']}})
        finished = self.wait_for(project, run['id'], 'succeeded')
        calls = self.repair_calls(run)
        self.assertEqual(['outside', 'coder', 'test-a', 'test-b', 'reviewer', 'coder', 'coder', 'coder', 'coder',
                          'test-a', 'test-b', 'reviewer', 'deliver'], [call['node']['id'] for call in calls])
        for call in calls[5:9]:
            self.assertEqual({'round': 1, 'coderId': 'coder', 'reviewerId': 'reviewer',
                              'expectedSnapshot': Runner.original_snapshot,
                              'findings': ['Verify POST returns HTTP 405 and Allow includes GET.']}, call['repair'])
        for call in calls[9:12]:
            self.assertEqual(Runner.first_correction, call['repair']['expectedSnapshot'])
        for evidence in ('coder', 'test-a', 'test-b', 'reviewer'):
            step = calls[-1]['previous'][evidence]
            self.assertEqual(Runner.first_correction, step['output']['snapshot'])
            self.assertNotIn('repairHistory', step)
        self.assertNotIn('repair', calls[-1])
        final_review = finished['steps']['reviewer']
        self.assertEqual('approved', final_review['repairState'])
        self.assertEqual('request_changes', final_review['repairHistory'][3]['output']['verdict'])
        self.assertEqual('approve', final_review['repairHistory'][-1]['output']['verdict'])
        self.assertEqual([0, 0, 0, 0, 1, 1, 1, 1, 1], [entry['round'] for entry in final_review['repairHistory']])

    def test_32_review_correction_uses_two_rounds_at_most_per_run(self):
        project = self.project()
        for scenario, last_review in (('exhaust', False), ('global-limit', True)):
            with self.subTest(scenario=scenario):
                flow = self.repair_flow(project, last_review=last_review)
                run = self.start(project, flow, {'reviewRepairFixture': scenario})
                finished = self.wait_for(project, run['id'], 'failed')
                self.assertIn('both review correction rounds', finished['error'])
                attempted = [call for call in self.repair_calls(run) if call['node']['type'] == 'coder' and 'repair' in call]
                self.assertEqual([1, 2], [call['repair']['round'] for call in attempted])
                self.assertNotIn('deliver', finished['steps'])
                rejected = finished['steps']['last-review' if last_review else 'reviewer']
                self.assertEqual('exhausted', rejected['repairState'])
                self.assertEqual('request_changes', rejected['output']['verdict'])
                self.assertEqual(Runner.second_correction, rejected['output']['snapshot'])
                if last_review:
                    self.assertEqual(['reviewer', 'last-review'], [call['repair']['reviewerId'] for call in attempted])

    def test_33_failed_retest_guides_second_correction_without_reviewing_the_failed_snapshot(self):
        project = self.project()
        flow = self.repair_flow(project)
        run = self.start(project, flow, {'reviewRepairFixture': 'test-failure'})
        finished = self.wait_for(project, run['id'], 'succeeded')
        correction_calls = [(call['node']['id'], call) for call in self.repair_calls(run) if 'repair' in call]
        self.assertEqual(['coder', 'test-a', 'coder', 'test-a', 'test-b', 'reviewer'], [key for key, _ in correction_calls])
        second_coder = correction_calls[2][1]
        self.assertEqual(Runner.first_correction, second_coder['repair']['expectedSnapshot'])
        failed_test = second_coder['previous']['test-a']
        self.assertEqual('failed', failed_test['status'])
        self.assertEqual(1, failed_test['output']['exitCode'])
        self.assertIn('Assertion failed: expected HTTP 405', failed_test['output']['summary'])
        reviewer = finished['steps']['reviewer']
        self.assertEqual(Runner.second_correction, reviewer['output']['snapshot'])
        self.assertEqual('failed', reviewer['repairHistory'][5]['status'])
        self.assertEqual('test.log', reviewer['repairHistory'][5]['output']['artifacts'][0]['name'])

    def test_34_review_correction_can_rerun_tests_without_code_edits_and_reject_invalid_results(self):
        project = self.project()
        flow = self.repair_flow(project)
        for scenario in ('noop', 'stale-test', 'empty-findings'):
            with self.subTest(scenario=scenario):
                run = self.start(project, flow, {'reviewRepairFixture': scenario})
                finished = self.wait_for(project, run['id'], 'succeeded' if scenario == 'noop' else 'failed')
                repairs = [call for call in self.repair_calls(run) if 'repair' in call]
                reviewer = finished['steps']['reviewer']
                if scenario == 'noop':
                    self.assertEqual(['coder', 'test-a', 'test-b', 'reviewer'], [call['node']['id'] for call in repairs])
                    self.assertFalse(finished['steps']['coder']['output']['changed'])
                    self.assertEqual(Runner.original_snapshot, reviewer['output']['snapshot'])
                elif scenario == 'stale-test':
                    self.assertEqual(['coder', 'test-a'], [call['node']['id'] for call in repairs])
                    self.assertEqual('stopped', reviewer['repairState'])
                    self.assertIn('expected snapshot', reviewer['repairHistory'][-1]['output']['summary'])
                    self.assertNotIn('deliver', finished['steps'])
                else:
                    self.assertEqual([], repairs)
                    self.assertNotIn('repairHistory', reviewer)

    def test_35_repaired_snapshot_cannot_be_delivered_via_an_old_review_on_another_branch(self):
        project = self.project()
        definition = graph([node('trigger'), node('coder'), node('test'), node('old-review', 'reviewer'), node('reviewer'),
                            node('gate', 'condition', {'value': True}), node('deliver')],
                           edge('trigger', 'coder'), edge('coder', 'test'), edge('test', 'old-review'),
                           edge('test', 'reviewer'), edge('reviewer', 'gate'), edge('gate', 'deliver', 'false'),
                           edge('old-review', 'deliver'))
        flow, _ = self.publish(project, definition)
        run = self.start(project, flow, {'reviewRepairFixture': 'stale-branch'})
        finished = self.wait_for(project, run['id'], 'failed')
        self.assertEqual('approved', finished['steps']['reviewer']['repairState'])
        self.assertEqual(Runner.original_snapshot, finished['steps']['old-review']['output']['snapshot'])
        self.assertIn('active path', finished['steps']['deliver']['output']['summary'])
        self.assertFalse(any(call['node']['id'] == 'deliver' for call in self.repair_calls(run)))

    def test_36_review_correction_preserves_completed_approvals_and_snapshot_dependent_conditions(self):
        project = self.project()
        for node_type, config in (('approval', {}), ('condition', {
                'source': 'test', 'path': 'exitCode', 'operator': 'equals', 'value': 0,
        })):
            with self.subTest(node_type=node_type):
                definition = graph([node('trigger'), node('coder'), node('test'), node('gate', node_type, config), node('reviewer')],
                                   edge('trigger', 'coder'), edge('coder', 'test'), edge('test', 'gate'),
                                   edge('gate', 'reviewer', 'true'))
                flow, _ = self.publish(project, definition)
                run = self.start(project, flow, {'reviewRepairFixture': 'approval-required'})
                if node_type == 'approval':
                    self.wait_for(project, run['id'], 'waiting_approval')
                    self.request(self.admin, 200, f'{project}/runs/{run["id"]}/approve', 'POST', {
                        'nodeId': 'gate', 'approved': True,
                    })
                finished = self.wait_for(project, run['id'], 'failed')
                self.assertIn('invalidate the completed gate step', finished['error'])
                self.assertEqual('stopped', finished['steps']['reviewer']['repairState'])
                self.assertFalse(any('repair' in call for call in self.repair_calls(run)))

    def test_37_initial_project_test_failure_is_repaired_and_verified_before_delivery(self):
        project = self.project()
        nodes = [node('trigger'), node('coder', config={'connection': 'repair-coder'}),
                 node('test-a', 'test', {'recipe': 'project'}), node('test-b', 'test', {'command': ['ok']}),
                 node('reviewer'), node('deliver')]
        ids = [item['id'] for item in nodes]
        flow, _ = self.publish(project, graph(nodes, *(edge(a, b) for a, b in zip(ids, ids[1:]))))
        expired = self.profile_connection(project, 'Expired', 'codex', secret='repair-expired')['id']
        live = self.profile_connection(project, 'Connected', 'codex', secret='repair-reconnected')['id']
        run = self.request(self.admin, 201, project + '/runs', 'POST', {
            'flowId': flow['id'], 'input': {'reviewRepairFixture': 'initial-test-resume'},
            'connectionIds': {'repair-coder': expired},
        })
        waiting = self.wait_for(project, run['id'], 'waiting_connection')
        self.assertEqual('coder', waiting['pendingNodeId'])
        initial = waiting['steps']['reviewer']
        self.assertEqual('active', initial['repairState'])
        self.assertEqual(['coder', 'test-a', 'coder'], [entry['nodeId'] for entry in initial['repairHistory']])
        self.assertEqual('failed', initial['repairHistory'][1]['status'])
        self.request(self.admin, 200, f'{project}/runs/{run["id"]}/resume', 'POST', {'connectionIds': {'repair-coder': live}})
        finished = self.wait_for(project, run['id'], 'succeeded')
        calls = self.repair_calls(run)
        self.assertEqual(['coder', 'test-a', 'coder', 'coder', 'test-a', 'test-b', 'reviewer', 'deliver'],
                         [call['node']['id'] for call in calls])
        for index in (0, 2, 3):
            self.assertEqual('project', calls[index]['verificationMode'])
        for index in (2, 3):
            failed = calls[index]['previous']['test-a']
            self.assertEqual('failed', failed['status'])
            self.assertEqual('missing-route', failed['output']['verification'][0]['id'])
            self.assertIn('Expected HTTP 404, received 200.', failed['output']['summary'])
        for index in (4, 5, 6):
            self.assertEqual(Runner.first_correction, calls[index]['repair']['expectedSnapshot'])
        self.assertEqual('approved', finished['steps']['reviewer']['repairState'])
        self.assertEqual(Runner.first_correction, finished['steps']['reviewer']['output']['snapshot'])

    def test_38_only_factual_adaptive_test_failures_on_the_active_snapshot_start_repair(self):
        project = self.project()
        for scenario, test_config, with_gate in (
                ('initial-stale', {'recipe': 'project'}, False),
                ('initial-infrastructure', {'recipe': 'project'}, False),
                ('initial-command', {'command': 'project-test'}, False),
                ('initial-gated', {'recipe': 'project'}, True),
                ('initial-sibling', {'recipe': 'project'}, False),
                ('initial-legacy-unavailable', {'recipe': 'weatherforecast'}, False),
                ('retest-legacy-unavailable', {'recipe': 'weatherforecast'}, False),
                ('initial-exhaust', {'recipe': 'weatherforecast'}, False)):
            with self.subTest(scenario=scenario):
                nodes = [node('trigger'), node('coder'), node('test-a', 'test', test_config)]
                if with_gate:
                    nodes.append(node('approval'))
                nodes.extend([node('reviewer'), node('deliver')])
                ordered = [item['id'] for item in nodes]
                edges = [edge(a, b) for a, b in zip(ordered, ordered[1:])]
                if scenario == 'initial-sibling':
                    nodes.append(node('test-b', 'test', {'command': 'side-check'}))
                    edges.insert(2, edge('test-a', 'test-b'))
                flow, _ = self.publish(project, graph(nodes, *edges))
                run = self.start(project, flow, {'reviewRepairFixture': scenario})
                failed = self.wait_for(project, run['id'], 'failed')
                calls = self.repair_calls(run)
                self.assertNotIn('deliver', failed['steps'])
                if scenario == 'initial-exhaust':
                    self.assertEqual([1, 2], [call['repair']['round'] for call in calls if call['node']['type'] == 'coder' and 'repair' in call])
                    self.assertEqual('weatherforecast', calls[0]['verificationMode'])
                    self.assertEqual('exhausted', failed['steps']['reviewer']['repairState'])
                    self.assertFalse(any(call['node']['type'] == 'reviewer' for call in calls))
                elif scenario == 'retest-legacy-unavailable':
                    repairs = [call for call in calls if 'repair' in call]
                    self.assertEqual(['coder', 'test'], [call['node']['type'] for call in repairs])
                    self.assertTrue(all(call['repair']['round'] == 1 for call in repairs))
                    self.assertEqual('stopped', failed['steps']['reviewer']['repairState'])
                else:
                    self.assertFalse(any('repair' in call for call in calls))
                    self.assertNotIn('reviewer', failed['steps'])
                    if 'command' in test_config:
                        self.assertNotIn('verificationMode', calls[0])

    def test_39_generated_implementation_fills_missing_verification_and_keeps_existing_steps(self):
        project = self.project()
        connection = self.profile_connection(project, 'Planning', 'codex', secret='verification-plan-secret')['id']
        endpoint = project + '/flows/generate'
        brief = 'Add a CSV serializer. Test comma escaping and embedded newlines.'
        prior_steps = ['council'] * 9
        cases = [
            (['coder'], ['coder', 'test', 'reviewer']),
            (['coder', 'approval', 'reviewer'], ['coder', 'approval', 'test', 'reviewer']),
            (['coder', 'test', 'reviewer'], ['coder', 'test', 'reviewer']),
            (['council', 'approval'], ['council', 'approval']),
            ([*prior_steps, 'coder'], [*prior_steps, 'coder', 'test', 'reviewer']),
        ]
        for proposed, expected in cases:
            with self.subTest(steps=proposed):
                Runner.plan_response = lambda _, steps=proposed: (200, {'name': 'CSV verification', 'steps': [
                    {'type': kind, 'label': f'Proposed {kind}'} for kind in steps
                ]})
                draft = self.request(self.admin, 201, endpoint, 'POST', {'brief': brief, 'connectionId': connection})
                nodes = draft['graph']['nodes']
                self.assertEqual(['trigger', *expected], [node['type'] for node in nodes])
                self.assertIsNone(draft['publishedVersion'])
                for node in nodes:
                    if node['type'] in ('council', 'coder', 'reviewer'):
                        self.assertEqual(brief, node['config']['taskBrief'])
                    elif node['type'] == 'test':
                        self.assertEqual({'recipe': 'project'}, node['config'])
                if 'approval' in proposed and 'reviewer' in proposed:
                    self.assertIn(edge('step-2', 'step-3', 'true'), draft['graph']['edges'])

    def startup_repair_run(self, project, scenario, *, with_external_steps=False):
        nodes = [node('trigger'), node('coder'), node('test', config={'recipe': 'weatherforecast'}),
                 node('reviewer'), node('deliver')]
        connections = {}
        if with_external_steps:
            nodes.insert(1, node('council', config={'mode': 'codex-only', 'connections': {'codex': 'design'}}))
            nodes.insert(3, node('record', 'http', {'url': 'http://fixture.test:8080/record', 'method': 'POST'}))
            connections['design'] = self.profile_connection(project, 'Design fixture', 'codex')['id']
        ordered = [item['id'] for item in nodes]
        flow, _ = self.publish(project, graph(nodes, *(edge(a, b) for a, b in zip(ordered, ordered[1:]))))

        with tempfile.TemporaryDirectory() as repository:
            def git(*args):
                return subprocess.check_output(['git', '-C', repository, *args], text=True).strip()

            git('init', '-q')
            snapshots = []
            for message in ('Source', 'Initial implementation', 'First correction', 'Second correction'):
                git('-c', 'user.name=Studio Fixture', '-c', 'user.email=fixture@example.test',
                    '-c', 'commit.gpgSign=false', 'commit', '--allow-empty', '-qm', message)
                snapshots.append(git('rev-parse', 'HEAD'))
        run = self.request(self.admin, 201, project + '/runs', 'POST', {
            'flowId': flow['id'], 'input': {'startupRepairFixture': scenario, 'snapshots': snapshots},
            'connectionIds': connections,
        })
        return run, snapshots

    def assert_startup_exit(self, output, snapshot):
        self.assertEqual(snapshot, output['snapshot'])
        self.assertNotIn('exitCode', output)
        self.assertEqual([{'id': 'weatherforecast-startup', 'kind': 'process-exit', 'passed': False,
                           'returnCode': -6, 'signal': 'SIGABRT'}], output['checks'])

    def test_40_weatherforecast_startup_exit_is_repaired_before_review_and_delivery(self):
        project = self.project()
        run, (_, initial, corrected, _) = self.startup_repair_run(project, 'recoverable', with_external_steps=True)
        finished = self.wait_for(project, run['id'], 'succeeded')
        calls = self.repair_calls(run)
        self.assertEqual(['council', 'coder', 'record', 'test', 'coder', 'test', 'reviewer', 'deliver'],
                         [call['node']['id'] for call in calls])
        self.assertEqual('POST', calls[2]['node']['config']['method'])
        correction = calls[4]
        self.assertEqual(1, correction['repair']['round'])
        self.assertEqual(initial, correction['repair']['expectedSnapshot'])
        self.assertEqual('weatherforecast', correction['verificationMode'])
        failed_step = correction['previous']['test']
        self.assertEqual('failed', failed_step['status'])
        self.assert_startup_exit(failed_step['output'], initial)
        self.assertNotIn('artifacts', failed_step['output'])
        summary, log_tail = failed_step['output']['summary'].split('\n\nTest log tail:\n', 1)
        self.assertIn('SIGABRT before it was ready on its isolated HTTP port', summary)
        self.assertIn('System.DllNotFoundException', log_tail)
        self.assertIn('libSkiaSharp', log_tail)
        self.assertEqual(3600, len(log_tail))

        self.assertEqual([corrected, corrected], [call['repair']['expectedSnapshot'] for call in calls[5:7]])
        delivery = calls[-1]['previous']
        self.assertEqual('succeeded', delivery['test']['status'])
        self.assertEqual(corrected, delivery['test']['output']['snapshot'])
        self.assertEqual([200, 405], [check['status'] for check in delivery['test']['output']['checks']])
        self.assertEqual('approve', delivery['reviewer']['output']['verdict'])
        self.assertEqual(corrected, delivery['reviewer']['output']['snapshot'])
        review = finished['steps']['reviewer']
        self.assertEqual('approved', review['repairState'])
        self.assertEqual(corrected, finished['steps']['deliver']['output']['snapshot'])
        original_failure = review['repairHistory'][1]['output']
        self.assert_startup_exit(original_failure, initial)
        self.assertEqual(['release-publish.log'], [artifact['name'] for artifact in original_failure['artifacts']])
        self.assertTrue(original_failure['artifacts'][0]['content'].endswith(log_tail))

    def test_41_persistent_weatherforecast_startup_exit_exhausts_two_correction_rounds(self):
        project = self.project()
        run, (_, initial, corrected, final) = self.startup_repair_run(project, 'persistent')
        finished = self.wait_for(project, run['id'], 'failed')
        calls = self.repair_calls(run)
        self.assertEqual(['coder', 'test', 'coder', 'test', 'coder', 'test'], [call['node']['id'] for call in calls])
        self.assertEqual([1, 2], [call['repair']['round'] for call in calls[2::2]])
        self.assertEqual([initial, corrected], [call['repair']['expectedSnapshot'] for call in calls[2::2]])
        second_failure = calls[4]['previous']['test']['output']
        self.assert_startup_exit(second_failure, corrected)
        self.assertIn(f'Startup of {corrected} aborted.', second_failure['summary'])
        review = finished['steps']['reviewer']
        self.assertEqual('exhausted', review['repairState'])
        self.assert_startup_exit(review['repairHistory'][-1]['output'], final)
        self.assertIn('both review correction rounds', finished['error'])
        self.assertNotIn('deliver', finished['steps'])

    def test_42_unavailable_weatherforecast_verifier_stops_initial_run_and_startup_correction(self):
        project = self.project()
        for scenario in ('unavailable', 'retest-unavailable'):
            with self.subTest(scenario=scenario):
                run, _ = self.startup_repair_run(project, scenario)
                finished = self.wait_for(project, run['id'], 'failed')
                calls = self.repair_calls(run)
                self.assertNotIn('deliver', finished['steps'])
                if scenario == 'unavailable':
                    self.assertEqual(['coder', 'test'], [call['node']['id'] for call in calls])
                    self.assertNotIn('reviewer', finished['steps'])
                    unavailable = finished['steps']['test']['output']
                else:
                    self.assertEqual(['coder', 'test', 'coder', 'test'], [call['node']['id'] for call in calls])
                    review = finished['steps']['reviewer']
                    self.assertEqual('stopped', review['repairState'])
                    unavailable = review['repairHistory'][-1]['output']
                self.assertEqual('verification_unavailable', unavailable['errorCode'])

    def assert_previous_patch_failure(self, call):
        self.assertEqual({'status': 'failed', 'output': {
            'errorCode': 'patch_apply_failed', 'snapshot': Runner.original_snapshot,
            'changed': False, 'summary': Runner.patch_diagnostic,
        }}, call['previous']['Previous patch application'])
        self.assertEqual('succeeded', call['previous']['coder']['status'])
        self.assertEqual(Runner.original_snapshot, call['previous']['coder']['output']['snapshot'])

    def test_43_rejected_review_correction_patch_retries_then_requires_fresh_tests_review_and_approval(self):
        project = self.project()
        coder_config = {'prompt': 'Preserve the existing route.', 'taskBrief': 'Keep the published HTTP contract.'}
        flow = self.repair_flow(project, coder_config, delivery_config={'mode': 'approved-pr', 'connection': 'delivery'})
        delivery = self.profile_connection(project, 'Delivery fixture', 'github')['id']
        run = self.request(self.admin, 201, project + '/runs', 'POST', {
            'flowId': flow['id'], 'input': {'reviewRepairFixture': 'patch-recovery', 'task': 'Verify POST returns HTTP 405.'},
            'connectionIds': {'delivery': delivery},
        })
        waiting = self.wait_for(project, run['id'], 'waiting_approval')
        calls = self.repair_calls(run)
        self.assertEqual(['outside', 'coder', 'test-a', 'test-b', 'reviewer', 'coder', 'coder',
                          'test-a', 'test-b', 'reviewer', 'deliver'], [call['node']['id'] for call in calls])
        first, second = calls[5:7]
        self.assertEqual({'round': 1, 'expectedSnapshot': Runner.original_snapshot, 'coderId': 'coder',
                          'reviewerId': 'reviewer', 'findings': ['Verify POST returns HTTP 405 and Allow includes GET.']},
                         first['repair'])
        self.assertEqual({**first['repair'], 'round': 2}, second['repair'])
        for call in (first, second):
            self.assertEqual(calls[1]['node']['config'], call['node']['config'])
            self.assertEqual(calls[1]['input'], call['input'])
        self.assertNotIn('Previous patch application', first['previous'])
        self.assert_previous_patch_failure(second)
        self.assertEqual([Runner.second_correction] * 3, [call['repair']['expectedSnapshot'] for call in calls[7:10]])
        self.assertEqual('approved', waiting['steps']['reviewer']['repairState'])
        history = waiting['steps']['reviewer']['repairHistory']
        self.assertEqual([0, 0, 0, 0, 1, 2, 2, 2, 2], [entry['round'] for entry in history])
        self.assertEqual(second['previous']['Previous patch application']['output'], history[4]['output'])
        self.assertEqual('request_changes', history[3]['output']['verdict'])
        self.assertFalse(calls[-1]['approved'])
        self.assertEqual('deliver', waiting['pendingNodeId'])
        self.assertNotIn('pullRequestUrl', waiting['steps']['deliver']['output'])
        self.request(self.admin, 200, f'{project}/runs/{run["id"]}/approve', 'POST', {'nodeId': 'deliver', 'approved': True})
        finished = self.wait_for(project, run['id'], 'succeeded')
        publication = self.repair_calls(run)[-1]
        self.assertTrue(publication['approved'])
        self.assertEqual('deliver', publication['node']['id'])
        self.assertEqual(Runner.second_correction, finished['steps']['deliver']['output']['snapshot'])
        self.assertEqual('https://github.com/fixture/repository/pull/1', finished['steps']['deliver']['output']['pullRequestUrl'])

    def test_44_rejected_correction_patch_retries_only_with_verified_no_change_and_remaining_budget(self):
        project = self.project()
        flow = self.repair_flow(project)
        for scenario in ('patch-exhaust', 'patch-stale', 'patch-invalid-sha', 'patch-generic',
                         'patch-missing-changed', 'patch-changed', 'patch-nonboolean-changed', 'patch-inadmissible-success'):
            with self.subTest(scenario=scenario):
                run = self.start(project, flow, {'reviewRepairFixture': scenario})
                finished = self.wait_for(project, run['id'], 'failed')
                repairs = [call for call in self.repair_calls(run) if 'repair' in call]
                expected_rounds = [1, 2] if scenario == 'patch-exhaust' else [1]
                self.assertEqual(['coder'] * len(expected_rounds), [call['node']['id'] for call in repairs])
                self.assertEqual(expected_rounds, [call['repair']['round'] for call in repairs])
                self.assertNotIn('deliver', finished['steps'])
                reviewer = finished['steps']['reviewer']
                self.assertEqual('request_changes', reviewer['output']['verdict'])
                self.assertEqual(Runner.original_snapshot, finished['steps']['coder']['output']['snapshot'])
                if scenario == 'patch-exhaust':
                    self.assert_previous_patch_failure(repairs[-1])
                    self.assertEqual('exhausted', reviewer['repairState'])
                    self.assertEqual(['patch_apply_failed', 'patch_apply_failed'],
                                     [entry['output']['errorCode'] for entry in reviewer['repairHistory'][-2:]])
                else:
                    self.assertEqual('stopped', reviewer['repairState'])

    def test_45_patch_retry_retains_same_snapshot_failing_test_evidence_after_resume(self):
        project = self.project()
        nodes = [node('trigger'), node('coder', config={'connection': 'repair-coder'}),
                 node('test-a', 'test', {'recipe': 'project'}), node('reviewer'), node('deliver')]
        ids = [item['id'] for item in nodes]
        flow, _ = self.publish(project, graph(nodes, *(edge(a, b) for a, b in zip(ids, ids[1:]))))
        expired = self.profile_connection(project, 'Expired patch coder', 'codex', secret='repair-expired')['id']
        live = self.profile_connection(project, 'Connected patch coder', 'codex', secret='repair-reconnected')['id']
        run = self.request(self.admin, 201, project + '/runs', 'POST', {
            'flowId': flow['id'], 'input': {'reviewRepairFixture': 'initial-patch-recovery'},
            'connectionIds': {'repair-coder': expired},
        })
        waiting = self.wait_for(project, run['id'], 'waiting_connection')
        self.assertEqual('coder', waiting['pendingNodeId'])
        self.assertNotIn('deliver', waiting['steps'])
        self.assertEqual('active', waiting['steps']['reviewer']['repairState'])
        self.request(self.admin, 200, f'{project}/runs/{run["id"]}/resume', 'POST', {'connectionIds': {'repair-coder': live}})
        finished = self.wait_for(project, run['id'], 'succeeded')
        calls = self.repair_calls(run)
        self.assertEqual(['coder', 'test-a', 'coder', 'coder', 'coder', 'test-a', 'reviewer', 'deliver'],
                         [call['node']['id'] for call in calls])
        self.assertEqual([1, 2, 2], [call['repair']['round'] for call in calls[2:5]])
        for call in calls[3:5]:
            self.assert_previous_patch_failure(call)
            self.assertEqual(calls[2]['repair']['findings'], call['repair']['findings'])
            self.assertEqual('project', call['verificationMode'])
            failure = call['previous']['test-a']
            self.assertEqual(calls[2]['previous']['test-a'], failure)
            self.assertEqual('failed', failure['status'])
            self.assertEqual(Runner.original_snapshot, failure['output']['snapshot'])
            self.assertEqual('missing-route', failure['output']['verification'][0]['id'])
            self.assertIn('Expected HTTP 404, received 200.', failure['output']['summary'])
        self.assertEqual('approved', finished['steps']['reviewer']['repairState'])
        self.assertEqual(Runner.second_correction, calls[-1]['previous']['reviewer']['output']['snapshot'])

    def correction_retry(self, run, mode, **extra):
        capability = run['capabilities']['correction']
        return {
            'nodeId': capability['ownerId'], 'mode': mode, 'requestId': str(uuid.uuid4()),
            'historyLength': capability['historyLength'], **extra,
        }

    def test_46_format_failure_recovers_through_fresh_tests_review_and_delivery_approval(self):
        project = self.project()
        delivery = self.profile_connection(project, 'Delivery connection', 'github')['id']
        for limit in (None, 1):
            with self.subTest(automatic_limit=limit):
                self.assert_format_recovery_delivery(project, delivery, limit)

    def assert_format_recovery_delivery(self, project, delivery, automatic_limit):
        flow = self.repair_flow(project, delivery_config={'mode': 'approved-pr', 'connection': 'delivery'},
                                correction_round_limit=automatic_limit)
        run = self.request(self.admin, 201, project + '/runs', 'POST', {
            'flowId': flow['id'], 'input': {'reviewRepairFixture': 'format-recovery'}, 'connectionIds': {'delivery': delivery},
        })
        if automatic_limit == 1:
            stopped = self.wait_for(project, run['id'], 'failed')
            self.assertNotIn('deliver', stopped['steps'])
            body = self.correction_retry(stopped, 'continue-correction')
            resumed = self.request(self.admin, 200, f'{project}/runs/{run["id"]}/retry', 'POST', body)
            self.assertEqual(run['id'], resumed['id'])
        waiting = self.wait_for(project, run['id'], 'waiting_approval')
        calls = self.repair_calls(run)
        repairs = [call for call in calls if 'repair' in call]
        self.assertEqual(['coder', 'coder', 'test-a', 'test-b', 'reviewer'], [call['node']['id'] for call in repairs])
        self.assertEqual([1, 2, 2, 2, 2], [call['repair']['round'] for call in repairs])
        self.assertEqual([Runner.original_snapshot] * 2 + [Runner.second_correction] * 3,
                         [call['repair']['expectedSnapshot'] for call in repairs])
        diagnostic = repairs[1]['previous']['Previous correction format']
        self.assertEqual({'status': 'failed', 'output': {
            'errorCode': 'correction_format_invalid', 'snapshot': Runner.original_snapshot,
            'changed': False, 'summary': Runner.format_diagnostic,
        }}, diagnostic)
        history = waiting['steps']['reviewer']['repairHistory']
        self.assertEqual(diagnostic['output'], history[4]['output'])
        self.assertEqual('approve', history[-1]['output']['verdict'])
        self.assertFalse(calls[-1]['approved'])
        self.assertNotIn('pullRequestUrl', waiting['steps']['deliver']['output'])
        self.request(self.admin, 200, f'{project}/runs/{run["id"]}/approve', 'POST', {'nodeId': 'deliver', 'approved': True})
        finished = self.wait_for(project, run['id'], 'succeeded')
        self.assertTrue(self.repair_calls(run)[-1]['approved'])
        self.assertEqual(Runner.second_correction, finished['steps']['deliver']['output']['snapshot'])

    def test_47_correction_limit_validates_on_publish_and_bounds_automatic_and_manual_rounds(self):
        project = self.project()
        for invalid in (0, 11, -1, 1.5, '2', True, None):
            with self.subTest(invalid=invalid):
                definition = {**graph([node('trigger')]), 'correctionRoundLimit': invalid}
                flow = self.request(self.admin, 201, project + '/flows', 'POST', {'name': 'Invalid limit', 'graph': definition})
                self.request(self.admin, 400, f'{project}/flows/{flow["id"]}/publish', 'POST', {'revision': flow['revision']})

        for limit in (1, 10, 5):
            with self.subTest(limit=limit):
                flow = self.repair_flow(project, correction_round_limit=limit)
                run = self.start(project, flow, {'reviewRepairFixture': 'format-exhaust'})
                failed = self.wait_for(project, run['id'], 'failed')
                rounds = range(1, limit + 1)
                self.assertEqual(list(rounds), [call['repair']['round'] for call in self.repair_calls(run) if 'repair' in call])
                self.assertEqual(limit, failed['graph']['correctionRoundLimit'])
                self.assertEqual(limit, failed['capabilities']['correction']['round'])
                self.assertFalse(failed['capabilities']['correction']['canContinueAutomatically'])
                self.assertEqual('exhausted', failed['steps']['reviewer']['repairState'])
                self.assertNotIn('deliver', failed['steps'])

        retry_url = f'{project}/runs/{run["id"]}/retry'
        for next_round in range(6, 11):
            body = self.correction_retry(failed, 'continue-correction')
            stale = {**body, 'historyLength': body['historyLength'] - 1}
            self.request(self.admin, 409, retry_url, 'POST', stale)
            started = self.request(self.admin, 200, retry_url, 'POST', body)
            self.assertEqual(run['id'], started['id'])
            failed = self.wait_for(project, run['id'], 'failed')
            review = failed['steps']['reviewer']
            self.assertEqual(next_round, review['repairHistory'][-1]['round'])
            self.assertEqual(body['historyLength'] + 1, len(review['repairHistory']))
            self.assertEqual('exhausted', review['repairState'])
            self.request(self.admin, 200, retry_url, 'POST', body)
            self.assertNotIn('deliver', failed['steps'])

        self.assertEqual(list(range(1, 11)), [call['repair']['round'] for call in self.repair_calls(run) if 'repair' in call])
        capped = failed['capabilities'].get('correction') or {}
        self.assertFalse(capped.get('canContinue'))
        self.assertFalse(capped.get('canContinueAutomatically'))
        self.request(self.admin, 409, retry_url, 'POST', {
            **body, 'requestId': str(uuid.uuid4()), 'historyLength': len(review['repairHistory']),
        })

    def prepare_legacy_correction(self, run_id, reviewer_calls=None):
        config = dict(part.split('=', 1) for part in os.environ['STUDIO_TEST_DATABASE'].split(';') if part)
        override = os.environ.get('STUDIO_TEST_PSQL_COMMAND')
        psql = shlex.split(override) if override else [
            'psql', '-h', config['Host'], '-p', config.get('Port', '5432'), '-U', config['Username'],
        ]
        subprocess.run([*psql, '-d', config['Database'], '-qXAt', '-v', 'ON_ERROR_STOP=1',
                        '-v', f'run_id={uuid.UUID(run_id)}', '-v', f'reviewer_calls={json.dumps(reviewer_calls)}'],
                       input="""UPDATE studio_runs
                                SET steps = (CASE WHEN :'reviewer_calls'::jsonb = 'null'::jsonb THEN steps
                                    ELSE jsonb_set(steps, '{reviewer,repairHistory,3,output,mcpCalls}', :'reviewer_calls'::jsonb)
                                END) #- '{reviewer,stoppedRepairCheckpoint}' #- '{reviewer,repairCheckpoint}'
                                WHERE id = :'run_id';""",
                       env={**os.environ, 'PGPASSWORD': config.get('Password', '')}, text=True, capture_output=True, check=True)

    def test_48_legacy_stopped_history_retries_current_coder_with_scoped_connection_switch(self):
        project = self.project()
        initial = self.profile_connection(project, 'Initial coder', 'codex', secret='initial-coder-fixture')['id']
        replacement = self.profile_connection(project, 'Replacement coder', 'claude', secret='replacement-coder-fixture')['id']
        foreign = self.profile_connection(self.project(), 'Unrelated coder', 'codex')['id']
        self.request(self.admin, 200, project + '/members', 'POST', {'username': 'member', 'role': 'member'})
        flow = self.repair_flow(project, {'agent': 'codex', 'connection': 'repair-coder', 'model': 'fixture-codex-model'})
        run = self.request(self.admin, 201, project + '/runs', 'POST', {
            'flowId': flow['id'], 'input': {'reviewRepairFixture': 'legacy-format'}, 'connectionIds': {'repair-coder': initial},
        })
        failed = self.wait_for(project, run['id'], 'failed')
        self.assertEqual('stopped', failed['steps']['reviewer']['repairState'])
        history = failed['steps']['reviewer']['repairHistory']
        self.assertEqual([0, 0, 0, 0, 1], [entry['round'] for entry in history])
        self.assertEqual({'summary': Runner.legacy_format_diagnostic}, history[-1]['output'])
        self.prepare_legacy_correction(run['id'])
        run_url = f'{project}/runs/{run["id"]}'
        stopped = self.request(self.admin, 200, run_url)
        self.assertEqual({
            'ownerId': 'reviewer', 'failedNodeId': 'coder', 'canRetryStep': True, 'canContinue': True,
            'canContinueAutomatically': True, 'nextRound': 2, 'round': 1, 'historyLength': len(history),
            'canSwitchCoder': True, 'replacementConnectionIds': [replacement],
        }, stopped['capabilities']['correction'])
        self.assertNotIn('repairCheckpoint', stopped['steps']['reviewer'])
        self.assertNotIn('stoppedRepairCheckpoint', stopped['steps']['reviewer'])
        self.assertIsNone(self.request(self.member, 200, run_url).get('capabilities', {}).get('correction'))

        body = self.correction_retry(stopped, 'retry-correction-step', connectionId=replacement)
        self.request(self.member, 403, run_url + '/retry', 'POST', body)
        self.request(self.admin, 400, run_url + '/retry', 'POST', {**body, 'connectionId': foreign})
        self.request(self.admin, 409, run_url + '/retry', 'POST', {**body, 'nodeId': 'coder'})
        started = self.request(self.admin, 200, run_url + '/retry', 'POST', body)
        self.assertEqual(run['id'], started['id'])
        finished = self.wait_for(project, run['id'], 'succeeded')
        calls = self.repair_calls(run)
        self.assertEqual(['outside', 'coder', 'test-a', 'test-b', 'reviewer', 'coder', 'coder',
                          'test-a', 'test-b', 'reviewer', 'deliver'], [call['node']['id'] for call in calls])
        self.assertEqual(calls[5]['repair'], calls[6]['repair'])
        self.assertEqual(initial, calls[5]['connections'][0]['id'])
        self.assertEqual(replacement, calls[6]['connections'][0]['id'])
        self.assertEqual('claude', calls[6]['node']['config']['agent'])
        self.assertNotIn('model', calls[6]['node']['config'])
        self.assertTrue(all(grant['id'] != replacement for call in calls[7:] for grant in call['connections']))
        self.assertEqual('correction_format_invalid', calls[6]['previous']['Previous correction format']['output']['errorCode'])
        self.assertEqual(initial, finished['connectionIds']['repair-coder'])
        self.assertEqual(history, finished['steps']['reviewer']['repairHistory'][:len(history)])
        self.assertEqual('approve', calls[-1]['previous']['reviewer']['output']['verdict'])
        replay = self.request(self.admin, 200, run_url + '/retry', 'POST', body)
        self.assertEqual('succeeded', replay['status'])
        self.request(self.admin, 409, run_url + '/retry', 'POST', {**body, 'historyLength': body['historyLength'] + 1})
        self.assertEqual(calls, self.repair_calls(run))

    def test_49_retrying_failed_reviewer_keeps_the_same_round_and_verified_snapshot(self):
        project = self.project()
        flow = self.repair_flow(project)
        run = self.start(project, flow, {'reviewRepairFixture': 'review-retry'})
        stopped = self.wait_for(project, run['id'], 'failed')
        self.assertNotIn('deliver', stopped['steps'])
        capability = stopped['capabilities']['correction']
        self.assertEqual('reviewer', capability['failedNodeId'])
        self.assertTrue(capability['canRetryStep'])
        self.assertFalse(capability['canSwitchCoder'])
        body = self.correction_retry(stopped, 'retry-correction-step')
        self.request(self.admin, 200, f'{project}/runs/{run["id"]}/retry', 'POST', body)
        finished = self.wait_for(project, run['id'], 'succeeded')
        calls = self.repair_calls(run)
        self.assertEqual(['coder', 'test-a', 'test-b', 'reviewer', 'reviewer'],
                         [call['node']['id'] for call in calls if 'repair' in call])
        self.assertEqual(calls[-3]['repair'], calls[-2]['repair'])
        self.assertEqual('approve', calls[-1]['previous']['reviewer']['output']['verdict'])
        self.assertEqual(Runner.first_correction, finished['steps']['reviewer']['output']['snapshot'])

    def test_50_initial_role_retry_pins_the_retained_git_snapshot(self):
        source = {'kind': 'git', 'location': 'https://github.com/fixture/repository', 'ref': 'main'}
        created = self.request(self.admin, 201, '/api/projects', 'POST', {'name': 'Retained Git checkout', 'source': source})
        project = f'/api/projects/{created["id"]}'
        flow = self.repair_flow(project)
        for variant, failed_node, expected_snapshot, status in (
            ('present', 'test-a', Runner.original_snapshot, 'succeeded'),
            ('resume', 'test-a', Runner.original_snapshot, 'succeeded'),
            ('missing', 'test-a', Runner.original_snapshot, 'failed'),
            ('moved', 'test-a', Runner.original_snapshot, 'failed'),
            ('response-mismatch', 'test-a', Runner.original_snapshot, 'failed'),
            ('after-capture', 'coder', Runner.original_snapshot, 'succeeded'),
            ('before-capture', 'coder', None, 'succeeded'),
        ):
            with self.subTest(variant=variant):
                run = self.start(project, flow, {'reviewRepairFixture': f'initial-step-retry-{variant}'})
                failed = self.wait_for(project, run['id'], 'failed')
                self.assertIn(failed_node, failed['capabilities']['retryableNodeIds'])
                if variant == 'after-capture':
                    self.assertEqual({'summary': Runner.initial_format_diagnostic, 'artifacts': [], 'cli': 'codex',
                                      'snapshot': expected_snapshot, 'changed': False},
                                     failed['steps']['coder']['output'])
                retry = {'nodeId': failed_node, 'requestId': str(uuid.uuid4())}
                resumed = self.request(self.admin, 200, f'{project}/runs/{run["id"]}/retry', 'POST', retry)
                self.assertEqual(run['id'], resumed['id'])
                if variant == 'resume':
                    waiting = self.wait_for(project, run['id'], 'waiting_connection')
                    self.assertEqual(failed_node, waiting['pendingNodeId'])
                    self.request(self.admin, 200, f'{project}/runs/{run["id"]}/resume', 'POST', {})
                final = self.wait_for(project, run['id'], status)
                calls = self.repair_calls(run)
                original, *retries = [call for call in calls if call['node']['id'] == failed_node]
                self.assertEqual(2 if variant == 'resume' else 1, len(retries))
                self.assertNotIn('expectedRetainedSnapshot', original)
                for retried in retries:
                    if expected_snapshot is None:
                        self.assertNotIn('expectedRetainedSnapshot', retried)
                    else:
                        self.assertEqual(expected_snapshot, retried['expectedRetainedSnapshot'])
                    self.assertEqual(original['source'], retried['source'])
                if status == 'failed':
                    self.assertEqual(['outside', 'coder', 'test-a', 'test-a'], [call['node']['id'] for call in calls])
                    self.assertNotIn('deliver', final['steps'])
                else:
                    self.assertEqual('approve', final['steps']['reviewer']['output']['verdict'])

    def test_51_legacy_coder_retry_rejects_replaying_reviewer_mcp_effects(self):
        project = self.project()
        flow = self.repair_flow(project)
        run = self.start(project, flow, {'reviewRepairFixture': 'legacy-format'})
        self.wait_for(project, run['id'], 'failed')
        reviewer_calls = [{'server': 'fixture', 'name': 'record-review', 'isError': False}]
        self.prepare_legacy_correction(run['id'], reviewer_calls)
        run_url = f'{project}/runs/{run["id"]}'
        legacy = self.request(self.admin, 200, run_url)
        history = legacy['steps']['reviewer']['repairHistory']
        self.assertEqual('reviewer', history[-2]['nodeId'])
        self.assertEqual(reviewer_calls, history[-2]['output']['mcpCalls'])
        self.assertEqual({'summary': Runner.legacy_format_diagnostic}, history[-1]['output'])
        self.assertNotIn('correction', legacy['capabilities'])
        initial_calls = list(self.repair_calls(run))
        for mode in ('retry-correction-step', 'continue-correction', 'continue-correction-automatic'):
            self.request(self.admin, 409, run_url + '/retry', 'POST', {
                'nodeId': 'reviewer', 'requestId': str(uuid.uuid4()), 'mode': mode, 'historyLength': len(history),
            })
        self.assertEqual(initial_calls, self.repair_calls(run))

    def test_52_legacy_evidence_limit_disables_further_correction_retries(self):
        project = self.project()
        flow = self.repair_flow(project)
        run = self.start(project, flow, {'reviewRepairFixture': 'legacy-format-evidence-limit'})
        self.wait_for(project, run['id'], 'failed')
        self.prepare_legacy_correction(run['id'])
        run_url = f'{project}/runs/{run["id"]}'
        legacy = self.request(self.admin, 200, run_url)
        body = self.correction_retry(legacy, 'retry-correction-step')
        self.request(self.admin, 200, run_url + '/retry', 'POST', body)
        failed = self.wait_for(project, run['id'], 'failed')
        self.assertEqual(Runner.evidence_limit, failed['error'])
        self.assertEqual(legacy['steps']['reviewer']['repairHistory'], failed['steps']['reviewer']['repairHistory'])
        self.assertNotIn('correction', failed['capabilities'])
        calls = self.repair_calls(run)
        self.assertEqual(['outside', 'coder', 'test-a', 'test-b', 'reviewer', 'coder', 'coder'],
                         [call['node']['id'] for call in calls])
        self.assertNotIn('deliver', failed['steps'])
        for mode in ('retry-correction-step', 'continue-correction', 'continue-correction-automatic'):
            self.request(self.admin, 409, run_url + '/retry', 'POST', {**body, 'requestId': str(uuid.uuid4()), 'mode': mode})
        self.assertEqual(calls, self.repair_calls(run))

    def test_53_initial_test_correction_allows_first_mcp_reviewer_execution_only(self):
        source = {'kind': 'git', 'location': 'https://github.com/fixture/repository', 'ref': 'main'}
        created = self.request(self.admin, 201, '/api/projects', 'POST', {'name': 'MCP review checkout', 'source': source})
        project = f'/api/projects/{created["id"]}'
        model = self.profile_connection(project, 'MCP reviewer model', 'claude')
        service = self.profile_connection(project, 'Review logs tool', 'http', 'http://fixture.test:8080')
        checkout = self.profile_connection(project, 'Reviewer repository checkout', 'github')['id']
        profile = self.request(self.admin, 201, project + '/agent-profiles', 'POST', {
            'name': 'MCP reviewer', 'agent': 'claude', 'role': 'reviewer', 'connectionId': model['id'],
            'instructions': 'Record your evidence.', 'skills': [],
            'mcpServers': [{'name': 'Review logs', 'url': 'http://fixture.test:8080/mcp',
                            'connectionId': service['id'], 'tools': ['record']}],
        })
        reviewer = {'profileId': profile['id'], 'profileRevision': 1, 'prompt': 'Review the repair.'}
        for verdict, status, missing_checkout in (
            ('approve', 'succeeded', False), ('reject', 'failed', False), ('reject', 'failed', True),
        ):
            with self.subTest(verdict=verdict, missing_checkout=missing_checkout):
                config = {**reviewer, 'sourceConnection': 'review-checkout'} if missing_checkout else reviewer
                nodes = [node('trigger'), node('coder'), node('test-a', 'test', {'recipe': 'project'}),
                         node('reviewer', config=config), node('deliver')]
                ids = [item['id'] for item in nodes]
                flow, _ = self.publish(project, graph(nodes, *(edge(a, b) for a, b in zip(ids, ids[1:]))))
                run = self.start(project, flow, {'reviewRepairFixture': f'initial-profile-review-{verdict}'})
                run_url = f'{project}/runs/{run["id"]}'
                if missing_checkout:
                    waiting = self.wait_for(project, run['id'], 'waiting_connection')
                    waiting_review = waiting['steps']['reviewer']
                    connection_wait = waiting_review['repairHistory'][-1]
                    self.assertEqual('reviewer', waiting['pendingNodeId'])
                    self.assertEqual('active', waiting_review['repairState'])
                    self.assertEqual('waiting_connection', connection_wait['status'])
                    self.assertEqual(1, connection_wait['round'])
                    self.assertEqual(['review-checkout'], connection_wait['output']['aliases'])
                    self.assertNotIn('repairPreDispatchWait', connection_wait)
                    self.assertEqual(['coder', 'test-a', 'coder', 'test-a'],
                                     [call['node']['id'] for call in self.repair_calls(run)])
                    self.request(self.admin, 200, run_url + '/resume', 'POST', {})
                    still_waiting = self.wait_for(project, run['id'], 'waiting_connection')
                    self.assertEqual(waiting_review['repairHistory'], still_waiting['steps']['reviewer']['repairHistory'])
                    self.assertEqual(['coder', 'test-a', 'coder', 'test-a'],
                                     [call['node']['id'] for call in self.repair_calls(run)])
                    self.request(self.admin, 200, run_url + '/resume', 'POST', {'connectionIds': {'review-checkout': checkout}})
                finished = self.wait_for(project, run['id'], status)
                calls = self.repair_calls(run)
                expected = ['coder', 'test-a', 'coder', 'test-a', 'reviewer']
                if verdict == 'approve':
                    expected.append('deliver')
                self.assertEqual(expected, [call['node']['id'] for call in calls])
                dispatch = calls[4]
                self.assertEqual(1, dispatch['repair']['round'])
                self.assertEqual(Runner.first_correction, dispatch['repair']['expectedSnapshot'])
                self.assertEqual(['record'], dispatch['node']['config']['profile']['mcpServers'][0]['tools'])
                if missing_checkout:
                    self.assertEqual(checkout, next(grant['id'] for grant in dispatch['connections']
                                                    if grant['name'] == 'review-checkout'))
                review = finished['steps']['reviewer']
                history = review['repairHistory']
                self.assertEqual([{'server': 'Review logs', 'name': 'record', 'isError': False}],
                                 history[-1]['output']['mcpCalls'])
                if verdict == 'approve':
                    self.assertEqual('approved', review['repairState'])
                    self.assertEqual('approve', calls[-1]['previous']['reviewer']['output']['verdict'])
                else:
                    self.assertEqual('request_changes', review['output']['verdict'])
                    self.assertNotIn('deliver', finished['steps'])
                    self.assertNotIn('correction', finished['capabilities'])
                    for mode in ('retry-correction-step', 'continue-correction', 'continue-correction-automatic'):
                        self.request(self.admin, 409, run_url + '/retry', 'POST', {
                            'nodeId': 'reviewer', 'requestId': str(uuid.uuid4()), 'mode': mode, 'historyLength': len(history),
                        })
                    self.assertEqual(calls, self.repair_calls(run))

    def test_54_correction_mode_validation_and_automatic_defaults(self):
        project = self.project()
        for invalid in ('', 'Automatic', 'interactive', None, True, 1, {}):
            with self.subTest(invalid=invalid):
                definition = {**graph([node('trigger')]), 'correctionMode': invalid}
                flow = self.request(self.admin, 201, project + '/flows', 'POST', {
                    'name': 'Invalid correction mode', 'graph': definition,
                })
                self.request(self.admin, 400, f'{project}/flows/{flow["id"]}/publish', 'POST', {
                    'revision': flow['revision'],
                })
        for mode in (None, 'automatic'):
            with self.subTest(mode=mode):
                flow = self.repair_flow(project, correction_mode=mode)
                run = self.start(project, flow, {'reviewRepairFixture': 'format-recovery'})
                finished = self.wait_for(project, run['id'], 'succeeded')
                repairs = [call for call in self.repair_calls(run) if 'repair' in call]
                self.assertEqual([1, 2], [call['repair']['round'] for call in repairs if call['node']['id'] == 'coder'])
                self.assertEqual('approved', finished['steps']['reviewer']['repairState'])
                self.assertEqual(flow['graph'], finished['graph'])

    def assert_manual_correction_pause(self, run, completed_round, failed_node):
        owner = run['steps']['reviewer']
        self.assertEqual('failed', run['status'])
        self.assertEqual('awaiting_confirmation', owner['repairState'])
        self.assertEqual('manual', owner['repairMode'])
        self.assertNotIn('repairCheckpoint', owner)
        self.assertNotIn('stoppedRepairCheckpoint', owner)
        self.assertNotIn('deliver', run['steps'])
        capability = run['capabilities']['correction']
        self.assertEqual('reviewer', capability['ownerId'])
        self.assertEqual(failed_node, capability['failedNodeId'])
        self.assertEqual(completed_round, capability['round'])
        self.assertEqual(completed_round + 1, capability['nextRound'])
        self.assertEqual(len(owner['repairHistory']), capability['historyLength'])
        self.assertTrue(capability['canContinue'])
        self.assertTrue(capability['canContinueAutomatically'])
        if completed_round == 0:
            self.assertFalse(capability['canRetryStep'])

    def test_55_manual_review_correction_pauses_before_each_round_and_preserves_delivery_approval(self):
        project = self.project()
        delivery = self.profile_connection(project, 'Delivery', 'github')['id']
        flow = self.repair_flow(project, delivery_config={'mode': 'approved-pr', 'connection': 'delivery'},
                                correction_mode='manual', correction_round_limit=2)
        run = self.request(self.admin, 201, project + '/runs', 'POST', {
            'flowId': flow['id'], 'input': {'reviewRepairFixture': 'format-recovery'}, 'connectionIds': {'delivery': delivery},
        })
        run_url = f'{project}/runs/{run["id"]}'
        paused = self.wait_for(project, run['id'], 'failed')
        self.assert_manual_correction_pause(paused, 0, 'reviewer')
        self.assertEqual(['outside', 'coder', 'test-a', 'test-b', 'reviewer'],
                         [call['node']['id'] for call in self.repair_calls(run)])
        self.assertEqual([0, 0, 0, 0], [entry['round'] for entry in paused['steps']['reviewer']['repairHistory']])
        self.request(self.admin, 409, run_url + '/retry', 'POST', self.correction_retry(paused, 'retry-correction-step'))

        flow_url = f'{project}/flows/{flow["id"]}'
        current = self.request(self.admin, 200, flow_url)
        new_graph = {**flow['graph'], 'correctionMode': 'automatic', 'correctionRoundLimit': 1}
        edited = self.request(self.admin, 200, flow_url + '/draft', 'PUT', {
            'revision': current['revision'], 'graph': new_graph,
        })
        revised = self.request(self.admin, 200, flow_url + '/publish', 'POST', {'revision': edited['revision']})
        self.assertEqual(2, revised['publishedVersion'])

        first = self.correction_retry(paused, 'continue-correction')
        self.request(self.admin, 200, run_url + '/retry', 'POST', first)
        paused_again = self.wait_for(project, run['id'], 'failed')
        self.assert_manual_correction_pause(paused_again, 1, 'coder')
        self.assertEqual(flow['graph'], paused_again['graph'])
        self.assertEqual(1, paused_again['version'])
        repairs = [call for call in self.repair_calls(run) if 'repair' in call]
        self.assertEqual(['coder'], [call['node']['id'] for call in repairs])
        self.assertEqual(1, repairs[0]['repair']['round'])
        self.request(self.admin, 200, run_url + '/retry', 'POST', first)
        self.request(self.admin, 409, run_url + '/retry', 'POST', {**first, 'requestId': str(uuid.uuid4())})
        self.assertEqual(repairs, [call for call in self.repair_calls(run) if 'repair' in call])

        self.request(self.admin, 200, run_url + '/retry', 'POST', self.correction_retry(paused_again, 'continue-correction'))
        waiting = self.wait_for(project, run['id'], 'waiting_approval')
        self.assertEqual('approved', waiting['steps']['reviewer']['repairState'])
        calls = self.repair_calls(run)
        self.assertEqual([('coder', 1), ('coder', 2), ('test-a', 2), ('test-b', 2), ('reviewer', 2)],
                         [(call['node']['id'], call['repair']['round']) for call in calls if 'repair' in call])
        self.assertFalse(calls[-1]['approved'])
        self.assertNotIn('pullRequestUrl', waiting['steps']['deliver']['output'])
        self.request(self.admin, 409, run_url + '/retry', 'POST',
                     self.correction_retry(paused_again, 'continue-correction-automatic'))
        self.request(self.admin, 200, run_url + '/approve', 'POST', {'nodeId': 'deliver', 'approved': True})
        finished = self.wait_for(project, run['id'], 'succeeded')
        self.assertTrue(self.repair_calls(run)[-1]['approved'])
        self.assertEqual(Runner.second_correction, finished['steps']['deliver']['output']['snapshot'])
        self.assertEqual(flow['graph'], finished['graph'])

    def test_56_manual_adaptive_test_pause_can_switch_to_automatic_with_remaining_budget(self):
        project = self.project()
        nodes = [node('trigger'), node('coder'), node('test-a', 'test', {'recipe': 'project'}), node('reviewer'), node('deliver')]
        ids = [item['id'] for item in nodes]
        definition = {**graph(nodes, *(edge(a, b) for a, b in zip(ids, ids[1:]))),
                      'correctionMode': 'manual', 'correctionRoundLimit': 3}
        flow, _ = self.publish(project, definition)
        run = self.start(project, flow, {'reviewRepairFixture': 'initial-exhaust'})
        retry_url = f'{project}/runs/{run["id"]}/retry'
        paused = self.wait_for(project, run['id'], 'failed')
        self.assert_manual_correction_pause(paused, 0, 'test-a')
        summary = next(item for item in self.request(self.admin, 200, project + '/runs') if item['id'] == run['id'])
        self.assertEqual(('correction', 'reviewer'), (summary['outcome']['reason'], summary['outcome']['stepLabel']))
        self.assertEqual(['coder', 'test-a'], [call['node']['id'] for call in self.repair_calls(run)])
        failure = paused['steps']['reviewer']['repairHistory'][-1]
        self.assertEqual('missing-route', failure['output']['verification'][0]['id'])
        self.request(self.admin, 200, retry_url, 'POST', self.correction_retry(paused, 'continue-correction'))
        paused_again = self.wait_for(project, run['id'], 'failed')
        self.assert_manual_correction_pause(paused_again, 1, 'test-a')
        self.assertEqual(['coder', 'test-a', 'coder', 'test-a'], [call['node']['id'] for call in self.repair_calls(run)])

        automatic = self.correction_retry(paused_again, 'continue-correction-automatic')
        self.request(self.admin, 409, retry_url, 'POST', {**automatic, 'historyLength': automatic['historyLength'] - 1})
        self.request(self.admin, 200, retry_url, 'POST', automatic)
        exhausted = self.wait_for(project, run['id'], 'failed')
        review = exhausted['steps']['reviewer']
        self.assertEqual('exhausted', review['repairState'])
        self.assertEqual('automatic', review['repairMode'])
        self.assertNotIn('deliver', exhausted['steps'])
        calls = self.repair_calls(run)
        repairs = [call for call in calls if 'repair' in call]
        self.assertEqual([('coder', 1), ('test-a', 1), ('coder', 2), ('test-a', 2), ('coder', 3), ('test-a', 3)],
                         [(call['node']['id'], call['repair']['round']) for call in repairs])
        capability = exhausted['capabilities']['correction']
        self.assertEqual(3, capability['round'])
        self.assertEqual(4, capability['nextRound'])
        self.assertTrue(capability['canContinue'])
        self.assertFalse(capability['canContinueAutomatically'])
        self.request(self.admin, 200, retry_url, 'POST', automatic)
        self.request(self.admin, 409, retry_url, 'POST', self.correction_retry(exhausted, 'continue-correction-automatic'))
        self.assertEqual(calls, self.repair_calls(run))

    def test_57_manual_review_pause_can_switch_to_automatic_and_succeed_without_another_click(self):
        project = self.project()
        flow = self.repair_flow(project, correction_mode='manual')
        run = self.start(project, flow, {'reviewRepairFixture': 'format-recovery'})
        paused = self.wait_for(project, run['id'], 'failed')
        self.assert_manual_correction_pause(paused, 0, 'reviewer')
        retry_url = f'{project}/runs/{run["id"]}/retry'
        body = self.correction_retry(paused, 'continue-correction-automatic')
        self.request(self.admin, 200, retry_url, 'POST', body)
        finished = self.wait_for(project, run['id'], 'succeeded')
        calls = self.repair_calls(run)
        self.assertEqual([('coder', 1), ('coder', 2), ('test-a', 2), ('test-b', 2), ('reviewer', 2)],
                         [(call['node']['id'], call['repair']['round']) for call in calls if 'repair' in call])
        self.assertEqual('approved', finished['steps']['reviewer']['repairState'])
        self.assertEqual('deliver', calls[-1]['node']['id'])
        self.assertEqual(Runner.second_correction, calls[-1]['previous']['reviewer']['output']['snapshot'])
        self.assertEqual('manual', finished['graph']['correctionMode'])
        self.request(self.admin, 200, retry_url, 'POST', body)
        self.assertEqual(calls, self.repair_calls(run))

    def test_58_manual_correction_availability_respects_viewer_rights_and_recovery_fences(self):
        project = self.project()
        self.request(self.admin, 200, project + '/members', 'POST', {'username': 'member', 'role': 'member'})
        flow = self.repair_flow(project, correction_mode='manual')
        parent_flow, _ = self.publish(project, graph([node('trigger'), node('approval')], edge('trigger', 'approval')))
        grandparent = self.start(project, parent_flow)
        self.wait_for(project, grandparent['id'], 'waiting_approval')
        self.request(self.admin, 200, f'{project}/runs/{grandparent["id"]}/cancel', 'POST')
        self.wait_for(project, grandparent['id'], 'canceled')
        parent = self.start(project, parent_flow)
        self.wait_for(project, parent['id'], 'waiting_approval')
        self.request(self.admin, 200, f'{project}/runs/{parent["id"]}/approve', 'POST', {
            'nodeId': 'approval', 'approved': True,
        })
        self.wait_for(project, parent['id'], 'succeeded')

        config = dict(part.split('=', 1) for part in os.environ['STUDIO_TEST_DATABASE'].split(';') if part)
        override = os.environ.get('STUDIO_TEST_PSQL_COMMAND')
        psql = shlex.split(override) if override else [
            'psql', '-h', config['Host'], '-p', config.get('Port', '5432'), '-U', config['Username'],
        ]
        fences = (
            ('expired', "UPDATE studio_runs SET updated_at=now()-interval '31 days' WHERE id=:'run_id';"),
            ('cleanup', "UPDATE studio_runs SET volume_cleanup_at='infinity' WHERE id=:'run_id';"),
            ('canceled ancestor', """INSERT INTO studio_run_subflows(parent_run_id,node_id,child_run_id)
                                   VALUES(:'grandparent_id','fixture-parent',:'parent_id'),
                                         (:'parent_id','fixture-child',:'run_id');"""),
        )
        for fence, update in fences:
            with self.subTest(fence=fence):
                run = self.start(project, flow, {'reviewRepairFixture': 'format-recovery'})
                run_url = f'{project}/runs/{run["id"]}'
                paused = self.wait_for(project, run['id'], 'failed')
                self.assert_manual_correction_pause(paused, 0, 'reviewer')
                self.assertTrue(paused['capabilities']['correctionAvailable'])
                viewer = self.request(self.member, 200, run_url)
                self.assertTrue(viewer['capabilities']['correctionAvailable'])
                self.assertFalse(viewer['capabilities']['canRestart'])
                self.assertEqual([], viewer['capabilities']['retryableNodeIds'])
                self.assertNotIn('correction', viewer['capabilities'])
                self.assertEqual(paused['steps'], viewer['steps'])
                for client in (self.admin, self.member):
                    listed = next(item for item in self.request(client, 200, project + '/runs') if item['id'] == run['id'])
                    self.assertEqual(('correction', 'reviewer'), (listed['outcome']['reason'], listed['outcome']['stepLabel']))

                modes = ('continue-correction', 'continue-correction-automatic')
                requests = [self.correction_retry(paused, mode) for mode in modes]
                for body in requests:
                    self.request(self.member, 403, run_url + '/retry', 'POST', body)

                # Age or retire the retained checkout, or record a child lineage with a terminal canceled ancestor.
                subprocess.run([*psql, '-d', config['Database'], '-qXAt', '-v', 'ON_ERROR_STOP=1',
                                '-v', f'run_id={uuid.UUID(run["id"])}', '-v', f'parent_id={uuid.UUID(parent["id"])}',
                                '-v', f'grandparent_id={uuid.UUID(grandparent["id"])}'], input=update,
                               env={**os.environ, 'PGPASSWORD': config.get('Password', '')}, text=True,
                               capture_output=True, check=True)

                calls = self.repair_calls(run)
                for client in (self.admin, self.member):
                    detail = self.request(client, 200, run_url)
                    self.assertFalse(detail['capabilities']['correctionAvailable'])
                    self.assertNotIn('correction', detail['capabilities'])
                    self.assertEqual(paused['steps'], detail['steps'])
                    listed = next(item for item in self.request(client, 200, project + '/runs') if item['id'] == run['id'])
                    self.assertEqual('failed', listed['outcome']['reason'])
                for body in requests:
                    self.request(self.admin, 409, run_url + '/retry', 'POST', body)
                self.assertEqual(calls, self.repair_calls(run))


    def test_99_user_started_runs_are_owner_only(self):
        project = self.project()
        flow, path = self.publish(project, graph([node('trigger')]))
        self.request(self.admin, 200, project + '/members', 'POST', {'username': 'member', 'role': 'member'})
        trigger = self.request(self.admin, 201, project + '/triggers', 'POST', {
            'flowId': flow['id'], 'name': 'panel', 'provider': 'task', 'secret': 'owner-only-secret',
        })
        fire = f'{project}/triggers/{trigger["id"]}/fire'
        self.request(self.member, 403, project + '/runs', 'POST', {'flowId': flow['id']})
        self.request(self.member, 403, fire, 'POST', {'eventId': 'member-event', 'input': {'task': 'x'}})
        self.request(self.admin, 202, fire, 'POST', {'eventId': 'owner-event', 'input': {'task': 'x'}})
        owned = self.start(project, flow)
        self.wait_for(project, owned['id'], 'succeeded')
        # A restart creates a new run, so it is owner-only even for the run's requester.
        with self.member_as_owner(project):
            requested = self.start(project, flow, client=self.member)
            self.wait_for(project, requested['id'], 'succeeded')
        self.assertTrue(self.request(self.admin, 200, f'{project}/runs/{owned["id"]}')['capabilities']['canRestart'])
        self.assertTrue(self.request(self.admin, 200, f'{project}/runs/{requested["id"]}')['capabilities']['canRestart'])
        self.assertFalse(self.request(self.member, 200, f'{project}/runs/{requested["id"]}')['capabilities']['canRestart'])
        restart = f'{project}/runs/{requested["id"]}/restart'
        self.request(self.member, 403, restart, 'POST', {'requestId': str(uuid.uuid4())})
        self.request(self.admin, 201, restart, 'POST', {'requestId': str(uuid.uuid4())})

if __name__ == '__main__':
    unittest.main(verbosity=2)
