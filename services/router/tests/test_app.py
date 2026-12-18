"""
API-level tests for the quota router (services/router/src/app.py).

The Gemini browser bridge is replaced by an in-process fake httpx client, and the
workspace is redirected to a temporary directory, so no containers are required.
"""
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

# Redirect workspace writes BEFORE importing the app modules (they read it at import time).
_TMP_WORKSPACE = tempfile.mkdtemp(prefix="zg-router-test-")
os.environ["WORKSPACE_ROOT"] = _TMP_WORKSPACE

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app as router_app  # noqa: E402

GEMINI_REPLY = """Here you go.

File: src/hello.py
```python
def greet(name):
    return f"Hello {name}"
```
"""


class _FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self):
        return self._payload


class _FakeAsyncClient:
    """Minimal stand-in for httpx.AsyncClient that records bridge calls."""

    calls = []
    reply = GEMINI_REPLY
    raise_exc = None

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, timeout=None):
        return _FakeResponse(200, {"status": "ok"})

    async def post(self, url, json=None, timeout=None):
        if _FakeAsyncClient.raise_exc:
            raise _FakeAsyncClient.raise_exc
        _FakeAsyncClient.calls.append({"url": url, "json": json})
        return _FakeResponse(200, {"raw_output": _FakeAsyncClient.reply, "status": "success"})


class TestRouterApi(unittest.TestCase):
    def setUp(self):
        _FakeAsyncClient.calls = []
        _FakeAsyncClient.reply = GEMINI_REPLY
        _FakeAsyncClient.raise_exc = None
        self.patcher = patch.object(router_app.httpx, "AsyncClient", _FakeAsyncClient)
        self.patcher.start()
        self.client = TestClient(router_app.app)

    def tearDown(self):
        self.patcher.stop()

    def test_healthz(self):
        res = self.client.get("/healthz")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertTrue(body["browser_bridge_connected"])
        self.assertIn("local_ai_enabled", body)

    def test_models_endpoint(self):
        ids = [m["id"] for m in self.client.get("/v1/models").json()["data"]]
        self.assertIn("zerogravity", ids)
        self.assertIn("0g", ids)

    def test_openwebui_meta_task_is_intercepted(self):
        payload = {"model": "zerogravity", "messages": [{"role": "user", "content": "### Task:\nGenerate a concise, 3-5 word title"}]}
        res = self.client.post("/v1/chat/completions", json=payload)
        self.assertEqual(res.status_code, 200)
        self.assertIn("title", res.json()["choices"][0]["message"]["content"])
        self.assertEqual(_FakeAsyncClient.calls, [], "meta tasks must not reach Gemini")

    def test_chat_completion_writes_files_and_flags_new_chat(self):
        payload = {"model": "zerogravity", "messages": [{"role": "user", "content": "Create src/hello.py"}]}
        res = self.client.post("/v1/chat/completions", json=payload)
        self.assertEqual(res.status_code, 200)
        content = res.json()["choices"][0]["message"]["content"]
        self.assertIn("ZeroGravity Workspace Files Created", content)

        written = os.path.join(_TMP_WORKSPACE, "src", "hello.py")
        self.assertTrue(os.path.isfile(written))
        with open(written, encoding="utf-8") as fh:
            self.assertIn("def greet", fh.read())

        self.assertEqual(len(_FakeAsyncClient.calls), 1)
        self.assertTrue(_FakeAsyncClient.calls[0]["json"]["new_chat"])
        self.assertTrue(os.path.isdir(os.path.join(_TMP_WORKSPACE, ".gemini-history")))

    def test_follow_up_turn_continues_same_chat(self):
        stale_file = os.path.join(_TMP_WORKSPACE, "turn1_file.txt")
        with open(stale_file, "w", encoding="utf-8") as fh:
            fh.write("keep me on turn 2")
        payload = {
            "model": "zerogravity",
            "messages": [
                {"role": "user", "content": "first"},
                {"role": "assistant", "content": "answer"},
                {"role": "user", "content": "Create src/hello.py"},
            ],
        }
        self.client.post("/v1/chat/completions", json=payload)
        self.assertFalse(_FakeAsyncClient.calls[0]["json"]["new_chat"])
        self.assertTrue(os.path.isfile(stale_file), "follow-up turns must preserve existing workspace files")

    def test_auto_project_subfolder_when_workspace_is_root(self):
        _FakeAsyncClient.reply = (
            "Project: ts-priority-queue\n\n"
            "File: src/hello.py\n"
            "```python\ndef greet(name):\n    return f'Hello {name}'\n```\n"
        )
        with patch.dict(os.environ, {"HOST_WORKSPACE_PATH": "./workspace"}):
            res1 = self.client.post(
                "/v1/chat/completions",
                json={"model": "zerogravity", "messages": [{"role": "user", "content": "Create src/hello.py"}]},
            )
            self.assertEqual(res1.status_code, 200)
            turn1_reply = res1.json()["choices"][0]["message"]["content"]
            self.assertIn("ZeroGravity Project Folder:", turn1_reply)
            self.assertTrue(os.path.isfile(os.path.join(_TMP_WORKSPACE, "ts-priority-queue", "src", "hello.py")))

            # Turn 2 in same conversation should automatically write into the same project folder
            _FakeAsyncClient.reply = (
                "File: src/extra.py\n"
                "```python\nX = 42\n```\n"
            )
            res2 = self.client.post(
                "/v1/chat/completions",
                json={
                    "model": "zerogravity",
                    "messages": [
                        {"role": "user", "content": "Create src/hello.py"},
                        {"role": "assistant", "content": turn1_reply},
                        {"role": "user", "content": "Now add src/extra.py"},
                    ],
                },
            )
            self.assertEqual(res2.status_code, 200)
            self.assertTrue(os.path.isfile(os.path.join(_TMP_WORKSPACE, "ts-priority-queue", "src", "extra.py")))

    def test_bridge_unreachable_returns_503(self):
        _FakeAsyncClient.raise_exc = httpx.ConnectError("refused")
        res = self.client.post("/generate", json={"prompt": "Create src/hello.py"})
        self.assertEqual(res.status_code, 503)

    def test_bridge_timeout_returns_504(self):
        _FakeAsyncClient.raise_exc = httpx.ReadTimeout("slow")
        res = self.client.post("/generate", json={"prompt": "Create src/hello.py"})
        self.assertEqual(res.status_code, 504)

    def test_path_traversal_is_rejected(self):
        _FakeAsyncClient.reply = "File: ../../etc/evil.py\n```python\nprint('x')\n```\n"
        res = self.client.post("/generate", json={"prompt": "do it"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["status"], "validation_failed")
        self.assertFalse(os.path.exists(os.path.join(_TMP_WORKSPACE, "..", "..", "etc", "evil.py")))

    def test_empty_messages_rejected(self):
        res = self.client.post("/v1/chat/completions", json={"model": "zerogravity", "messages": []})
        self.assertEqual(res.status_code, 400)

    def test_root_relative_turn_does_not_nest_under_prior_project_folder(self):
        for host_ws in ("./workspace", ""):
            _FakeAsyncClient.calls = []
            _FakeAsyncClient.reply = (
                "Project: caas\n\n"
                "File: config.yml\n"
                "```yaml\nservice: caas\n```\n"
            )
            with patch.dict(os.environ, {"HOST_WORKSPACE_PATH": host_ws}):
                res1 = self.client.post(
                    "/v1/chat/completions",
                    json={"model": "zerogravity", "messages": [{"role": "user", "content": "Create caas/config.yml"}]},
                )
                self.assertEqual(res1.status_code, 200)
                turn1_reply = res1.json()["choices"][0]["message"]["content"]

                _FakeAsyncClient.reply = (
                    "File: mft/config.yml\n"
                    "```yaml\nflows:\n- id: RF001\n```\n"
                )
                res2 = self.client.post(
                    "/v1/chat/completions",
                    json={
                        "model": "zerogravity",
                        "messages": [
                            {"role": "user", "content": "Create caas/config.yml"},
                            {"role": "assistant", "content": turn1_reply},
                            {"role": "user", "content": "Now create mft/config.yml"},
                        ],
                    },
                )
                self.assertEqual(res2.status_code, 200)
                mft_path = os.path.join(_TMP_WORKSPACE, "mft", "config.yml")
                self.assertTrue(os.path.isfile(mft_path))
                self.assertFalse(os.path.exists(os.path.join(_TMP_WORKSPACE, "caas", "mft", "config.yml")))
                with open(mft_path, encoding="utf-8") as fh:
                    self.assertIn("  - id: RF001", fh.read())

    def test_existing_workspace_files_injected_into_prompt(self):
        mft_dir = os.path.join(_TMP_WORKSPACE, "mft")
        os.makedirs(mft_dir, exist_ok=True)
        real_cfg = os.path.join(mft_dir, "inject_test.yml")
        with open(real_cfg, "w", encoding="utf-8") as fh:
            fh.write("existing_key: from_disk\n")

        _FakeAsyncClient.reply = "File: mft/inject_test.yml\n```yaml\nexisting_key: updated\n```\n"
        res = self.client.post(
            "/generate",
            json={
                "prompt": "Update mft/inject_test.yml (ignore mft/missing.yml and ../../etc/passwd)",
            },
        )
        self.assertEqual(res.status_code, 200)
        sent_prompt = _FakeAsyncClient.calls[0]["json"]["prompt"]
        self.assertIn("--- BEGIN EXISTING FILE: mft/inject_test.yml ---", sent_prompt)
        self.assertIn("existing_key: from_disk", sent_prompt)
        self.assertNotIn("mft/missing.yml ---", sent_prompt)
        self.assertNotIn("/etc/passwd ---", sent_prompt)

    def test_workspace_tree_injected_compactly_and_bounded(self):
        tree_ws = tempfile.mkdtemp(prefix="zg-tree-test-")
        for rel, body in [
            ("caas/config.yml", "service: caas\n"),
            ("mft/config.yml", "service: mft\n"),
            (".gitkeep", ""),
            (".gemini-history/ignore.md", "ignored\n"),
        ]:
            target = os.path.join(tree_ws, rel)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "w", encoding="utf-8") as fh:
                fh.write(body)
        many_dir = os.path.join(tree_ws, "zzz_many")
        os.makedirs(many_dir, exist_ok=True)
        for idx in range(30):
            with open(os.path.join(many_dir, f"file_{idx:02d}.py"), "w", encoding="utf-8") as fh:
                fh.write("x = 1\n")

        tree = router_app.collect_workspace_tree(
            "Update mft config",
            workspace_root=tree_ws,
            max_files=8,
            max_chars=300,
        )
        self.assertLessEqual(len(tree), 300)
        self.assertIn("mft/: config.yml", tree)
        self.assertIn("more files)", tree)
        self.assertNotIn(".gitkeep", tree)
        self.assertNotIn("ignore.md", tree)

        # Prioritizes mentioned directory (`mft/`) before unmentioned dirs
        self.assertLess(tree.index("mft/:"), tree.index("caas/:") if "caas/:" in tree else len(tree))

        # Full /generate call injects the live tree
        _FakeAsyncClient.reply = "File: mft/inject_test.yml\n```yaml\nexisting_key: ok\n```\n"
        res = self.client.post("/generate", json={"prompt": "Check mft/inject_test.yml"})
        self.assertEqual(res.status_code, 200)
        sent_prompt = _FakeAsyncClient.calls[0]["json"]["prompt"]
        self.assertIn("Current Workspace Tree (live on disk", sent_prompt)
        self.assertIn("mft/:", sent_prompt)

    def test_moved_file_fallback_resolves_new_location(self):
        new_dir = os.path.join(_TMP_WORKSPACE, "new_dir")
        os.makedirs(new_dir, exist_ok=True)
        with open(os.path.join(new_dir, "unique_moved.py"), "w", encoding="utf-8") as fh:
            fh.write("def moved_fn():\n    return 'on_disk'\n")

        for sub in ("dir_a", "dir_b"):
            d = os.path.join(_TMP_WORKSPACE, sub)
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "dup.yml"), "w", encoding="utf-8") as fh:
                fh.write(f"from: {sub}\n")

        _FakeAsyncClient.reply = "File: new_dir/unique_moved.py\n```python\ndef moved_fn():\n    return 'updated'\n```\n"
        res = self.client.post(
            "/generate",
            json={"prompt": "Update old_dir/unique_moved.py and check old_dir/dup.yml"},
        )
        self.assertEqual(res.status_code, 200)
        sent_prompt = _FakeAsyncClient.calls[0]["json"]["prompt"]
        self.assertIn(
            "--- BEGIN EXISTING FILE: new_dir/unique_moved.py (moved from old_dir/unique_moved.py) ---",
            sent_prompt,
        )
        self.assertIn("def moved_fn():", sent_prompt)
        self.assertNotIn("dup.yml ---", sent_prompt)
        self.assertIn("dir_a/: dup.yml", sent_prompt)
        self.assertIn("dir_b/: dup.yml", sent_prompt)

    def test_class_stem_references_inject_unique_source_files(self):
        java_svc_dir = os.path.join(_TMP_WORKSPACE, "src", "main", "java", "com", "boulanger", "reach5export", "service")
        os.makedirs(java_svc_dir, exist_ok=True)
        with open(os.path.join(java_svc_dir, "Reach5ExportService.java"), "w", encoding="utf-8") as fh:
            fh.write("public class Reach5ExportService { /* BDFService.sendMultipartFile */ }\n")
        with open(os.path.join(java_svc_dir, "ExportReport.java"), "w", encoding="utf-8") as fh:
            fh.write("public record ExportReport(String streamName, String jobId) {}\n")

        # Ambiguous stem across two folders must not be injected implicitly
        for sub in ("pkg_one", "pkg_two"):
            d = os.path.join(_TMP_WORKSPACE, sub)
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "SharedHelper.java"), "w", encoding="utf-8") as fh:
                fh.write(f"// {sub}\n")

        _FakeAsyncClient.reply = "File: src/main/java/com/boulanger/reach5export/service/ExportReport.java\n```java\npublic record ExportReport(String jobId) {}\n```\n"
        res = self.client.post(
            "/generate",
            json={"prompt": "Dans `Reach5ExportService` et `ExportReport`, retire streamName (java, Helper, SharedHelper)."},
        )
        self.assertEqual(res.status_code, 200)
        sent_prompt = _FakeAsyncClient.calls[0]["json"]["prompt"]
        self.assertIn(
            "--- BEGIN EXISTING FILE: src/main/java/com/boulanger/reach5export/service/Reach5ExportService.java ---",
            sent_prompt,
        )
        self.assertIn(
            "--- BEGIN EXISTING FILE: src/main/java/com/boulanger/reach5export/service/ExportReport.java ---",
            sent_prompt,
        )
        self.assertNotIn("SharedHelper.java ---", sent_prompt)


if __name__ == "__main__":
    unittest.main()

