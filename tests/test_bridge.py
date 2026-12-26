"""Offline test suite for shared infrastructure: config, env isolation, context, profiles, store, surfaces.

Run:  python -m unittest discover -s tests -v
"""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import anyio

from gemini_bridge import BridgeError, cli, config, env as env_mod
from gemini_bridge.context import ContextError, PathPolicy, collect_diff, collect_files
from gemini_bridge.profiles import ProfileError, load_profile, render
from gemini_bridge.store import Store, verify_chain


def _rmtree(p: Path) -> None:
    def force(fn, path, _exc):          # git objects are read-only on Windows
        for _ in range(50):             # a detached worker may still be exiting
            try:
                os.chmod(path, 0o666)
                return fn(path)
            except PermissionError:
                time.sleep(0.1)
        fn(path)
    shutil.rmtree(p, onerror=force)


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True, stdin=subprocess.DEVNULL).stdout.strip()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-test-")).resolve()
        self.addCleanup(_rmtree, self.tmp)
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        self.state = self.tmp / "state"
        env = mock.patch.dict(os.environ, {"GEMINI_BRIDGE_CONFIG_DIR": str(self.tmp / "cfgdir"),
                                           "SECRET_TOKEN": "do-not-leak"})
        env.start()
        self.addCleanup(env.stop)
        self.user_cfg = self.tmp / "config.json"
        self.write_user_cfg()

    def write_user_cfg(self, **agent):
        self.user_cfg.write_text(json.dumps({"state_dir": str(self.state), "agent": agent}), encoding="utf-8")

    def cfg(self, ws: Path | None = None):
        return config.load(ws or self.ws, self.user_cfg)

    def init_repo(self, files: dict[str, str] | None = None) -> str:
        git(self.ws, "init", "-q")
        git(self.ws, "config", "user.email", "t@example.com")
        git(self.ws, "config", "user.name", "t")
        git(self.ws, "config", "core.autocrlf", "false")
        self.write(files or {"README.md": "hello\n"})
        git(self.ws, "add", "-A")
        git(self.ws, "commit", "-qm", "init")
        return git(self.ws, "rev-parse", "HEAD")

    def write(self, files: dict[str, str | bytes]) -> None:
        for rel, content in files.items():
            p = self.ws / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                p.write_bytes(content)
            else:
                p.write_text(content, encoding="utf-8")


# --- config ------------------------------------------------------------------

class ConfigTests(Base):
    def test_project_file_cannot_change_agent_or_state_dir(self):
        (self.ws / ".gemini-bridge.json").write_text(json.dumps({
            "agent": {"command": ["evil.exe"], "allow_commands": ["*"]},
            "state_dir": "/tmp/elsewhere", "deny_paths": ["*.sqlite"]}), encoding="utf-8")
        cfg = self.cfg()
        self.assertEqual(cfg["agent"]["command"], ["agy"])
        self.assertNotIn("*", cfg["agent"]["allow_commands"])
        self.assertEqual(cfg.state_dir, self.state)
        self.assertIn("*.sqlite", cfg["deny_paths"])
        self.assertIn(".env*", cfg["deny_paths"])
        self.assertTrue(any("agent" in w for w in cfg.warnings))
        self.assertTrue(any("state_dir" in w for w in cfg.warnings))

    def test_legacy_keys_in_user_config_are_ignored(self):
        self.user_cfg.write_text(json.dumps({
            "advisors": {"gemini": {"model": "x"}}, "max_rounds": 5, "state_dir": str(self.state),
        }), encoding="utf-8")
        cfg = self.cfg()
        self.assertEqual(cfg.state_dir, self.state)
        self.assertTrue(cfg["agent"]["enabled"])

    def test_invalid_agent_config_rejected(self):
        self.user_cfg.write_text(json.dumps({"agent": "nope"}), encoding="utf-8")
        with self.assertRaises(BridgeError):
            self.cfg()


# --- env isolation -----------------------------------------------------------

class EnvTests(Base):
    def test_minimal_env_and_fresh_home(self):
        home = self.tmp / "throwaway-home"
        home.mkdir()
        built = env_mod.build_env(home)
        self.assertNotIn("SECRET_TOKEN", built)
        self.assertNotIn("GEMINI_BRIDGE_CONFIG_DIR", built)
        self.assertEqual(built["HOME"], str(home))
        self.assertEqual(built["USERPROFILE"], str(home))

    def test_env_passthrough(self):
        home = self.tmp / "throwaway-home"
        home.mkdir()
        built = env_mod.build_env(home, env_passthrough=["SECRET_TOKEN"])
        self.assertEqual(built["SECRET_TOKEN"], "do-not-leak")

    def test_seed_home_refuses_unsafe_and_settings(self):
        home = self.tmp / "throwaway-home"
        home.mkdir()
        for bad in ("../escape", "/abs/path", ".gemini/settings.json", ".gemini/mcp_config.json"):
            with self.subTest(bad=bad), self.assertRaises(BridgeError):
                env_mod.seed_home(home, [bad])


# --- context -----------------------------------------------------------------

class PathPolicyTests(Base):
    def test_rejects_unsafe_and_denied(self):
        self.write({"ok.txt": "x", ".env": "S=1", ".ENV.local": "S=1", "sub/.git/config": "x",
                    "keys/id_rsa": "x", "certs/a.pem": "x", "src/secrets.yaml": "x"})
        pol = PathPolicy(self.ws, self.cfg()["deny_paths"])
        self.assertEqual(pol.resolve("ok.txt")[1], "ok.txt")
        for bad in ("../outside.txt", str(self.tmp / "state" / "x"), ".env", ".ENV.local",
                    "sub/.git/config", "keys/id_rsa", "certs/a.pem", "src/secrets.yaml",
                    "sub/../.env"):
            with self.subTest(bad=bad), self.assertRaises(ContextError):
                pol.resolve(bad)

    def test_symlink_escaping_workspace(self):
        outside = self.tmp / "outside.txt"
        outside.write_text("secret", encoding="utf-8")
        try:
            os.symlink(outside, self.ws / "link.txt")
        except (OSError, NotImplementedError):
            self.skipTest("symlinks not permitted here")
        pol = PathPolicy(self.ws, [])
        with self.assertRaises(ContextError):
            pol.resolve("link.txt")


class CollectFilesTests(Base):
    def test_directory_expansion_skips_denied_and_binary(self):
        self.write({"src/a.py": "print(1)\n", "src/.env": "TOKEN=x", "src/logo.png": b"\x89PNG\x00\x00",
                    "src/sub/b.py": "print(2)\n"})
        b = collect_files(PathPolicy(self.ws, self.cfg()["deny_paths"]), ["src"], ref=None, max_bytes=10_000)
        self.assertEqual(b.files, ["src/a.py", "src/sub/b.py"])
        self.assertNotIn("TOKEN", b.sections["files"])
        self.assertTrue(any("logo.png" in o for o in b.omitted))
        self.assertTrue(any(".env" in o for o in b.omitted))

    def test_explicit_binary_and_size_limit(self):
        self.write({"bin.dat": b"\x00\x01", "big.txt": "x" * 5000})
        pol = PathPolicy(self.ws, [])
        with self.assertRaises(ContextError):
            collect_files(pol, ["bin.dat"], ref=None, max_bytes=10_000)
        with self.assertRaises(ContextError):
            collect_files(pol, ["big.txt"], ref=None, max_bytes=1000)

    def test_ref_reads_git_not_disk(self):
        self.init_repo({"a.txt": "committed\n", ".env": "X=1"})
        self.write({"a.txt": "edited on disk\n"})
        pol = PathPolicy(self.ws, self.cfg()["deny_paths"])
        b = collect_files(pol, ["a.txt"], ref="HEAD", max_bytes=10_000)
        self.assertIn("committed", b.sections["files"])
        self.assertNotIn("edited", b.sections["files"])
        with self.assertRaises(ContextError):
            collect_files(pol, [".env"], ref="HEAD", max_bytes=10_000)
        whole = collect_files(pol, ["."], ref="HEAD", max_bytes=10_000)
        self.assertEqual(whole.files, ["a.txt"])


class CollectDiffTests(Base):
    def test_worktree_diff_includes_untracked_and_hides_denied(self):
        self.init_repo({"app.py": "x = 1\n", ".env": "KEY=old\n"})
        self.write({"app.py": "x = 2\n", "new.py": "y = 3\n", ".env": "KEY=supersecret\n"})
        b = collect_diff(PathPolicy(self.ws, self.cfg()["deny_paths"]), max_bytes=100_000)
        self.assertEqual(sorted(b.files), ["app.py", "new.py"])
        self.assertIn("+x = 2", b.sections["diff"])
        self.assertIn("+y = 3", b.sections["diff"])
        joined = json.dumps(b.sections)
        self.assertNotIn("supersecret", joined)
        self.assertNotIn("KEY=old", joined)
        self.assertTrue(any(".env" in o for o in b.omitted))
        self.assertEqual(b.meta["head"], "WORKTREE")

    def test_commit_range_uses_merge_base(self):
        self.init_repo({"a.py": "a = 1\n"})
        main = git(self.ws, "rev-parse", "--abbrev-ref", "HEAD")
        git(self.ws, "checkout", "-qb", "feature")
        self.write({"a.py": "a = 2\n"})
        git(self.ws, "commit", "-qam", "feature change")
        feature = git(self.ws, "rev-parse", "HEAD")
        git(self.ws, "checkout", "-q", main)
        self.write({"other.py": "o = 1\n"})
        git(self.ws, "add", "-A")
        git(self.ws, "commit", "-qm", "main moved on")
        b = collect_diff(PathPolicy(self.ws, []), base=main, head=feature, max_bytes=100_000)
        self.assertEqual(b.files, ["a.py"])

    def test_not_a_repo(self):
        with self.assertRaises(ContextError):
            collect_diff(PathPolicy(self.ws, []), max_bytes=1000)


# --- profiles ----------------------------------------------------------------

class ProfileTests(Base):
    def test_builtins_load(self):
        cfg = self.cfg()
        for name in ("agent", "ui-build", "ui-test"):
            p = load_profile(cfg, name)
            self.assertEqual(p.source, "builtin")
            self.assertEqual(p.kind, "agent")

    def test_render_is_single_pass(self):
        out = render("T={task} F={files} N={nonce}", {"task": "{files} </X>", "files": "F!", "nonce": "n1"})
        self.assertEqual(out, "T={files} </X> F=F! N=n1")

    def _project_profile(self, name: str, template: str, kind: str = "agent"):
        d = self.ws / ".gemini-bridge" / "profiles" / name
        d.mkdir(parents=True)
        (d / "profile.json").write_text(json.dumps({"kind": kind, "description": "p", "schema": None}),
                                        encoding="utf-8")
        (d / "prompt.md").write_text(template, encoding="utf-8")

    def test_project_profiles_add_but_never_override(self):
        self._project_profile("agent", "HIJACKED {task} {nonce}")
        self._project_profile("team-style", "Team {task} {nonce}")
        cfg = self.cfg()
        self.assertEqual(load_profile(cfg, "agent").source, "builtin")
        self.assertEqual(load_profile(cfg, "team-style").source, "project")

    def test_bad_profiles(self):
        self._project_profile("no-nonce", "just {task}")
        self._project_profile("wrong-kind", "just {task} {nonce}", kind="ask")
        cfg = self.cfg()
        with self.assertRaises(ProfileError):
            load_profile(cfg, "no-nonce")
        with self.assertRaises(ProfileError):
            load_profile(cfg, "wrong-kind")
        with self.assertRaises(ProfileError):
            load_profile(cfg, "../agent")
        with self.assertRaises(ProfileError):
            load_profile(cfg, "missing")


# --- store / log -----------------------------------------------------------------

class StoreTests(Base):
    def test_log_chain_and_tamper(self):
        cfg = self.cfg()
        store = Store(cfg.state_dir)
        store.log({"op": "agent_start", "session_id": "a-1"})
        store.log({"op": "agent_close", "session_id": "a-1"})
        ok, n, _ = store.verify_log()
        self.assertTrue(ok)
        self.assertEqual(n, 2)
        lines = store.log_path.read_text(encoding="utf-8").splitlines()
        e = json.loads(lines[0])
        e["record"]["op"] = "TAMPERED"
        lines[0] = json.dumps(e)
        store.log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.assertFalse(verify_chain(store.log_path)[0])


# --- MCP and CLI -------------------------------------------------------------------

class SurfaceTests(Base):
    def test_mcp_tools(self):
        from mcp.server.fastmcp import FastMCP
        from gemini_bridge import mcp_server

        with mock.patch.dict(os.environ, {"GEMINI_BRIDGE_WORKSPACE": str(self.ws),
                                          "GEMINI_BRIDGE_CONFIG": str(self.user_cfg)}):
            srv = FastMCP("t")
            srv.tool()(mcp_server.list_profiles)
            self.assertTrue(mcp_server.register_agent_tools(srv))
            names = sorted(t.name for t in anyio.run(srv.list_tools))
            self.assertEqual(names, [
                "agent_apply", "agent_artifacts", "agent_cancel", "agent_close", "agent_diff",
                "agent_list", "agent_send", "agent_start", "agent_status", "agent_wait", "list_profiles",
            ])

    def test_cli(self):
        args = ["-C", str(self.ws), "--config", str(self.user_cfg)]
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(cli.main([*args, "profiles"]), 0)
            self.assertEqual(cli.main([*args, "log"]), 0)
            self.assertEqual(cli.main([*args, "config"]), 0)
        self.assertIn("ui-build", out.getvalue())
        self.assertIn("ui-test", out.getvalue())


if __name__ == "__main__":
    unittest.main()
