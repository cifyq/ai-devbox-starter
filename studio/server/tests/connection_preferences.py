#!/usr/bin/env python3
"""Verify GitHub discovery and reusable connection defaults against local fixtures."""
import concurrent.futures
import json
import pathlib
import subprocess
import threading
import unittest
import uuid
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import control_plane as studio
import core_integrity
import github_app as github


class ConnectionPreferences(github.GitHubAppFixture):
    start_run = studio.ControlPlane.start

    def connect(self, project, name, provider, client=None, scope='project'):
        return self.request(client or self.admin, 201, project + '/connections', 'POST', {
            'name': name, 'provider': provider, 'scope': scope, 'secret': 'fixture-' + name,
        })['id']

    def defaults(self, project, bindings, scope='project', status=200, client=None):
        return self.request(client or self.admin, status, project + '/connection-defaults', 'PUT', {
            'scope': scope, 'bindings': bindings,
        })

    @staticmethod
    def draft_graph(source=None):
        return studio.graph([
            studio.node('trigger', config={'repository': source} if source else {}),
            studio.node('coder', config={'agent': 'codex'}),
            studio.node('test'),
            studio.node('reviewer', config={'agent': 'codex', 'connection': 'review-model'}),
            studio.node('deliver', config={'mode': 'draft-pr'}),
        ], studio.edge('trigger', 'coder'), studio.edge('coder', 'test'), studio.edge('test', 'reviewer'), studio.edge('reviewer', 'deliver'))

    def test_discovery_lists_only_visible_credentials_and_rechecks_revocation(self):
        project, _ = self.project_for()
        other, _ = self.project_for()
        self.add_member(project)
        key = self.connect(project, 'private-list', 'github', scope='personal')
        path = f'{project}/github-repositories?connectionId={key}'
        entered, release = threading.Event(), threading.Event()
        calls = []

        def list_handler(handler):
            url = urlsplit(handler.path)
            query = parse_qs(url.query)
            calls.append((url.path, query))
            if handler.headers.get('Authorization') != 'Bearer fixture-private-list' or url.path != '/user/repos':
                handler.reply(401, {})
                return
            page = query.get('page', ['1'])[0]
            if page == '3':
                entered.set()
                release.wait(5)
            candidate = {'full_name': f'Org/repo-{page}', 'default_branch': f'release/{page}', 'ignored': 'fixture-private-list'}
            next_link = ('<https://api.github.com/user/repos?per_page=25&page=2>; rel="next"' if page == '1' else
                         '<https://unknown.invalid/user/repos?page=3>; rel="next"')
            handler.reply(200, [candidate, {**candidate, 'full_name': 'untrusted.example/org/repo'}, candidate], {'Link': next_link})

        with patch.object(github.FixtureGitHub, 'do_GET', list_handler):
            self.request(self.anonymous, 401, path)
            self.request(self.member, 400, path)
            self.request(self.admin, 400, f'{other}/github-repositories?connectionId={key}')
            self.request(self.admin, 400, path + '&page=101')
            self.assertEqual([], calls)
            for page, has_more in ((1, True), (2, False)):
                payload = self.request(self.admin, 200, f'{path}&page={page}')
                self.assertEqual({'repositories': [{'fullName': f'Org/repo-{page}', 'defaultBranch': f'release/{page}'}],
                                  'hasMore': has_more}, payload)
            self.assertEqual([('/user/repos', {'per_page': ['25'], 'page': [str(page)]}) for page in (1, 2)], calls)

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(self.admin.call, path + '&page=3')
                try:
                    self.assertTrue(entered.wait(4))
                    self.request(self.admin, 204, project + '/connections/' + key, 'DELETE')
                finally:
                    release.set()
                status, payload = future.result(timeout=6)
            self.assertEqual(409, status, payload)
            self.assertNotIn('repositories', payload)
        log = pathlib.Path(self.env['STUDIO_LOCAL_SOURCE_ROOT'], 'studio.log').read_text()
        self.assertNotIn('fixture-private-list', log)

    def test_app_discovery_and_workflow_override_keep_the_repository_exact(self):
        project, source = self.project_for()
        self.add_member(project)
        self.register(project, source)
        setup = self.request(self.admin, 200, project + '/github-source/app')
        self.install(setup['installUrl'])
        connection = self.finish(project, source)['connectionId']
        path = f'{project}/github-repositories?connectionId={connection}'
        begin = len(github.FixtureGitHub.calls)
        self.assertEqual({'repositories': [{'fullName': 'org/private', 'defaultBranch': 'main'}], 'hasMore': False},
                         self.request(self.admin, 200, path))
        self.assertEqual({'repositories': [], 'hasMore': False}, self.request(self.admin, 200, path + '&page=2'))
        self.request(self.member, 400, path)
        calls = github.FixtureGitHub.calls[begin:]
        self.assertEqual(['/repos/org/private/installation', '/repos/org/private'], [item['path'] for item in calls if item['method'] == 'GET'])
        self.assertEqual({'repositories': ['private'], 'permissions': {'contents': 'read'}}, next(item['data'] for item in calls if item['method'] == 'POST'))
        self.defaults(project, {'github-write': connection}, 'personal', status=400)

        self.request(self.admin, 200, project + '/source', 'PUT', {**source, 'location': 'https://github.com/org/other.git'})
        flow, _ = self.publish(project, studio.graph([
            studio.node('trigger', config={'repository': source}), studio.node('test'),
        ], studio.edge('trigger', 'test')))
        other, _ = self.publish(project, studio.graph([studio.node('trigger')]))
        self.request(self.admin, 400, project + '/runs', 'POST', {'flowId': other['id'], 'githubSourceConnectionId': connection})
        with self.member_as_owner(project):
            self.request(self.member, 400, project + '/runs', 'POST', {'flowId': flow['id'], 'githubSourceConnectionId': connection})
        for body in ({}, {'githubSourceConnectionId': connection}):
            run = self.request(self.admin, 201, project + '/runs', 'POST', {'flowId': flow['id'], **body})
            completed = self.wait_for(project, run['id'], 'succeeded')
            payload = next(call for call in studio.Runner.calls if call['runId'] == run['id'])
            self.assertEqual(source, completed['source'])
            self.assertEqual([], payload['connections'])
            grant = payload['githubSource']['connection']
            self.assertEqual(connection, grant['id'])
            self.assertNotIn(grant['secret'], json.dumps(completed))

    def test_new_drafts_inherit_distinct_defaults_by_scope_and_keep_historical_pins(self):
        project, source = self.project_for()
        other, _ = self.project_for()
        self.add_member(project)
        shared_model = self.connect(project, 'shared-model', 'codex')
        personal_model = self.connect(project, 'my-model', 'codex', self.member, 'personal')
        read_key = self.connect(project, 'git-read', 'github')
        first_write = self.connect(project, 'git-write', 'github')
        other_key = self.connect(other, 'cross-project', 'github')
        shared = {'codex': shared_model, 'github-read': read_key, 'github-write': first_write}
        self.defaults(project, {'github-read': shared_model}, status=400)
        self.defaults(project, {'github-read': other_key}, status=400)
        self.defaults(project, {'codex': personal_model}, status=400)
        self.defaults(project, shared, status=403, client=self.member)
        self.assertEqual({'personal': {}, 'shared': shared}, self.defaults(project, shared))
        preference = self.defaults(project, {'codex': personal_model}, 'personal', client=self.member)
        self.assertEqual({'personal': {'codex': personal_model}, 'shared': shared}, preference)
        self.assertEqual({'personal': {}, 'shared': shared}, self.request(self.admin, 200, project + '/connection-defaults'))
        self.assertEqual({'personal': {}, 'shared': {}}, self.request(self.admin, 200, other + '/connection-defaults'))

        graph = self.draft_graph(source)
        expected_shared = {'codex': shared_model, 'review-model': shared_model, 'github-read': read_key, 'delivery': first_write}
        expected_member = {**expected_shared, 'codex': personal_model, 'review-model': personal_model}
        flow = self.request(self.member, 201, project + '/flows', 'POST', {'name': 'Member workflow', 'graph': self.draft_graph()})
        self.assertEqual({'github-read': read_key, 'delivery': first_write}, flow['connectionIds'])
        self.assertEqual({'codex': personal_model, 'review-model': personal_model}, flow['suggestedConnectionIds'])
        original = self.request(self.admin, 201, project + '/flows', 'POST', {'name': 'Owner workflow', 'graph': graph})
        self.assertEqual({'github-read': read_key, 'delivery': first_write}, original['connectionIds'])
        self.assertEqual({'codex': shared_model, 'review-model': shared_model}, original['suggestedConnectionIds'])
        self.assertEqual('github-read', original['graph']['nodes'][0]['config']['repositoryConnection'])
        member_publish = f'{project}/flows/{flow["id"]}/publish'
        self.request(self.member, 403, member_publish, 'POST', {'revision': flow['revision']})
        self.request(self.admin, 200, member_publish, 'POST', {'revision': flow['revision']})
        published = self.request(self.admin, 200, member_publish.removesuffix('publish') + 'published')
        self.assertEqual(expected_shared, published['connectionIds'])
        with self.member_as_owner(project):
            requester = self.request(self.member, 201, project + '/runs', 'POST', {'flowId': flow['id']})
        self.assertEqual(expected_member, requester['connectionIds'])
        self.wait_for(project, requester['id'], 'succeeded', client=self.member)
        dispatched = [call for call in studio.Runner.calls if call['runId'] == requester['id']]
        self.assertEqual({personal_model, read_key}, {grant['id'] for grant in dispatched[0]['connections']})
        self.assertEqual({read_key, first_write}, {grant['id'] for grant in dispatched[-1]['connections']})

        replacement = self.connect(project, 'second-write', 'github')
        self.defaults(project, {**shared, 'github-write': replacement})
        another = self.request(self.admin, 201, project + '/flows', 'POST', {
            'name': 'New defaults and explicit override', 'graph': graph, 'connectionIds': {'delivery': first_write},
        })
        self.assertEqual(first_write, another['connectionIds']['delivery'])
        newest = self.request(self.admin, 201, project + '/flows', 'POST', {'name': 'New defaults', 'graph': graph})
        self.assertEqual(replacement, newest['connectionIds']['delivery'])
        self.assertEqual(first_write, self.request(self.admin, 200, member_publish.removesuffix('publish') + 'published')['connectionIds']['delivery'])
        self.request(self.admin, 204, project + '/connections/' + first_write, 'DELETE')
        historical = self.request(self.admin, 201, project + '/runs', 'POST', {'flowId': flow['id']})
        paused = self.wait_for(project, historical['id'], 'waiting_connection')
        self.assertEqual(['delivery'], paused['steps']['deliver']['output']['aliases'])
        self.assertFalse(any(call['runId'] == historical['id'] for call in studio.Runner.calls))

        self.request(self.admin, 204, project + '/connections/' + replacement, 'DELETE')
        self.assertNotIn('github-write', self.request(self.admin, 200, project + '/connection-defaults')['shared'])
        new_unbound = self.request(self.admin, 201, project + '/flows', 'POST', {'name': 'After revocation', 'graph': graph})
        self.assertNotIn('delivery', new_unbound['connectionIds'])

    def test_generated_flows_inherit_checkout_and_preserve_selected_planner(self):
        project, _ = self.project_for()
        default_coder = self.connect(project, 'codex-default', 'codex')
        default_claude = self.connect(project, 'claude-default', 'claude')
        selected_coder = self.connect(project, 'codex-chosen', 'codex')
        read = self.connect(project, 'read-for-new-flows', 'github')
        write = self.connect(project, 'write-for-new-flows', 'github')
        self.defaults(project, {'codex': default_coder, 'claude': default_claude, 'github-read': read, 'github-write': write})
        plan = {'name': 'Generated workflow', 'steps': [{'type': 'council', 'label': 'Plan'}, {'type': 'coder', 'label': 'Build'}]}
        with patch.object(studio.Runner, 'plan_response', lambda _: (200, plan)):
            result = self.request(self.admin, 201, project + '/flows/generate', 'POST', {
                'connectionId': selected_coder, 'brief': 'Plan and update the test fixture.',
            })
            opted_out = self.request(self.admin, 201, project + '/flows/generate', 'POST', {
                'connectionId': selected_coder, 'brief': 'Use the public checkout.', 'useSourceDefault': False,
            })
        self.assertEqual({'planner-agent': selected_coder, 'codex': selected_coder, 'github-read': read},
                         result['connectionIds'])
        self.assertEqual({'claude': default_claude}, result['suggestedConnectionIds'])
        self.assertEqual('github-read', result['graph']['nodes'][0]['config']['repositoryConnection'])
        self.assertNotIn('repositoryConnection', opted_out['graph']['nodes'][0]['config'])
        self.assertNotIn('github-read', opted_out['connectionIds'])
        self.assertEqual(selected_coder, studio.Runner.plan_calls[-1]['connection']['id'])

    def test_legacy_native_aliases_use_only_a_unique_visible_provider_or_a_saved_default(self):
        project, _ = self.project_for()
        self.add_member(project)
        graph = studio.graph([
            studio.node('trigger'), studio.node('council', config={'connections': {'codex': 'design', 'claude': 'critic'}}),
            studio.node('coder', config={'agent': 'copilot', 'connection': 'implementation'}),
            studio.node('reviewer', config={'agent': 'claude'}),
        ], studio.edge('trigger', 'council'), studio.edge('council', 'coder'), studio.edge('coder', 'reviewer'))
        flow, path = self.publish(project, graph)
        published = path + '/published'
        self.assertEqual({}, self.request(self.member, 200, published)['connectionIds'])
        codex = self.connect(project, 'shared-codex', 'codex')
        claude = self.connect(project, 'personal-claude', 'claude', self.member, 'personal')
        copilot = self.connect(project, 'shared-copilot', 'copilot')
        expected = {'design': codex, 'critic': claude, 'implementation': copilot, 'claude': claude}
        self.assertEqual(expected, self.request(self.member, 200, published)['connectionIds'])
        self.assertEqual({'design': codex, 'implementation': copilot}, self.request(self.admin, 200, published)['connectionIds'])
        self.assertEqual({'design': codex, 'implementation': copilot},
                         self.request(self.member, 200, published + '?scope=project')['connectionIds'])
        single = self.start_run(project, flow, client=self.member)
        self.assertEqual(expected, single['connectionIds'])
        self.wait_for(project, single['id'], 'succeeded', client=self.member)
        self.assertEqual([(codex, claude), (copilot,), (claude,)],
                         [tuple(grant['id'] for grant in call['connections']) for call in studio.Runner.calls
                          if call['runId'] == single['id']])

        private_codex = self.connect(project, 'personal-codex', 'codex', self.member, 'personal')
        extra_codex = self.connect(project, 'second-shared-codex', 'codex')
        self.assertNotIn('design', self.request(self.member, 200, published)['connectionIds'])
        blocked = self.start_run(project, flow, client=self.member)
        waiting = self.wait_for(project, blocked['id'], 'waiting_connection', client=self.member)
        self.assertEqual(['design'], waiting['steps']['council']['output']['aliases'])
        self.assertFalse(any(call['runId'] == blocked['id'] for call in studio.Runner.calls))
        self.defaults(project, {'codex': extra_codex})
        self.defaults(project, {'claude': claude}, 'personal', client=self.member)
        update = self.request(self.member, 200, project + '/connection-defaults', 'PATCH', {
            'scope': 'personal', 'bindings': {'codex': private_codex},
        })
        self.assertEqual({'personal': {'claude': claude, 'codex': private_codex}, 'shared': {'codex': extra_codex}}, update)
        self.assertEqual({**expected, 'design': private_codex}, self.request(self.member, 200, published)['connectionIds'])
        self.assertEqual(extra_codex, self.request(self.member, 200, published + '?scope=project')['connectionIds']['design'])
        with self.member_as_owner(project):
            override = self.request(self.member, 201, project + '/runs', 'POST', {
                'flowId': flow['id'], 'connectionIds': {'design': codex},
            })
        self.assertEqual(codex, override['connectionIds']['design'])

    def test_fresh_runs_resolve_current_defaults_while_restart_keeps_the_snapshot_and_explicit_pins(self):
        project, _ = self.project_for()
        first = self.connect(project, 'first', 'codex')
        second = self.connect(project, 'second', 'codex')
        self.defaults(project, {'codex': first})
        graph = studio.graph([studio.node('trigger'), studio.node('coder', config={'agent': 'codex'})], studio.edge('trigger', 'coder'))
        flow, _ = self.publish(project, graph)
        pinned = self.request(self.admin, 201, project + '/flows', 'POST', {
            'name': 'Pinned', 'graph': graph, 'connectionIds': {'codex': first},
        })
        pin_path = f'{project}/flows/{pinned["id"]}'
        self.request(self.admin, 200, pin_path + '/publish', 'POST', {'revision': pinned['revision']})
        original = self.start_run(project, flow)
        self.assertEqual({'codex': first}, original['connectionIds'])
        self.wait_for(project, original['id'], 'succeeded')

        self.defaults(project, {'codex': second})
        restarted = self.request(self.admin, 201, f'{project}/runs/{original["id"]}/restart', 'POST', {'requestId': str(uuid.uuid4())})
        fresh = self.start_run(project, flow)
        fixed = self.start_run(project, pinned)
        for run, expected in ((restarted, first), (fresh, second), (fixed, first)):
            self.assertEqual({'codex': expected}, run['connectionIds'])
            self.wait_for(project, run['id'], 'succeeded')
            call, = [call for call in studio.Runner.calls if call['runId'] == run['id']]
            self.assertEqual([expected], [grant['id'] for grant in call['connections']])

        self.request(self.admin, 204, f'{project}/connections/{first}', 'DELETE')
        self.assertEqual({}, self.request(self.admin, 200, pin_path + '/published')['connectionIds'])
        revoked = self.start_run(project, pinned)
        waiting = self.wait_for(project, revoked['id'], 'waiting_connection')
        self.assertEqual(['codex'], waiting['steps']['coder']['output']['aliases'])
        self.assertFalse(any(call['runId'] == revoked['id'] for call in studio.Runner.calls))

    def test_unattended_subflow_ignores_personal_native_defaults(self):
        project, _ = self.project_for()
        personal = self.connect(project, 'personal-codex', 'codex', scope='personal')
        self.defaults(project, {'codex': personal}, 'personal')
        child, _ = self.publish(project, studio.graph([
            studio.node('trigger'), studio.node('coder', config={'agent': 'codex'}),
        ], studio.edge('trigger', 'coder')))
        parent, _ = self.publish(project, studio.graph([
            studio.node('trigger'), studio.node('child', 'subflow', {'flowId': child['id'], 'version': 1, 'inputs': {}}),
        ], studio.edge('trigger', 'child')))
        shared = self.connect(project, 'shared-codex', 'codex')
        hook = self.request(self.admin, 201, project + '/triggers', 'POST', {
            'name': 'Test unattended', 'flowId': parent['id'], 'provider': 'generic', 'secret': 'fixture-unattended-hook',
        })
        manual = self.start_run(project, child)
        self.assertEqual({'codex': personal}, manual['connectionIds'])
        delivery = self.request(self.anonymous, 202, hook['url'], 'POST', {}, headers={
            'Authorization': 'Bearer fixture-unattended-hook', 'X-Studio-Event-Id': 'unattended-child',
        })
        finished = self.wait_for(project, delivery['runId'], 'succeeded')
        child_id = finished['steps']['child']['output']['runId']
        run = self.request(self.admin, 200, f'{project}/runs/{child_id}')
        self.assertIsNone(run['requestedBy'])
        self.assertEqual({'codex': shared}, run['connectionIds'])
        call, = [call for call in studio.Runner.calls if call['runId'] == child_id]
        self.assertEqual([(shared, 'project')], [(grant['id'], grant['scope']) for grant in call['connections']])

    def test_unconditional_pull_request_stops_before_runner_until_writer_is_resolved(self):
        project, source = self.project_for()
        model = self.connect(project, 'codex', 'codex')
        writer = self.connect(project, 'writer', 'github')
        flow, path = self.publish(project, self.draft_graph(source))
        ready = self.request(self.admin, 200, path + '/published')
        self.assertEqual(source, ready['source'])
        self.assertEqual([{'nodeId': 'deliver', 'alias': 'delivery', 'provider': 'github'}], ready['deliveryConnectionRequired'])
        run = self.start_run(project, flow)
        self.assertEqual(('waiting_connection', 'deliver'), (run['status'], run['pendingNodeId']))
        self.assertEqual('delivery_connection_required', run['steps']['deliver']['output']['errorCode'])
        self.assertFalse(any(call['runId'] == run['id'] for call in studio.Runner.calls))
        resume = f'{project}/runs/{run["id"]}/resume'
        state = self.request(self.admin, 200, resume, 'POST', {'connectionIds': {'delivery': model}})
        self.assertEqual('waiting_connection', state['status'])
        self.assertFalse(any(call['runId'] == run['id'] for call in studio.Runner.calls))
        self.request(self.admin, 200, resume, 'POST', {'connectionIds': {'delivery': writer}})
        self.wait_for(project, run['id'], 'succeeded')
        completed = [call for call in studio.Runner.calls if call['runId'] == run['id']]
        self.assertEqual(['coder', 'test', 'reviewer', 'deliver'], [call['node']['id'] for call in completed])
        self.assertEqual([writer], [grant['id'] for grant in completed[-1]['connections']])

    def test_canceled_preflight_run_restarts_with_its_pinned_source_and_waits_without_spending(self):
        project, source = self.project_for()
        model = self.connect(project, 'codex', 'codex')
        writer = self.connect(project, 'writer', 'github')
        flow, _ = self.publish(project, self.draft_graph(source))
        hook = self.request(self.admin, 201, project + '/triggers', 'POST', {
            'name': 'Unattended delivery', 'flowId': flow['id'], 'provider': 'generic', 'secret': 'fixture-unattended-pr',
        })
        delivery = self.request(self.anonymous, 202, hook['url'], 'POST', {}, headers={
            'Authorization': 'Bearer fixture-unattended-pr', 'X-Studio-Event-Id': 'blocked-pr',
        })
        run = self.wait_for(project, delivery['runId'], 'waiting_connection')
        path = f'{project}/runs/{run["id"]}'
        self.request(self.admin, 200, path + '/cancel', 'POST')
        replay = self.request(self.admin, 201, path + '/restart', 'POST', {'requestId': str(uuid.uuid4())})
        self.assertEqual(('waiting_connection', source, run['id'], None, {'codex': model, 'review-model': model}),
                         (replay['status'], replay['source'], replay['parentRunId'], replay['requestedBy'], replay['connectionIds']))
        self.assertFalse(any(call['runId'] in (run['id'], replay['id']) for call in studio.Runner.calls))
        private = self.connect(project, 'personal-writer', 'github', scope='personal')
        resume = f'{project}/runs/{replay["id"]}/resume'
        self.request(self.admin, 400, resume, 'POST', {'connectionIds': {'delivery': private}})
        self.request(self.admin, 200, resume, 'POST', {'connectionIds': {'delivery': writer}})
        self.wait_for(project, replay['id'], 'succeeded')

    def test_pr_preflight_accounts_for_both_condition_outcomes(self):
        project, source = self.project_for()
        self.connect(project, 'codex', 'codex')
        common = self.draft_graph(source)
        common['nodes'].append(studio.node('route', 'condition', {'path': 'publish', 'operator': 'truthy'}))
        common['edges'][-1:] = [studio.edge('reviewer', 'route'), studio.edge('route', 'deliver', 'true')]
        common['edges'].append(studio.edge('route', 'deliver', 'false'))
        both, path = self.publish(project, common)
        self.assertEqual([{'nodeId': 'deliver', 'alias': 'delivery', 'provider': 'github'}],
                         self.request(self.admin, 200, path + '/published')['deliveryConnectionRequired'])
        blocked = self.start_run(project, both)
        self.assertEqual('waiting_connection', blocked['status'])
        self.assertFalse(any(call['runId'] == blocked['id'] for call in studio.Runner.calls))

        common['nodes'].append(studio.node('otherwise', 'transform', {'value': 'skip publishing'}))
        common['edges'][-1] = studio.edge('route', 'otherwise', 'false')
        optional, path = self.publish(project, common)
        view = self.request(self.admin, 200, path + '/published')
        self.assertEqual([], view['deliveryConnectionRequired'])
        self.assertEqual([{'nodeId': 'deliver', 'alias': 'delivery', 'provider': 'github'}], view['deliveryConnections'])
        allowed = self.start_run(project, optional, input={'publish': False})
        finished = self.wait_for(project, allowed['id'], 'succeeded')
        self.assertEqual('skipped', finished['steps']['deliver']['status'])

    def test_project_repo_switch_fences_copied_defaults_but_keeps_explicit_and_run_pins(self):
        project, source = self.project_for()
        self.add_member(project)
        read = self.connect(project, 'repo-a-read', 'github')
        write = self.connect(project, 'repo-a-write', 'github')
        personal = self.connect(project, 'repo-a-personal', 'github', self.member, 'personal')
        model = self.connect(project, 'model', 'codex')
        self.defaults(project, {'github-read': read, 'github-write': write})
        self.defaults(project, {'github-write': personal}, 'personal', client=self.member)
        definition = self.draft_graph()
        old = self.request(self.member, 201, project + '/flows', 'POST', {'name': 'Repo A chooses defaults', 'graph': definition})
        path = f'{project}/flows/{old["id"]}'
        self.request(self.admin, 200, path + '/publish', 'POST', {'revision': old['revision']})
        first = self.start_run(project, old, client=self.member)
        self.wait_for(project, first['id'], 'succeeded', client=self.member)
        self.assertEqual((source, personal), (first['source'], first['connectionIds']['delivery']))
        other_source = {**source, 'location': 'https://github.com/org/second.git'}
        self.request(self.admin, 200, project + '/source', 'PUT', other_source)
        self.assertEqual({'personal': {}, 'shared': {}}, self.request(self.member, 200, project + '/connection-defaults'))
        self.assertEqual({'personal': {}, 'shared': {'codex': model}}, self.defaults(project, {'codex': model}))
        stale = self.request(self.admin, 200, project + '/connection-defaults', 'PUT', {
            'scope': 'project', 'bindings': {'codex': model, 'github-read': read, 'github-write': write},
        })
        self.assertEqual({'personal': {}, 'shared': {'codex': model}}, stale)
        self.request(self.admin, 409, project + '/connection-defaults', 'PUT', {
            'scope': 'project', 'bindings': {'github-write': write}, 'confirmedPurposes': ['github-write'],
            'expectedSourceLocation': source['location'],
        })
        self.assertEqual(write, core_integrity.CoreIntegrity.sql(
            f"SELECT connection_id FROM studio_connection_defaults WHERE project_id='{uuid.UUID(project.rsplit('/', 1)[-1])}' "
            "AND purpose='github-write' AND user_id IS NULL;"))
        view = self.request(self.member, 200, path + '/published')
        self.assertEqual((other_source, {'codex': model, 'review-model': model}), (view['source'], view['connectionIds']))
        self.assertEqual({}, self.request(self.member, 200, path)['connectionIds'])
        blocked = self.start_run(project, old, client=self.member)
        self.assertEqual('waiting_connection', blocked['status'])
        self.assertFalse(any(call['runId'] == blocked['id'] for call in studio.Runner.calls))

        fresh, fresh_path = self.publish(project, definition)
        self.assertEqual({}, fresh['connectionIds'])
        self.assertNotIn('repositoryConnection', fresh['graph']['nodes'][0]['config'])
        self.assertEqual([{'nodeId': 'deliver', 'alias': 'delivery', 'provider': 'github'}],
                         self.request(self.admin, 200, fresh_path + '/published')['deliveryConnectionRequired'])

        saved = self.request(self.member, 200, f'{project}/runs/{first["id"]}')
        self.assertEqual((source, personal), (saved['source'], saved['connectionIds']['delivery']))
        changed = self.request(self.admin, 200, path + '/draft', 'PUT', {
            'revision': old['revision'], 'graph': old['graph'], 'connectionIds': {'github-read': read, 'delivery': write},
            'confirmedConnectionAliases': ['github-read', 'delivery'],
        })
        self.request(self.admin, 200, path + '/publish', 'POST', {'revision': changed['revision']})
        confirmed = self.request(self.member, 200, path + '/published')['connectionIds']
        self.assertEqual((read, write), (confirmed['github-read'], confirmed['delivery']))
        preference = self.request(self.admin, 200, project + '/connection-defaults', 'PUT', {
            'scope': 'project', 'bindings': {'codex': model, 'github-write': write}, 'confirmedPurposes': ['github-write'],
            'expectedSourceLocation': other_source['location'],
        })
        self.assertEqual({'personal': {}, 'shared': {'codex': model, 'github-write': write}}, preference)

    def test_unknown_legacy_bindings_are_preserved_and_same_id_can_be_confirmed(self):
        project, _ = self.project_for()
        writer = self.connect(project, 'legacy-writer', 'github')
        flow = self.request(self.admin, 201, project + '/flows', 'POST', {
            'name': 'Legacy positional Git choice', 'graph': self.draft_graph(), 'connectionIds': {'delivery': writer},
        })
        path = f'{project}/flows/{flow["id"]}'
        self.request(self.admin, 200, path + '/publish', 'POST', {'revision': flow['revision']})
        identifier = uuid.UUID(flow['id'])
        core_integrity.CoreIntegrity.sql(f"UPDATE studio_flows SET git_default_sources=NULL WHERE id='{identifier}'; "
                          f"UPDATE studio_versions SET git_default_sources=NULL WHERE flow_id='{identifier}';")
        unproven = self.request(self.admin, 200, path + '/published')
        self.assertEqual({}, unproven['connectionIds'])
        self.assertEqual(writer, core_integrity.CoreIntegrity.sql(
            f"SELECT bindings->>'delivery' FROM studio_versions WHERE flow_id='{identifier}';"))
        reselected = self.request(self.admin, 200, path + '/draft', 'PUT', {
            'revision': flow['revision'], 'graph': flow['graph'], 'connectionIds': {'delivery': writer},
            'confirmedConnectionAliases': ['delivery'],
        })
        self.request(self.admin, 200, path + '/publish', 'POST', {'revision': reselected['revision']})
        self.assertEqual({'delivery': writer}, self.request(self.admin, 200, path + '/published')['connectionIds'])

    def test_legacy_migration_requires_proven_repo_from_own_delivery_and_ignores_unused_writer(self):
        project, source = self.project_for()
        self.connect(project, 'model', 'codex')
        writer = self.connect(project, 'legacy-writer', 'github')

        def legacy_flow(name, explicit_alias=True):
            definition = self.draft_graph()
            if explicit_alias:
                definition['nodes'][-1]['config']['connection'] = 'delivery'
            flow = self.request(self.admin, 201, project + '/flows', 'POST', {
                'name': name, 'graph': definition, 'connectionIds': {'delivery': writer},
            })
            path = f'{project}/flows/{flow["id"]}'
            self.request(self.admin, 200, path + '/publish', 'POST', {'revision': flow['revision']})
            return flow, path

        one, one_path = legacy_flow('One recorded repository')
        both, both_path = legacy_flow('Multiple recorded repositories')
        _, unrelated_path = legacy_flow('Only unrelated recorded deliveries')
        inherited, inherited_path = legacy_flow('Unused named key beside inherited grant', explicit_alias=False)
        for flow in (one, both, inherited):
            started = self.start_run(project, flow)
            self.wait_for(project, started['id'], 'succeeded')
        self.request(self.admin, 200, project + '/source', 'PUT', {**source, 'location': 'https://github.com/org/other.git'})
        second = self.start_run(project, both)
        self.wait_for(project, second['id'], 'succeeded')
        self.request(self.admin, 200, project + '/source', 'PUT', source)
        # Restore the pre-migration storage boundary, and emulate an old successful delivery whose inherited
        # OAuth checkout grant supplied the writer despite the named key appearing in captured run bindings.
        project_id, inherited_id = uuid.UUID(project.rsplit('/', 1)[-1]), uuid.UUID(inherited['id'])
        core_integrity.CoreIntegrity.sql(f"""
            UPDATE studio_versions SET git_default_sources=NULL WHERE project_id='{project_id}';
            UPDATE studio_runs SET source=source || jsonb_build_object('repositoryGrantId','{uuid.uuid4()}'::text)
                WHERE project_id='{project_id}' AND flow_id='{inherited_id}';
        """)
        initialized = subprocess.run([*self.command, 'bootstrap', 'migration-test'], env=self.env, capture_output=True, text=True)
        self.assertEqual(1, initialized.returncode)
        self.assertIn('already been bootstrapped', initialized.stderr)
        self.assertEqual(writer, self.request(self.admin, 200, one_path + '/published')['connectionIds']['delivery'])
        for path in (both_path, unrelated_path, inherited_path):
            self.assertNotIn('delivery', self.request(self.admin, 200, path + '/published')['connectionIds'])

    def test_reverting_workflow_repo_inherits_current_project_defaults_with_provenance(self):
        project, source = self.project_for()
        read = self.connect(project, 'read-a', 'github')
        write = self.connect(project, 'write-a', 'github')
        self.defaults(project, {'github-read': read, 'github-write': write})
        own = {**source, 'location': 'https://github.com/org/override.git'}
        flow, path = self.publish(project, self.draft_graph(own))
        self.assertEqual({}, flow['connectionIds'])
        fallback = self.request(self.admin, 200, path + '/draft', 'PUT', {
            'revision': flow['revision'], 'graph': self.draft_graph(), 'connectionIds': {},
        })
        self.assertEqual({'github-read': read, 'delivery': write}, fallback['connectionIds'])
        self.request(self.admin, 200, path + '/publish', 'POST', {'revision': fallback['revision']})
        self.assertEqual(fallback['connectionIds'], self.request(self.admin, 200, path + '/published')['connectionIds'])
        self.request(self.admin, 200, project + '/source', 'PUT', {**source, 'location': 'https://github.com/org/second.git'})
        self.assertEqual({}, self.request(self.admin, 200, path + '/published')['connectionIds'])

    def test_partial_defaults_update_keeps_repo_writer_and_rejects_stale_git_changes_atomically(self):
        created = self.request(self.admin, 201, '/api/projects', 'POST', {
            'name': 'Defaults without a repository', 'source': {'kind': 'empty'},
        })
        project = f'/api/projects/{created["id"]}'
        path = project + '/connection-defaults'
        first = self.connect(project, 'first-codex', 'codex')
        second = self.connect(project, 'second-codex', 'codex')
        old_read = self.connect(project, 'repo-a-read', 'github')
        writer = self.connect(project, 'repo-b-write', 'github')
        stale_writer = self.connect(project, 'stale-repo-a-choice', 'github')
        source_a = {'kind': 'git', 'location': 'https://github.com/org/repo-a.git'}
        source_b = {**source_a, 'location': 'https://github.com/org/repo-b.git'}

        def partial(body, status=200):
            return self.request(self.admin, status, path, 'PATCH', {'scope': 'project', **body})

        self.assertEqual({'codex': first}, partial({'bindings': {'codex': first}})['shared'])
        self.request(self.admin, 200, project + '/source', 'PUT', source_a)
        partial({'bindings': {'github-read': old_read}, 'expectedSourceLocation': source_a['location']})
        self.request(self.admin, 200, project + '/source', 'PUT', source_b)
        partial({'bindings': {'github-write': writer}, 'expectedSourceLocation': source_b['location']})
        expected = {'codex': second, 'github-write': writer}
        self.assertEqual(expected, partial({'bindings': {'codex': second}, 'expectedSourceLocation': source_a['location']})['shared'])
        for stale in ({'bindings': {'github-write': stale_writer}, 'clearPurposes': ['codex']},
                      {'bindings': {'codex': first}, 'clearPurposes': ['github-write']}):
            partial({**stale, 'expectedSourceLocation': source_a['location']}, status=409)
            self.assertEqual(expected, self.request(self.admin, 200, path)['shared'])
        partial({'bindings': {'codex': first}, 'clearPurposes': ['codex']}, status=400)
        partial({'clearPurposes': ['unsupported']}, status=400)
        self.assertEqual(expected, partial({'clearPurposes': ['github-read'], 'expectedSourceLocation': source_b['location']})['shared'])
        self.assertEqual({'github-write': writer}, partial({'clearPurposes': ['codex']})['shared'])
        self.assertEqual({}, partial({'clearPurposes': ['github-write'], 'expectedSourceLocation': source_b['location']})['shared'])
        self.request(self.admin, 200, project + '/source', 'PUT', source_a)
        self.assertEqual({'github-read': old_read}, self.request(self.admin, 200, path)['shared'])

    def test_other_repository_does_not_inherit_project_git_defaults(self):
        project, source = self.project_for()
        read = self.connect(project, 'read', 'github')
        write = self.connect(project, 'write', 'github')
        model = self.connect(project, 'codex', 'codex')
        self.defaults(project, {'github-read': read, 'github-write': write, 'codex': model})
        other = {**source, 'location': 'https://github.com/org/other.git'}
        flow, path = self.publish(project, self.draft_graph(other))
        self.assertNotIn('repositoryConnection', flow['graph']['nodes'][0]['config'])
        self.assertEqual({}, flow['connectionIds'])
        view = self.request(self.admin, 200, path + '/published')
        self.assertEqual({'codex': model, 'review-model': model}, view['connectionIds'])
        self.assertEqual([{'nodeId': 'deliver', 'alias': 'delivery', 'provider': 'github'}], view['deliveryConnectionRequired'])
        opted_out = self.request(self.admin, 201, project + '/flows', 'POST', {
            'name': 'Public checkout', 'graph': self.draft_graph(source), 'useSourceDefault': False,
        })
        self.assertNotIn('repositoryConnection', opted_out['graph']['nodes'][0]['config'])
        self.assertEqual({'delivery': write}, opted_out['connectionIds'])

    def test_same_github_repository_inherits_defaults_with_or_without_git_suffix(self):
        project, source = self.project_for()
        read = self.connect(project, 'read', 'github')
        write = self.connect(project, 'write', 'github')
        self.defaults(project, {'github-read': read, 'github-write': write})
        for project_location in (source['location'], source['location'].removesuffix('.git')):
            self.request(self.admin, 200, project + '/source', 'PUT', {**source, 'location': project_location})
            for override in (None, source, {**source, 'location': source['location'].removesuffix('.git').upper()}):
                with self.subTest(project_location=project_location, override=override):
                    flow, path = self.publish(project, self.draft_graph(override))
                    self.assertEqual({'github-read': read, 'delivery': write}, flow['connectionIds'])
                    self.assertEqual('github-read', flow['graph']['nodes'][0]['config']['repositoryConnection'])
                    self.assertEqual([], self.request(self.admin, 200, path + '/published')['deliveryConnectionRequired'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
