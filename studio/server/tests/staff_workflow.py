"""API-level coverage for saved staff agents and graph-scoped dispatch."""
import json
import unittest
from unittest.mock import patch

import control_plane
from control_plane import edge, graph, node


class StaffRunner(control_plane.Runner):
    calls = []

    def do_POST(self):
        if self.path != "/execute" or self.headers.get("Authorization") != "Bearer " + self.shared_token:
            self.send_error(401)
            return
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.calls.append(request)
        step = request["node"]["id"]
        output = {"summary": step, "text": f"{step} handoff text"} if request["node"]["type"] == "staff" else {"summary": "coder accepted"}
        self.write_json({"status": "succeeded", "output": output})


class StaffControlPlane(unittest.TestCase):
    request = control_plane.ControlPlane.request
    start = control_plane.ControlPlane.start
    stop = staticmethod(control_plane.ControlPlane.stop)
    wait_for = control_plane.ControlPlane.wait_for

    @classmethod
    def setUpClass(cls):
        with patch.object(control_plane, "Runner", StaffRunner):
            control_plane.ControlPlane.setUpClass.__func__(cls)
        cls.admin.call("/api/auth/accept", "POST", {"token": cls.invite, "password": "fixture-only-password"})

    def new_project(self):
        project = self.request(self.admin, 201, "/api/projects", "POST", {"name": "Yayın ekibi", "source": {"kind": "empty"}})
        return f"/api/projects/{project['id']}"

    def test_staff_profile_pin_and_only_direct_active_handoffs(self):
        project = self.new_project()
        model = self.request(self.admin, 201, project + "/connections", "POST", {
            "name": "Staff model", "scope": "project", "provider": "codex", "secret": "fixture-only-model-key",
        })

        def profile(name, title):
            return {"name": name, "role": "staff", "roleTitle": title, "agent": "codex",
                    "model": "fixture-model", "connectionId": model["id"],
                    "skills": [{"name": "Checklist", "content": "Retain this pinned guidance."}]}

        profiles = {}
        for key, title in (("lead", "Ürün Sahibi"), ("outside", "Muhasebeci"), ("editor", "Video editörü")):
            spec = profile(key, title)
            saved = self.request(self.admin, 201, project + "/agent-profiles", "POST", spec)
            self.assertEqual(title, saved["roleTitle"])
            profiles[key] = saved
        self.request(self.admin, 400, project + "/agent-profiles", "POST", profile("invalid", " "))

        def staff(key):
            saved = profiles[key]
            return node(key, "staff", {"profileId": saved["id"], "profileRevision": saved["revision"], "prompt": "Prepare evidence."})

        staff_only = graph([node("trigger"), staff("lead"), staff("outside"), staff("editor"),
                            node("gate", "condition", {"source": "trigger", "path": "enableGate", "operator": "truthy"})],
                           edge("trigger", "lead"), edge("trigger", "outside"), edge("lead", "editor"),
                           edge("trigger", "gate"), edge("gate", "editor", "true"))
        implementation = graph([*staff_only["nodes"], node("coder", config={"agent": "codex"})],
                               *staff_only["edges"], edge("editor", "coder"))
        draft = self.request(self.admin, 201, project + "/flows", "POST", {
            "name": "Staff into implementation", "graph": implementation, "connectionIds": {"codex": model["id"]},
        })
        flow_path = f"{project}/flows/{draft['id']}"
        self.request(self.admin, 200, flow_path + "/publish", "POST", {"revision": draft["revision"]})

        lead = profiles["lead"]
        self.request(self.admin, 200, f"{project}/agent-profiles/{lead['id']}", "PUT",
                     dict(profile("Edited name", "Edited role"), revision=lead["revision"]))
        displayed = self.request(self.admin, 200, flow_path + "/published")
        self.assertEqual({"name": "lead", "roleTitle": "Ürün Sahibi"}, displayed["graph"]["nodes"][1]["config"]["profile"])

        StaffRunner.calls.clear()
        run = self.start(project, draft, {"enableGate": False, "title": "Fixture production"})
        final = self.wait_for(project, run["id"], "succeeded")
        self.assertEqual("editor handoff text", final["steps"]["editor"]["output"]["text"])
        calls = {item["node"]["id"]: item for item in StaffRunner.calls}
        self.assertEqual({"lead", "outside", "editor", "coder"}, set(calls))
        for name in ("lead", "outside", "editor"):
            self.assertNotIn("source", calls[name])
            self.assertNotIn("githubSource", calls[name])
            self.assertNotIn("approved", calls[name])
        self.assertEqual("Ürün Sahibi", calls["lead"]["node"]["config"]["profile"]["roleTitle"])
        self.assertEqual("Retain this pinned guidance.", calls["lead"]["node"]["config"]["profile"]["skills"][0]["content"])
        self.assertEqual({"lead"}, set(calls["editor"]["previous"]))
        self.assertEqual("lead handoff text", calls["editor"]["previous"]["lead"]["output"]["text"])
        self.assertEqual({"editor"}, set(calls["coder"]["staffInputs"]))
        self.assertEqual({"trigger"}, set(calls["coder"]["previous"]))

    def test_unconfigured_or_mismatched_staff_profile_cannot_publish(self):
        project = self.new_project()

        def reject_publication(definition, status):
            draft = self.request(self.admin, 201, project + "/flows", "POST", {"name": "Invalid staff graph", "graph": definition})
            return self.request(self.admin, status, f"{project}/flows/{draft['id']}/publish", "POST", {"revision": draft["revision"]})

        bare = graph([node("trigger"), node("staff", config={"prompt": "Do the task."})], edge("trigger", "staff"))
        self.assertIn("saved profile", reject_publication(bare, 400)["error"])

        model = self.request(self.admin, 201, project + "/connections", "POST", {
            "name": "Profile model", "scope": "project", "provider": "codex", "secret": "fixture-only-model-key",
        })
        coder = self.request(self.admin, 201, project + "/agent-profiles", "POST", {
            "name": "Coder", "role": "coder", "agent": "codex", "connectionId": model["id"],
        })
        mismatch = graph([node("trigger"), node("staff", config={"prompt": "Do the task.", "profileId": coder["id"],
                                                               "profileRevision": coder["revision"]})], edge("trigger", "staff"))
        self.assertIn("match the node", reject_publication(mismatch, 400)["error"])


if __name__ == "__main__":
    unittest.main()
