#!/usr/bin/env python3
"""Exercise terminal run retention against disposable PostgreSQL and a runner fixture."""
import json
import subprocess
import unittest
import urllib.error
import uuid
from unittest.mock import patch

import core_integrity as studio


class CleanupRunner(studio.IntegrityRunner):
    releases = []
    unavailable = set()

    def do_POST(self):
        if self.path != '/run-volumes/release':
            return super().do_POST()
        if self.headers.get('Authorization') != 'Bearer ' + self.shared_token:
            self.send_error(401)
            return
        length = int(self.headers.get('Content-Length', '0'))
        if not 0 < length <= 4096 or self.headers.get('Transfer-Encoding'):
            self.send_error(400)
            return
        request = json.loads(self.rfile.read(length))
        if set(request) != {'projectId', 'runId'}:
            self.send_error(400)
            return
        self.releases.append(request)
        self.send_response(503 if request['runId'] in self.unavailable else 204)
        self.end_headers()


class RunVolumeCleanup(unittest.TestCase):
    request = studio.CoreIntegrity.request
    stop = staticmethod(studio.CoreIntegrity.stop)
    wait_for = studio.CoreIntegrity.wait_for
    project = studio.CoreIntegrity.project
    publish = studio.CoreIntegrity.publish
    start = studio.CoreIntegrity.start
    sequence = staticmethod(studio.CoreIntegrity.sequence)
    merge_steps = staticmethod(studio.CoreIntegrity.merge_steps)
    connection = studio.CoreIntegrity.connection
    detail = studio.CoreIntegrity.detail
    retry = studio.CoreIntegrity.retry
    sql = staticmethod(studio.CoreIntegrity.sql)
    eventually = studio.CoreIntegrity.eventually

    @classmethod
    def setUpClass(cls):
        with patch.object(studio, 'IntegrityRunner', CleanupRunner):
            studio.CoreIntegrity.setUpClass.__func__(cls)

    def start_server(self):
        self.server = subprocess.Popen(self.command, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop, self.server)

        def healthy():
            try:
                return self.anonymous.call('/healthz')[0] == 200
            except urllib.error.URLError:
                return False

        self.eventually(healthy)

    def seed(self, original, status, age=31, claim_expires_at='NULL'):
        run = str(uuid.uuid4())
        self.sql(f"""
            INSERT INTO studio_runs(id,project_id,flow_id,version,actor_id,parent_run_id,source,input,bindings,
                status,pending_node,steps,updated_at,claim_expires_at,action_poll_at)
            SELECT '{run}',project_id,flow_id,version,actor_id,id,source,input,bindings,
                '{status}','deliver',steps,now()-interval '{age} days',{claim_expires_at},now()+interval '1 day'
            FROM studio_runs WHERE id='{original}'
            """)
        return run

    def cleanup_at(self, run):
        return self.sql(f"SELECT coalesce(volume_cleanup_at::text,'') FROM studio_runs WHERE id='{run}'")

    def test_retention_preserves_live_and_recent_runs_and_retries_expired_cleanup(self):
        project = self.project(git=True)
        flow = self.publish(project, self.sequence(*self.merge_steps()), {'delivery': self.connection(project, 'github')})
        expired = self.start(project, flow, scenario='pending')
        baseline = self.wait_for(project, expired, 'succeeded')
        self.assertEqual(['deliver'], baseline['capabilities']['retryableNodeIds'])
        duplicate = self.start(project, flow, scenario='pending')
        self.wait_for(project, duplicate, 'succeeded')
        retry_request = {'nodeId': 'deliver', 'requestId': str(uuid.uuid4())}
        duplicate_path = f'{project}/runs/{duplicate}/retry'
        self.request(self.admin, 200, duplicate_path, 'POST', retry_request)
        original_retry = self.wait_for(project, duplicate, 'succeeded')
        self.stop(self.server)

        eligible = {status: self.seed(expired, status) for status in ('failed', 'interrupted', 'canceled')}
        preserved = {status: self.seed(expired, status, claim_expires_at="now()+interval '1 day'")
                     for status in ('running', 'canceled')}
        preserved.update({status: self.seed(expired, status)
                          for status in ('queued', 'waiting_connection', 'waiting_approval', 'waiting_external')})
        self.sql("""
            ALTER TABLE studio_runs DROP CONSTRAINT studio_runs_status_check;
            ALTER TABLE studio_runs ADD CONSTRAINT studio_runs_status_check CHECK (status IN
                ('queued','running','waiting_approval','waiting_connection','waiting_external',
                 'succeeded','failed','canceled','interrupted','future_status'));
            """)
        preserved['future_status'] = self.seed(expired, 'future_status')
        recent = self.seed(expired, 'succeeded', age=29)
        self.sql(f"""
            UPDATE studio_runs SET updated_at=now()-interval '720 hours' WHERE id IN ('{expired}','{duplicate}');
            INSERT INTO studio_run_subflows(parent_run_id,node_id,child_run_id)
            VALUES('{expired}','fixture-child','{preserved['waiting_approval']}');
            """)
        CleanupRunner.unavailable.add(expired)
        self.start_server()

        self.eventually(lambda: all(self.cleanup_at(run) == 'infinity' for run in eligible.values()))
        self.eventually(lambda: self.cleanup_at(duplicate) == 'infinity')
        self.eventually(lambda: any(call['runId'] == expired for call in CleanupRunner.releases))
        first_attempt = self.cleanup_at(expired)
        self.assertTrue(first_attempt and first_attempt != 'infinity')
        self.assertEqual(['deliver'], self.detail(project, recent)['capabilities']['retryableNodeIds'])
        aged_run = self.detail(project, expired)
        self.assertEqual([], aged_run['capabilities']['retryableNodeIds'])
        self.assertEqual(baseline['steps'], aged_run['steps'])
        self.assertIn('recovery window has expired', self.retry(project, expired, 'deliver', 409)['error'])
        count = sum(call['runId'] == duplicate for call in CleanupRunner.calls)
        replay = self.request(self.admin, 200, duplicate_path, 'POST', retry_request)
        self.assertEqual('succeeded', replay['status'])
        self.assertEqual(original_retry['steps'], replay['steps'])
        self.assertEqual(count, sum(call['runId'] == duplicate for call in CleanupRunner.calls))

        self.stop(self.server)
        self.sql(f"""
            UPDATE studio_runs SET volume_cleanup_at=now()-interval '1 minute',updated_at=now() WHERE id='{expired}';
            UPDATE studio_runs SET claim_expires_at=now()-interval '1 minute' WHERE id='{preserved['canceled']}';
            """)
        ended_claim = preserved.pop('canceled')
        CleanupRunner.unavailable.remove(expired)
        self.start_server()
        self.eventually(lambda: self.cleanup_at(expired) == 'infinity')
        self.eventually(lambda: self.cleanup_at(ended_claim) == 'infinity')
        self.assertIn('recovery window has expired', self.retry(project, expired, 'deliver', 409)['error'])
        calls = [request['runId'] for request in CleanupRunner.releases]
        self.assertCountEqual(calls, [*eligible.values(), duplicate, expired, expired, ended_claim])
        self.assertTrue(all(request['projectId'] == project.rsplit('/', 1)[1] for request in CleanupRunner.releases))
        for run in [*preserved.values(), recent]:
            self.assertEqual('', self.cleanup_at(run))


if __name__ == '__main__':
    unittest.main()
