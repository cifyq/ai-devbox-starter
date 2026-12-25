#!/usr/bin/env python3
"""Exercise signed Jira issues through Studio's webhook, agent dispatch bodies and Jira write-back (faked Atlassian API)."""
import hashlib
import hmac
import json
import socket
import pathlib
import secrets
import ssl
import subprocess
import tempfile
import threading
import unittest
import uuid
from http.server import ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import urlsplit

import control_plane as studio
import github_source as source_fixture


CLOUD = '70ab4de0-4611-4c10-91b1-c7798c592489'
SITE = 'https://fixture.atlassian.net'
SNAPSHOT = 'a' * 40
PULL_REQUEST = 'https://github.com/fixture/project/pull/12'
TEST_SUMMARY = 'All 12 fixture checks passed.'
SOURCE = {'kind': 'git', 'location': 'https://github.com/fixture/project', 'ref': 'refs/heads/main'}
TOKEN = 'fixture-jira-key'
AGENT_TYPES = ('council', 'coder', 'test', 'reviewer', 'agent')


class JiraRunner(studio.Runner):
    calls = []
    failing = set()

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
        if node['id'] in self.failing:
            self.write_json({'status': 'failed', 'output': {'summary': 'Fixture failure.'}})
            return
        output = {'snapshot': SNAPSHOT, 'summary': node['id']}
        if node['type'] == 'test':
            output.update(exitCode=0, summary=TEST_SUMMARY)
        if node['type'] == 'reviewer':
            output['verdict'] = 'approve'
        if node['type'] == 'deliver':
            output.update(draft=True, pullRequestUrl=PULL_REQUEST)
        self.write_json({'status': 'succeeded', 'output': output})


class Atlassian(source_fixture.GitHub):
    """Just enough of api.atlassian.com for the task.comment and task.update actions."""
    lock = threading.Lock()
    issues = {}
    log = []
    accessible = None

    def body(self):
        return json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))) or b'null')

    def route(self, method):
        address = urlsplit(self.path)
        with self.lock:
            self.log.append((method, self.path))
        if self.headers.get('Host') != 'api.atlassian.com' or self.headers.get('Authorization') != 'Bearer ' + TOKEN:
            self.reply(401, {})
            return
        prefix = f'/ex/jira/{CLOUD}/rest/api/3/'
        if address.path == '/oauth/token/accessible-resources':
            self.reply(200, [{'id': CLOUD, 'url': SITE, 'name': 'Fixture'}] if self.accessible is None else self.accessible)
        elif address.path == prefix + 'myself':
            self.reply(200, {'accountId': 'studio-account'})
        elif address.path.startswith(prefix + 'issue/'):
            key, *route = address.path.removeprefix(prefix + 'issue/').split('/')
            issue = self.issues.get(key)
            if issue is None:
                self.reply(404, {})
            elif not route and issue.get('drop'):
                # Close the TLS connection without answering, as a lost network would.
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
            elif not route and issue.get('http_status'):
                self.reply(issue['http_status'], {})
            elif not route:
                self.reply(200, {'id': issue['id'], 'key': issue.get('returned_key', key),
                                 'fields': {**issue['fields'], 'status': {'name': issue['status']}}})
            elif route == ['comment']:
                self.comment(method, issue)
            elif route == ['transitions']:
                if method == 'POST':
                    chosen = next(item for item in issue['transitions'] if item['id'] == self.body()['transition']['id'])
                    issue['status'] = chosen['to']['name']
                    self.reply(204, '')
                else:
                    self.reply(200, {'transitions': issue['transitions']})
            else:
                self.reply(404, {})
        else:
            self.reply(404, {})

    def comment(self, method, issue):
        if method == 'GET':
            self.reply(200, {'comments': issue['comments']})
            return
        stored = {'id': str(1000 + len(issue['comments'])), 'body': self.body()['body']}
        issue['comments'].append(stored)
        if issue.get('lose_reply'):
            issue['lose_reply'] = False
            self.reply(503, {})
        else:
            self.reply(201, stored)

    def do_GET(self):
        self.route('GET')

    def do_POST(self):
        self.route('POST')

    @classmethod
    def issue(cls, key, transitions=(('31', 'In Review'),), id=None, fields=None, **extra):
        cls.issues[key] = {'status': 'In Progress', 'comments': [], 'id': id or '99' + key.split('-')[1],
                           'fields': {'project': {'key': 'OPS'}, 'summary': 'Pulled summary', **(fields or {})}, **extra, 'transitions': [
            {'id': identifier, 'name': 'Move', 'to': {'name': name}} for identifier, name in transitions]}

    @classmethod
    def comments_on(cls, key):
        return cls.issues[key]['comments']


class Proxy(source_fixture.Proxy):
    def do_CONNECT(self):
        if self.path != 'api.atlassian.com:443':
            self.send_error(403)
            return
        self.send_response(200)
        self.end_headers()
        with self.server.tls.wrap_socket(self.connection, server_side=True) as connection:
            Atlassian(connection, self.client_address, self.server)


def adf(*paragraphs):
    return {'type': 'doc', 'version': 1, 'content': [
        {'type': 'paragraph', 'content': [{'type': 'text', 'text': text}] if text else []} for text in paragraphs]}


class JiraTaskWorkflow(unittest.TestCase):
    request = studio.ControlPlane.request
    stop = staticmethod(studio.ControlPlane.stop)
    wait_for = studio.ControlPlane.wait_for

    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        root = pathlib.Path(folder.name)
        cert, key = root / 'fixture.crt', root / 'fixture.key'
        subprocess.run(['openssl', 'req', '-new', '-x509', '-nodes', '-days', '1', '-newkey', 'rsa:2048',
                        '-subj', '/CN=api.atlassian.com', '-addext', 'subjectAltName=DNS:api.atlassian.com',
                        '-keyout', str(key), '-out', str(cert)], check=True, capture_output=True)
        proxy = ThreadingHTTPServer(('127.0.0.1', 0), Proxy)
        proxy.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        proxy.tls.load_cert_chain(cert, key)
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        cls.addClassCleanup(proxy.server_close)
        cls.addClassCleanup(proxy.shutdown)
        origin = f'http://127.0.0.1:{proxy.server_port}'
        JiraRunner.calls.clear()
        with patch.object(studio, 'Runner', JiraRunner), patch.dict('os.environ', {
                'STUDIO_TEST_EXTERNAL_PROXY': origin, 'SSL_CERT_FILE': str(cert)}):
            studio.ControlPlane.setUpClass.__func__(cls)
        status, result = cls.admin.call('/api/auth/accept', 'POST', {'token': cls.invite, 'password': 'fixture-jira-tasks-password'})
        if status != 200:
            raise RuntimeError(f'Could not sign into the Studio fixture: {result}')

    def project(self):
        result = self.request(self.admin, 201, '/api/projects', 'POST', {'name': 'Jira tasks', 'source': SOURCE})
        return f'/api/projects/{result["id"]}'

    def connection(self, project, provider, secret='fixture-connection'):
        return self.request(self.admin, 201, project + '/connections', 'POST', {
            'name': f'{provider} {uuid.uuid4().hex[:6]}', 'provider': provider, 'scope': 'project', 'secret': secret})['id']

    def resource(self, project, connection=None):
        return self.request(self.admin, 201, project + '/integrations/resources', 'POST', {
            'name': 'Jira OPS', 'kind': 'task', 'provider': 'jira', 'connectionId': connection or self.connection(project, 'jira', TOKEN),
            'config': {'cloudId': CLOUD, 'projectKey': 'OPS', 'siteUrl': SITE, 'statusMap': {'in_review': 'In Review', 'done': 'Done'}},
        })['id']

    def flow(self, project, nodes, edges=None):
        connections = {'design': self.connection(project, 'codex'), 'coder': self.connection(project, 'codex'),
                       'delivery': self.connection(project, 'github'), 'openai': self.connection(project, 'openai')}
        definition = studio.graph(nodes, *(edges or [studio.edge(left['id'], right['id']) for left, right in zip(nodes, nodes[1:])]))
        flow = self.request(self.admin, 201, project + '/flows', 'POST', {
            'name': 'Jira task', 'graph': definition, 'connectionIds': connections})
        return self.request(self.admin, 200, f'{project}/flows/{flow["id"]}/publish', 'POST', {'revision': flow['revision']})

    def trigger(self, project, flow, resource=None, event='jira:issue_created'):
        secret = secrets.token_urlsafe(24)
        body = {'name': 'Jira', 'provider': 'jira', 'flowId': flow['id'], 'secret': secret, 'filter': {'event': event}}
        if resource:
            body['taskResourceId'] = resource
        return self.request(self.admin, 201, project + '/triggers', 'POST', body), secret

    def hook(self, trigger, secret, payload, event_id, expected=202):
        raw = json.dumps(payload).encode()
        signature = 'sha256=' + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        status, body = self.anonymous.call(trigger['url'], 'POST', raw=raw, headers={
            'X-Hub-Signature': signature, 'X-Atlassian-Webhook-Identifier': event_id})
        self.assertEqual(expected, status, body)
        return body

    @staticmethod
    def event(key='OPS-7', fields=None, issue_id=None):
        number = key.split('-')[1]
        issue_id = issue_id or f'99{number:0>2}'
        return {
            'webhookEvent': 'jira:issue_created', 'timestamp': 1766500000000,
            # About 3 KB of account data and empty custom fields that must never reach an agent.
            'user': {'accountId': 'acct-1', 'displayName': 'Reporter Person', 'emailAddress': 'reporter@example.com',
                     'avatarUrls': {size: f'https://avatar.example/{size}/{"x" * 80}' for size in ('16x16', '24x24', '32x32', '48x48')}},
            'issue': {'id': issue_id, 'key': key, 'self': f'{SITE}/rest/api/3/issue/{issue_id}', 'fields': {
                'project': {'key': 'OPS'}, 'summary': 'Fix the şehir label', 'description': 'Keep the existing route.\nAdd a fixture.',
                'labels': ['backend', 'p0'], 'priority': {'name': 'High'}, 'issuetype': {'name': 'Bug'},
                'creator': {'accountId': 'acct-1', 'displayName': 'Reporter Person'},
                **{f'customfield_{10000 + index}': None if index % 2 else {'value': 'x' * 60} for index in range(24)},
                **(fields or {})}},
        }

    def agent_nodes(self):
        return [studio.node('trigger'),
                studio.node('council', config={'mode': 'codex-only', 'connections': {'codex': 'design'}}),
                studio.node('coder', config={'agent': 'codex', 'connection': 'coder'}), studio.node('test'),
                studio.node('reviewer'), studio.node('agent'), studio.node('notify', 'http', {'url': 'http://fixture.test:8080/start', 'bodyFrom': {}}),
                studio.node('deliver', config={'mode': 'draft-pr', 'connection': 'delivery', 'base': 'main'})]

    @staticmethod
    def dispatched(run_id):
        return {call['node']['type']: call for call in JiraRunner.calls if call['runId'] == run_id}

    def test_signed_issue_gives_agents_normalized_input_and_deliver_the_tracker_key(self):
        project = self.project()
        flow = self.flow(project, self.agent_nodes())
        resource = self.resource(project)
        trigger, secret = self.trigger(project, flow, resource)
        payload = self.event()
        status, _ = self.anonymous.call(trigger['url'], 'POST', raw=json.dumps(payload).encode(), headers={
            'X-Hub-Signature': 'sha256=' + 'f' * 64, 'X-Atlassian-Webhook-Identifier': 'bad-signature'})
        self.assertEqual(401, status)

        delivery = self.hook(trigger, secret, payload, 'event-1')
        run = self.wait_for(project, delivery['runId'], 'succeeded')
        expected = {'provider': 'jira', 'taskId': 'OPS-7', 'task': 'Fix the şehir label',
                    'description': 'Keep the existing route.\nAdd a fixture.', 'issueType': 'Bug', 'priority': 'High',
                    'labels': ['backend', 'p0']}
        calls = self.dispatched(run['id'])
        self.assertEqual([*AGENT_TYPES, 'http', 'deliver'], [call['node']['type'] for call in JiraRunner.calls if call['runId'] == run['id']])
        for kind in AGENT_TYPES:
            with self.subTest(step=kind):
                self.assertEqual(expected, calls[kind]['input'])
                self.assertNotIn('githubIssue', calls[kind])
                self.assertNotIn('trackerTask', calls[kind])
        # HTTP bodies keep the verified payload; only agent steps get the trimmed object.
        self.assertEqual(payload, calls['http']['input'])
        self.assertEqual(payload, calls['http']['node']['config']['body'])
        # The deliver step keeps the verified payload as input and adds only the tracker identity.
        self.assertEqual(payload, calls['deliver']['input'])
        self.assertEqual({'provider': 'jira', 'key': 'OPS-7'}, calls['deliver']['trackerTask'])
        self.assertNotIn('githubIssue', calls['deliver'])
        self.assertEqual({**payload, 'taskId': 'OPS-7'}, run['steps']['trigger']['output'])
        self.assertEqual(payload, run['input'])

        # JP-AC-2: a retry with the same identifier, or the same body under a new identifier, finds the same run.
        for event_id in ('event-1', 'a-new-identifier'):
            self.assertEqual({'runId': run['id'], 'duplicate': True}, self.hook(trigger, secret, payload, event_id, expected=200))
        self.assertEqual([run['id']], [item['id'] for item in self.request(self.admin, 200, project + '/runs')])
        self.assertEqual(7, len([call for call in JiraRunner.calls if call['runId'] == run['id']]))

    def test_description_flattening_limits_and_fallback_to_the_raw_payload(self):
        project = self.project()
        flow = self.flow(project, [studio.node('trigger'), studio.node('coder', config={'agent': 'codex', 'connection': 'coder'})])
        resource = self.resource(project)
        trigger, secret = self.trigger(project, flow, resource)
        unbound, unbound_secret = self.trigger(project, flow)
        document = {'type': 'doc', 'version': 1, 'content': [
            {'type': 'heading', 'attrs': {'level': 2}, 'content': [{'type': 'text', 'text': 'Goal'}]},
            {'type': 'paragraph', 'content': [{'type': 'text', 'text': 'First line'}, {'type': 'hardBreak'},
                                              {'type': 'text', 'text': 'second ', 'marks': [{'type': 'strong'}]},
                                              {'type': 'mention', 'attrs': {'id': '1', 'text': '@dev'}}]},
            {'type': 'bulletList', 'content': [{'type': 'listItem', 'content': [
                {'type': 'paragraph', 'content': [{'type': 'text', 'text': 'item'}]}]}]},
            {'type': 'media', 'attrs': {'id': 'ignored'}},
        ]}
        long_text = 'a' * 7998 + '\u0007😀' + 'b' * 500
        cases = {
            'ADF description': ('OPS-11', {'description': document, 'labels': [f'label-{index}-' + 'x' * 70 for index in range(30)]},
                                {'description': 'Goal\nFirst line\nsecond @dev\nitem', 'labels': [(f'label-{index}-' + 'x' * 70)[:64] for index in range(20)]}),
            'over-long text with control characters': ('OPS-12', {'description': long_text, 'summary': 'T\u0001' + 'x' * 300},
                                                       {'description': 'a' * 7998 + '😀', 'task': 'T' + 'x' * 254}),
            'cut inside a surrogate pair': ('OPS-19', {'description': 'a' * 7999 + '😀'}, {'description': 'a' * 7999}),
            'missing description and metadata': ('OPS-13', {'description': None, 'labels': 'not-a-list', 'priority': None, 'issuetype': None},
                                                 {'description': '', 'labels': []}),
        }
        for name, (key, fields, changes) in cases.items():
            with self.subTest(case=name):
                run = self.wait_for(project, self.hook(trigger, secret, self.event(key, fields), key)['runId'], 'succeeded')
                sent = self.dispatched(run['id'])['coder']['input']
                self.assertEqual({'provider', 'taskId', 'task', 'description', 'labels'} | ({'issueType', 'priority'} if 'priority' not in fields else set()),
                                 set(sent))
                for field, value in changes.items():
                    self.assertEqual(value, sent[field])
                self.assertLessEqual(len(sent['description']), 8000)

        # Without a usable summary, or without a registered task, agents keep the raw webhook JSON.
        missing = self.event('OPS-14', {'summary': ''})
        no_string = self.event('OPS-15', {'summary': {'unexpected': 'object'}})
        for payload, hook, hook_secret in ((missing, trigger, secret), (no_string, trigger, secret),
                                           (self.event('OPS-16'), unbound, unbound_secret)):
            with self.subTest(fallback=payload['issue']['key']):
                run = self.wait_for(project, self.hook(hook, hook_secret, payload, payload['issue']['key'])['runId'], 'succeeded')
                self.assertEqual(payload, self.dispatched(run['id'])['coder']['input'])
        # A manual run has no verified Jira origin either, even when its input looks like a webhook.
        manual = self.request(self.admin, 201, project + '/runs', 'POST', {'flowId': flow['id'], 'input': self.event('OPS-17')})
        run = self.wait_for(project, manual['id'], 'succeeded')
        self.assertEqual(self.event('OPS-17'), self.dispatched(run['id'])['coder']['input'])

    def test_unexpected_shapes_and_unicode_format_characters_are_handled(self):
        project = self.project()
        flow = self.flow(project, [studio.node('trigger'), studio.node('coder', config={'agent': 'codex', 'connection': 'coder'})])
        trigger, secret = self.trigger(project, flow, self.resource(project))

        def sent(key, fields):
            payload = self.event(key, fields)
            run = self.wait_for(project, self.hook(trigger, secret, payload, key)['runId'], 'succeeded')
            return self.dispatched(run['id'])['coder']['input']

        # JSON shapes Jira does not send must not interrupt the step; the unusable fields are simply omitted.
        mention = {'type': 'doc', 'version': 1, 'content': [{'type': 'paragraph', 'content': [
            {'type': 'text', 'text': 'Hello '}, {'type': 'mention', 'attrs': 'not-an-object'}, {'type': 'text', 'text': 'there'}]}]}
        odd = sent('OPS-21', {'issuetype': 'Bug', 'priority': ['High'], 'description': mention, 'labels': ['ok', 7, None, {'x': 1}]})
        self.assertEqual({'provider': 'jira', 'taskId': 'OPS-21', 'task': 'Fix the \u015fehir label', 'description': 'Hello there',
                          'labels': ['ok']}, odd)
        self.assertEqual('', sent('OPS-22', {'description': ['not', 'text'], 'issuetype': {'name': ['x']}, 'priority': 5})['description'])

        # Bidi overrides, directional marks and tag characters are removed; ordinary text and emoji stay.
        hidden = 'a\u202eb\u2066c\u2069d\u200ee\u200ff\U000e0041g \U0001f600'
        self.assertEqual('abcdefg \U0001f600', sent('OPS-23', {'description': hidden, 'summary': '\u202eSummary\U000e0049'})['description'])
        self.assertEqual('Summary', sent('OPS-24', {'summary': '\u202eSummary\U000e0049'})['task'])

        # The serialized object the council receives stays well under its 10,000-byte cut, so task and taskId survive.
        heavy = ('\u015f"\\' * 4000)[:8000]
        result = sent('OPS-25', {'description': heavy})
        encoded = json.dumps(result, ensure_ascii=False, sort_keys=True).encode()
        self.assertLessEqual(len(encoded), 9000)
        self.assertEqual(('OPS-25', 'Fix the \u015fehir label'), (result['taskId'], result['task']))
        self.assertTrue(result['description'] and heavy.startswith(result['description']))
        self.assertLess(len(result['description']), 8000)

    def write_back_flow(self, project, resource):
        """The template's graph: agents, deliver, then Jira write-back behind a condition on the verified task id."""
        nodes = [studio.node('trigger'), studio.node('council', config={'mode': 'codex-only', 'connections': {'codex': 'design'}}),
                 studio.node('coder', config={'agent': 'codex', 'connection': 'coder'}), studio.node('test'),
                 studio.node('reviewer'), studio.node('deliver', config={'mode': 'draft-pr', 'connection': 'delivery', 'base': 'main'}),
                 studio.node('has-task', 'condition', {'source': 'trigger', 'path': 'taskId', 'operator': 'exists'})]
        for node_id, action, inputs in (
                ('comment', 'task.comment', {'taskId': {'from': 'trigger', 'path': 'taskId'}, 'revision': {'from': 'deliver', 'path': 'snapshot'},
                                             'testSummary': {'from': 'test', 'path': 'summary'},
                                             'pullRequestUrl': {'from': 'deliver', 'path': 'pullRequestUrl'}}),
                ('status', 'task.update', {'taskId': {'from': 'trigger', 'path': 'taskId'}, 'status': 'in_review'})):
            nodes.append(studio.node(node_id, 'action', {'action': action, 'version': 1, 'resourceId': resource, 'inputs': inputs}))
        ids = [item['id'] for item in nodes]
        edges = [studio.edge(left, right, 'true' if right == 'comment' else None) for left, right in zip(ids, ids[1:])]
        return self.flow(project, nodes, edges)

    def test_manual_start_keeps_the_panel_input_and_skips_jira_write_back(self):
        Atlassian.log.clear()
        project = self.project()
        resource = self.resource(project)
        flow = self.write_back_flow(project, resource)
        panel = {'title': 'Typed in the panel', 'description': 'Describe the change here.'}
        manual = self.request(self.admin, 201, project + '/runs', 'POST', {'flowId': flow['id'], 'input': panel})
        run = self.wait_for(project, manual['id'], 'succeeded')
        calls = self.dispatched(run['id'])
        for kind in ('coder', 'test', 'reviewer'):
            self.assertEqual(panel, calls[kind]['input'])
        self.assertEqual(panel, calls['deliver']['input'])
        for kind, call in calls.items():
            self.assertNotIn('trackerTask', call, kind)
            self.assertNotIn('githubIssue', call, kind)
        self.assertNotIn('taskId', run['steps']['trigger']['output'])
        # The gated write-back steps never ran, so no provider operation exists and the Jira API was never called.
        self.assertEqual([], run['operations'])
        self.assertEqual([], Atlassian.log)
        self.assertNotIn(run['steps'].get('comment', {}).get('status'), ('succeeded', 'failed', 'waiting_connection'))
        self.assertNotIn(run['steps'].get('status', {}).get('status'), ('succeeded', 'failed', 'waiting_connection'))

    def test_agent_coder_runs_as_prompt_for_tracker_input_unless_opted_in(self):
        project = self.project()
        resource = self.resource(project)
        agent = {'agent': 'codex', 'connection': 'coder', 'execution': 'agent', 'interaction': 'autonomous',
                 'agentLimits': {'timeoutSeconds': 300}}
        default = self.flow(project, [studio.node('trigger'), studio.node('coder', config=agent)])
        opted = self.flow(project, [studio.node('trigger'), studio.node('coder', config={**agent, 'agentOnIntake': True})])
        for flow, expected in ((default, {'agent': 'codex', 'connection': 'coder', 'execution': 'prompt', 'interaction': 'autonomous'}),
                               (opted, {**agent, 'agentOnIntake': True})):
            trigger, secret = self.trigger(project, flow, resource)
            run = self.wait_for(project, self.hook(trigger, secret, self.event(), uuid.uuid4().hex)['runId'], 'succeeded')
            coder = self.dispatched(run['id'])['coder']
            self.assertEqual(expected, coder['node']['config'])
            self.assertNotIn('agentContext', coder)
            self.assertEqual('intake' if flow is default else None, run['steps']['coder']['output'].get('executionDowngraded'))
        # An agent coder without an interaction keeps the autonomous behaviour when it is downgraded.
        bare = self.flow(project, [studio.node('trigger'), studio.node('coder', config={'agent': 'codex', 'connection': 'coder', 'execution': 'agent'})])
        trigger, secret = self.trigger(project, bare, resource)
        run = self.wait_for(project, self.hook(trigger, secret, self.event('OPS-31'), uuid.uuid4().hex)['runId'], 'succeeded')
        coder = self.dispatched(run['id'])['coder']
        self.assertEqual(('prompt', 'autonomous'), (coder['node']['config']['execution'], coder['node']['config']['interaction']))
        self.assertFalse(coder['clarification']['allowed'])
        # The decision comes from the run origin: a Jira issue whose text cannot be parsed is downgraded too.
        for label, fields in (('empty', {'summary': ''}), ('object', {'summary': {'unexpected': 'object'}}), ('bidi-only', {'summary': '\u202e'})):
            trigger, secret = self.trigger(project, default, resource)
            run = self.wait_for(project, self.hook(trigger, secret, self.event(f'OPS-9{len(label)}', fields), uuid.uuid4().hex)['runId'], 'succeeded')
            self.assertEqual('prompt', self.dispatched(run['id'])['coder']['node']['config']['execution'], label)
            self.assertEqual('intake', run['steps']['coder']['output']['executionDowngraded'], label)
        # Any other webhook trigger is external as well.
        secret = 'fixture-generic-hook'
        generic = self.request(self.admin, 201, project + '/triggers', 'POST', {
            'name': 'Generic', 'provider': 'generic', 'flowId': default['id'], 'secret': secret, 'filter': {}})
        status, body = self.anonymous.call(generic['url'], 'POST', raw=b'{"task":"From a webhook"}', headers={'Authorization': 'Bearer ' + secret, 'X-Studio-Event-Id': 'generic-1'})
        self.assertEqual(202, status, body)
        run = self.wait_for(project, body['runId'], 'succeeded')
        self.assertEqual('prompt', self.dispatched(run['id'])['coder']['node']['config']['execution'])
        self.assertEqual('intake', run['steps']['coder']['output']['executionDowngraded'])
        # A panel run of the same flow keeps agent execution.
        run = self.wait_for(project, self.request(self.admin, 201, project + '/runs', 'POST', {
            'flowId': default['id'], 'input': {'title': 'Panel', 'description': 'Typed.'}})['id'], 'succeeded')
        coder = self.dispatched(run['id'])['coder']
        self.assertEqual(agent, coder['node']['config'])
        self.assertNotIn('executionDowngraded', run['steps']['coder']['output'])
        project = self.project()
        for config in ({'execution': 'prompt', 'agentOnIntake': True}, {'execution': 'agent', 'agent': 'codex', 'agentOnIntake': 'yes'}):
            flow = self.request(self.admin, 201, project + '/flows', 'POST', {'name': 'Bad', 'graph': studio.graph(
                [studio.node('trigger'), studio.node('coder', config=config)], studio.edge('trigger', 'coder'))})
            self.request(self.admin, 400, f'{project}/flows/{flow["id"]}/publish', 'POST', {'revision': flow['revision']})

    def test_comment_and_status_update_against_jira_blocked_and_rerun(self):
        project = self.project()
        resource = self.resource(project)
        flow = self.write_back_flow(project, resource)
        trigger, secret = self.trigger(project, flow, resource)

        Atlassian.issue('OPS-7')
        run = self.wait_for(project, self.hook(trigger, secret, self.event('OPS-7'), 'ok')['runId'], 'succeeded')
        comments = Atlassian.comments_on('OPS-7')
        self.assertEqual(1, len(comments))
        self.assertEqual('doc', comments[0]['body']['type'])
        text = json.dumps(comments[0]['body'])
        for evidence in (PULL_REQUEST, TEST_SUMMARY, SNAPSHOT, 'Studio operation'):
            self.assertIn(evidence, text)
        self.assertEqual('In Review', Atlassian.issues['OPS-7']['status'])
        self.assertEqual('succeeded', run['steps']['status']['status'])

        # No offered transition, or two matching ones, blocks the update and fails the run; the comment was posted once.
        for key, transitions in (('OPS-8', ()), ('OPS-9', (('31', 'In Review'), ('32', 'In Review')))):
            with self.subTest(key=key):
                Atlassian.issue(key, transitions)
                failed = self.wait_for(project, self.hook(trigger, secret, self.event(key), key)['runId'], 'failed')
                self.assertEqual('failed', failed['steps']['status']['status'])
                self.assertEqual('In Progress', Atlassian.issues[key]['status'])
                self.assertEqual(1, len(Atlassian.comments_on(key)))
                self.assertEqual(['succeeded', 'blocked'], [operation['state'] for operation in failed['operations']])

        # A comment whose response was lost is confirmed from Jira on retry instead of being posted again.
        Atlassian.issue('OPS-10', lose_reply=True)
        interrupted = self.wait_for(project, self.hook(trigger, secret, self.event('OPS-10'), 'lost')['runId'], 'interrupted')
        self.assertEqual(1, len(Atlassian.comments_on('OPS-10')))
        self.request(self.admin, 200, f'{project}/runs/{interrupted["id"]}/retry', 'POST', {
            'nodeId': 'comment', 'requestId': str(uuid.uuid4())})
        self.wait_for(project, interrupted['id'], 'succeeded')
        self.assertEqual(1, len(Atlassian.comments_on('OPS-10')))
        self.assertEqual('In Review', Atlassian.issues['OPS-10']['status'])

    def test_revoked_jira_connection_waits_for_a_reconnect(self):
        Atlassian.log.clear()
        project = self.project()
        connection = self.connection(project, 'jira', 'fixture-jira-key')
        resource = self.resource(project, connection)
        flow = self.write_back_flow(project, resource)
        trigger, secret = self.trigger(project, flow, resource)
        self.request(self.admin, 204, f'{project}/connections/{connection}', 'DELETE')
        waiting = self.wait_for(project, self.hook(trigger, secret, self.event('OPS-18'), 'revoked')['runId'], 'waiting_connection')
        self.assertEqual('waiting_connection', waiting['steps']['comment']['status'])
        self.assertEqual({'provider': 'jira', 'key': 'OPS-18'}, self.dispatched(waiting['id'])['deliver']['trackerTask'])
        self.assertEqual([], Atlassian.log)


if __name__ == '__main__':
    unittest.main(verbosity=2)
