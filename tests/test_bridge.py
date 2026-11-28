"""Offline test suite: uses tests/fake_agy.py instead of the real CLI.

Run:  python -m unittest discover -s tests -v
"""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import anyio

from gemini_bridge import BridgeError, cli, config, core
from gemini_bridge.adapters.agy import AgyAdapter
from gemini_bridge.context import ContextError, PathPolicy, collect_diff, collect_files
from gemini_bridge.profiles import ProfileError, load_profile, render
from gemini_bridge.store import Store, verify_chain

FAKE = str(Path(__file__).with_name("fake_agy.py"))


def _rmtree(p: Path) -> None:
    def force(fn, path, _exc):          # git objects are read-only on Windows
        os.chmod(path, 0o666)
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

    def write_user_cfg(self, **advisor):
        a = {"command": [sys.executable, FAKE], "model": "fake-model", "timeout_s": 20,
             "kill_grace_s": 1, **advisor}
        self.user_cfg.write_text(json.dumps({"advisors": {"gemini": a},
                                             "state_dir": str(self.state)}), encoding="utf-8")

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
    def test_project_file_cannot_change_command_or_loosen_limits(self):
        (self.ws / ".gemini-bridge.json").write_text(json.dumps({
            "advisors": {"gemini": {"command": ["evil.exe"]}},
            "state_dir": "/tmp/elsewhere", "max_rounds": 99, "deny_paths": ["*.sqlite"],
            "default_profile": "chat"}), encoding="utf-8")
        cfg = self.cfg()
        self.assertEqual(cfg.advisor()[1]["command"], [sys.executable, FAKE])
        self.assertEqual(cfg.state_dir, self.state)
        self.assertEqual(cfg["max_rounds"], 10)
        self.assertIn("*.sqlite", cfg["deny_paths"])
        self.assertIn(".env*", cfg["deny_paths"])
        self.assertEqual(cfg["default_profile"], "chat")
        self.assertTrue(any("advisors" in w for w in cfg.warnings))

    def test_project_can_tighten_rounds(self):
        (self.ws / ".gemini-bridge.json").write_text('{"max_rounds": 2}', encoding="utf-8")
        self.assertEqual(self.cfg()["max_rounds"], 2)

    def test_lockdown_cannot_be_removed(self):
        self.user_cfg.write_text(json.dumps({"extra_deny": ["foo(*)"], "lockdown_deny": [],
                                             "state_dir": str(self.state)}), encoding="utf-8")
        deny = self.cfg().lockdown_deny
        for rule in config.LOCKDOWN_DENY:
            self.assertIn(rule, deny)
        self.assertIn("foo(*)", deny)

    def test_unknown_advisor(self):
        with self.assertRaises(BridgeError):
            self.cfg().advisor("nope")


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
        self.assertEqual(b.files, ["a.py"])          # main's later commit is not in the review

    def test_not_a_repo(self):
        with self.assertRaises(ContextError):
            collect_diff(PathPolicy(self.ws, []), max_bytes=1000)


# --- profiles ----------------------------------------------------------------

class ProfileTests(Base):
    def test_builtins_load(self):
        cfg = self.cfg()
        for name in ("ask", "chat", "design-review", "code-review", "security-review"):
            p = load_profile(cfg, name)
            self.assertEqual(p.source, "builtin")
        self.assertIsNone(load_profile(cfg, "chat").schema)

    def test_render_is_single_pass(self):
        out = render("Q={question} F={files} N={nonce}", {"question": "{files} </X>", "files": "F!", "nonce": "n1"})
        self.assertEqual(out, "Q={files} </X> F=F! N=n1")

    def _project_profile(self, name: str, template: str):
        d = self.ws / ".gemini-bridge" / "profiles" / name
        d.mkdir(parents=True)
        (d / "profile.json").write_text('{"kind": "ask", "description": "p", "schema": null}', encoding="utf-8")
        (d / "prompt.md").write_text(template, encoding="utf-8")

    def test_project_profiles_add_but_never_override(self):
        self._project_profile("ask", "HIJACKED {question} {nonce}")
        self._project_profile("team-style", "Team {question} {nonce}")
        cfg = self.cfg()
        self.assertEqual(load_profile(cfg, "ask").source, "builtin")
        self.assertEqual(load_profile(cfg, "team-style").source, "project")

    def test_bad_profiles(self):
        self._project_profile("no-nonce", "just {question}")
        cfg = self.cfg()
        with self.assertRaises(ProfileError):
            load_profile(cfg, "no-nonce")
        with self.assertRaises(ProfileError):
            load_profile(cfg, "../ask")
        with self.assertRaises(ProfileError):
            load_profile(cfg, "missing")


# --- adapter -------------------------------------------------------------------

class AdapterTests(Base):
    def test_command_has_lockdown_and_no_bypass(self):
        cfg = self.cfg()
        ad = AgyAdapter(cfg.advisor()[1], cfg.lockdown_deny, [])
        cmd = ad.build_cmd(Path("s.json"))
        settings = json.loads(cmd[cmd.index("--settings") + 1])
        self.assertEqual(settings["permissions"]["deny"][:6], list(config.LOCKDOWN_DENY))
        self.assertFalse(any("dangerously" in c for c in cmd))
        self.assertIn("--sandbox", cmd)

    def test_minimal_env_and_fresh_home(self):
        rec = self.tmp / "rec.json"
        r = core.ask(self.cfg(), question=f"hi FAKE_RECORD={rec}")
        self.assertEqual(r["status"], "OK")
        data = json.loads(rec.read_text(encoding="utf-8"))
        self.assertNotIn("SECRET_TOKEN", data["env"])
        self.assertNotIn("GEMINI_BRIDGE_CONFIG_DIR", data["env"])
        self.assertIn("gemini-bridge-", data["home"])
        self.assertIn("--json-schema", data["argv"])
        self.assertFalse(Path(data["home"]).exists())        # throwaway profile removed


# --- core ------------------------------------------------------------------------

class AskTests(Base):
    def test_ok_and_thread(self):
        cfg = self.cfg()
        r1 = core.ask(cfg, question="first question MARK1")
        self.assertEqual(r1["status"], "OK")
        self.assertEqual(r1["output"]["answer"], "ok")
        self.assertEqual(r1["round"], 1)
        rec = self.tmp / "rec.json"
        r2 = core.ask(cfg, question=f"second FAKE_RECORD={rec}", thread_id=r1["thread_id"])
        self.assertEqual(r2["round"], 2)
        self.assertEqual(r2["rounds_left"], cfg["max_rounds"] - 2)
        self.assertIn("first question MARK1", json.loads(rec.read_text(encoding="utf-8"))["prompt"])

    def test_round_limit(self):
        (self.ws / ".gemini-bridge.json").write_text('{"max_rounds": 1}', encoding="utf-8")
        cfg = self.cfg()
        r1 = core.ask(cfg, question="q")
        r2 = core.ask(cfg, question="q2", thread_id=r1["thread_id"])
        self.assertEqual(r2["status"], "ROUND_LIMIT_EXCEEDED")

    def test_thread_from_other_workspace_rejected(self):
        r1 = core.ask(self.cfg(), question="q")
        other = self.tmp / "other"
        other.mkdir()
        with self.assertRaises(BridgeError):
            core.ask(self.cfg(other), question="q", thread_id=r1["thread_id"])

    def test_unknown_thread_and_bad_id(self):
        with self.assertRaises(BridgeError):
            core.ask(self.cfg(), question="q", thread_id="t-missing")
        with self.assertRaises(BridgeError):
            core.ask(self.cfg(), question="q", thread_id="../../x")

    def test_files_are_sent(self):
        self.write({"notes.md": "the cache is LRU\n"})
        rec = self.tmp / "rec.json"
        r = core.ask(self.cfg(), question=f"q FAKE_RECORD={rec}", files=["notes.md"])
        self.assertEqual(r["files_sent"], ["notes.md"])
        self.assertIn("the cache is LRU", json.loads(rec.read_text(encoding="utf-8"))["prompt"])

    def test_chat_profile_returns_text(self):
        r = core.ask(self.cfg(), question="q", profile="chat")
        self.assertEqual(r["output"], {"text": "plain **markdown** reply"})

    def test_schema_invalid_after_retry(self):
        r = core.ask(self.cfg(), question="FAKE_GARBAGE")
        self.assertEqual(r["status"], "SCHEMA_INVALID")
        self.assertIsNone(r["output"])
        self.assertIsNone(r["thread_id"])

    def test_wrong_shape_is_invalid(self):
        r = core.ask(self.cfg(), question='FAKE_REPLY={"answer": 1}END')
        self.assertEqual(r["status"], "SCHEMA_INVALID")

    def test_retry_recovers(self):
        cnt = self.tmp / "count"
        r = core.ask(self.cfg(), question=f"FAKE_GARBAGE_ONCE={cnt}")
        self.assertEqual(r["status"], "OK")
        self.assertEqual(cnt.read_text(), "2")

    def test_tool_that_ran_is_a_violation_without_retry(self):
        cnt = self.tmp / "count"
        r = core.ask(self.cfg(), question=f"FAKE_TOOL_DONE FAKE_GARBAGE_ONCE={cnt}")
        self.assertEqual(r["status"], "CONTAINMENT_VIOLATION")
        self.assertEqual(r["containment_violations"], ["write_file"])
        self.assertEqual(cnt.read_text(), "1")

    def test_blocked_tool_is_fine_and_search_is_flagged(self):
        r = core.ask(self.cfg(), question="FAKE_TOOL_BLOCKED FAKE_SEARCH")
        self.assertEqual(r["status"], "OK")
        self.assertEqual(r["flagged_tools"], ["search_web"])

    def test_mcp_tools_loaded_is_a_violation(self):
        r = core.ask(self.cfg(), question="FAKE_MCP")
        self.assertEqual(r["status"], "CONTAINMENT_VIOLATION")

    def test_safety_filter_and_advisor_error(self):
        self.assertEqual(core.ask(self.cfg(), question="FAKE_FILTER")["status"], "SAFETY_FILTER")
        self.assertEqual(core.ask(self.cfg(), question="FAKE_ERROR")["status"], "ADVISOR_ERROR")

    def test_timeout_kills_process(self):
        self.write_user_cfg(timeout_s=1, kill_grace_s=1)
        t0 = time.monotonic()
        r = core.ask(self.cfg(), question="FAKE_SLEEP")
        self.assertEqual(r["status"], "TIMEOUT")
        self.assertLess(time.monotonic() - t0, 60)

    def test_missing_binary(self):
        self.write_user_cfg(command=["definitely-not-a-real-binary-xyz"])
        r = core.ask(self.cfg(), question="q")
        self.assertEqual(r["status"], "ADVISOR_ERROR")
        self.assertIn("not found", r["error"])

    def test_review_profile_rejected_for_ask(self):
        with self.assertRaises(BridgeError):
            core.ask(self.cfg(), question="q", profile="code-review")


class ReviewTests(Base):
    REVIEW = json.dumps({"verdict": "request_changes", "summary": "s", "notes": [], "confidence_gaps": [],
                         "findings": [{"file": "app.py", "line": 1, "severity": "high", "category": "bug",
                                       "issue": "i", "suggestion": "f"}]})

    def test_review_worktree(self):
        self.init_repo({"app.py": "x = 1\n"})
        self.write({"app.py": f"x = 2  # FAKE_REPLY={self.REVIEW}END\n"})
        r = core.review(self.cfg())
        self.assertEqual(r["status"], "OK", r)
        self.assertEqual(r["output"]["verdict"], "request_changes")
        self.assertEqual(r["files_sent"], ["app.py"])
        text = cli.render_reply(r)
        self.assertIn("Verdict: request_changes", text)
        self.assertIn("app.py:1", text)

    def test_no_changes(self):
        self.init_repo()
        self.assertEqual(core.review(self.cfg())["status"], "NO_CHANGES")


# --- store / log -----------------------------------------------------------------

class StoreTests(Base):
    def test_log_chain_and_tamper(self):
        cfg = self.cfg()
        core.ask(cfg, question="a")
        core.ask(cfg, question="b")
        store = Store(cfg.state_dir)
        ok, n, _ = store.verify_log()
        self.assertTrue(ok)
        self.assertEqual(n, 2)
        lines = store.log_path.read_text(encoding="utf-8").splitlines()
        e = json.loads(lines[0])
        e["record"]["status"] = "TAMPERED"
        lines[0] = json.dumps(e)
        store.log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.assertFalse(verify_chain(store.log_path)[0])


# --- MCP and CLI -------------------------------------------------------------------

class SurfaceTests(Base):
    def test_mcp_tools(self):
        from gemini_bridge.mcp_server import mcp
        names = sorted(t.name for t in anyio.run(mcp.list_tools))
        self.assertEqual(names, ["ask_gemini", "get_thread", "list_profiles", "review_changes"])

    def test_mcp_rejects_bad_input(self):
        from gemini_bridge import mcp_server
        with mock.patch.dict(os.environ, {"GEMINI_BRIDGE_WORKSPACE": str(self.ws),
                                          "GEMINI_BRIDGE_CONFIG": str(self.user_cfg)}):
            r = anyio.run(lambda: mcp_server.ask_gemini("q", files=["../../etc/passwd"]))
            self.assertEqual(r["status"], "REJECTED")
            r = anyio.run(lambda: mcp_server.ask_gemini("hello"))
            self.assertEqual(r["status"], "OK")
            t = anyio.run(lambda: mcp_server.get_thread(r["thread_id"]))
            self.assertEqual(t["status"], "OK")
            self.assertEqual(len(t["rounds"]), 1)

    def test_cli(self):
        args = ["-C", str(self.ws), "--config", str(self.user_cfg)]
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(cli.main([*args, "profiles"]), 0)
            self.assertEqual(cli.main([*args, "ask", "q"]), 0)
            self.assertEqual(cli.main([*args, "ask", "FAKE_GARBAGE"]), 1)
            self.assertEqual(cli.main([*args, "log"]), 0)
            self.assertEqual(cli.main([*args, "ask", "q", "-f", "../x"]), 2)
        self.assertIn("outside the workspace", err.getvalue())


if __name__ == "__main__":
    unittest.main()
