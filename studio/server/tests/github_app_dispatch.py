#!/usr/bin/env python3
"""Verify that GitHub App installation tokens stay on the checkout path."""
import json
import pathlib
import unittest
import urllib.error
import urllib.request
import uuid
from unittest.mock import patch

import control_plane as studio
import github_app as fixture


class GitHubAppDispatch(fixture.GitHubAppFixture):
    def connected_project(self):
        project, source = self.project_for()
        self.register(project, source)
        setup = self.request(self.admin, 200, project + '/github-source/app')
        self.install(setup['installUrl'], token_length=550)
        choice = self.finish(project, source)
        return project, source, choice['connectionId']

    def checkout_flow(self, project):
        definition = studio.graph(
            [studio.node('trigger'), studio.node('test', config={'recipe': 'weatherforecast'})],
            studio.edge('trigger', 'test'),
        )
        return self.publish(project, definition)[0]

    def runner_request(self, run):
        return next(call for call in studio.Runner.calls if call['runId'] == run['id'])

    def run_flow(self, project, flow, client=None):
        return studio.ControlPlane.start(self, project, flow, client=client)

    def test_checkout_tokens_are_renewed_and_pinned_to_actor_project_and_repository(self):
        project, source, connection_id = self.connected_project()
        self.request(self.admin, 200, project + '/members', 'POST', {'username': 'member', 'role': 'member'})
        flow = self.checkout_flow(project)
        endpoint = project + '/runs'
        first = self.run_flow(project, flow)
        history = self.wait_for(project, first['id'], 'succeeded')
        first_request = self.runner_request(first)
        first_grant = first_request['githubSource']['connection']
        token = first_grant['secret']
        self.assertGreater(len(token), 512)
        self.assertEqual({'id': connection_id, 'name': 'github-source', 'provider': 'github', 'scope': 'personal',
                          'endpoint': None, 'authMode': 'key', 'secret': token}, first_grant)
        self.assertEqual([], first_request['connections'])
        self.assertEqual({}, history['connectionIds'])
        self.assertNotIn(token, json.dumps(history))

        restarted = self.request(self.admin, 201, f"{endpoint}/{first['id']}/restart", 'POST',
                                 {'requestId': str(uuid.uuid4())})
        history = self.wait_for(project, restarted['id'], 'succeeded')
        restarted_grant = self.runner_request(restarted)['githubSource']['connection']
        self.assertEqual(connection_id, restarted_grant['id'])
        self.assertNotEqual(token, restarted_grant['secret'])
        self.assertNotIn(restarted_grant['secret'], json.dumps(history))

        member_run = self.run_flow(project, flow, client=self.member)
        self.wait_for(project, member_run['id'], 'succeeded', client=self.member)
        self.assertIsNone(self.runner_request(member_run)['githubSource'])
        for caller, selected_project, selected_source in (
            (self.member, project, source),
            (self.admin, *self.project_for()),
        ):
            before = len(fixture.FixtureGitHub.calls)
            self.request(caller, 400, selected_project + '/github-source/check', 'POST',
                         {'source': selected_source, 'connectionId': connection_id})
            self.assertEqual(before, len(fixture.FixtureGitHub.calls))

        other = self.request(self.admin, 200, project + '/source', 'PUT',
                             {**source, 'location': 'https://github.com/org/other.git'})['source']
        self.request(self.admin, 400, project + '/github-source/check', 'POST',
                     {'source': other, 'connectionId': connection_id})
        other_run = self.run_flow(project, flow)
        self.wait_for(project, other_run['id'], 'succeeded')
        self.assertIsNone(self.runner_request(other_run)['githubSource'])

    def test_checkout_connection_is_unavailable_for_general_bindings_and_planner_aliases(self):
        project, _, connection_id = self.connected_project()
        nodes = ('trigger', 'coder', 'test', 'reviewer', 'deliver')
        delivery = studio.graph([studio.node(node) for node in nodes[:-1]] + [studio.node('deliver', config={'mode': 'draft-pr'})],
                                *(studio.edge(before, after) for before, after in zip(nodes, nodes[1:])))
        self.request(self.admin, 400, project + '/flows', 'POST',
                     {'name': 'Delivery', 'graph': delivery, 'connectionIds': {'delivery': connection_id}})
        flow, _ = self.publish(project, delivery)
        self.request(self.admin, 400, project + '/runs', 'POST',
                     {'flowId': flow['id'], 'connectionIds': {'delivery': connection_id}})

        model = self.request(self.admin, 201, project + '/connections', 'POST',
                             {'name': 'Model grant', 'provider': 'copilot', 'scope': 'personal', 'secret': 'fixture-model'})
        path = project + '/flows/generate'
        body = {'brief': 'Review the checkout.', 'connectionId': model['id']}
        before = len(studio.Runner.plan_calls)
        self.request(self.admin, 400, path, 'POST', {**body, 'sourceConnectionId': connection_id})
        self.request(self.admin, 400, path, 'POST', {**body, 'connectionId': connection_id})
        self.assertEqual(before, len(studio.Runner.plan_calls))

        plan = {'name': 'Git App flow', 'steps': [{'type': 'reviewer', 'label': 'Review'}]}
        with patch.object(studio.Runner, 'plan_response', lambda _: (200, plan)):
            draft = self.request(self.admin, 201, path, 'POST', body)
        self.assertEqual({'planner-agent': model['id']}, draft['connectionIds'])
        self.assertNotIn('sourceConnection', draft['graph']['nodes'][1]['config'])
        self.assertEqual(model['id'], studio.Runner.plan_calls[-1]['connection']['id'])
        self.request(self.admin, 200, f"{project}/flows/{draft['id']}/publish", 'POST', {'revision': draft['revision']})
        run = self.run_flow(project, draft)
        self.wait_for(project, run['id'], 'succeeded')
        request = self.runner_request(run)
        self.assertEqual({model['id']}, {grant['id'] for grant in request['connections']})
        self.assertEqual(connection_id, request['githubSource']['connection']['id'])

    def test_revoked_provider_connection_fails_checkout_without_dispatch(self):
        project, _, _ = self.connected_project()
        flow = self.checkout_flow(project)
        with patch.dict(fixture.FixtureGitHub.installations, clear=True):
            run = self.run_flow(project, flow)
            failed = self.wait_for(project, run['id'], 'failed')
        output = failed['steps']['test']['output']
        self.assertEqual('git_access_denied', output['errorCode'])
        self.assertEqual('revoked', output['repoAccess'])
        self.assertIn('kurulumu tamamlayın', output['summary'])
        self.assertFalse(any(call['runId'] == run['id'] for call in studio.Runner.calls))

    def test_existing_checkout_can_continue_after_revocation_without_minting_again(self):
        project, _, connection_id = self.connected_project()
        nodes = [studio.node('trigger'), studio.node('first', 'test'), studio.node('pause', 'approval'), studio.node('last', 'test')]
        flow, _ = self.publish(project, studio.graph(nodes, studio.edge('trigger', 'first'), studio.edge('first', 'pause'),
                                                    studio.edge('pause', 'last')))
        run = self.run_flow(project, flow)
        self.wait_for(project, run['id'], 'waiting_approval')
        first = self.runner_request(run)
        self.assertEqual(connection_id, first['githubSource']['connection']['id'])

        before = len(fixture.FixtureGitHub.calls)
        with patch.dict(fixture.FixtureGitHub.installations, clear=True):
            self.request(self.admin, 200, f"{project}/runs/{run['id']}/approve", 'POST', {'nodeId': 'pause', 'approved': True})
            self.wait_for(project, run['id'], 'succeeded')
        self.assertEqual(before, len(fixture.FixtureGitHub.calls))
        later = next(call for call in studio.Runner.calls if call['runId'] == run['id'] and call['node']['id'] == 'last')
        self.assertEqual({'connection': None}, later['githubSource'])

    def test_callback_query_credentials_are_filtered_from_studio_logs(self):
        project, _ = self.project_for()
        project_id = project.rsplit('/', 1)[1]
        code = f'fixture-code-{uuid.uuid4()}'
        state = f'fixture-state-{uuid.uuid4()}'
        for route in ('return', 'installed'):
            url = f'{self.url}/github-app/{route}/{project_id}?code={code}&state={state}'
            try:
                response = urllib.request.urlopen(url, timeout=5)
            except urllib.error.HTTPError as error:
                response = error
            with response:
                self.assertIn(response.status, (200, 404))
                self.assertEqual('no-store', response.headers.get('Cache-Control'))
                self.assertEqual('no-referrer', response.headers.get('Referrer-Policy'))
        self.request(self.admin, 200, project)
        log = pathlib.Path(self.env['STUDIO_LOCAL_SOURCE_ROOT'], 'studio.log').read_text()
        self.assertNotIn(code, log)
        self.assertNotIn(state, log)


if __name__ == '__main__':
    unittest.main(verbosity=2)
