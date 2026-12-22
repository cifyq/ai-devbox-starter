#!/usr/bin/env python3
"""Exercise catalog bindings, acknowledgement, targeted retry, and PR polling on PostgreSQL."""
import collections
import json
import threading
import unittest
import uuid
from unittest.mock import patch

import control_plane
from control_plane import edge, graph, node


REVIEWED = 'a' * 40
MERGED = 'b' * 40


class Broker(control_plane.Runner):
    calls = []
    entries = collections.Counter()
    barrier = threading.Barrier(2, timeout=6)
    lock = threading.Lock()

    def do_POST(self):
        if self.path not in ('/execute', '/plans') or self.headers.get('Authorization') != 'Bearer ' + self.shared_token:
            self.send_error(401)
            return
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.path == '/plans':
            self.plan_calls.append(request)
            saved = request['context']['resources'][0]
            config = {'action': 'staging.verify', 'version': 1, 'resourceId': saved['id'],
                      'inputs': {'revision': {'from': 'trigger', 'path': 'revision'}}}
            self.write_json({'name': 'Extended draft', 'graph': graph(
                [{'id': 'probe', 'type': 'action', 'label': 'Staging check', 'config': config}],
                edge('approval', 'probe', 'true'))})
            return
        current = request['node']
        with self.lock:
            self.calls.append(request)
            key = (request['runId'], current['id'])
            self.entries[key] += 1
            attempt = self.entries[key]
        kind = current['type']
        status, output = 'succeeded', {'summary': current['id'], 'snapshot': REVIEWED}
        if kind == 'staging-probe':
            output = {'summary': 'Valid staging probe.', 'revision': current['config']['revision'], 'checks': ['http']}
            if attempt == 1:
                status = 'failed'
        elif kind == 'reviewer':
            output.update(verdict='approve', findings=[])
        elif kind == 'deliver':
            output.update(mergeState='pending', pullRequestUrl='https://github.com/example/project/pull/4')
            if request.get('recheckMerge') is True:
                output.update(mergeState='merged', mergeSnapshot=MERGED)
        elif kind == 'staff':
            if attempt == 1:
                try:
                    self.barrier.wait()
                except threading.BrokenBarrierError:
                    status = 'failed'
                    output['summary'] = 'The sibling did not run concurrently.'
                else:
                    if current['id'] == 'second':
                        status = 'failed'
            output['text'] = f'Output from {current["id"]}.'
        self.write_json({'status': status, 'output': output})


class ActionWorkflow(unittest.TestCase):
    request = control_plane.ControlPlane.request
    publish = control_plane.ControlPlane.publish
    start = control_plane.ControlPlane.start
    stop = staticmethod(control_plane.ControlPlane.stop)
    wait_for = control_plane.ControlPlane.wait_for

    @classmethod
    def setUpClass(cls):
        with patch.object(control_plane, 'Runner', Broker):
            control_plane.ControlPlane.setUpClass.__func__(cls)
        status, _ = cls.admin.call('/api/auth/accept', 'POST', {'token': cls.invite, 'password': 'fixture-only-password'})
        if status != 200:
            raise RuntimeError('Could not authenticate the fixture administrator.')

    def project(self, git=False):
        source = {'kind': 'git', 'location': 'https://github.com/example/project', 'ref': 'refs/heads/main'} if git else {'kind': 'empty'}
        project = self.request(self.admin, 201, '/api/projects', 'POST', {'name': 'Operations', 'source': source})
        return f'/api/projects/{project["id"]}'

    def resource(self, project):
        return self.request(self.admin, 201, project + '/integrations/resources', 'POST', {
            'name': 'Staging', 'kind': 'staging', 'provider': 'http', 'config': {'url': 'http://fixture.test:8080/healthz'},
        })['id']

    @staticmethod
    def action(node_id, action, resource_id, **inputs):
        return node(node_id, 'action', {'action': action, 'version': 1, 'resourceId': resource_id, 'inputs': inputs})

    @staticmethod
    def dispatches(run_id):
        return [call for call in Broker.calls if call['runId'] == run_id]

    def test_catalog_and_ancestor_validation(self):
        self.request(self.anonymous, 401, '/api/action-catalog')
        catalog = self.request(self.admin, 200, '/api/action-catalog')
        self.assertEqual(1, catalog['version'])
        by_id = {action['id']: action for action in catalog['actions']}
        self.assertEqual(['staging'], by_id['staging.verify']['resourceKinds'])
        self.assertEqual(['revision'], [item['name'] for item in by_id['staging.verify']['inputs'] if item['required']])
        project = self.project()
        resource = self.resource(project)
        definition = graph([node('trigger'), node('branch', 'transform', {'value': MERGED}),
                            self.action('check', 'staging.verify', resource, revision={'from': 'branch'})],
                           edge('trigger', 'branch'), edge('trigger', 'check'))
        flow = self.request(self.admin, 201, project + '/flows', 'POST', {'name': 'Invalid reference', 'graph': definition})
        blocked = self.request(self.admin, 400, f'{project}/flows/{flow["id"]}/publish', 'POST', {'revision': flow['revision']})
        self.assertIn('earlier connected node output', blocked['error'])

    def test_durable_attempts_targeted_retry_and_restart_fence(self):
        project = self.project()
        resource = self.resource(project)
        definition = graph([node('trigger'), self.action('staging', 'staging.verify', resource,
                                                       revision={'from': 'trigger', 'path': 'revision'})], edge('trigger', 'staging'))
        flow, _ = self.publish(project, definition)
        run = self.start(project, flow, {'revision': MERGED})
        path = f'{project}/runs/{run["id"]}'
        failed = self.wait_for(project, run['id'], 'failed')
        self.assertEqual('staging', failed['pendingNodeId'])
        self.assertEqual('failed', failed['operations'][0]['state'])
        self.assertEqual(MERGED, failed['operations'][0]['output']['revision'])
        self.assertTrue(failed['steps']['staging']['output']['retryable'])
        self.request(self.admin, 409, path + '/restart', 'POST', {'requestId': str(uuid.uuid4())})
        retry = {'nodeId': 'staging', 'requestId': str(uuid.uuid4())}
        self.request(self.admin, 200, path + '/retry', 'POST', retry)
        self.request(self.admin, 200, path + '/retry', 'POST', retry)
        final = self.wait_for(project, run['id'], 'succeeded')
        attempts = final['operations']
        self.assertEqual([(1, 'failed'), (2, 'succeeded')], [(receipt['attempt'], receipt['state']) for receipt in attempts])
        self.assertNotEqual(attempts[0]['operationId'], attempts[1]['operationId'])
        self.assertEqual(attempts[1]['operationId'], final['steps']['staging']['output']['operationId'])
        self.assertEqual([MERGED, MERGED], [call['node']['config']['revision'] for call in self.dispatches(run['id'])])

    def test_staff_overlap_acknowledges_sibling_and_join_waits_for_targeted_retry(self):
        project = self.project()
        connection = self.request(self.admin, 201, project + '/connections', 'POST', {
            'name': 'Model', 'scope': 'project', 'provider': 'codex', 'secret': 'fixture-model',
        })
        staff = self.request(self.admin, 201, project + '/agent-profiles', 'POST', {
            'name': 'Staff profile', 'role': 'staff', 'roleTitle': 'Tester', 'agent': 'codex',
            'connectionId': connection['id'], 'model': 'fixture-model',
        })
        config = {'profileId': staff['id'], 'profileRevision': staff['revision'], 'prompt': 'Summarize results.'}
        flow, _ = self.publish(project, graph([node('trigger'), node('first', 'staff', config),
                                              node('second', 'staff', config), node('join')],
                                             edge('trigger', 'first'), edge('trigger', 'second'),
                                             edge('first', 'join'), edge('second', 'join')))
        run = self.start(project, flow)
        failed = self.wait_for(project, run['id'], 'failed')
        self.assertEqual('succeeded', failed['steps']['first']['status'])
        self.assertEqual('failed', failed['steps']['second']['status'])
        self.assertNotIn('join', failed['steps'])
        self.request(self.admin, 200, f'{project}/runs/{run["id"]}/retry', 'POST', {
            'nodeId': 'second', 'requestId': str(uuid.uuid4()),
        })
        final = self.wait_for(project, run['id'], 'succeeded')
        self.assertEqual({'first', 'second'}, set(final['steps']['join']['output']['results']))
        self.assertCountEqual(['first', 'second', 'second'], [call['node']['id'] for call in self.dispatches(run['id'])])

    def test_downstream_pipeline_uses_confirmed_merge_revision_after_read_only_poll(self):
        project = self.project(git=True)
        # The pipeline's nonexistent resource stops before any network dispatch, after the merge binding is matched.
        ids = ['trigger', 'coder', 'test', 'reviewer', 'deliver', 'pipeline']
        nodes = [node('trigger'), node('coder'), node('test'), node('reviewer'), node('deliver', config={'mode': 'merge-pr'}),
                 self.action('pipeline', 'pipeline.run', str(uuid.uuid4()), revision={'from': 'deliver', 'path': 'mergeSnapshot'})]
        flow, _ = self.publish(project, graph(nodes, *(edge(left, right) for left, right in zip(ids, ids[1:]))))
        connection = self.request(self.admin, 201, project + '/connections', 'POST', {
            'name': 'Delivery', 'scope': 'project', 'provider': 'github', 'secret': 'fixture-delivery',
        })
        run = self.request(self.admin, 201, project + '/runs', 'POST', {
            'flowId': flow['id'], 'connectionIds': {'delivery': connection['id']},
        })
        waiting = self.wait_for(project, run['id'], 'waiting_external')
        self.assertEqual('pending', waiting['steps']['deliver']['output']['mergeState'])
        self.assertNotIn('pipeline', waiting['steps'])
        final = self.wait_for(project, run['id'], 'failed')
        self.assertEqual(MERGED, final['steps']['deliver']['output']['mergeSnapshot'])
        self.assertEqual('blocked', final['steps']['pipeline']['output']['actionState'])
        self.assertIn('destination is unavailable', final['steps']['pipeline']['output']['summary'])
        deliveries = [call for call in self.dispatches(run['id']) if call['node']['type'] == 'deliver']
        self.assertEqual([None, True], [call.get('recheckMerge') for call in deliveries])

    def test_planner_extends_existing_dag_using_registered_action_and_keeps_original(self):
        project = self.project()
        resource = self.resource(project)
        original = graph([node('trigger'), node('fork', 'condition'), node('approval'), node('other', 'transform')],
                         edge('trigger', 'fork'), edge('fork', 'approval', 'true'), edge('fork', 'other', 'false'))
        flow, original_path = self.publish(project, original)
        connection = self.request(self.admin, 201, project + '/connections', 'POST', {
            'name': 'Planner', 'scope': 'project', 'provider': 'codex', 'secret': 'planner-credential-only',
        })
        new = self.request(self.admin, 201, project + '/flows/generate', 'POST', {
            'brief': 'Check Staging after the existing approval.', 'connectionId': connection['id'], 'existingFlowId': flow['id'],
        })
        self.assertIsNone(new.get('publishedVersion'))
        self.assertEqual(original['nodes'], new['graph']['nodes'][:-1])
        self.assertEqual(original['edges'], new['graph']['edges'][:-1])
        self.assertEqual(edge('approval', 'probe', 'true'), new['graph']['edges'][-1])
        self.assertEqual(resource, new['graph']['nodes'][-1]['config']['resourceId'])
        self.assertEqual(original, self.request(self.admin, 200, original_path)['graph'])
        context = Broker.plan_calls[-1]['context']
        self.assertEqual([{'id': resource, 'kind': 'staging', 'name': 'Staging'}], context['resources'])
        self.assertNotIn('fixture.test', json.dumps(context))
        self.assertNotIn('planner-credential-only', json.dumps(context))

    def test_subflow_waits_for_the_pinned_child_and_surfaces_parsed_outputs(self):
        project = self.project()
        first = graph([node('trigger'), node('approval'), node('parse', 'transform', {
            'source': 'trigger', 'path': 'structured', 'parseJson': True,
        })], edge('trigger', 'approval'), edge('approval', 'parse', 'true'))
        child, child_path = self.publish(project, first)
        second = graph([node('trigger'), node('new-step', 'transform', {'value': 'new'})], edge('trigger', 'new-step'))
        edited = self.request(self.admin, 200, child_path + '/draft', 'PUT', {'revision': child['revision'], 'graph': second})
        self.request(self.admin, 200, child_path + '/publish', 'POST', {'revision': edited['revision']})
        parent, _ = self.publish(project, graph([node('trigger'), node('invoke', 'subflow', {
            'flowId': child['id'], 'version': 1, 'inputs': {'structured': {'from': 'trigger', 'path': 'staffText'}},
        })], edge('trigger', 'invoke')))
        run = self.start(project, parent, {'staffText': '{"testSummary":"ok"}'})
        waiting = self.wait_for(project, run['id'], 'waiting_external')
        child_run = waiting['steps']['invoke']['output']['runId']
        approval = self.wait_for(project, child_run, 'waiting_approval')
        self.assertEqual(1, approval['version'])
        self.assertEqual(run['id'], approval['parentRunId'])
        self.assertEqual('invoke', approval['trigger']['parentNodeId'])
        self.request(self.admin, 200, f'{project}/runs/{child_run}/approve', 'POST', {'nodeId': 'approval', 'approved': True})
        final = self.wait_for(project, run['id'], 'succeeded')
        receipt = final['steps']['invoke']['output']
        self.assertEqual(child_run, receipt['runId'])
        self.assertEqual({'testSummary': 'ok'}, receipt['results']['parse'])
        all_runs = self.request(self.admin, 200, project + '/runs')
        self.assertEqual([child_run], [item['id'] for item in all_runs if item['parentRunId'] == run['id']])
        self.request(self.admin, 409, f'{project}/runs/{run["id"]}/restart', 'POST', {'requestId': str(uuid.uuid4())})


if __name__ == '__main__':
    unittest.main()
