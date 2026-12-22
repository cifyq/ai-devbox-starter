#!/usr/bin/env python3
"""Exercise Studio's durable dispatch and subflow boundaries against disposable PostgreSQL."""
import json
import os
import shlex
import subprocess
import threading
import time
import unittest
import urllib.error
import uuid
from unittest.mock import patch

import control_plane as studio
from control_plane import edge, graph, node


REVIEWED = 'a' * 40
MERGED = 'b' * 40
OTHER = 'c' * 40
PULL = 'https://github.com/fixture/project/pull/21'


class IntegrityRunner(studio.Runner):
    calls = []
    hold = {}

    def do_POST(self):
        if self.path != '/execute' or self.headers.get('Authorization') != 'Bearer ' + self.shared_token:
            self.send_error(401)
            return
        call = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.calls.append(call)
        step = call['node']
        kind = step['type']
        incoming = call.get('input') or {}
        scenario = incoming.get('scenario')
        key = step['id'] if kind == 'staff' else kind
        if paused := self.hold.pop(key, None):
            entered, release = paused
            entered.set()
            release.wait(15)
        output = {'summary': step['id'], 'snapshot': REVIEWED}
        if kind == 'reviewer':
            output.update(verdict='approve', findings=[])
        elif kind == 'deliver':
            recheck = call.get('recheckMerge') is True
            pending = scenario in ('pending', 'mismatch') and not recheck
            output.update(mergeState='pending' if pending else 'merged', pullRequestUrl=PULL)
            if not pending:
                output['mergeSnapshot'] = MERGED
            reads = sum(entry['runId'] == call['runId'] and entry.get('recheckMerge') is True for entry in self.calls)
            if scenario == 'mismatch' and recheck and reads == 1:
                output['pullRequestUrl'] = PULL + '0'
        elif kind == 'staging-probe':
            output = {'summary': 'Confirmed staging revision.', 'revision': step['config']['revision'],
                      'checks': [{'kind': 'http', 'passed': True}]}
        elif kind == 'staff':
            output['text'] = 'Acknowledged ' + step['id']
        try:
            self.write_json({'status': 'succeeded', 'output': output})
        except (BrokenPipeError, ConnectionResetError):
            pass  # The deliberate dispatcher crash closes its in-flight request.


class CoreIntegrity(unittest.TestCase):
    request = studio.ControlPlane.request
    stop = staticmethod(studio.ControlPlane.stop)
    wait_for = studio.ControlPlane.wait_for

    @classmethod
    def setUpClass(cls):
        launch = subprocess.Popen

        def track(args, **kwargs):
            process = launch(args, **kwargs)
            if args == cls.command:
                cls.server = process
            return process

        with patch.object(studio, 'Runner', IntegrityRunner), patch.object(studio.subprocess, 'Popen', side_effect=track):
            studio.ControlPlane.setUpClass.__func__(cls)
        status, _ = cls.admin.call('/api/auth/accept', 'POST', {'token': cls.invite, 'password': 'fixture-only-password'})
        if status != 200:
            raise RuntimeError('Could not authenticate the fixture administrator.')

    def project(self, git=False):
        source = {'kind': 'git', 'location': 'https://github.com/fixture/project', 'ref': 'refs/heads/main'} if git else {'kind': 'empty'}
        result = self.request(self.admin, 201, '/api/projects', 'POST', {'name': 'Core integrity', 'source': source})
        return f'/api/projects/{result["id"]}'

    def publish(self, project, definition, bindings=None):
        result = self.request(self.admin, 201, project + '/flows', 'POST', {
            'name': 'Core fixture', 'graph': definition, 'connectionIds': bindings or {},
        })
        self.request(self.admin, 200, f'{project}/flows/{result["id"]}/publish', 'POST', {'revision': result['revision']})
        return result['id']

    def start(self, project, flow, **inputs):
        return self.request(self.admin, 201, project + '/runs', 'POST', {'flowId': flow, 'input': inputs})['id']

    def connection(self, project, provider):
        return self.request(self.admin, 201, project + '/connections', 'POST', {
            'name': provider, 'provider': provider, 'scope': 'project', 'secret': 'fixture-' + provider,
        })['id']

    def staging(self, project):
        return self.request(self.admin, 201, project + '/integrations/resources', 'POST', {
            'name': 'Staging', 'provider': 'http', 'kind': 'staging', 'config': {'url': 'http://fixture.test:8080/healthz'},
        })['id']

    @staticmethod
    def sequence(*steps):
        return graph(steps, *(edge(left['id'], right['id']) for left, right in zip(steps, steps[1:])))

    @staticmethod
    def merge_steps():
        return [node('trigger'), node('coder'), node('test'), node('reviewer'), node('deliver', config={'mode': 'merge-pr'})]

    @staticmethod
    def action(step, action, resource, revision):
        return node(step, 'action', {'action': action, 'version': 1, 'resourceId': resource, 'inputs': {'revision': revision}})

    @staticmethod
    def invoke(flow, **inputs):
        return node('invoke', 'subflow', {'flowId': flow, 'version': 1, 'inputs': inputs})

    def detail(self, project, run):
        return self.request(self.admin, 200, f'{project}/runs/{run}')

    def retry(self, project, run, node_id, status=200):
        return self.request(self.admin, status, f'{project}/runs/{run}/retry', 'POST', {
            'requestId': str(uuid.uuid4()), 'nodeId': node_id,
        })

    def restart(self, project, run, status):
        return self.request(self.admin, status, f'{project}/runs/{run}/restart', 'POST', {'requestId': str(uuid.uuid4())})

    def pause(self, node_id):
        entered, release = threading.Event(), threading.Event()
        IntegrityRunner.hold[node_id] = (entered, release)
        self.addCleanup(release.set)
        return entered, release

    @staticmethod
    def calls(run):
        return [call for call in IntegrityRunner.calls if call['runId'] == run]

    @staticmethod
    def sql(command):
        config = dict(part.split('=', 1) for part in os.environ['STUDIO_TEST_DATABASE'].split(';') if part)
        override = os.environ.get('STUDIO_TEST_PSQL_COMMAND')
        if override:
            shell = shlex.split(override)
        else:
            shell = ['psql', '-h', config['Host'], '-p', config.get('Port', '5432'), '-U', config['Username']]
        return subprocess.run([*shell, '-d', config['Database'], '-qXAt', '-v', 'ON_ERROR_STOP=1'],
                              input=command, env={**os.environ, 'PGPASSWORD': config.get('Password', '')},
                              text=True, capture_output=True, check=True).stdout.strip()

    def eventually(self, check):
        for _ in range(100):
            if value := check():
                return value
            time.sleep(.1)
        self.fail('Timed out waiting for durable fixture state.')

    def test_terminal_first_delivery_receipts_fence_restart_and_allow_read_only_check(self):
        project = self.project(git=True)
        flow = self.publish(project, self.sequence(*self.merge_steps()), {'delivery': self.connection(project, 'github')})
        run = self.start(project, flow, scenario='mismatch')
        past = self.wait_for(project, run, 'succeeded')
        self.assertNotIn('mergePolls', past['steps']['deliver']['output'])
        self.assertEqual({'canRestart': False, 'retryableNodeIds': ['deliver']}, past['capabilities'])
        self.restart(project, run, 409)
        self.retry(project, run, 'deliver')
        uncertain = self.wait_for(project, run, 'interrupted')
        self.assertEqual(PULL, uncertain['steps']['deliver']['output']['pullRequestUrl'])
        self.assertEqual('pending', uncertain['steps']['deliver']['output']['mergeState'])
        self.retry(project, run, 'deliver')
        done = self.wait_for(project, run, 'succeeded')
        self.assertEqual(MERGED, done['steps']['deliver']['output']['mergeSnapshot'])
        self.assertEqual(PULL, done['steps']['deliver']['output']['pullRequestUrl'])
        self.assertEqual({'canRestart': False, 'retryableNodeIds': []}, done['capabilities'])
        self.assertEqual([None, True, True], [call.get('recheckMerge') for call in self.calls(run) if call['node']['type'] == 'deliver'])

        independent = self.start(project, flow, scenario='merged')
        final = self.wait_for(project, independent, 'succeeded')
        self.assertNotIn('mergePolls', final['steps']['deliver']['output'])
        self.assertEqual('merged', final['steps']['deliver']['output']['mergeState'])
        self.restart(project, independent, 409)
        self.assertEqual([None], [call.get('recheckMerge') for call in self.calls(independent) if call['node']['type'] == 'deliver'])

    def test_child_pending_merge_must_be_confirmed_and_fences_parent_pipeline(self):
        project = self.project(git=True)
        binding = {'delivery': self.connection(project, 'github')}
        child = self.publish(project, self.sequence(*self.merge_steps()), binding)
        for revision in (OTHER, MERGED):
            parent = self.publish(project, self.sequence(
                node('trigger'), self.invoke(child, scenario='pending'),
                self.action('deploy', 'pipeline.run', str(uuid.uuid4()), revision),
            ))
            run = self.start(project, parent)
            child_id = self.wait_for(project, run, 'waiting_external')['steps']['invoke']['output']['runId']
            waiting = self.wait_for(project, child_id, 'waiting_external')
            self.assertEqual('pending', waiting['steps']['deliver']['output']['mergeState'])
            self.assertEqual([], self.detail(project, run)['operations'])
            final = self.wait_for(project, run, 'failed')
            self.assertEqual([MERGED], final['steps']['invoke']['output']['revisionEvidence']['merged'])
            self.assertEqual([None, True], [call.get('recheckMerge') for call in self.calls(child_id) if call['node']['type'] == 'deliver'])
            if revision == OTHER:
                self.assertEqual([], final['operations'])
                self.assertIn('confirmed merge commit', final['steps']['deploy']['output']['summary'])
            else:
                self.assertEqual('blocked', final['operations'][0]['state'])
                self.assertIn('destination is unavailable', final['steps']['deploy']['output']['summary'])

    def test_parent_merge_fences_child_pipeline(self):
        project = self.project(git=True)
        binding = {'delivery': self.connection(project, 'github')}
        child = self.publish(project, self.sequence(node('trigger'), self.action('deploy', 'pipeline.run', str(uuid.uuid4()), OTHER)))
        parent = self.publish(project, self.sequence(*self.merge_steps(), self.invoke(child)), binding)
        run = self.start(project, parent)
        failed = self.wait_for(project, run, 'failed')
        child_id = failed['steps']['invoke']['output']['runId']
        rejected = self.detail(project, child_id)
        self.assertEqual([], rejected['operations'])
        self.assertIn('confirmed merge commit', rejected['steps']['deploy']['output']['summary'])

    def test_nested_deployment_receipt_fences_parent_staging_revision(self):
        project = self.project()
        resource = str(uuid.uuid4())
        leaf = self.publish(project, self.sequence(
            node('trigger'), node('approval'), self.action('deploy', 'pipeline.run', resource, MERGED),
        ))
        middle = self.publish(project, self.sequence(node('trigger'), self.invoke(leaf)))
        staging = self.staging(project)
        for revision in (OTHER, MERGED):
            parent = self.publish(project, self.sequence(
                node('trigger'), self.invoke(middle), self.action('verify', 'staging.verify', staging, revision),
            ))
            run = self.start(project, parent)
            middle_id = self.wait_for(project, run, 'waiting_external')['steps']['invoke']['output']['runId']
            leaf_id = self.wait_for(project, middle_id, 'waiting_external')['steps']['invoke']['output']['runId']
            self.wait_for(project, leaf_id, 'waiting_approval')
            # Seed the provider's acknowledged pipeline operation. The HTTP fixture resolves only the staging probe.
            self.sql(f"""INSERT INTO studio_action_operations
                (run_id,node_id,attempt,operation_id,stage,action,action_version,resource_id,inputs,receipt,output)
                VALUES('{leaf_id}','deploy',1,'{uuid.uuid4()}','succeeded','pipeline.run',1,'{resource}',
                    '{{"revision":"{MERGED}"}}',
                    '{{"runId":31415,"revision":"{MERGED}","ref":"refs/heads/main"}}',
                    '{{"runId":31415,"revision":"{MERGED}","conclusion":"success"}}');""")
            self.request(self.admin, 200, f'{project}/runs/{leaf_id}/approve', 'POST', {'nodeId': 'approval', 'approved': True})
            final = self.wait_for(project, run, 'succeeded' if revision == MERGED else 'failed')
            self.assertEqual([MERGED], final['steps']['invoke']['output']['revisionEvidence']['deployed'])
            if revision == OTHER:
                self.assertEqual([], final['operations'])
                self.assertEqual([], self.calls(run))
                self.assertIn('confirmed by the upstream deployment', final['steps']['verify']['output']['summary'])
            else:
                self.assertEqual(MERGED, self.calls(run)[0]['node']['config']['revision'])

    def test_dispatcher_crash_keeps_acknowledged_staff_and_prior_action_receipt(self):
        project = self.project()
        model = self.connection(project, 'codex')
        staff = self.request(self.admin, 201, project + '/agent-profiles', 'POST', {
            'name': 'Staff fixture', 'role': 'staff', 'roleTitle': 'Test analyst',
            'agent': 'codex', 'connectionId': model, 'model': 'fixture-model',
        })
        config = {'profileId': staff['id'], 'profileRevision': staff['revision'], 'prompt': 'Confirm the fixture.'}
        stages = [
            node('trigger'), self.action('probe', 'staging.verify', self.staging(project), MERGED),
            node('first', 'staff', config), node('second', 'staff', config), node('join'),
        ]
        flow = self.publish(project, graph(stages, edge('trigger', 'probe'), edge('probe', 'first'),
            edge('probe', 'second'), edge('first', 'join'), edge('second', 'join')))
        entered, release = self.pause('second')
        run = self.start(project, flow)
        self.assertTrue(entered.wait(8))
        checkpoint = self.eventually(lambda: current if (current := self.detail(project, run))['steps']
                                     .get('first', {}).get('status') == 'succeeded' else None)
        operation = checkpoint['operations'][0]['operationId']
        self.server.kill()
        self.server.wait(timeout=5)
        release.set()
        self.sql(f"UPDATE studio_runs SET claim_expires_at=now()-interval '1 second' WHERE id='{run}';")
        self.server = subprocess.Popen(self.command, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addClassCleanup(self.stop, self.server)

        def health():
            try:
                return self.anonymous.call('/healthz')[0] == 200
            except urllib.error.URLError:
                return False

        self.eventually(health)
        interrupted = self.wait_for(project, run, 'interrupted')
        self.assertEqual('second', interrupted['pendingNodeId'])
        self.assertEqual('interrupted', interrupted['steps']['second']['status'])
        self.assertEqual(['second'], interrupted['capabilities']['retryableNodeIds'])
        self.assertCountEqual(['staging-probe', 'first', 'second'], [call['node']['id'] for call in self.calls(run)])
        self.retry(project, run, 'first', 409)
        self.retry(project, run, 'second')
        final = self.wait_for(project, run, 'succeeded')
        self.assertEqual(operation, final['operations'][0]['operationId'])
        self.assertEqual({'first', 'second'}, set(final['steps']['join']['output']['results']))
        self.assertCountEqual(['staging-probe', 'first', 'second', 'second'], [call['node']['id'] for call in self.calls(run)])

    def test_parent_cancel_stops_nested_queued_effects_and_keeps_inflight_receipt(self):
        project = self.project()
        leaf = self.publish(project, self.sequence(
            node('trigger'), self.action('probe', 'staging.verify', self.staging(project), MERGED),
            node('later', 'http', {'url': 'http://fixture.test:8080/later'}),
        ))
        middle = self.publish(project, self.sequence(node('trigger'), self.invoke(leaf)))
        parent = self.publish(project, self.sequence(node('trigger'), self.invoke(middle)))
        entered, release = self.pause('staging-probe')
        run = self.start(project, parent)
        middle_id = self.wait_for(project, run, 'waiting_external')['steps']['invoke']['output']['runId']
        leaf_id = self.wait_for(project, middle_id, 'waiting_external')['steps']['invoke']['output']['runId']
        self.assertTrue(entered.wait(8))
        response = self.request(self.admin, 200, f'{project}/runs/{run}/cancel', 'POST')
        self.assertEqual('canceled', response['status'])
        for descendant in (middle_id, leaf_id):
            self.assertEqual('canceled', self.detail(project, descendant)['status'])
            self.restart(project, descendant, 409)
        release.set()
        final = self.eventually(lambda: current if (current := self.detail(project, leaf_id))['operations'][0]['state']
                                == 'succeeded' else None)
        self.assertEqual('canceled', final['status'])
        self.assertEqual(MERGED, final['operations'][0]['output']['revision'])
        self.assertNotIn('later', final['steps'])
        self.assertEqual(['staging-probe'], [call['node']['type'] for call in self.calls(leaf_id)])
        # Simulate an older database whose already-canceled parent left a queued child.
        self.assertEqual('queued', self.sql(f"UPDATE studio_runs SET status='queued' WHERE id='{leaf_id}' RETURNING status;"))
        self.wait_for(project, leaf_id, 'canceled')
        self.assertEqual(['staging-probe'], [call['node']['type'] for call in self.calls(leaf_id)])

    def test_managed_child_cannot_restart_before_its_parent_is_canceled(self):
        project = self.project()
        child = self.publish(project, self.sequence(
            node('trigger'), node('approval'), node('effect', 'http', {'url': 'http://fixture.test:8080/effect'}),
        ))
        parent = self.publish(project, self.sequence(node('trigger'), self.invoke(child), node('approval')))
        parent_id = self.start(project, parent)
        child_id = self.wait_for(project, parent_id, 'waiting_external')['steps']['invoke']['output']['runId']
        self.wait_for(project, child_id, 'waiting_approval')
        self.request(self.admin, 200, f'{project}/runs/{child_id}/approve', 'POST', {'nodeId': 'approval', 'approved': True})
        self.wait_for(project, child_id, 'succeeded')
        self.wait_for(project, parent_id, 'waiting_approval')

        # A restart here would fork another child at its approval gate before cancellation can see it.
        error = self.restart(project, child_id, 409)
        self.assertIn('managed subflow', error['error'])
        self.assertFalse(self.detail(project, child_id)['capabilities']['canRestart'])
        self.request(self.admin, 200, f'{project}/runs/{parent_id}/cancel', 'POST')
        child_runs = self.request(self.admin, 200, f'{project}/runs')
        self.assertEqual([child_id], [run['id'] for run in child_runs if run['flowId'] == child])
        self.assertEqual(['effect'], [call['node']['id'] for call in self.calls(child_id)])

        independent = self.start(project, child)
        self.wait_for(project, independent, 'waiting_approval')
        self.request(self.admin, 200, f'{project}/runs/{independent}/approve', 'POST', {'nodeId': 'approval', 'approved': True})
        completed = self.wait_for(project, independent, 'succeeded')
        self.assertIsNone(completed['parentRunId'])
        self.assertTrue(completed['capabilities']['canRestart'])
        self.assertEqual(['effect'], [call['node']['id'] for call in self.calls(independent)])

    def test_cancel_fences_delivery_before_its_acknowledgement_returns(self):
        project = self.project(git=True)
        flow = self.publish(project, self.sequence(*self.merge_steps()), {'delivery': self.connection(project, 'github')})
        entered, release = self.pause('deliver')
        run = self.start(project, flow, scenario='merged')
        self.assertTrue(entered.wait(8))
        result = self.request(self.admin, 200, f'{project}/runs/{run}/cancel', 'POST')
        self.assertEqual('canceled', result['status'])
        self.restart(project, run, 409)
        release.set()
        final = self.eventually(lambda: current if (current := self.detail(project, run))['steps']
                                .get('deliver', {}).get('output', {}).get('mergeSnapshot') == MERGED else None)
        self.assertEqual('canceled', final['status'])
        self.assertEqual(PULL, final['steps']['deliver']['output']['pullRequestUrl'])
        self.assertEqual([None], [call.get('recheckMerge') for call in self.calls(run) if call['node']['type'] == 'deliver'])


if __name__ == '__main__':
    unittest.main()
