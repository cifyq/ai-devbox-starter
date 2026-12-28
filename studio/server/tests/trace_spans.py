#!/usr/bin/env python3
"""Step timing spans (studio_runs.step_spans) and the display-only agent trace evidence boundary."""
import json
import pathlib
import unittest
import uuid
from datetime import datetime
from unittest.mock import patch

import control_plane as studio
import core_integrity
from control_plane import edge, graph, node

REVIEWED = ['a' * 40, 'c' * 40, 'e' * 40]
MERGED = ['b' * 40, 'd' * 40, 'f' * 40]
CORRECTED = '1' * 40
TRACE = {'version': 1, 'cli': 'codex', 'events': [{'seq': 1, 'kind': 'message', 'text': 'SECRET-TRACE-TEXT'}]}
SCHEMA = pathlib.Path(__file__).parents[1] / 'Schema.sql'


class SpanRunner(studio.Runner):
    calls = []

    def do_POST(self):
        if self.path != '/execute' or self.headers.get('Authorization') != 'Bearer ' + self.shared_token:
            self.send_error(401)
            return
        call = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.calls.append(call)
        kind, repair = call['node']['type'], call.get('repair')
        scenario = (call.get('input') or {}).get('scenario')
        cycle = (call.get('stagingCorrection') or {}).get('cycle', 0)
        snapshot = repair['expectedSnapshot'] if repair and not call.get('stagingCorrection') else REVIEWED[cycle]
        status, output = 'succeeded', {'summary': kind, 'snapshot': snapshot}
        if kind == 'coder':
            output['changed'] = True
            if scenario == 'uncertain':
                status = 'not-a-known-status'
            elif repair and not call.get('stagingCorrection'):
                output['snapshot'] = CORRECTED
        elif kind == 'test':
            output['exitCode'] = 0
        elif kind == 'reviewer':
            if scenario == 'review' and not repair:
                status, output = 'failed', {**output, 'verdict': 'request_changes', 'findings': ['Fix it.']}
            else:
                output.update(verdict='approve', findings=[])
        elif kind == 'deliver':
            rechecks = sum(item['runId'] == call['runId'] and item.get('recheckMerge') is True for item in self.calls)
            pending = scenario == 'pending' and rechecks < 3
            output.update(mergeState='pending' if pending else 'merged', targetRef='refs/heads/main',
                          pullRequestUrl=f'https://github.com/fixture/project/pull/{21 + cycle}')
            if not pending:
                output['mergeSnapshot'] = MERGED[cycle]
        elif kind == 'staging-probe':
            revision = call['node']['config']['revision']
            passed = revision == MERGED[2]
            status = 'succeeded' if passed else 'failed'
            output = {'summary': 'Fixture staging check.', 'revision': revision,
                      'checks': [{'id': 'health', 'kind': 'http', 'passed': passed, **({} if passed else {'failureKind': 'assertion'})}]}
        elif kind == 'staff':
            output['text'] = 'Acknowledged ' + call['node']['id']
        output['agentTrace'] = TRACE
        self.write_json({'status': status, 'output': output})


class TraceSpans(unittest.TestCase):
    request = core_integrity.CoreIntegrity.request
    stop = staticmethod(core_integrity.CoreIntegrity.stop)
    wait_for = core_integrity.CoreIntegrity.wait_for
    project = core_integrity.CoreIntegrity.project
    publish = core_integrity.CoreIntegrity.publish
    connection = core_integrity.CoreIntegrity.connection
    start = core_integrity.CoreIntegrity.start
    staging = core_integrity.CoreIntegrity.staging
    sequence = staticmethod(core_integrity.CoreIntegrity.sequence)
    detail = core_integrity.CoreIntegrity.detail
    eventually = core_integrity.CoreIntegrity.eventually
    sql = staticmethod(core_integrity.CoreIntegrity.sql)

    @classmethod
    def setUpClass(cls):
        with patch.object(studio, 'Runner', SpanRunner):
            studio.ControlPlane.setUpClass.__func__(cls)
        status, _ = cls.admin.call('/api/auth/accept', 'POST', {'token': cls.invite, 'password': 'fixture-only-password'})
        if status != 200:
            raise RuntimeError('Could not authenticate the fixture administrator.')

    def setUp(self):
        SpanRunner.calls.clear()

    def calls(self, run):
        return [call for call in SpanRunner.calls if call['runId'] == run]

    def spans(self, project, run):
        return self.detail(project, run)['stepSpans']

    def assert_closed_in_order(self, run, spans):
        self.assertTrue(spans)
        created, updated = (datetime.fromisoformat(run[key]) for key in ('createdAt', 'updatedAt'))
        previous = created
        for span in spans:
            started, finished = datetime.fromisoformat(span['startedAt']), datetime.fromisoformat(span['finishedAt'])
            self.assertLessEqual(previous, started)
            self.assertLessEqual(started, finished)
            previous = finished
        self.assertLessEqual(previous, updated)

    def assert_no_trace_forwarded(self, run):
        forwarded = [step for call in self.calls(run) for step in call['previous'].values()]
        self.assertTrue(forwarded)
        for step in forwarded:
            self.assertNotIn('agentTrace', step.get('output') or {})
        self.assertNotIn('SECRET-TRACE-TEXT', json.dumps([call['previous'] for call in self.calls(run)]))

    def test_schema_applies_twice_and_old_runs_report_no_spans(self):
        project = self.project()
        flow = self.publish(project, self.sequence(node('trigger'), node('coder')))
        run = self.start(project, flow)
        self.wait_for(project, run, 'succeeded')
        self.sql(SCHEMA.read_text())
        self.sql(SCHEMA.read_text())
        self.assertEqual(['trigger', 'coder'], [span['node'] for span in self.spans(project, run)])
        self.assertEqual('1', self.sql("SELECT count(*) FROM information_schema.columns WHERE table_name='studio_runs' "
                                       "AND column_name='step_spans'"))
        # A run recorded before spans existed holds the column default.
        self.sql(f"UPDATE studio_runs SET step_spans=DEFAULT WHERE id='{run}'")
        self.assertEqual([], self.spans(project, run))

    def test_linear_run_records_one_closed_database_timed_span_per_executed_node(self):
        project = self.project()
        flow = self.publish(project, self.sequence(node('trigger'), node('coder'), node('test'), node('reviewer')))
        run = self.start(project, flow)
        done = self.wait_for(project, run, 'succeeded')
        spans = done['stepSpans']
        self.assertEqual(['trigger', 'coder', 'test', 'reviewer'], [span['node'] for span in spans])
        for span in spans:
            self.assertEqual('step', span['kind'])
            self.assertEqual('succeeded', span['status'])
            self.assertNotIn('round', span)
        self.assert_closed_in_order(done, spans)
        # Every timestamp is a Postgres timestamptz rendering, not a host clock string.
        self.assertEqual('t', self.sql(f"SELECT bool_and((s->>'startedAt')::timestamptz>=created_at AND "
                                       f"(s->>'finishedAt')::timestamptz<=updated_at) FROM studio_runs, "
                                       f"jsonb_array_elements(step_spans) s WHERE id='{run}'"))
        self.assertTrue(all(span['startedAt'].endswith('+00:00') for span in spans))

    def test_interrupt_leaves_an_unclosed_span_and_never_a_finish_time(self):
        project = self.project()
        flow = self.publish(project, self.sequence(node('trigger'), node('coder')))
        run = self.start(project, flow, scenario='uncertain')
        interrupted = self.wait_for(project, run, 'interrupted')
        spans = interrupted['stepSpans']
        self.assertEqual([('trigger', 'succeeded'), ('coder', 'interrupted')], [(s['node'], s['status']) for s in spans])
        self.assertIn('finishedAt', spans[0])
        self.assertNotIn('finishedAt', spans[1])

    def test_review_correction_spans_carry_kind_and_round_and_forward_no_trace(self):
        project = self.project()
        flow = self.publish(project, self.sequence(node('trigger'), node('coder'), node('test'), node('reviewer')))
        run = self.start(project, flow, scenario='review')
        done = self.wait_for(project, run, 'succeeded')
        spans = done['stepSpans']
        self.assertEqual([('trigger', 'step', None), ('coder', 'step', None), ('test', 'step', None), ('reviewer', 'step', None),
                          ('coder', 'correction', 1), ('test', 'correction', 1), ('reviewer', 'correction', 1)],
                         [(s['node'], s['kind'], s.get('round')) for s in spans])
        self.assertEqual(['succeeded', 'succeeded', 'succeeded', 'failed', 'succeeded', 'succeeded', 'succeeded'],
                         [s['status'] for s in spans])
        self.assertTrue(all('finishedAt' in s for s in spans))
        self.assert_no_trace_forwarded(run)
        # The stored step evidence keeps the trace for display.
        self.assertEqual(TRACE, done['steps']['coder']['output']['agentTrace'])

    def pipeline(self, project, delivery):
        return self.request(self.admin, 201, f'{project}/integrations/resources', 'POST', {
            'name': 'Fixture pipeline', 'kind': 'pipeline', 'provider': 'github', 'connectionId': delivery,
            'config': {'repository': 'fixture/project', 'workflow': 'staging.yml', 'ref': 'refs/heads/main'},
        })['id']

    def test_staging_correction_spans_and_stripped_evidence(self):
        project = self.project(git=True)
        delivery = self.connection(project, 'github')
        pipeline = self.pipeline(project, delivery)
        nodes = [node('trigger'), node('coder'), node('test'), node('reviewer'), node('deliver', config={'mode': 'merge-pr'}),
                 node('merged', 'condition', {'source': 'deliver', 'path': 'mergeState', 'operator': 'equals', 'value': 'merged'}),
                 node('gate', 'approval'),
                 node('deploy', 'action', {'action': 'pipeline.run', 'version': 1, 'resourceId': pipeline, 'inputs': {
                     'revision': {'from': 'deliver', 'path': 'mergeSnapshot'}, 'ref': {'from': 'deliver', 'path': 'targetRef'}}}),
                 node('verify', 'action', {'action': 'staging.verify', 'version': 1, 'resourceId': self.staging(project),
                                           'inputs': {'revision': {'from': 'deploy', 'path': 'revision'}}, 'repairOnFailure': True})]
        edges = [edge(a['id'], b['id'], 'true') if a['type'] in ('condition', 'approval') else edge(a['id'], b['id'])
                 for a, b in zip(nodes, nodes[1:])]
        flow = self.publish(project, graph(nodes, *edges), {'delivery': delivery})
        run = self.start(project, flow)
        self.wait_for(project, run, 'waiting_approval')
        self.sql(f"""INSERT INTO studio_action_operations
            (run_id,node_id,attempt,operation_id,stage,action,action_version,resource_id,inputs,receipt,output,
                correction_cycle,cycle_attempt)
            VALUES('{run}','deploy',1,'{uuid.uuid4()}','succeeded','pipeline.run',1,'{pipeline}',
                '{{"revision":"{MERGED[0]}","ref":"refs/heads/main"}}','{{"runId":31415,"revision":"{MERGED[0]}","ref":"refs/heads/main"}}',
                '{{"runId":31415,"revision":"{MERGED[0]}","conclusion":"success"}}',0,1);""")
        self.request(self.admin, 200, f'{project}/runs/{run}/approve', 'POST', {'nodeId': 'gate', 'approved': True})
        paused = self.wait_for(project, run, 'waiting_approval')
        self.assertEqual(1, paused['steps']['gate']['output']['stagingCorrectionCycle'])
        staging = [s for s in paused['stepSpans'] if s['kind'] == 'staging']
        self.assertTrue(staging)
        self.assertTrue(all(s['round'] == 1 and 'finishedAt' in s for s in staging))
        self.assertEqual('waiting_approval', staging[-1]['status'])
        self.assertEqual(1, len([s for s in paused['stepSpans'] if s['node'] == 'gate' and s['kind'] == 'step']))
        self.assert_no_trace_forwarded(run)

    def test_polling_a_pending_merge_keeps_one_span_for_the_waiting_period(self):
        project = self.project(git=True)
        delivery = self.connection(project, 'github')
        nodes = [node('trigger'), node('coder'), node('test'), node('reviewer'), node('deliver', config={'mode': 'merge-pr'}),
                 node('merged', 'condition', {'source': 'deliver', 'path': 'mergeState', 'operator': 'equals', 'value': 'merged'}),
                 node('gate', 'approval'),
                 node('deploy', 'action', {'action': 'pipeline.run', 'version': 1, 'resourceId': self.pipeline(project, delivery), 'inputs': {
                     'revision': {'from': 'deliver', 'path': 'mergeSnapshot'}, 'ref': {'from': 'deliver', 'path': 'targetRef'}}})]
        edges = [edge(a['id'], b['id'], 'true') if a['type'] in ('condition', 'approval') else edge(a['id'], b['id'])
                 for a, b in zip(nodes, nodes[1:])]
        run = self.start(project, self.publish(project, graph(nodes, *edges), {'delivery': delivery}), scenario='pending')
        done = self.wait_for(project, run, 'waiting_approval')
        rechecks = [call for call in self.calls(run) if call.get('recheckMerge') is True]
        self.assertEqual(3, len(rechecks))
        deliver = [s for s in done['stepSpans'] if s['node'] == 'deliver']
        self.assertEqual(1, len(deliver))
        self.assertEqual(('step', 'succeeded'), (deliver[0]['kind'], deliver[0]['status']))
        self.assertIn('finishedAt', deliver[0])
        self.assertEqual(['trigger', 'coder', 'test', 'reviewer', 'deliver', 'merged', 'gate'], [s['node'] for s in done['stepSpans']])

    def test_canceling_a_run_leaves_no_open_span(self):
        project = self.project()
        flow = self.publish(project, self.sequence(node('trigger'), node('gate', 'approval')))
        run = self.start(project, flow)
        self.wait_for(project, run, 'waiting_approval')
        self.sql(f"UPDATE studio_runs SET step_spans=studio_open_span(step_spans,'gate','step',NULL) WHERE id='{run}'")
        self.request(self.admin, 200, f'{project}/runs/{run}/cancel', 'POST')
        spans = self.spans(project, run)
        self.assertEqual(['interrupted'], [s['status'] for s in spans if 'finishedAt' not in s])

    def test_staff_steps_own_their_spans(self):
        project = self.project()
        model = self.connection(project, 'codex')
        staff = self.request(self.admin, 201, project + '/agent-profiles', 'POST', {
            'name': 'staff', 'role': 'staff', 'roleTitle': 'Editor', 'agent': 'codex', 'model': 'fixture-model', 'connectionId': model,
        })
        config = {'profileId': staff['id'], 'profileRevision': staff['revision'], 'prompt': 'Prepare evidence.'}
        nodes = [node('trigger'), node('first', 'staff', config), node('second', 'staff', config), node('coder', config={'agent': 'codex'})]
        flow = self.publish(project, graph(nodes, edge('trigger', 'first'), edge('trigger', 'second'),
                                           edge('first', 'coder'), edge('second', 'coder')), {'codex': model})
        run = self.start(project, flow)
        done = self.wait_for(project, run, 'succeeded')
        spans = done['stepSpans']
        self.assertEqual(['staff', 'staff'], [s['kind'] for s in spans if s['node'] in ('first', 'second')])
        self.assertEqual({'trigger', 'first', 'second', 'coder'}, {s['node'] for s in spans})
        self.assertTrue(all(s['status'] == 'succeeded' and 'finishedAt' in s for s in spans))
        self.assertEqual('step', next(s for s in spans if s['node'] == 'coder')['kind'])
        self.assert_no_trace_forwarded(run)

    def seed_running(self, project, run, node_id, extra=''):
        """Leaves the run as a crashed dispatcher would: claimed, lease expired, one span open on node_id."""
        self.sql(f"""UPDATE studio_runs SET status='running',claim_id=gen_random_uuid(),claim_expires_at=now()-interval '1 second',
            pending_node='{node_id}',step_spans=studio_open_span(step_spans,'{node_id}','step',NULL){extra} WHERE id='{run}'""")

    def test_lease_expiry_interrupts_the_open_span_without_a_finish_time(self):
        project = self.project()
        flow = self.publish(project, self.sequence(node('trigger'), node('gate', 'approval'), node('coder')))
        run = self.start(project, flow)
        self.wait_for(project, run, 'waiting_approval')
        self.seed_running(project, run, 'gate')
        interrupted = self.wait_for(project, run, 'interrupted')
        open_spans = [s for s in interrupted['stepSpans'] if s['node'] == 'gate' and 'finishedAt' not in s]
        self.assertEqual(['interrupted'], [s['status'] for s in open_spans])
        self.assertEqual(0, len([s for s in interrupted['stepSpans'] if 'finishedAt' not in s and s['status'] != 'interrupted']))

    def test_opening_never_leaves_two_open_spans_and_staff_batch_expiry_interrupts_unconfirmed_members(self):
        project = self.project()
        flow = self.publish(project, self.sequence(node('trigger'), node('gate', 'approval'), node('coder')))
        run = self.start(project, flow)
        self.wait_for(project, run, 'waiting_approval')
        opened = json.loads(self.sql("SELECT studio_open_span(studio_open_span('[]','a','step',NULL),'b','correction',2)"))
        self.assertEqual([('a', 'interrupted'), ('b', 'unknown')], [(s['node'], s['status']) for s in opened])
        self.assertEqual(2, opened[1]['round'])
        self.assertTrue(all('finishedAt' not in s for s in opened))
        reserved = json.loads(self.sql("SELECT studio_open_spans(studio_open_span('[]','a','step',NULL),ARRAY['x','y'],'staff',NULL)"))
        self.assertEqual([('a', 'interrupted'), ('x', 'unknown'), ('y', 'unknown')], [(s['node'], s['status']) for s in reserved])
        # A staff batch that lost its lease: unconfirmed members become interrupted, confirmed ones keep their finish.
        self.sql(f"""UPDATE studio_runs SET status='running',claim_id=gen_random_uuid(),claim_expires_at=now()-interval '1 second',
            pending_node='first',steps=steps || '{{"first":{{"status":"dispatching","staffBatch":true}},
            "second":{{"status":"succeeded","staffBatch":true}}}}'::jsonb,
            step_spans=studio_close_spans(studio_open_spans(step_spans,ARRAY['first','second'],'staff',NULL),'second','succeeded')
            WHERE id='{run}'""")
        stopped = self.wait_for(project, run, 'interrupted')['stepSpans']
        by_node = {s['node']: s for s in stopped if s['kind'] == 'staff'}
        self.assertEqual('interrupted', by_node['first']['status'])
        self.assertNotIn('finishedAt', by_node['first'])
        self.assertEqual('succeeded', by_node['second']['status'])
        self.assertIn('finishedAt', by_node['second'])

    def test_recording_stops_at_200_spans(self):
        self.assertEqual('200', self.sql("""SELECT jsonb_array_length(studio_open_spans('[]',
            (SELECT array_agg('n'||i) FROM generate_series(1,300) i),'staff',NULL))"""))
        project = self.project()
        flow = self.publish(project, self.sequence(node('trigger'), node('gate', 'approval'), node('coder'), node('test'), node('reviewer')))
        run = self.start(project, flow)
        self.wait_for(project, run, 'waiting_approval')
        self.sql(f"""UPDATE studio_runs SET step_spans=(SELECT jsonb_agg(jsonb_build_object('node','old'||i,'kind','step',
            'startedAt',to_jsonb(now()),'finishedAt',to_jsonb(now()),'status','succeeded')) FROM generate_series(1,198) i) WHERE id='{run}'""")
        self.request(self.admin, 200, f'{project}/runs/{run}/approve', 'POST', {'nodeId': 'gate', 'approved': True})
        done = self.wait_for(project, run, 'succeeded')
        self.assertEqual(200, len(done['stepSpans']))
        self.assertEqual(['coder', 'test'], [s['node'] for s in done['stepSpans'][198:]])
        self.assertTrue(all('finishedAt' in s for s in done['stepSpans']))

    def test_spans_are_only_in_run_detail_under_existing_access(self):
        project = self.project()
        flow = self.publish(project, self.sequence(node('trigger'), node('coder')))
        run = self.start(project, flow)
        self.wait_for(project, run, 'succeeded')
        self.assertIn('stepSpans', self.detail(project, run))
        listed = self.request(self.admin, 200, project + '/runs')
        self.assertTrue(listed)
        for entry in listed:
            self.assertNotIn('stepSpans', entry)
            self.assertNotIn('steps', entry)
        self.request(self.anonymous, 401, f'{project}/runs/{run}')
        status, body = self.admin.call(f'{project}/runs/{uuid.uuid4()}')
        self.assertEqual(404, status)
        self.assertNotIn('stepSpans', body)


if __name__ == '__main__':
    unittest.main()
