"""Static governance & isolation boundary tests for claude-provider-hub (stdlib unittest)."""

from __future__ import annotations

import ast
import json
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parent
HOST_CLAUDE_JSON_RE = re.compile(r"""(?:~|\$HOME|expanduser\([^)]*\))/?\.claude\.json""")


def _py_non_docstring_strings(path: pathlib.Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=str(path))
    docstring_nodes: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                docstring_nodes.add(id(node.body[0].value))
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstring_nodes:
            out.append(node.value)
    return out


class TestGovernanceBoundaries(unittest.TestCase):
    def test_no_host_claude_json_access(self) -> None:
        for rel in (
            "bridge.py",
            "clhub_bridge/alerts.py",
            "clhub_bridge/breaker.py",
            "clhub_bridge/dashboard.py",
            "clhub_bridge/endpoints.py",
            "clhub_bridge/ops.py",
            "clhub_bridge/ping.py",
            "clhub_bridge/pricing.py",
            "clhub_bridge/router.py",
            "clhub_bridge/upstream.py",
            "profile_sync.py",
            "model_sync.py",
            "upgrade.py",
            "package_release.py",
            "sidecar_server.py",
            "config_snapshot.py",
            "doctor.py",
        ):
            path = ROOT / rel
            if not path.is_file():
                continue
            for literal in _py_non_docstring_strings(path):
                self.assertFalse(
                    HOST_CLAUDE_JSON_RE.search(literal),
                    f"{rel} must never touch host ~/.claude.json in executable code: {literal!r}",
                )

        for rel in ("clhub", "install.sh"):
            path = ROOT / rel
            if not path.is_file():
                continue
            for idx, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                self.assertFalse(
                    HOST_CLAUDE_JSON_RE.search(stripped),
                    f"{rel}:{idx} must never touch host ~/.claude.json: {stripped}",
                )

    def test_clhub_clears_host_oauth_and_api_env_vars(self) -> None:
        clhub_text = (ROOT / "clhub").read_text(encoding="utf-8")
        for var in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_REFRESH_TOKEN"):
            self.assertIn(var, clhub_text)
        self.assertIn("unset ANTHROPIC_API_KEY CLAUDE_CODE_OAUTH_TOKEN", clhub_text)

    def test_providers_json_valid_schema(self) -> None:
        data = json.loads((ROOT / "providers.json").read_text(encoding="utf-8"))
        providers = data.get("providers")
        self.assertIsInstance(providers, list)
        self.assertGreater(len(providers), 0)
        for p in providers:
            self.assertIn("id", p)
            self.assertIn("protocol", p)

    def test_compatibility_manifest_valid_schema(self) -> None:
        import upgrade

        manifest = upgrade.load_local_manifest(ROOT)
        self.assertEqual(manifest["claude_cli"]["package"], "@anthropic-ai/claude-code")
        self.assertTrue(upgrade.parse_semver(manifest["claude_cli"]["recommended"]))
        self.assertTrue(upgrade.parse_semver(upgrade.read_local_clhub_version(ROOT)))

    def test_config_snapshot_never_allowlists_secrets(self) -> None:
        import config_snapshot

        combined = set(config_snapshot.CONFIG_ALLOWLIST) | set(config_snapshot.PROFILE_ALLOWLIST)
        for forbidden in (".claude.json", "bridge_token", "keys"):
            self.assertNotIn(forbidden, combined)
        for item in combined:
            self.assertFalse(item.endswith((".key", ".token")), f"Secret-like filename allowlisted: {item}")


if __name__ == "__main__":
    unittest.main()
