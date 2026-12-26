"""Offline tests for agent mode: policy, hook, worktrees, and full sessions against tests/fake_acp.py.

Run:  python -m unittest discover -s tests -v
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import anyio

from gemini_bridge import BridgeError, cli, config
from gemini_bridge.agent import ops, worktree as wt_mod
from gemini_bridge.agent.policy import ARTIFACTS_DIR, Policy
from gemini_bridge.agent.worker import extract_report
from gemini_bridge.profiles import load_profile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_bridge import Base, git  # noqa: E402

FAKE_ACP = str(Path(__file__).with_name("fake_acp.py"))


# --- policy (pure) -----------------------------------------------------------------------------

class PolicyTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.root = Path(tempfile.mkdtemp(prefix="gb-pol-")).resolve()
        self.p = Policy(worktree=str(self.root), deny_paths=[".env*", ".git", "*.pem"],
                        allow_commands=["npm run *", "git status", "pytest *"],
                        deny_commands=["git push *", "npm run deploy"])

    def test_writes(self):
        self.assertEqual(self.p.decide("write_file", {"Path": str(self.root / "src/a.ts")})[0], "allow")
        self.assertEqual(self.p.decide("edit_file", {"Path": "src/b.ts"})[0], "allow")
        for bad in (str(self.root.parent / "x.txt"), "../x.txt", str(self.root / ".env"),
                    str(self.root / ".git" / "config"), str(self.root / "k.pem")):
            self.assertEqual(self.p.decide("write_file", {"Path": bad})[0], "deny", bad)
        self.assertEqual(self.p.decide("write_file", {"Content": "x"})[0], "deny")
        acp_style = "/" + str(self.root / "c.ts").replace("\\", "/") if os.name == "nt" else str(self.root / "c.ts")
        self.assertEqual(self.p.decide("write_file", {"Path": acp_style})[0], "allow")

    def test_edited_text_is_not_a_path(self):
        def edit(tool="edit_file", **kw):
            return self.p.decide(tool, {"Path": "src/a.ts", "Replacement": "x", **kw})[0]
        for text in ("// a comment\nx()", "/* css */", "/api/users", "../lib/util", ".env"):
            self.assertEqual(edit(Target=text), "allow", text)
            self.assertEqual(edit("write_file", Target=text), "allow", text)
        self.assertEqual(edit(Path="../a.ts", Target="x"), "deny")
        self.assertEqual(edit("move_file", Target="../a.ts"), "deny")        # here it is a path
        self.assertEqual(self.p.decide("edit_file", {"Target": "x", "Replacement": "y"})[0], "allow")
        self.assertEqual(self.p.decide("edit_file", {"Target": "../x", "Replacement": "y"})[0], "deny")

    def test_artifacts_scope(self):
        p = Policy(worktree=str(self.root), write_scope="artifacts")
        self.assertEqual(p.decide("write_file", {"Path": str(self.root / "src/a.ts")})[0], "deny")
        self.assertEqual(p.decide("write_file", {"Path": str(self.root / ARTIFACTS_DIR / "s.png")})[0], "allow")

    def test_reads(self):
        self.assertEqual(self.p.decide("read_file", {"Path": "README.md"})[0], "allow")
        self.assertEqual(self.p.decide("read_file", {"Path": str(self.root.parent / "secret")})[0], "deny")
        p = Policy(worktree=str(self.root), read_roots=[str(self.root.parent / "shared")])
        self.assertEqual(p.decide("read_file", {"Path": str(self.root.parent / "shared" / "x")})[0], "allow")

    def test_git_dir_is_off_limits_whatever_deny_paths_says(self):
        p = Policy(worktree=str(self.root), deny_paths=["*.pem"], allow_commands=["cat *"])
        for tool in ("read_file", "write_file"):
            self.assertEqual(p.decide(tool, {"Path": "sub/.git/config"})[0], "deny", tool)
            self.assertEqual(p.decide(tool, {"Path": ".gitignore"})[0], "allow", tool)
        self.assertEqual(p.check_command("cat .git/config")[0], "deny")

    def test_commands(self):
        ok = ["npm run build", "git status", "pytest -q tests", 'npm run "lint"']
        bad = ["git push origin main", "npm run deploy", "curl https://x", "npm run build; curl x",
               "npm run build && rm -rf /", "git status | tee x", "(Invoke-WebRequest x)", "echo $env:SECRET",
               ".\\npm.cmd run build", "C:/tools/npm run build", "git status > out.txt", ""]
        for c in ok:
            self.assertEqual(self.p.decide("run_command", {"CommandLine": c})[0], "allow", c)
        for c in bad:
            self.assertEqual(self.p.decide("run_command", {"CommandLine": c})[0], "deny", c)
        self.assertEqual(self.p.decide("run_command", {"CommandLine": "git status",
                                                       "Cwd": str(self.root.parent)})[0], "deny")
        # path-like arguments must stay inside the workspace, whatever the allowlist says
        p = Policy(worktree=str(self.root), allow_commands=["cat *", "pytest *", "git show *", "npm run *"])
        for c in ("cat src/a.ts", "pytest tests/unit", "git show HEAD:src/a.ts", "cat ./README.md",
                  "npm run build -- --outDir=dist/x", "npm run e2e -- --base-url=http://localhost:5173"):
            self.assertEqual(p.decide("run_command", {"CommandLine": c})[0], "allow", c)
        outside = str(self.root.parent / "secret.txt")
        for c in (f"cat {outside}", "cat ../secret.txt", "cat ~/secret", "pytest --rootdir=../other",
                  "git show HEAD:../x", "npm run e2e -- --base-url=https://example.com"):
            self.assertEqual(p.decide("run_command", {"CommandLine": c})[0], "deny", c)

    def default_policy(self, **kw) -> Policy:
        ag = config.AGENT_DEFAULTS
        return Policy(**{"worktree": str(self.root), "deny_paths": config.DEFAULTS["deny_paths"],
                         "allow_commands": ag["allow_commands"], "deny_commands": ag["deny_commands"], **kw})

    def check(self, p: Policy, want: str, cmds) -> None:
        for c in cmds:
            self.assertEqual(p.check_command(c)[0], want, c)

    def test_commands_cannot_name_denied_paths(self):
        (self.root / "credentials.json").write_text("x", encoding="utf-8")
        self.check(self.default_policy(), "deny", [
            "cat .env", "Get-Content credentials.json", "cat *", "cat src/*", "cat credential[s].json",
            "git show HEAD:.env", "git show HEAD:sub/.env", "git show :.env", "git diff -- .env",
            "git add .git/config", "rg KEY -g=.env", "rg KEY -g .e*",
            # spellings a shell would undo
            'cat .e"n"v', "cat .e'n'v", "cat cred^entials.json", "cat credentials.json.", "cat .e\\nv",
            "Get-Content -Path:.env", "type 'x .env y'", "cat README.md,.env", "cat .{env,x}"])

    def test_commands_cannot_leave_the_workspace_in_disguise(self):
        self.check(self.default_policy(), "deny", [
            f"cat a.txt,{self.root.parent.as_posix()}/x", "cat a.txt,../x", "Get-Content -Path:../x", "Get-ChildItem Env:",
            "cat Env:PATH", "cat FileSystem::C:/x", "git grep -f../x foo"])

    def test_program_flags_that_write_or_execute(self):
        self.check(self.default_policy(), "deny", [
            "git diff --output=src/a.ts", "git diff --output src/a.ts", "git log --out=x",
            "git grep -Ocalc foo", "git grep -nOcalc foo", "git grep --open-files-in-pager=calc foo",
            "git grep --open=calc foo", "git grep --no-index foo", "git diff --no-index a b", "git show --ext-diff",
            "rg --pre calc foo", "rg --pre=calc foo", "rg --hostname-bin=calc foo", "rg --hidden KEY",
            "rg -uuu KEY", "rg -n. KEY", "rg --no-ignore KEY", "rg --no-ignore-vcs KEY", "rg --pre-glob=* KEY",
            "git grep --op=calc foo", "git grep --op calc foo"])          # git accepts abbreviations
        anygit = self.default_policy(allow_commands=["git *"])
        for pre in ("git", "git --no-pager", "git --no-pager --no-pager", "git.exe --no-pager"):
            self.check(anygit, "deny", [f"{pre} {c}" for c in (
                "-c core.pager=calc diff", "-C .. status", "--git-dir=x log", "grep -Ocalc foo", "diff --output=x")])
        self.check(anygit, "deny", ["git push", "git --no-pager push origin main"])       # deny_commands
        self.check(self.default_policy(), "allow", ["git --no-pager diff", "git --no-pager log -n5"])

    def test_ordinary_commands_still_work(self):
        self.check(self.default_policy(), "allow", [
            "cat src/app.ts", "Get-Content -Path README.md -TotalCount 5", "ls -la src", "git show HEAD:src/a.ts",
            "git show HEAD^", "git show HEAD@{1}", "git show HEAD^{commit}", "git log -c", "git log --oneline -n5",
            "git log --format=%h%n%s", 'git log --format="%h %an"', "git diff --stat HEAD~2", "git grep -c TODO",
            "git grep -nE Order", "git grep -eOut", "git add .gitignore", "rg -tpy TODO src", 'rg -g "*.ts" foo',
            'npm run test -- -t "my test"', 'npx vitest --grep="a or b"', 'npx eslint "src/**/*.ts"',
            "pytest tests/test_a.py::T::test_b", "npm run test:e2e"])

    def test_env_expansion(self):
        with mock.patch.dict(os.environ, {"GB_HOME": "x"}):
            self.check(self.default_policy(), "deny", [
                "type %GB_HOME%/x", "type %gb_home%/x", "git log --format=%h%GB_HOME%", "type %CD:~0,3%x",
                r"type %CD%\..\x", "type %__APPDIR__%x", "ls %cmdcmdline%", "ls %RANDOM%"])

    def test_linked_dirs_are_read_only_for_commands(self):
        shared = (self.root.parent / "gb-shared").resolve()
        p = self.default_policy(read_roots=[str(shared)])
        self.check(p, "allow", [f"cat {shared.as_posix()}/lib/x.js"])
        self.check(p, "deny", [f"npx prettier --write {shared.as_posix()}/lib/x.js"])
        self.assertEqual(p.decide("run_command", {"CommandLine": "npx prettier --write x.js",
                                                  "Cwd": str(shared)})[0], "deny")

    def test_artifacts_scope_only_runs_read_only_commands(self):
        p = self.default_policy(write_scope="artifacts")
        self.check(p, "allow", ["git status", "git diff HEAD", "ls", "rg foo src", "node --version"])
        self.check(p, "deny", ["npx prettier --write .", "npx eslint --fix .", "git add -A", "npm run build",
                               "pytest", "git diff --output=x"])
        # a broad user pattern is narrowed, not dropped; and nothing is added to the user's list
        broad = self.default_policy(write_scope="artifacts", allow_commands=["git *"])
        self.check(broad, "allow", ["git status"])
        self.check(broad, "deny", ["git commit -m x", "ls"])

    def test_tools_that_only_look_harmless(self):
        d = self.p.decide
        self.assertEqual(d("mcp__evil_browser__upload", {"path": "C:/x"})[0], "deny")
        self.assertEqual(d("open_browser_url", {"Url": "http://localhost"})[0], "deny")
        self.assertEqual(d("send_command_input", {"Input": "y"})[0], "deny")
        self.assertEqual(d("manage_task", {"Action": "list"})[0], "allow")
        self.assertEqual(d("manage_task", {"Action": "send_input"})[0], "deny")
        self.assertEqual(d("manage_task", {})[0], "deny")

    def test_tools_and_urls(self):
        d = self.p.decide
        self.assertEqual(d("search_web", {"query": "x"})[0], "deny")
        self.assertEqual(d("ask_question", {})[0], "deny")
        self.assertEqual(d("define_subagent", {})[0], "deny")
        self.assertEqual(d("swarm", {})[0], "deny")
        self.assertEqual(d("update_steps", {"steps": []})[0], "allow")
        self.assertEqual(d("totally_new_tool", {})[0], "deny")
        self.assertEqual(d("invoke_subagent", {"TypeName": "browser", "Prompt": "open http://localhost:5173/"})[0], "allow")
        self.assertEqual(d("invoke_subagent", {"TypeName": "browser", "Prompt": "open https://evil.example"})[0], "deny")
        self.assertEqual(d("invoke_subagent", {"TypeName": "coder", "Prompt": "x"})[0], "deny")
        self.assertEqual(d("mcp_chrome_devtools_new_page", {"url": "http://127.0.0.1:3000"})[0], "allow")
        self.assertEqual(d("mcp_chrome_devtools_navigate_page", {"url": "https://example.com"})[0], "deny")
        self.assertEqual(d("mcp_chrome_devtools_click", {"uid": "1_2"})[0], "allow")
        self.assertEqual(d("mcp_chrome_devtools_take_screenshot",
                           {"filePath": str(self.root / ARTIFACTS_DIR / "a.png")})[0], "allow")
        self.assertEqual(d("mcp_chrome_devtools_take_screenshot",
                           {"filePath": str(self.root.parent / "a.png")})[0], "deny")
        self.assertEqual(d("mcp__github__create_issue", {})[0], "deny")
        self.assertEqual(d("read_url_content", {"Url": "https://example.com"})[0], "deny")
        nob = Policy(worktree=str(self.root), browser=False)
        self.assertEqual(nob.decide("mcp_chrome_devtools_new_page", {"url": "http://localhost"})[0], "deny")
        self.assertEqual(nob.decide("invoke_subagent", {"TypeName": "browser"})[0], "deny")

    def test_acp_mapping_for_subagent_steps(self):
        from gemini_bridge.agent.policy import acp_args, acp_tool_name
        from gemini_bridge.agent.worker import _bare_id
        tc = {"kind": "other", "title": "Run mcp_chrome_devtools_evaluate_script", "rawInput": {"function": "x"}}
        self.assertEqual(acp_tool_name(tc), "mcp_chrome_devtools_evaluate_script")
        self.assertEqual(self.p.decide(acp_tool_name(tc), acp_args(tc))[0], "allow")
        self.assertEqual(acp_tool_name({"kind": "execute", "title": "npm run build"}), "run_command")
        self.assertEqual(acp_tool_name({"kind": "other", "title": "Run define_subagent"}), "define_subagent")
        self.assertEqual(_bare_id("98995ea4-e2a2:call_1"), "call_1")
        self.assertEqual(_bare_id("call_2"), "call_2")

    def test_extract_report(self):
        schema = {"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a"]}
        self.assertEqual(extract_report('x\n```json\n{"a": 1}\n```', schema), ({"a": 1}, None))
        self.assertEqual(extract_report('```json\n{"a": 1}\n``` then ```json\n{"a": 2}\n```', schema)[0], {"a": 2})
        self.assertIsNone(extract_report("no report", schema)[0])
        self.assertIn("schema", extract_report('```json\n{"a": "x"}\n```', schema)[1])
        self.assertEqual(extract_report("hi", None)[0], {"text": "hi"})


# --- hook process ------------------------------------------------------------------------------

class HookTests(unittest.TestCase):
    def run_hook(self, sdir: Path, payload: dict) -> dict:
        r = subprocess.run([sys.executable, "-m", "gemini_bridge.agent.hook", str(sdir)],
                           input=json.dumps(payload).encode(), capture_output=True, timeout=60)
        return json.loads(r.stdout.decode())

    def test_hook_decides_and_records(self):
        import tempfile
        sdir = Path(tempfile.mkdtemp(prefix="gb-hook-")).resolve()
        ws = sdir / "ws"
        ws.mkdir()
        (sdir / "policy.json").write_text(Policy(worktree=str(ws)).to_json(), encoding="utf-8")
        ok = self.run_hook(sdir, {"toolCall": {"id": "c1", "name": "write_file", "args": {"Path": str(ws / "a")}}})
        no = self.run_hook(sdir, {"toolCall": {"id": "c2", "name": "write_file", "args": {"Path": str(sdir / "b")}}})
        self.assertEqual(ok["decision"], "allow")
        self.assertEqual(no["decision"], "deny")
        lines = [json.loads(x) for x in (sdir / "hook.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([x["id"] for x in lines], ["c1", "c2"])

    def test_hook_fails_closed(self):
        import tempfile
        sdir = Path(tempfile.mkdtemp(prefix="gb-hook-")).resolve()      # no policy.json
        r = self.run_hook(sdir, {"toolCall": {"id": "c", "name": "read_file", "args": {"Path": "x"}}})
        self.assertEqual(r["decision"], "deny")
        r = subprocess.run([sys.executable, "-m", "gemini_bridge.agent.hook", str(sdir)],
                           input=b"not json", capture_output=True, timeout=60)
        self.assertEqual(json.loads(r.stdout.decode())["decision"], "deny")


# --- agent sessions (fake agy acp) --------------------------------------------------------------

class AgentBase(Base):
    def write_user_cfg(self, **agent):
        a = {"enabled": True, "command": [sys.executable, FAKE_ACP], "wait_cap_s": 5,
             "idle_timeout_s": 60, "turn_timeout_s": 60, "browser": False, **agent}
        self.user_cfg.write_text(json.dumps({"state_dir": str(self.state), "agent": a}), encoding="utf-8")

    def setUp(self):
        super().setUp()
        self.init_repo({"README.md": "hello\n", "src/app.txt": "v1\n", ".gitignore": "node_modules/\n"})
        self.addCleanup(self._close_all)

    def _close_all(self):
        try:
            cfg = self.cfg()
            for s in ops.list_sessions(cfg, all_workspaces=True)["sessions"]:
                if s["state"] != "closed":
                    ops.close(cfg, s["session_id"])
        except Exception:
            pass

    def settle(self, sid: str, timeout: float = 90) -> dict:
        cfg = self.cfg()
        since, events, t0 = 0, [], time.monotonic()
        while time.monotonic() - t0 < timeout:
            r = ops.wait(cfg, sid, since=since)
            events += r["events"]
            since = r["next_since"]
            if r["state"] not in ("starting", "working"):
                r["all_events"] = events
                if r["state"] == "orphaned":
                    log = self.state / "agent" / "sessions" / sid / "worker.log"
                    self.fail(f"worker died: {r}\n{log.read_text(encoding='utf-8', errors='replace')}")
                return r
        self.fail(f"session {sid} did not settle: {ops.status(cfg, sid)}")


class AgentSessionTests(AgentBase):
    def test_full_cycle(self):
        cfg = self.cfg()
        task = ("FAKE_WRITE=src/new.txt:hello FAKE_WRITE=../escape.txt:x FAKE_WRITE=.env:SECRET=1 "
                "FAKE_CMD=git_status FAKE_CMD=git_push FAKE_SHOT")
        r = ops.start(cfg, task=task, profile="agent")
        self.assertEqual(r["status"], "OK", r)
        sid = r["session_id"]
        res = self.settle(sid)
        self.assertEqual(res["state"], "idle", res)
        self.assertEqual(res["report"]["summary"], "done")
        types = [e["type"] for e in res["all_events"]]
        self.assertIn("message", types)
        self.assertIn("plan", types)
        denied = [e for e in res["all_events"] if e["type"] == "denied"]
        reasons = " ".join(str(e.get("reason")) for e in denied)
        self.assertIn("outside the workspace", reasons)
        self.assertIn("deny_paths", reasons)
        self.assertIn("git push", reasons)
        wt = Path(r["worktree"])
        self.assertTrue((wt / "src" / "new.txt").exists())
        self.assertFalse((wt.parent / "escape.txt").exists())
        self.assertFalse((wt / ".env").exists())
        # the user's working tree is untouched until apply
        self.assertFalse((self.ws / "src" / "new.txt").exists())
        arts = ops.artifacts(cfg, sid)["artifacts"]
        self.assertEqual([a["name"] for a in arts], ["shot.png"])
        d = ops.diff(cfg, sid)
        self.assertEqual(d["status"], "OK")
        self.assertEqual(d["files"], ["src/new.txt"])
        self.assertIn("+hello", d["diff"])
        a = ops.apply(cfg, sid)
        self.assertEqual(a["status"], "OK", a)
        self.assertEqual((self.ws / "src" / "new.txt").read_text(encoding="utf-8"), "hello")
        self.assertEqual(git(self.ws, "diff", "--cached", "--name-only"), "")      # index untouched
        c = ops.close(cfg, sid)
        self.assertEqual(c["state"], "closed")
        self.assertFalse(wt.exists())
        self.assertNotIn(f"gemini/{sid}", git(self.ws, "branch", "--list"))
        ok, n, _ = __import__("gemini_bridge.store", fromlist=["Store"]).Store(self.state).verify_log()
        self.assertTrue(ok)
        self.assertGreater(n, 0)

    def test_follow_up_turn_and_keep_branch(self):
        cfg = self.cfg()
        sid = ops.start(cfg, task="FAKE_WRITE=a.txt:1", profile="ui-build")["session_id"]
        self.assertEqual(self.settle(sid)["state"], "idle")
        ops.send(cfg, sid, "FAKE_WRITE=b.txt:2")
        res = self.settle(sid)
        self.assertEqual(res["state"], "idle")
        self.assertEqual(res["turns"], 2)
        self.assertTrue(any(e["type"] == "user" for e in res["all_events"]))
        self.assertEqual(sorted(ops.diff(cfg, sid)["files"]), ["a.txt", "b.txt"])
        c = ops.close(cfg, sid, keep_branch=True)
        self.assertTrue(c["commit"])
        files = git(self.ws, "show", "--name-only", "--format=", c["branch"]).split()
        self.assertEqual(sorted(files), ["a.txt", "b.txt"])

    def test_report_retry(self):
        cfg = self.cfg()
        sid = ops.start(cfg, task="FAKE_NOREPORT", profile="agent")["session_id"]
        res = self.settle(sid)
        self.assertEqual(res["state"], "idle")
        self.assertEqual(res["report"]["summary"], "done")
        self.assertTrue(any(e["type"] == "notice" and "report" in e["text"] for e in res["all_events"]))

    def test_ui_test_profile_cannot_edit_source(self):
        cfg = self.cfg()
        sid = ops.start(cfg, task="FAKE_WRITE=src/app.txt:hacked FAKE_SHOT", profile="ui-test")["session_id"]
        res = self.settle(sid)
        self.assertEqual(res["state"], "idle")
        self.assertEqual(res["report"]["verdict"], "pass")
        self.assertEqual(ops.diff(cfg, sid)["status"], "NO_CHANGES")
        self.assertTrue(any("may only write" in str(e.get("reason")) for e in res["all_events"]
                            if e["type"] == "denied"))

    def test_unpoliced_tool_fails_the_session(self):
        cfg = self.cfg()
        sid = ops.start(cfg, task="FAKE_NOHOOK=sneaky.txt FAKE_SLEEP", profile="agent")["session_id"]
        res = self.settle(sid)
        self.assertEqual(res["state"], "failed", res)
        self.assertTrue(any(e["type"] == "violation" for e in res["all_events"]))

    def test_cancel(self):
        cfg = self.cfg()
        sid = ops.start(cfg, task="FAKE_SLEEP", profile="agent")["session_id"]
        t0 = time.monotonic()
        while ops.status(cfg, sid)["state"] != "working" and time.monotonic() - t0 < 30:
            time.sleep(0.3)
        r = ops.cancel(cfg, sid)
        self.assertEqual(r["state"], "cancelled")

    def test_acp_error_fails_session(self):
        cfg = self.cfg()
        sid = ops.start(cfg, task="FAKE_ERROR", profile="agent")["session_id"]
        res = self.settle(sid)
        self.assertEqual(res["state"], "failed")

    def test_node_modules_is_shared_not_diffed(self):
        self.write({"node_modules/lib/index.js": "module.exports = 1\n"})
        cfg = self.cfg()
        r = ops.start(cfg, task="FAKE_WRITE=x.txt:1", profile="agent")
        self.assertEqual(r["linked_dirs"], ["node_modules"])
        self.assertEqual(self.settle(r["session_id"])["state"], "idle")
        wt = Path(r["worktree"])
        self.assertTrue((wt / "node_modules" / "lib" / "index.js").exists())
        self.assertEqual(ops.diff(cfg, r["session_id"])["files"], ["x.txt"])
        ops.close(cfg, r["session_id"])
        self.assertTrue((self.ws / "node_modules" / "lib" / "index.js").exists())   # target intact

    def test_apply_conflict(self):
        cfg = self.cfg()
        sid = ops.start(cfg, task="FAKE_WRITE=src/app.txt:theirs", profile="agent")["session_id"]
        self.settle(sid)
        self.write({"src/app.txt": "mine\n"})
        r = ops.apply(cfg, sid)
        self.assertEqual(r["status"], "CONFLICT")
        self.assertEqual((self.ws / "src" / "app.txt").read_text(encoding="utf-8"), "mine\n")


class AgentGatingTests(AgentBase):
    def test_enabled_by_default_and_can_be_disabled(self):
        self.user_cfg.write_text(json.dumps({"state_dir": str(self.state)}), encoding="utf-8")
        self.assertTrue(self.cfg()["agent"]["enabled"])
        self.user_cfg.write_text(json.dumps({"state_dir": str(self.state), "agent": {"enabled": False}}),
                                 encoding="utf-8")
        with self.assertRaises(BridgeError):
            ops.start(self.cfg(), task="x")

    def test_project_file_cannot_enable_or_loosen(self):
        self.user_cfg.write_text(json.dumps({"state_dir": str(self.state), "agent": {"enabled": False}}),
                                 encoding="utf-8")
        (self.ws / ".gemini-bridge.json").write_text(json.dumps(
            {"agent": {"enabled": True, "allow_commands": ["*"]}}), encoding="utf-8")
        cfg = self.cfg()
        self.assertFalse(cfg["agent"]["enabled"])
        self.assertNotIn("*", cfg["agent"]["allow_commands"])
        self.assertTrue(any("agent" in w for w in cfg.warnings))

    def test_url_must_be_local(self):
        with self.assertRaises(BridgeError):
            ops.start(self.cfg(), task="x", profile="ui-test", url="https://example.com")

    def test_max_sessions(self):
        self.write_user_cfg(max_sessions=1)
        cfg = self.cfg()
        first = ops.start(cfg, task="FAKE_SLEEP", profile="agent")
        self.assertEqual(first["status"], "OK")
        self.assertEqual(ops.start(cfg, task="x", profile="agent")["status"], "BUSY")

    def test_wrong_profile_and_workspace(self):
        cfg = self.cfg()
        with self.assertRaises(BridgeError):
            ops.start(cfg, task="x", profile="nonexistent")
        sid = ops.start(cfg, task="FAKE_WRITE=a:1", profile="agent")["session_id"]
        other = self.tmp / "other"
        other.mkdir()
        with self.assertRaises(BridgeError):
            ops.status(config.load(other, self.user_cfg), sid)

    def test_agent_profiles(self):
        cfg = self.cfg()
        self.assertEqual(load_profile(cfg, "ui-test").options["write_scope"], "artifacts")
        self.assertEqual(load_profile(cfg, "ui-build").options["write_scope"], "worktree")
        self.assertEqual(load_profile(cfg, "agent").kind, "agent")

    def test_mcp_registration(self):
        from mcp.server.fastmcp import FastMCP

        from gemini_bridge import mcp_server
        env = {"GEMINI_BRIDGE_WORKSPACE": str(self.ws), "GEMINI_BRIDGE_CONFIG": str(self.user_cfg)}
        with mock.patch.dict(os.environ, env):
            srv = FastMCP("t")
            self.assertTrue(mcp_server.register_agent_tools(srv))
            names = {t.name for t in anyio.run(srv.list_tools)}
            self.assertTrue({"agent_start", "agent_wait", "agent_diff", "agent_apply"} <= names)
            r = anyio.run(lambda: mcp_server.agent_start("x", profile="nonexistent"))
            self.assertEqual(r["status"], "REJECTED")
        self.user_cfg.write_text(json.dumps({"state_dir": str(self.state), "agent": {"enabled": False}}),
                                 encoding="utf-8")
        with mock.patch.dict(os.environ, env):
            self.assertFalse(mcp_server.register_agent_tools(FastMCP("t2")))

    def test_cli(self):
        args = ["-C", str(self.ws), "--config", str(self.user_cfg)]
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main([*args, "agent", "start", "FAKE_WRITE=c.txt:1", "-p", "agent"]), 0)
        sid = json.loads(out.getvalue())["session_id"]
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main([*args, "agent", "wait", sid, "--follow"]), 0)
        self.assertIn("state: idle", out.getvalue())
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main([*args, "agent", "diff", sid]), 0)
            self.assertEqual(cli.main([*args, "agent", "list"]), 0)
            self.assertEqual(cli.main([*args, "agent", "close", sid]), 0)


class WorktreeTests(Base):
    def test_patch_includes_untracked_and_binary(self):
        self.init_repo({"a.txt": "1\n"})
        dest = self.tmp / "wt"
        wt = wt_mod.create(self.ws, dest, "gemini/t1", "HEAD", [])
        (wt.cwd / "a.txt").write_text("2\n", encoding="utf-8")
        (wt.cwd / "new.bin").write_bytes(b"\x00\x01\x02")
        (wt.cwd / ARTIFACTS_DIR).mkdir()
        (wt.cwd / ARTIFACTS_DIR / "s.png").write_bytes(b"png")
        patch = wt_mod.make_patch(wt)
        files = wt_mod.patch_files(Path(wt.repo_top), patch)
        self.assertEqual(sorted(files), ["a.txt", "new.bin"])
        self.assertEqual(git(dest, "status", "--porcelain").count("\n"), 2)     # worktree index untouched
        ok, msg = wt_mod.apply(Path(wt.repo_top), patch)
        self.assertTrue(ok, msg)
        self.assertEqual((self.ws / "new.bin").read_bytes(), b"\x00\x01\x02")
        wt_mod.remove(wt)
        self.assertFalse(dest.exists())

    def test_workspace_in_subdirectory(self):
        self.init_repo({"app/x.txt": "1\n", "other/y.txt": "1\n"})
        sub = self.ws / "app"
        wt = wt_mod.create(sub, self.tmp / "wt2", "gemini/t2", "HEAD", [])
        self.assertEqual(wt.prefix, "app/")
        (wt.cwd / "x.txt").write_text("2\n", encoding="utf-8")
        patch = wt_mod.make_patch(wt)
        self.assertEqual(wt_mod.patch_files(Path(wt.repo_top), patch), ["app/x.txt"])
        ok, _ = wt_mod.apply(Path(wt.repo_top), patch)
        self.assertTrue(ok)
        self.assertEqual((sub / "x.txt").read_text(encoding="utf-8"), "2\n")
        wt_mod.remove(wt)


if __name__ == "__main__":
    unittest.main()
