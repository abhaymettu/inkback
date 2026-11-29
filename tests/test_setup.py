"""`inkback init` (starter config, harness registration) and `inkback doctor`."""

from __future__ import annotations

import contextlib
import io
import json
import tomllib
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from test_inkback import VaultCase

import inkback.core as pr
import inkback.loop as rl
from inkback import cli, doctor, scaffold
from inkback import config as cf

ARGV = ["inkback", "mcp"]


class TestInit(VaultCase):
    def test_config_text_parses_to_the_given_settings(self) -> None:
        res = scaffold.init(self.v.root, self.v.root, "markdown-sidecar", hooks=["echo hi"],
                            webhooks=["https://example.com/ink"], render_format="svg")
        self.assertTrue(res["config_written"])
        text = Path(res["config"]).read_text()
        self.assertIn('vault = "."', text)
        c = cf.load(vault=self.v.root, start=self.v.root, env={}, user=False)
        self.assertEqual(c.warnings, ())
        self.assertEqual((c.vault, c.editor, c.render_format), (self.v.root, "markdown-sidecar", "svg"))
        self.assertEqual([(h.type, h.command or h.url) for h in c.hooks],
                         [("shell", "echo hi"), ("webhook", "https://example.com/ink")])

    def test_bare_template_parses_with_defaults(self) -> None:
        data = tomllib.loads(scaffold.config_text("/notes"))
        c = cf.parse(data, "t", Path("/"))
        self.assertEqual((c.warnings, c.hooks, c.routes, c.render_format), ((), (), (), "auto"))
        self.assertEqual(c.vault, Path("/notes"))

    def test_existing_config_kept_unless_forced(self) -> None:
        p = self.v.write("inkback.toml", "editor = \"pencil-layer\"\n")
        res = scaffold.init(self.v.root, self.v.root)
        self.assertEqual((res["config_written"], res["config_kept"]), (False, True))
        self.assertEqual(p.read_text(), "editor = \"pencil-layer\"\n")
        res = scaffold.init(self.v.root, self.v.root, force=True)
        self.assertTrue(res["config_written"])
        self.assertIn("[render]", p.read_text())

    def test_vault_elsewhere_is_absolute(self) -> None:
        proj = self.v.tmp / "proj"
        res = scaffold.init(proj, self.v.root)
        self.assertIn(f"vault = {json.dumps(str(self.v.root))}", Path(res["config"]).read_text())

    def test_project_harness_files_merge_and_keep_other_keys(self) -> None:
        mcp = self.v.write(".mcp.json", json.dumps({"mcpServers": {"other": {"command": "x"}}, "keep": 1}))
        r = scaffold.register("claude-code", self.v.root, self.v.root, ARGV)
        self.assertEqual((r["written"], r["replaced"]), (True, False))
        d = json.loads(mcp.read_text())
        self.assertEqual(d["keep"], 1)
        self.assertEqual(d["mcpServers"]["other"], {"command": "x"})
        self.assertEqual(d["mcpServers"]["inkback"], {"type": "stdio", "command": "inkback", "args": ["mcp"],
                                                      "env": {"INKBACK_VAULT": str(self.v.root)}})
        self.assertTrue(scaffold.register("claude-code", self.v.root, self.v.root, ARGV)["replaced"])
        for name, key in (("cursor", "mcpServers"), ("vscode", "servers"), ("gemini", "mcpServers"), ("opencode", "mcp")):
            r = scaffold.register(name, self.v.root, self.v.root, ARGV)
            entry = json.loads(Path(r["path"]).read_text())[key]["inkback"]
            env = entry.get("env") or entry.get("environment")
            self.assertEqual(env, {"INKBACK_VAULT": str(self.v.root)}, name)
        oc = json.loads((self.v.root / "opencode.json").read_text())["mcp"]["inkback"]
        self.assertEqual((oc["type"], oc["command"]), ("local", ["inkback", "mcp"]))

    def test_invalid_json_left_alone(self) -> None:
        p = self.v.write(".cursor/mcp.json", "{not json")
        with self.assertRaisesRegex(pr.ReviewError, "not valid JSON"):
            scaffold.register("cursor", self.v.root, self.v.root, ARGV)
        self.assertEqual(p.read_text(), "{not json")

    def test_user_level_harnesses_print_only(self) -> None:
        for name in ("codex", "windsurf", "zed"):
            r = scaffold.register(name, self.v.root, self.v.root, ARGV)
            self.assertFalse(r["written"])
            self.assertTrue(r["path"].startswith("~"))
        codex = tomllib.loads(scaffold.snippet("codex", self.v.root, ARGV))["mcp_servers"]["inkback"]
        self.assertEqual((codex["command"], codex["args"], codex["env"]),
                         ("inkback", ["mcp"], {"INKBACK_VAULT": str(self.v.root)}))
        zed = json.loads(scaffold.snippet("zed", self.v.root, ARGV))
        self.assertIn("inkback", zed["context_servers"])
        with self.assertRaisesRegex(pr.ReviewError, "unknown harness"):
            scaffold.init(self.v.root, self.v.root, harnesses=["emacs"])

    def test_mcp_argv_falls_back_to_the_module(self) -> None:
        with mock.patch.object(scaffold.shutil, "which", return_value=None):
            argv = scaffold.mcp_argv()
        self.assertEqual(argv[1:], ["-m", "inkback", "mcp"])

    def test_cli_init(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out), contextlib.chdir(self.v.root):
            rc = cli.main(["--vault", str(self.v.root), "init", "--harness", "claude-code", "--harness", "codex",
                           "--on-ink", "echo hi", "--json"])
        self.assertEqual(rc, 0)
        res = json.loads(out.getvalue())
        self.assertEqual([h["written"] for h in res["harnesses"]], [True, False])
        self.assertTrue((self.v.root / ".mcp.json").is_file())
        self.assertIn('command = "echo hi"', (self.v.root / "inkback.toml").read_text())

    def test_init_from_a_project_folder_points_later_commands_at_the_vault(self) -> None:
        proj = self.v.root.parent / (self.v.root.name + "-project")
        proj.mkdir()
        self.v.write("specs/run-04.md", "# run 04\n")
        with redirect_stdout(io.StringIO()), contextlib.chdir(proj):
            self.assertEqual(cli.main(["--vault", str(self.v.root), "init", "--harness", "claude-code"]), 0)
            self.assertTrue((proj / "inkback.toml").is_file())
            self.assertTrue((proj / ".mcp.json").is_file())
            self.assertFalse((self.v.root / "inkback.toml").exists())
            self.assertEqual(cf.load(start=proj, env={}, user=False).vault, self.v.root)
            self.assertEqual(cli.main(["queue", "specs/run-04.md", "--owner", "claude-code"]), 0)


class TestDoctor(VaultCase):
    def ctx(self, toml: str = "") -> rl.Context:
        self.v.write("inkback.toml", '[render]\nlayout = "estimate"\nformat = "svg"\n' + toml)
        return rl.Context(self.v.root, cf.load(vault=self.v.root, start=self.v.root, env={}, user=False))

    def by(self, checks: list[doctor.Check]) -> dict[str, doctor.Check]:
        return {c.name: c for c in checks}

    def test_healthy_vault_without_hooks_warns_only(self) -> None:
        self.v.fixture()
        checks = doctor.run(self.ctx(), env={})
        self.assertFalse(doctor.failed(checks), [c.as_dict() for c in checks])
        b = self.by(checks)
        self.assertEqual(b["render"].status, "ok")
        self.assertIn("estimate layout, svg pages", b["render"].detail)
        self.assertEqual(b["editor"].detail, "pencil-layer: 1 ink file(s)")
        self.assertEqual(b["hooks"].status, "warn")

    def test_hook_problems_fail(self) -> None:
        ctx = self.ctx('[[hooks]]\ntype = "webhook"\nurl = "https://example.com"\nsecret_env = "NOPE_SECRET"\n'
                       '[[hooks]]\ntype = "python"\nentry = "no_such_module_xyz:fn"\n'
                       '[[hooks]]\ntype = "shell"\ncommand = "definitely-not-a-binary-xyz --flag"\n')
        checks = doctor.run(ctx, render=False, env={})
        self.assertTrue(doctor.failed(checks))
        st = [(c.name, c.status) for c in checks if c.name.startswith("hook[")]
        self.assertEqual(st, [("hook[0] (webhook)", "fail"), ("hook[1] (python)", "fail"), ("hook[2] (shell)", "warn")])
        ok = doctor.run(ctx, render=False, env={"NOPE_SECRET": "s"})
        self.assertEqual(self.by(ok)["hook[0] (webhook)"].status, "ok")

    def test_missing_vault_and_malformed_sidecar(self) -> None:
        ctx = rl.Context(self.v.tmp / "nowhere", cf.Config(vault=self.v.tmp / "nowhere"))
        checks = doctor.run(ctx, render=False, env={})
        self.assertEqual(checks[-1].name, "vault")
        self.assertTrue(doctor.failed(checks))
        self.v.write("n.md", "x\n")
        self.v.write(f"{pr.DEFAULT_INK_FOLDER}/n.md.json", "{oops")
        b = self.by(doctor.run(self.ctx(), render=False, env={}))
        self.assertEqual(b["sidecars"].status, "warn")
        self.assertIn("malformed: n.md", b["sidecars"].detail)

    def test_no_chromium_still_renders(self) -> None:
        self.v.write("inkback.toml", "")
        ctx = rl.Context(self.v.root, cf.load(vault=self.v.root, start=self.v.root, env={}, user=False))
        with mock.patch.object(pr, "find_chrome", return_value=None):
            b = self.by(doctor.run(ctx, env={}))
        self.assertEqual((b["chromium"].status, b["render"].status), ("warn", "ok"))
        self.assertIn("estimate layout, svg", b["render"].detail)

    def test_cli_doctor_exit_codes(self) -> None:
        self.v.fixture()
        self.ctx()
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(["--vault", str(self.v.root), "doctor", "--json"])
        res = json.loads(out.getvalue())
        self.assertEqual((rc, res["ok"]), (0, True))
        self.v.write("inkback.toml", '[[hooks]]\ntype = "python"\nentry = "no_such_module_xyz:fn"\n')
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["--vault", str(self.v.root), "doctor", "--no-render"]), 1)


class TestPortability(VaultCase):
    def fake_exe(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
        path.chmod(0o755)
        return path

    def test_chrome_found_in_windows_playwright_cache_and_program_files(self) -> None:
        local = self.v.tmp / "AppData" / "Local"
        shell = self.fake_exe(local / "ms-playwright/chromium_headless_shell-1200/chrome-win/chrome-headless-shell.exe")
        env = {"LOCALAPPDATA": str(local)}
        with mock.patch.dict(pr.os.environ, env, clear=True), mock.patch.object(pr, "HOME", self.v.tmp / "home"), \
                mock.patch.object(pr.shutil, "which", return_value=None), mock.patch.object(pr, "MAC_APPS", ()):
            self.assertEqual(pr.find_chrome(), str(shell))
            shell.unlink()
            edge = self.fake_exe(self.v.tmp / "PF" / "Microsoft/Edge/Application/msedge.exe")
            pr.os.environ["PROGRAMFILES"] = str(self.v.tmp / "PF")
            self.assertEqual(pr.find_chrome(), str(edge))
            self.assertIn("--headless=new", pr._chrome_base(str(edge)))

    def test_state_lock_is_reentrant_across_calls(self) -> None:
        with rl.state_lock():
            pass
        with rl.state_lock():
            self.assertTrue((pr.state_dir() / "lock").is_file())
