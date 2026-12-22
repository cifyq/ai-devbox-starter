#!/usr/bin/env python3
"""Verify published launch fences and the compact run history through Studio's HTTP API."""

import copy
import json
import unittest
from unittest.mock import patch

import control_plane as studio
import github_issue_workflow as issues


class OverviewRunner(studio.Runner):
    def do_POST(self):
        if self.headers.get('Authorization') != 'Bearer ' + self.shared_token or self.path != '/execute':
            self.send_error(403)
            return
        run = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        task = run['input'].get('task', '')
        kind = run['node']['type']
        output = {'snapshot': issues.SNAPSHOT}
        status = 'succeeded'
        if kind == 'test':
            output['exitCode'] = 1 if task == 'Fail verification' else 0
            if output['exitCode'] == 1:
                status = 'failed'
                output['summary'] = 'SENSITIVE_RUNNER_OUTPUT'
        elif kind == 'reviewer':
            output['verdict'] = 'approve'
        elif kind == 'deliver':
            repository = 'OtherOrg/OtherRepo' if task == 'Unrelated pull request' else issues.REPOSITORY
            url = f'https://github.com/{repository}/pull/62'
            if task == 'Unsafe pull request':
                url += '?token=SENSITIVE_LINK_PARAMETER'
            output.update(draft=True, pullRequestUrl=url)
        self.write_json({'status': status, 'output': output})


class LaunchRunOverview(unittest.TestCase):
    stop = staticmethod(studio.ControlPlane.stop)
    request = studio.ControlPlane.request
    wait_for = studio.ControlPlane.wait_for
    flow = issues.GitHubIssueWorkflow.flow
    hook = issues.GitHubIssueWorkflow.hook
    trigger = issues.GitHubIssueWorkflow.trigger
    connection = issues.GitHubIssueWorkflow.connection

    @classmethod
    def setUpClass(cls):
        with patch.object(studio, 'Runner', OverviewRunner):
            studio.ControlPlane.setUpClass.__func__(cls)
        status, result = cls.admin.call('/api/auth/accept', 'POST', {
            'token': cls.invite, 'password': 'fixture-run-overview-password',
        })
        if status != 200:
            raise RuntimeError(f'Could not sign into the Studio fixture: {result}')

    def test_graph_and_binding_differences_survive_reload_and_launch_is_pinned(self):
        project = studio.ControlPlane.project(self)
        member = self.request(self.admin, 201, '/api/users/invite', 'POST', {'username': 'library-member'})
        self.request(self.member, 200, '/api/auth/accept', 'POST', {
            'token': member['token'], 'password': 'fixture-library-member-password',
        })
        self.request(self.admin, 200, project + '/members', 'POST', {'username': 'library-member', 'role': 'member'})
        codex = self.connection(project, 'Default Codex', 'codex')
        personal = self.connection(project, 'Personal Codex', 'codex', scope='personal')
        self.request(self.admin, 200, project + '/connection-defaults', 'PUT', {
            'scope': 'project', 'bindings': {'codex': codex},
        })
        graph = studio.graph([studio.node('trigger'), studio.node('coder', config={'agent': 'codex'})], studio.edge('trigger', 'coder'))
        unpublished, _ = self.flow(project, graph, publish=False)
        flow, path = self.flow(project, graph)

        def library(client):
            return {row['id']: row for row in self.request(client, 200, project + '/flows')}

        self.assertFalse(flow['draftDiffersFromPublished'])
        listed = library(self.admin)
        self.assertNotIn('draftDiffersFromPublished', listed[unpublished['id']])
        self.assertFalse(listed[flow['id']]['draftDiffersFromPublished'])
        self.assertEqual({'codex': codex}, self.request(self.admin, 200, path + '/published')['connectionIds'])

        def save(changed_graph, revision, **changes):
            return self.request(self.admin, 200, path + '/draft', 'PUT', {
                'graph': changed_graph, 'revision': revision, **changes,
            })

        named = save(graph, flow['revision'], name='Just a new display name')
        self.assertFalse(self.request(self.admin, 200, path)['draftDiffersFromPublished'])
        self.assertFalse(library(self.admin)[flow['id']]['draftDiffersFromPublished'])
        changed_graph = copy.deepcopy(graph)
        changed_graph['nodes'].append(studio.node('slack-notification', 'action', {
            'action': 'notification.send', 'provider': 'slack',
        }))
        changed_graph['edges'].append(studio.edge('coder', 'slack-notification'))
        changed = save(changed_graph, named['revision'])
        self.assertTrue(changed['draftDiffersFromPublished'])
        self.assertTrue(self.request(self.admin, 200, path)['draftDiffersFromPublished'])
        changed_row = library(self.member)[flow['id']]
        self.assertTrue(changed_row['draftDiffersFromPublished'])
        self.assertEqual(1, changed_row['publishedVersion'])
        self.assertEqual(changed_graph, changed_row['graph'])
        self.assertEqual(graph, self.request(self.member, 200, path + '/published')['graph'])
        self.request(self.admin, 409, path + '/publish', 'POST', {'revision': named['revision']})
        self.assertEqual([], self.request(self.admin, 200, project + '/runs'))

        request = {'flowId': flow['id'], 'expectedVersion': 1, 'input': {'title': 'Use the release'}}
        old_run = self.request(self.admin, 201, project + '/runs', 'POST', request)
        completed = self.wait_for(project, old_run['id'], 'succeeded')
        self.assertEqual(graph, completed['graph'])
        self.assertEqual('Use the release', completed['taskTitle'])
        restored = save(graph, changed['revision'])
        self.assertFalse(restored['draftDiffersFromPublished'])
        self.assertFalse(library(self.admin)[flow['id']]['draftDiffersFromPublished'])

        changed = save(graph, restored['revision'], connectionIds={'codex': personal})
        self.assertTrue(changed['draftDiffersFromPublished'])
        self.assertTrue(self.request(self.admin, 200, path)['draftDiffersFromPublished'])
        self.assertTrue(library(self.admin)[flow['id']]['draftDiffersFromPublished'])
        member_row = library(self.member)[flow['id']]
        self.assertFalse(member_row['draftDiffersFromPublished'])
        member_detail = self.request(self.member, 200, path)
        self.assertFalse(member_detail['draftDiffersFromPublished'])
        self.assertEqual(member_detail['connectionIds'], member_row['connectionIds'])
        self.assertNotIn(personal, member_row['connectionIds'].values())
        release = self.request(self.admin, 200, path + '/publish', 'POST', {'revision': changed['revision']})
        self.assertEqual(2, release['publishedVersion'])
        self.assertFalse(release['draftDiffersFromPublished'])
        self.assertFalse(self.request(self.admin, 200, path)['draftDiffersFromPublished'])
        self.assertFalse(library(self.admin)[flow['id']]['draftDiffersFromPublished'])
        self.request(self.admin, 409, project + '/runs', 'POST', request)
        self.assertEqual([old_run['id']], [item['id'] for item in self.request(self.admin, 200, project + '/runs')])

    def test_history_projects_task_title_safe_result_and_pending_or_failed_step(self):
        project = studio.ControlPlane.project(self)
        model = self.connection(project, 'Codex worker', 'codex')
        writer = self.connection(project, 'Pull request writer', 'github')
        nodes = [issues.GitHubIssueWorkflow.starting_node(), studio.node('coder', config={'agent': 'codex'}),
                 studio.node('test'), studio.node('reviewer', config={'agent': 'codex'}),
                 studio.node('deliver', config={'mode': 'draft-pr'})]
        nodes[2]['label'] = 'Proje kabul testleri'
        graph = studio.graph(nodes, *(studio.edge(before['id'], after['id']) for before, after in zip(nodes, nodes[1:])))
        flow, _ = self.flow(project, graph, {'codex': model, 'delivery': writer})
        trigger, secret = self.trigger(project, flow)
        cases = [('Gerçek görev başlığı', 'succeeded'), ('Fail verification', 'failed'),
                 ('Unrelated pull request', 'succeeded'), ('Unsafe pull request', 'succeeded')]
        ids = []
        for number, (title, status) in enumerate(cases, 10):
            event = issues.GitHubIssueWorkflow.event(number=number, body='SENSITIVE_ISSUE_BODY')
            event['issue']['title'] = title
            code, result = self.hook(trigger, secret, event, delivery=f'delivery-{number}')
            self.assertEqual(202, code, result)
            ids.append(result['runId'])
            run = self.wait_for(project, result['runId'], status)
            self.assertEqual(title, run['taskTitle'])

        approval = studio.node('approval')
        approval['label'] = 'Dağıtım onayı'
        manual_flow, _ = self.flow(project, studio.graph([studio.node('trigger'), approval], studio.edge('trigger', 'approval')))
        manual = self.request(self.admin, 201, project + '/runs', 'POST', {
            'flowId': manual_flow['id'], 'input': {'title': 'Elle başlatılan görev', 'issue': {'title': 'Spoofed provider title'}},
        })
        self.wait_for(project, manual['id'], 'waiting_approval')
        result = self.request(self.admin, 200, project + '/runs')
        summaries = {item['id']: item for item in result}
        success, failed, unrelated, unsafe = [summaries[run_id] for run_id in ids]
        self.assertEqual('Gerçek görev başlığı', success['taskTitle'])
        self.assertEqual('draft', success['outcome']['pullRequestState'])
        self.assertEqual(f'https://github.com/{issues.REPOSITORY}/pull/62', success['outcome']['pullRequestUrl'])
        self.assertEqual(('failed', 'Proje kabul testleri'), (failed['outcome']['reason'], failed['outcome']['stepLabel']))
        self.assertIsNone(unrelated['outcome'])
        self.assertIsNone(unsafe['outcome'])
        waiting = summaries[manual['id']]
        self.assertEqual('Elle başlatılan görev', waiting['taskTitle'])
        self.assertEqual(('approval', 'Dağıtım onayı'), (waiting['outcome']['reason'], waiting['outcome']['stepLabel']))
        self.assertNotIn('githubIssue', waiting['trigger'])
        self.assertFalse(any(set(item) & {'error', 'input', 'steps', 'source'} for item in result))
        self.assertNotIn('SENSITIVE_', json.dumps(result))
        self.request(self.anonymous, 401, project + '/runs')
        self.assertEqual([], self.request(self.admin, 200, studio.ControlPlane.project(self) + '/runs'))


if __name__ == '__main__':
    unittest.main()
