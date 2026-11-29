"""`inkback mcp` driven over real stdin/stdout pipes, plus the harness templates and `inkback service`."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import plistlib
import subprocess
import sys
import tomllib
import unittest
from pathlib import Path

from test_inkback import HOOK, LR, RISK, ROOT, LoopCase, Sent, at, fake_renderer

import inkback.loop as rl
from inkback import cli
from inkback.adapters import sign

HARN = ROOT / "examples" / "harnesses"


class MCP:
    """A live `inkback mcp` subprocess spoken to line by line."""

    def __init__(self, vault: Path, env: dict[str, str]) -> None:
        self.p = subprocess.Popen(
            [sys.executable, "-m", "inkback", "--vault", str(vault), "mcp"], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, bufsize=1,
        )
        self.next_id = 0

    def raw(self, line: str) -> dict | list:
        assert self.p.stdin and self.p.stdout
        self.p.stdin.write(line + "\n")
        self.p.stdin.flush()
        return json.loads(self.p.stdout.readline())

    def notify(self, method: str, params: dict | None = None) -> None:
        assert self.p.stdin
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method, "params": params or {}}) + "\n")
        self.p.stdin.flush()

    def call(self, method: str, params: dict | None = None) -> dict:
        self.next_id += 1
        msg = {"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params or {}}
        res = self.raw(json.dumps(msg))
        assert isinstance(res, dict) and res["id"] == self.next_id, res
        return res

    def tool(self, name: str, **args) -> dict:
        res = self.call("tools/call", {"name": name, "arguments": args})
        assert "result" in res, res
        return res["result"]

    def close(self) -> tuple[int, str]:
        assert self.p.stdin and self.p.stderr
        self.p.stdin.close()
        code = self.p.wait(timeout=20)
        err = self.p.stderr.read()
        assert self.p.stdout
        self.p.stdout.close()
        self.p.stderr.close()
        return code, err


class TestMCPServer(LoopCase):
    def setUp(self) -> None:
        super().setUp()
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "src")
        self.m = MCP(self.v.root, env)

    def tearDown(self) -> None:
        if self.m.p.poll() is None:
            self.m.close()
        super().tearDown()

    def init(self) -> dict:
        res = self.m.call("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                         "clientInfo": {"name": "test", "version": "0"}})
        self.m.notify("notifications/initialized")
        return res

    def test_handshake_and_tool_list(self) -> None:
        res = self.init()["result"]
        self.assertEqual(res["protocolVersion"], "2025-06-18")
        self.assertEqual(res["serverInfo"]["name"], "inkback")
        self.assertIn("tools", res["capabilities"])
        names = [t["name"] for t in self.m.call("tools/list")["result"]["tools"]]
        self.assertEqual(names, ["inkback_status", "inkback_pending", "inkback_queue", "inkback_render",
                                 "inkback_read_round", "inkback_reply", "inkback_approve", "inkback_inspect", "inkback_replay",
                                 "inkback_watch_once"])
        self.assertEqual(self.m.call("ping")["result"], {})
        unknown = self.m.call("initialize", {"protocolVersion": "1999-01-01"})["result"]["protocolVersion"]
        self.assertEqual(unknown, "2025-11-25")

    def test_errors_keep_the_server_alive(self) -> None:
        self.init()
        self.assertEqual(self.m.raw("{not json")["error"]["code"], -32700)
        self.assertEqual(self.m.call("no/such/method")["error"]["code"], -32601)
        self.assertEqual(self.m.call("tools/call", {"name": "inkback_nope"})["error"]["code"], -32602)
        self.assertEqual(self.m.call("tools/call", {"name": "inkback_reply", "arguments": {}})["error"]["code"], -32602)
        bad = self.m.tool("inkback_reply", note="missing.md", after_line=1, body="x")
        self.assertTrue(bad["isError"])
        self.assertIn("not found", bad["content"][0]["text"])
        batch = self.m.raw(json.dumps([{"jsonrpc": "2.0", "id": 90, "method": "ping"},
                                       {"jsonrpc": "2.0", "method": "notifications/progress"},
                                       {"jsonrpc": "2.0", "id": 91, "method": "ping"}]))
        self.assertEqual([r["id"] for r in batch], [90, 91])
        self.assertEqual(self.m.tool("inkback_status")["structuredContent"]["outbox"], 0)
        code, _ = self.m.close()
        self.assertEqual(code, 0)

    def test_round_read_reply_approve_over_the_wire(self) -> None:
        note = self.v.fixture()
        self.set_mtime(self.ink_path(note), at(-60))
        sent = Sent()
        rl.watch_once(self.v.root, now=at(0), sender=sent, renderer=fake_renderer, targets=[HOOK])
        rl.watch_once(self.v.root, now=at(20), sender=sent, renderer=fake_renderer, targets=[HOOK])
        self.init()
        pend = self.m.tool("inkback_pending")["structuredContent"]["pending"]
        self.assertEqual([r["note"] for r in pend], [note])
        rnd = self.m.tool("inkback_read_round", note=note)
        info = rnd["structuredContent"]
        self.assertEqual((info["round"], info["event"]["lines"]), (1, [9, 11, 16, 17]))
        img = [c for c in rnd["content"] if c["type"] == "image"]
        self.assertEqual(img[0]["mimeType"], "image/png")
        self.assertTrue(base64.b64decode(img[0]["data"]).startswith(b"\x89PNG"))
        lr, risk = self.ln(note, LR), self.ln(note, RISK)
        dry = self.m.tool("inkback_reply", note=note, replies=[{"after_line": lr, "body": "fine"}], dry_run=True)
        self.assertIn("+  > [!note] Agent reply (r1)", dry["structuredContent"]["diff"])
        self.assertNotIn("Agent reply", (self.v.root / note).read_text())
        res = self.m.tool("inkback_reply", note=note, replies=[{"after_line": risk, "body": "Deduping first."},
                                                               {"after_line": lr, "body": "2e-5 holds.", "kind": "proposal"}])
        sc = res["structuredContent"]
        self.assertEqual(sc["check"]["displaced"], 0)
        lines = self.lines(note)
        for r, head in zip(sc["replies"], ("> [!note] Agent reply (r1)", "> [!tip] Proposed edit (r1)")):
            self.assertEqual(lines[r["inserted_at"] - 1].strip(), head)
        self.assertEqual(self.resolved_texts(note).count(RISK), sum(1 for t in self.resolved_texts(note) if t == RISK))
        res_list = self.m.call("resources/list")["result"]["resources"]
        self.assertIn("inkback://queue", [r["uri"] for r in res_list])
        round_uri = next(r["uri"] for r in res_list if r["uri"].startswith("inkback://round/"))
        body = json.loads(self.m.call("resources/read", {"uri": round_uri})["result"]["contents"][0]["text"])
        self.assertEqual(body["note"], note)
        self.assertEqual(self.m.call("resources/read", {"uri": "inkback://nope"})["error"]["code"], -32002)
        ap = self.m.tool("inkback_approve", note=note)["structuredContent"]
        self.assertEqual(ap["note"], note)
        self.assertIn("review_status: approved", (self.v.root / note).read_text())
        code, _ = self.m.close()
        self.assertEqual(code, 0)


class TestReplyCLI(LoopCase):
    def run_cli(self, *args: str, stdin: str = "") -> tuple[int, str]:
        import io
        from contextlib import redirect_stderr, redirect_stdout

        buf = io.StringIO()
        old = sys.stdin
        sys.stdin = io.StringIO(stdin)
        try:
            with redirect_stdout(buf), redirect_stderr(buf):
                code = cli.main(["--vault", str(self.v.root), *args])
        finally:
            sys.stdin = old
        return code, buf.getvalue()

    def test_batch_body_file_stdin_and_dry_run(self) -> None:
        note = self.v.fixture()
        lr, risk = self.ln(note, LR), self.ln(note, RISK)
        before = (self.v.root / note).read_text()
        code, out = self.run_cli("reply", note, "--after-line", str(lr), "--body", "x", "--dry-run", "--wait-s", "0")
        self.assertEqual(code, 0)
        self.assertIn("+  > x", out)
        self.assertEqual((self.v.root / note).read_text(), before)
        batch = self.v.write("replies.json", json.dumps([{"after_line": risk, "body": "one"}, {"after_line": lr, "body": "two"}]))
        code, out = self.run_cli("reply", note, "--batch-json", str(batch), "--wait-s", "0", "--json")
        self.assertEqual(code, 0, out)
        res = json.loads(out)
        self.assertEqual(len(res["replies"]), 2)
        self.assertEqual(res["check"]["displaced"], 0)
        code, out = self.run_cli("reply", note, "--after-line", "1", "--stdin", "--wait-s", "0", stdin="from stdin\n")
        self.assertEqual(code, 0, out)
        self.assertIn("> from stdin", (self.v.root / note).read_text())
        code, out = self.run_cli("reply", note, "--batch-json", "-", stdin="{broken")
        self.assertEqual(code, 2)
        self.assertIn("not valid JSON", out)


class TestHarnessTemplates(unittest.TestCase):
    def mcp_entry(self, d: dict) -> tuple[object, list[str]]:
        cmd, args = d.get("command"), d.get("args", [])
        if isinstance(cmd, list):
            cmd, args = cmd[0], cmd[1:]
        return cmd, args

    def test_every_mcp_snippet_launches_inkback_mcp(self) -> None:
        found = {
            "claude-code": json.loads((HARN / "claude-code/.mcp.json").read_text())["mcpServers"]["inkback"],
            "cursor": json.loads((HARN / "cursor/mcp.json").read_text())["mcpServers"]["inkback"],
            "windsurf": json.loads((HARN / "windsurf/mcp_config.json").read_text())["mcpServers"]["inkback"],
            "zed": json.loads((HARN / "zed/settings.json").read_text())["context_servers"]["inkback"],
            "gemini": json.loads((HARN / "gemini/settings.json").read_text())["mcpServers"]["inkback"],
            "opencode": json.loads((HARN / "opencode/opencode.json").read_text())["mcp"]["inkback"],
            "codex": tomllib.loads((HARN / "codex/config.toml").read_text())["mcp_servers"]["inkback"],
        }
        for name, entry in found.items():
            self.assertEqual(self.mcp_entry(entry), ("inkback", ["mcp"]), name)

    def test_hook_scripts_parse_and_are_executable(self) -> None:
        scripts = sorted(HARN.glob("*/hook.sh")) + sorted((ROOT / "examples/hooks").glob("*.sh"))
        self.assertGreaterEqual(len(scripts), 8)
        for s in scripts:
            self.assertTrue(os.access(s, os.X_OK), s)
            self.assertTrue(s.read_text().startswith("#!/bin/sh"), s)
            self.assertEqual(subprocess.run(["sh", "-n", str(s)], capture_output=True).returncode, 0, s)

    def test_webhook_receiver_checks_the_signature_inkback_sends(self) -> None:
        spec = importlib.util.spec_from_file_location("receiver", HARN / "webhook/receiver.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        body = b'{"event":"ink"}'
        self.assertTrue(mod.verify("k", body, sign("k", body)))
        self.assertFalse(mod.verify("k", body, sign("other", body)))
        self.assertFalse(mod.verify("k", body, None))
        self.assertIn("lines 9, 11", mod.summary({"event": "ink", "note": "a.md", "round": 1, "new_strokes": 3, "lines": [9, 11]}))
        cfg = tomllib.loads((HARN / "webhook/inkback.toml").read_text())
        self.assertEqual(cfg["hooks"][0]["secret_env"], "INKBACK_WEBHOOK_SECRET")


class TestService(LoopCase):
    def test_systemd_and_launchd(self) -> None:
        import io
        from contextlib import redirect_stdout

        for kind in ("systemd", "launchd"):
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(cli.main(["--vault", str(self.v.root), "service", "--kind", kind, "--on-ink", "echo hi"]), 0)
            text = buf.getvalue()
            if kind == "launchd":
                args = plistlib.loads(text.encode())["ProgramArguments"]
            else:
                line = next(t for t in text.splitlines() if t.startswith("ExecStart="))
                import shlex

                args = shlex.split(line[len("ExecStart="):])
            self.assertEqual(args[1:3], ["-m", "inkback"])
            self.assertEqual(args[-3:], ["watch", "--on-ink", "echo hi"])
            self.assertIn(str(self.v.root), args)


if __name__ == "__main__":
    unittest.main()
