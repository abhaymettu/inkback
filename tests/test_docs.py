"""The reference docs name every config key, environment variable and placeholder the code accepts."""

import re
import unittest
from pathlib import Path

from inkback import config as cfg

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "inkback"


class ConfigurationDocTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.doc = (ROOT / "docs" / "CONFIGURATION.md").read_text(encoding="utf-8")

    def test_every_key_is_documented(self) -> None:
        keys = set(cfg._TOP) | cfg._HOOK_KEYS | cfg._ROUTE_KEYS
        for sec, names in cfg._SECTIONS.items():
            self.assertIn(f"[{sec}]" if sec != "editor" else "[editor]", self.doc)
            keys |= names
        def named(k: str) -> bool:
            return any(form in self.doc for form in (f"`{k}`", f"`[{k}]`", f"`[[{k}]]`"))

        missing = sorted(k for k in keys if not named(k))
        self.assertEqual(missing, [])

    def test_every_env_var_is_documented(self) -> None:
        names: set[str] = set()
        for f in SRC.rglob("*.py"):
            names |= set(re.findall(r"\bINKBACK_[A-Z_]+\b", f.read_text(encoding="utf-8")))
        missing = sorted(n for n in names if n not in self.doc)
        self.assertEqual(missing, [])

    def test_enums_are_documented(self) -> None:
        for v in (*cfg.CALLOUT_STYLES, *cfg.RENDER_FORMATS, *cfg.RENDER_LAYOUTS, *cfg.HOOK_TYPES, *cfg.HOOK_EVENTS):
            self.assertTrue(f"`{v}`" in self.doc or f'"{v}"' in self.doc, v)

    def test_template_placeholders_are_documented(self) -> None:
        loop = (SRC / "loop.py").read_text(encoding="utf-8")
        fmt = re.search(r"\.format\((type=.*?)\)\n", loop, re.S)
        assert fmt is not None
        for name in re.findall(r"(\w+)=", fmt.group(1)):
            self.assertTrue(f"`{{{name}}}`" in self.doc, name)
        sub = re.search(r"safe_substitute\((.*?)\)\.strip", loop, re.S)
        assert sub is not None
        for name in re.findall(r"(\w+)=", sub.group(1)):
            self.assertTrue(f"`${name}`" in self.doc, name)


class McpDocTest(unittest.TestCase):
    def test_every_tool_and_argument_is_documented(self) -> None:
        from inkback import mcp

        doc = (ROOT / "docs" / "MCP.md").read_text(encoding="utf-8")
        for tool in mcp.TOOLS:
            self.assertTrue(f"`{tool['name']}`" in doc, tool["name"])
            for arg in tool["inputSchema"].get("properties", {}):
                self.assertTrue(f"`{arg}`" in doc, f"{tool['name']}.{arg}")
        for version in mcp.PROTOCOL_VERSIONS:
            self.assertTrue(f"`{version}`" in doc, version)


class LinkTest(unittest.TestCase):
    """Every repository path a public doc links to exists."""

    DOCS = ("README.md", "AGENTS.md", "llms.txt", "skills/inkback/SKILL.md", *sorted(
        p.relative_to(ROOT).as_posix() for p in (ROOT / "docs").glob("*.md")))
    REPO = "https://github.com/abhaymettu/inkback/"

    def test_links_resolve(self) -> None:
        bad = []
        for rel in self.DOCS:
            doc = ROOT / rel
            if not doc.is_file():
                continue
            for target in re.findall(r"\]\(([^)\s]+)\)", doc.read_text(encoding="utf-8")):
                target = target.split("#", 1)[0]
                if target.startswith(self.REPO):
                    path = ROOT / re.sub(r"^(blob|tree)/main/", "", target[len(self.REPO):])
                elif "://" in target or target.startswith("mailto:") or not target:
                    continue
                else:
                    path = (doc.parent / target).resolve()
                if not path.exists():
                    bad.append(f"{rel} -> {target}")
        self.assertEqual(bad, [])


if __name__ == "__main__":
    unittest.main()
