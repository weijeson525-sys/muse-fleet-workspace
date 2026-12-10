#!/usr/bin/env python3
import json, os, sys, tempfile, threading, unittest, urllib.request, urllib.error

TMP = tempfile.mkdtemp(prefix="fws-test-")
os.environ["FWS_ROOT"] = TMP
os.environ["FWS_PORT"] = "18799"
os.environ["FWS_SEATS"] = "coordinator,agent-a,agent-b"
os.environ["FWS_ADMIN_SEAT"] = "coordinator"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
import server  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402

server.ensure_layout()
TOK = {s: server.issue_token(s) for s in ("coordinator", "agent-a")}
SRV = ThreadingHTTPServer(("127.0.0.1", 18799), server.Handler)
threading.Thread(target=SRV.serve_forever, daemon=True).start()
BASE = "http://127.0.0.1:18799"

def call(method, path, seat=None, payload=None, token=None):
    req = urllib.request.Request(BASE + path, method=method,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Content-Type": "application/json",
                 **({"Authorization": "Bearer " + (token or TOK[seat])} if seat or token else {})})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")

class TestWorkspace(unittest.TestCase):
    def test_health_and_auth(self):
        self.assertEqual(call("GET", "/health")[0], 200)
        self.assertEqual(call("GET", "/api/tasks")[0], 401)
        self.assertEqual(call("GET", "/api/tasks", token="fws_wrong")[0], 401)

    def test_token_hash_only_on_disk(self):
        raw = open(server.tokens_path(), encoding="utf-8").read()
        self.assertNotIn(TOK["coordinator"], raw)
        self.assertIn("hash", raw)

    def test_write_read_scope(self):
        self.assertEqual(call("POST", "/api/write", "agent-a",
            {"path": "drafts/agent-a/a.md", "content": "hello"})[0], 200)
        code, r = call("GET", "/api/read?path=drafts/agent-a/a.md", "agent-a")
        self.assertEqual((code, r["content"]), (200, "hello"))
        # agent-a cannot write shared/ or coordinator inbox, cannot read state
        self.assertEqual(call("POST", "/api/write", "agent-a",
            {"path": "shared/x.md", "content": "x"})[0], 403)
        self.assertEqual(call("POST", "/api/write", "agent-a",
            {"path": "inbox/coordinator/x.md", "content": "x"})[0], 403)
        self.assertEqual(call("GET", "/api/read?path=../state/tokens.json", "coordinator")[0], 400)

    def test_path_escape_and_symlink(self):
        for p in ["../etc/passwd", "/etc/passwd", "drafts/agent-a/../../shared/x"]:
            self.assertIn(call("POST", "/api/write", "coordinator", {"path": p, "content": "x"})[0], (400, 403))
        link = os.path.join(server.DATA, "shared", "escape")
        if not os.path.lexists(link):
            os.symlink("/etc", link)
        self.assertEqual(call("GET", "/api/read?path=shared/escape/passwd", "coordinator")[0], 403)

    def test_secret_scan(self):
        self.assertEqual(call("POST", "/api/write", "coordinator",
            {"path": "shared/k.md", "content": "api" + "_key = " + "a" * 16})[0], 403)
        self.assertEqual(call("POST", "/api/write", "coordinator",
            {"path": "shared/.env", "content": "x"})[0], 403)
        self.assertEqual(call("POST", "/api/write", "coordinator",
            {"path": "shared/ok.md", "content": "讨论 token 预算，不要轮询"})[0], 200)

    def test_task_flow_state_machine_dedupe(self):
        code, r = call("POST", "/api/task", "coordinator",
            {"to": "agent-a", "body": "验收任务", "priority": "urgent", "id": "t-test-001"})
        self.assertEqual(code, 200)
        self.assertEqual(call("POST", "/api/task", "coordinator",
            {"to": "agent-a", "body": "dup", "id": "t-test-001"})[0], 409)
        server.sentinel_once()  # auto-ack
        _, r = call("GET", "/api/tasks", "agent-a")
        t = [x for x in r["tasks"] if x["id"] == "t-test-001"][0]
        self.assertEqual(t["status"], "acked")
        self.assertEqual(call("POST", "/api/task/status", "agent-a",
            {"id": "t-test-001", "status": "done"})[0], 409)  # acked->done illegal
        self.assertEqual(call("POST", "/api/task/status", "agent-a",
            {"id": "t-test-001", "status": "doing"})[0], 200)
        self.assertEqual(call("POST", "/api/task/status", "agent-a",
            {"id": "t-test-001", "status": "done"})[0], 200)
        self.assertEqual(call("POST", "/api/task/status", "agent-a",
            {"id": "t-test-001", "status": "doing"})[0], 409)

    def test_soft_delete_and_search_board(self):
        call("POST", "/api/write", "coordinator", {"path": "shared/del-me.md", "content": "x"})
        self.assertEqual(call("POST", "/api/delete", "coordinator", {"path": "shared/del-me.md"})[0], 200)
        self.assertFalse(os.path.exists(os.path.join(server.DATA, "shared/del-me.md")))
        self.assertTrue(any("del-me" in n for n in os.listdir(os.path.join(server.DATA, "trash"))))
        code, r = call("GET", "/api/search?q=ok.md", "coordinator")
        self.assertIn("shared/ok.md", r["hits"])
        code, r = call("GET", "/api/board", "coordinator")
        self.assertIn("任务板", r["board"])

    def test_revoke(self):
        tmp_tok = server.issue_token("agent-b")
        self.assertEqual(call("GET", "/api/tasks", token=tmp_tok)[0], 200)
        server.revoke_token("agent-b")
        self.assertEqual(call("GET", "/api/tasks", token=tmp_tok)[0], 401)

    def test_concurrent_writes(self):
        errs = []
        def w(i):
            code, _ = call("POST", "/api/write", "coordinator",
                           {"path": f"shared/conc-{i}.md", "content": str(i)})
            if code != 200:
                errs.append(code)
        ts = [threading.Thread(target=w, args=(i,)) for i in range(20)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual(errs, [])

if __name__ == "__main__":
    unittest.main(verbosity=2)
