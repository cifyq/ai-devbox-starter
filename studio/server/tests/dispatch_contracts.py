"""Exercise the API contracts for agent evidence, local checkout reuse, publication, and proxy limits."""
import pathlib
import socket
import subprocess
import tempfile
import time
import unittest
import urllib.error

import control_plane
from control_plane import Client, Runner, edge, graph, node


class DispatchContracts(unittest.TestCase):
    project = control_plane.ControlPlane.project
    publish = control_plane.ControlPlane.publish
    request = control_plane.ControlPlane.request
    start = control_plane.ControlPlane.start
    stop = staticmethod(control_plane.ControlPlane.stop)
    wait_for = control_plane.ControlPlane.wait_for

    @classmethod
    def setUpClass(cls):
        control_plane.ControlPlane.setUpClass.__func__(cls)
        status, response = cls.admin.call(
            '/api/auth/accept', 'POST', {'token': cls.invite, 'password': 'fixture-only-password'},
        )
        if status != 200:
            raise RuntimeError(response)

    def calls(self, run):
        return [call for call in Runner.calls if call['runId'] == run['id']]

    def bind_models(self, project, *providers):
        return {
            provider: self.request(self.admin, 201, project + '/connections', 'POST', {
                'name': f'{provider} fixture', 'provider': provider, 'scope': 'project', 'secret': 'fixture-key',
            })['id']
            for provider in providers
        }

    def test_agents_receive_only_active_ancestors(self):
        project = self.project()
        bindings = self.bind_models(project, 'codex', 'openai')
        definition = graph([
            node('trigger'), node('sibling', 'transform', {'value': {'decision': 'Unrelated'}}),
            node('gate', 'condition', {'path': 'route', 'operator': 'equals', 'value': 'other'}),
            node('skipped', 'transform'), node('entry', 'transform', {'value': 'Active'}),
            node('council', config={'mode': 'codex-only'}), node('coder', config={'agent': 'codex'}),
            node('reviewer', config={'agent': 'codex'}), node('agent'),
        ], edge('trigger', 'sibling'), edge('trigger', 'gate'), edge('trigger', 'entry'),
           edge('gate', 'skipped', 'true'), edge('gate', 'council', 'true'), edge('skipped', 'council'),
           edge('entry', 'council'), edge('council', 'coder'), edge('coder', 'reviewer'), edge('reviewer', 'agent'))
        flow, _ = self.publish(project, definition)
        run = self.request(self.admin, 201, project + '/runs', 'POST', {
            'flowId': flow['id'], 'connectionIds': bindings, 'input': {'route': 'active'},
        })
        final = self.wait_for(project, run['id'], 'succeeded')
        self.assertEqual('succeeded', final['steps']['sibling']['status'])
        self.assertEqual('succeeded', final['steps']['gate']['status'])
        self.assertEqual('skipped', final['steps']['skipped']['status'])
        calls = self.calls(run)
        roles = ['council', 'coder', 'reviewer', 'agent']
        self.assertEqual(roles, [call['node']['id'] for call in calls])
        for index, call in enumerate(calls):
            self.assertEqual({'trigger', 'entry', *roles[:index]}, set(call['previous']))
        self.assertEqual('codex-only', calls[1]['previous']['council']['output']['mode'])

    def test_correction_dispatch_adds_only_its_recorded_diagnostics_to_active_evidence(self):
        project = self.project()
        definition = graph([
            node('trigger'), node('sibling', 'transform', {'value': {'decision': 'Unrelated'}}),
            node('coder'), node('test-a', 'test', {'recipe': 'project'}), node('reviewer'), node('deliver'),
        ], edge('trigger', 'sibling'), edge('trigger', 'coder'), edge('coder', 'test-a'),
           edge('test-a', 'reviewer'), edge('reviewer', 'deliver'))
        flow, _ = self.publish(project, definition)
        run = self.start(project, flow, {'reviewRepairFixture': 'initial-patch-recovery'})
        self.wait_for(project, run['id'], 'succeeded')
        initial, test, first, second, retest, reviewer, delivery = self.calls(run)
        self.assertEqual(['coder', 'test-a', 'coder', 'coder', 'test-a', 'reviewer', 'deliver'],
                         [call['node']['id'] for call in (initial, test, first, second, retest, reviewer, delivery)])
        self.assertEqual({'trigger', 'coder', 'test-a'}, set(first['previous']))
        self.assertEqual('failed', first['previous']['test-a']['status'])
        self.assertIn('Expected HTTP 404, received 200.', first['previous']['test-a']['output']['summary'])
        self.assertEqual({'trigger', 'coder', 'test-a', 'Previous patch application'}, set(second['previous']))
        self.assertEqual(Runner.patch_diagnostic, second['previous']['Previous patch application']['output']['summary'])
        self.assertEqual({'trigger', 'coder'}, set(retest['previous']))
        self.assertEqual({'trigger', 'coder', 'test-a'}, set(reviewer['previous']))
        self.assertEqual({'trigger', 'coder', 'test-a', 'reviewer'}, set(delivery['previous']))
        self.assertEqual('approve', delivery['previous']['reviewer']['output']['verdict'])

    def test_review_on_a_sibling_branch_cannot_start_a_coder_correction(self):
        project = self.project()
        definition = graph([
            node('trigger'), node('coder'), node('entry', 'transform'), node('test', 'test'), node('reviewer'),
        ], edge('trigger', 'coder'), edge('trigger', 'entry'), edge('coder', 'test'), edge('entry', 'reviewer'))
        flow, _ = self.publish(project, definition)
        run = self.start(project, flow, {'reviewRepairFixture': 'reject'})
        final = self.wait_for(project, run['id'], 'failed')
        calls = self.calls(run)
        self.assertEqual(['coder', 'test', 'reviewer'], [call['node']['id'] for call in calls])
        self.assertEqual({'trigger', 'entry'}, set(calls[-1]['previous']))
        self.assertEqual('request_changes', final['steps']['reviewer']['output']['verdict'])
        self.assertEqual('stopped', final['steps']['reviewer']['repairState'])

    def test_checkout_dispatches_reuse_the_capture_after_the_import_disappears(self):
        directory = pathlib.Path(self.env['STUDIO_LOCAL_SOURCE_ROOT']) / 'capture-fixture'
        directory.mkdir()
        source = {'kind': 'local', 'location': directory.name}
        project = self.request(self.admin, 201, '/api/projects', 'POST', {'name': 'Capture fixture', 'source': source})
        path = f'/api/projects/{project["id"]}'
        ordered = [node('trigger'), node('coder'), node('approval'), node('http'), node('test'),
                   node('reviewer'), node('deliver', config={'mode': 'patch'})]
        ids = [item['id'] for item in ordered]
        flow, _ = self.publish(path, graph(ordered, *(edge(left, right) for left, right in zip(ids, ids[1:]))))
        run = self.start(path, flow)
        self.wait_for(path, run['id'], 'waiting_approval')
        (initial,) = self.calls(run)
        self.assertEqual('coder', initial['node']['id'])
        self.assertNotIn('reuseLocalSource', initial)
        directory.rmdir()
        self.request(self.admin, 200, f'{path}/runs/{run["id"]}/approve', 'POST', {
            'nodeId': 'approval', 'approved': True,
        })
        self.wait_for(path, run['id'], 'succeeded')
        _, http, *checkout = self.calls(run)
        self.assertEqual('http', http['node']['id'])
        self.assertIsNone(http.get('source'))
        self.assertNotIn('reuseLocalSource', http)
        self.assertEqual(['test', 'reviewer', 'deliver'], [call['node']['id'] for call in checkout])
        for call in checkout:
            self.assertEqual({**source, 'ref': None}, call['source'])
            self.assertIs(True, call['reuseLocalSource'])

    def test_paused_council_preserves_the_captured_revision_across_resume(self):
        project = self.project()
        rejected = self.request(self.admin, 201, project + '/connections', 'POST', {
            'name': 'Rejected fixture', 'provider': 'codex', 'scope': 'project', 'secret': 'fixture-rejected',
        })['id']
        fresh = self.bind_models(project, 'codex')
        definition = graph([node('trigger'), node('council', config={'mode': 'codex-only'})], edge('trigger', 'council'))
        flow, _ = self.publish(project, definition)
        input_data = {'reviewRepairFixture': 'local-council-volume-lost'}

        run = self.request(self.admin, 201, project + '/runs', 'POST', {
            'flowId': flow['id'], 'connectionIds': {'codex': rejected}, 'input': input_data,
        })
        paused = self.wait_for(project, run['id'], 'waiting_connection')
        self.assertEqual(Runner.original_snapshot, paused['steps']['council']['output']['snapshot'])
        (initial,) = self.calls(run)
        self.assertNotIn('reuseLocalSource', initial)

        self.request(self.admin, 204, f'{project}/connections/{rejected}', 'DELETE')
        resume = f'{project}/runs/{run["id"]}/resume'
        self.request(self.admin, 200, resume, 'POST', {})
        paused = self.wait_for(project, run['id'], 'waiting_connection')
        self.assertEqual(Runner.original_snapshot, paused['steps']['council']['output']['snapshot'])
        self.assertEqual([initial], self.calls(run))

        self.request(self.admin, 200, resume, 'POST', {'connectionIds': fresh})
        failed = self.wait_for(project, run['id'], 'failed')
        self.assertIn('captured local checkout is unavailable', failed['steps']['council']['output']['summary'])
        _, retried = self.calls(run)
        self.assertIs(True, retried['reuseLocalSource'])
        self.assertEqual(Runner.original_snapshot, retried['expectedLocalSourceRevision'])

        project = self.project()
        flow, _ = self.publish(project, definition)
        run = self.start(project, flow, input_data)
        paused = self.wait_for(project, run['id'], 'waiting_connection')
        self.assertNotIn('snapshot', paused['steps']['council']['output'])
        self.assertEqual([], self.calls(run))
        fresh = self.bind_models(project, 'codex')
        self.request(self.admin, 200, f'{project}/runs/{run["id"]}/resume', 'POST', {'connectionIds': fresh})
        self.wait_for(project, run['id'], 'succeeded')
        (new_capture,) = self.calls(run)
        self.assertNotIn('reuseLocalSource', new_capture)
        self.assertNotIn('expectedLocalSourceRevision', new_capture)

    def test_published_ids_match_runner_and_work_in_references_and_approvals(self):
        project = self.project()
        definition = graph([node('trigger'), node('item\u0000name', 'http')], edge('trigger', 'item\u0000name'))
        result = self.request(self.admin, 400, project + '/flows', 'POST', {'name': 'Check node ID', 'graph': definition})
        self.assertIn('Node identifiers cannot contain a null character', result['error'])
        for invalid in ('_lead', 'item/name', 'español', 'item\n', 'a' * 129):
            with self.subTest(identifier=invalid):
                definition = graph([node('trigger'), node(invalid, 'http')], edge('trigger', invalid))
                flow = self.request(self.admin, 201, project + '/flows', 'POST', {
                    'name': 'Check node ID', 'graph': definition,
                })
                result = self.request(self.admin, 400, f'{project}/flows/{flow["id"]}/publish', 'POST', {
                    'revision': flow['revision'],
                })
                self.assertIn('Node identifiers must be 1–128 characters', result['error'])
        approval = 'A' + '._:-' * 31 + 'X7z'
        remote = '7' + 'a' * 127
        definition = graph([node('trigger'), node(approval, 'approval'), node(remote, 'http', {
            'bodyFrom': {'source': approval, 'path': 'approved'},
        })], edge('trigger', approval), edge(approval, remote, 'true'))
        flow, _ = self.publish(project, definition)
        run = self.start(project, flow)
        waiting = self.wait_for(project, run['id'], 'waiting_approval')
        self.assertEqual(approval, waiting['pendingNodeId'])
        self.request(self.admin, 200, f'{project}/runs/{run["id"]}/approve', 'POST', {
            'nodeId': approval, 'approved': True,
        })
        self.wait_for(project, run['id'], 'succeeded')
        (call,) = self.calls(run)
        self.assertEqual(remote, call['node']['id'])
        self.assertIs(True, call['node']['config']['body'])

    def proxy_client(self, trusted, log):
        with socket.socket() as port:
            port.bind(('127.0.0.1', 0))
            url = f'http://127.0.0.1:{port.getsockname()[1]}'
        env = {**self.env, 'ASPNETCORE_URLS': url, 'STUDIO_TRUSTED_PROXY': trusted}
        server = subprocess.Popen(self.command, env=env, stdout=log, stderr=subprocess.STDOUT)
        self.addCleanup(self.stop, server)
        client = Client(url)
        for _ in range(50):
            try:
                if client.call('/healthz')[0] == 200:
                    return client
            except urllib.error.URLError:
                pass
            time.sleep(.1)
        log.seek(0)
        self.fail(log.read().decode())

    def test_auth_budget_uses_forwarded_client_only_from_a_trusted_proxy(self):
        def login(client, expected, forwarded_for):
            self.request(client, expected, '/api/auth/login', 'POST', {'username': 'unknown', 'password': ''},
                         headers={'X-Forwarded-For': forwarded_for})

        with tempfile.TemporaryFile() as log:
            client = self.proxy_client('127.0.0.1', log)
            for index in range(20):
                login(client, 401, f'198.51.100.{index + 1}, 192.0.2.1')
            login(client, 429, '198.51.100.200, 192.0.2.1')
            for _ in range(20):
                login(client, 401, '192.0.2.2')
            login(client, 429, '192.0.2.2')

        with tempfile.TemporaryFile() as log:
            client = self.proxy_client('127.0.0.2', log)
            for index in range(20):
                login(client, 401, f'192.0.2.{index + 1}')
            login(client, 429, '192.0.2.200')


if __name__ == '__main__':
    unittest.main()
