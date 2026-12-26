"""Offline tests for the agent worker's reliability: file races, hook log, startup, idle exit, cleanup.

Run:  python -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from gemini_bridge import BridgeError, proc, store
from gemini_bridge.agent import ops, worktree as wt_mod
from gemini_bridge.agent.acp import AcpError
from gemini_bridge.agent.browser import BrowserHost
from gemini_bridge.agent.policy import ARTIFACTS_DIR
from gemini_bridge.agent.session import Session, pid_fields
from gemini_bridge.agent.worker import StartupError, Worker

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_agent import AgentBase  # noqa: E402
from test_bridge import Base, git  # noqa: E402

PY = Path(sys.executable).as_posix()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def hook_line(i, decision="allow", name="write_file", **args) -> str:
    return json.dumps({"decision": decision, "id": i, "name": name, "reason": "r", "args": args}) + "\n"


# --- files -------------------------------------------------------------------------------------

class FileRaceTests(Base):
    def session(self) -> Session:
        s = Session(self.tmp, "a-1")
        s.inbox.mkdir(parents=True)
        store.atomic_write_json(s.meta_path, {"state": "idle", "pad": "x" * 3000})
        return s

    def test_meta_reads_survive_concurrent_writes(self):
        s = self.session()
        errors, stop = [], time.monotonic() + 2

        def loop(fn):
            while time.monotonic() < stop:
                try:
                    fn()
                except Exception as e:  # noqa: BLE001
                    errors.append(repr(e))
                time.sleep(0.001)           # still hundreds of times busier than a real session
        ts = [threading.Thread(target=loop, args=(f,)) for f in
              (s.read, s.read, lambda: store.atomic_write_json(s.meta_path, {"pad": "y" * 3000}))]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(errors, [])

    def test_inbox_delivers_each_message_once_without_errors(self):
        s = self.session()
        errors, sent, got = [], [], []
        done = threading.Event()

        def post():
            for i in range(300):
                try:
                    s.post("message", text=str(i))
                    sent.append(str(i))
                except Exception as e:  # noqa: BLE001
                    errors.append(repr(e))
            done.set()
        t = threading.Thread(target=post)
        t.start()
        while not done.is_set():
            got += [m["text"] for m in s.take_inbox()]
        got += [m["text"] for m in s.take_inbox()]
        t.join()
        self.assertEqual(errors, [])
        self.assertEqual(sorted(got), sorted(sent))

    def test_inbox_ignores_half_written_files(self):
        s = self.session()
        with mock.patch.object(store.os, "replace", side_effect=lambda *_: self.assertEqual(s.take_inbox(), [])):
            s.post("message", text="x")

    def test_a_fresh_heartbeat_does_not_hide_a_dead_worker(self):
        s = self.session()
        p = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
        s.update(state="working", heartbeat_ts=time.time(), worker_pid=p.pid)
        self.assertTrue(s.worker_alive())
        p.communicate(b"\n")
        self.assertFalse(s.worker_alive())
        self.assertEqual(s.effective_state(), "orphaned")

    def test_only_the_current_worker_may_update(self):
        s = self.session()
        s.update(worker_token="new", worker_pid=2, heartbeat_ts=1.0)
        s.update_as("old", worker_pid=None, heartbeat_ts=None)
        self.assertEqual(s.read()["worker_pid"], 2)
        s.update_as("new", worker_pid=None)
        self.assertIsNone(s.read()["worker_pid"])


# --- the worker, without a running agy ------------------------------------------------------------

class WorkerUnitTests(AgentBase):
    def worker(self, **kw) -> Worker:
        with mock.patch.object(ops, "spawn_worker"):
            sid = ops.start(self.cfg(), task="t", **{"profile": "agent", **kw})["session_id"]
        return Worker(self.state, sid)

    def events(self, w: Worker, kind: str) -> list[dict]:
        return [e for e in w.s.read_events() if e["type"] == kind]

    def test_half_written_hook_line_is_not_lost(self):
        w = self.worker()
        log, line = w.s.dir / "hook.jsonl", hook_line("c1").encode()
        log.write_bytes(line[:20])
        self.assertFalse(w._hook_saw("c1"))
        with open(log, "ab") as f:
            f.write(line[20:])
        self.assertTrue(w._hook_saw("conv:c1"))

    def test_denials_are_reported_once(self):
        w = self.worker()
        log = w.s.dir / "hook.jsonl"
        log.write_text("".join(hook_line(f"d{i}", "deny") for i in range(10)), encoding="utf-8")
        ts = [threading.Thread(target=w._drain_hook_log) for _ in range(4)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(len(self.events(w, "denied")), 10)
        self.assertEqual(w.s.read()["denied_count"], 10)
        # a worker that resumes the session continues where the last one stopped
        with open(log, "a", encoding="utf-8") as f:
            f.write(hook_line("s", name="invoke_subagent"))
        w._drain_hook_log()
        w2 = Worker(self.state, w.s.id)
        w2._drain_hook_log()
        self.assertEqual(w2.s.read()["denied_count"], 10)
        self.assertFalse(w2._subagent_live)
        self.assertTrue(w2._hook_saw("d3"))           # still knows the old steps were checked

    def test_acp_file_requests_are_refused(self):
        w = self.worker()
        w._prepare_profile()
        for m in ("fs/read_text_file", "fs/write_text_file"):
            with self.assertRaises(AcpError) as cm:
                w.on_request(m, {"path": str(w.wt.cwd / "README.md"), "content": "x"})
            self.assertEqual(cm.exception.code, -32601)

    def test_harvest_keeps_same_named_files_and_refreshes(self):
        w = self.worker()
        a = w.wt.cwd / ARTIFACTS_DIR
        for d in ("mobile", "desktop"):
            (a / d).mkdir(parents=True)
            (a / d / "home.png").write_text(d[:4], encoding="utf-8")
        (a / "top.png").write_text("1111", encoding="utf-8")
        w._harvest()
        self.assertEqual(sorted(p.name for p in w.s.artifacts.iterdir()),
                         ["desktop__home.png", "mobile__home.png", "top.png"])
        time.sleep(0.05)
        (a / "top.png").write_text("2222", encoding="utf-8")        # retaken, same size
        w._harvest()
        self.assertEqual((w.s.artifacts / "top.png").read_text(encoding="utf-8"), "2222")

    def test_idle_waits_for_queued_messages(self):
        w = self.worker()
        w.set_state("working")
        w.s.post("message", text="more")
        w._set_idle()
        self.assertEqual(w.s.read()["state"], "working")
        w.s.take_inbox()
        w._set_idle()
        self.assertEqual(w.s.read()["state"], "idle")

    def test_wait_ignores_turn_end_until_the_state_settles(self):
        w = self.worker()
        w.s.update(state="working", heartbeat_ts=time.time())
        w.ev.emit("turn_end", stop_reason="end_turn")
        r = ops.wait(self.cfg(), w.s.id, timeout_s=1.5)
        self.assertGreaterEqual(r["waited_s"], 1.4)
        w.s.update(state="idle")
        self.assertLess(ops.wait(self.cfg(), w.s.id, timeout_s=5)["waited_s"], 1)

    def test_cancel_while_waiting_for_the_browser_subagent_sticks(self):
        w = self.worker()
        w.client, w.acp_sid, w._subagent_live = mock.Mock(), "s", True
        w.client.request.return_value = {"stopReason": "end_turn"}
        w._harvest = lambda: w.s.post("cancel")         # arrives after the turn, during the wait
        w._run_turn("x")
        self.assertEqual(w.s.read()["state"], "cancelled")

    def test_missing_chrome_is_fatal_only_for_browser_profiles(self):
        self.write_user_cfg(browser=True, browser_executable=str(self.tmp / "nope.exe"))
        d = self.tmp / "cfgdir" / "profiles" / "audit"
        d.mkdir(parents=True)
        (d / "profile.json").write_text(json.dumps({"kind": "agent", "write_scope": "artifacts"}), encoding="utf-8")
        (d / "prompt.md").write_text("{task} {nonce}", encoding="utf-8")
        w = self.worker(profile="audit")
        w._prepare_profile()
        w._start_browser()
        self.assertFalse(self.events(w, "browser")[0]["ok"])
        w = self.worker(profile="ui-test")
        w._prepare_profile()
        with self.assertRaises(StartupError):
            w._start_browser()
        w._resuming = True
        w._start_browser()

    def test_serve_must_really_be_ours(self):
        with socket.socket() as other:
            other.bind(("127.0.0.1", 0))
            other.listen()
            url = f"http://127.0.0.1:{other.getsockname()[1]}/"
            w = self.worker(serve="npm run dev", url=url)
            with self.assertRaisesRegex(StartupError, "another program"):
                w._start_server(dict(os.environ))
        self.assertIsNone(w.server)

    def test_serve_without_url_that_exits_at_once(self):
        w = self.worker()
        w.meta["serve"] = f"{PY} -c raise(SystemExit(3))"
        with self.assertRaisesRegex(StartupError, "code 3"):
            w._start_server(dict(os.environ))
        w._resuming = True              # a follow-up may not need the app, and failed is final
        w._start_server(dict(os.environ))

    def test_stop_kills_every_recorded_process(self):
        w = self.worker()
        w.s.update(agent_pid=11, chrome_pid=12, serve_pid=13, worker_pid=14, heartbeat_ts=None)
        with mock.patch.object(ops.proc, "kill_tree") as kill, \
                mock.patch.object(ops.proc, "pid_alive", side_effect=[True] * 4 + [False] * 4):
            ops._stop_worker(w.s, "close")
        self.assertEqual([c.args[0] for c in kill.call_args_list], [11, 12, 13, 14])
        self.assertFalse(any(w.s.read()[k] for k in ops.PID_KEYS))

    @unittest.skipUnless(os.name == "nt", "on POSIX kill_tree only hits process group leaders")
    def test_stop_spares_a_process_that_reused_a_recorded_pid(self):
        w = self.worker()
        p = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
        try:
            real = ops.proc.start_time(p.pid)
            w.s.update(serve_pid=p.pid, serve_pid_started=real - 1)        # recorded for an earlier process
            ops._stop_worker(w.s, "close")
            self.assertIsNone(p.poll())
            w.s.update(serve_pid=p.pid, serve_pid_started=real)
            ops._stop_worker(w.s, "close")
            self.assertIsNotNone(p.wait(timeout=10))
        finally:
            p.kill()
            p.stdin.close()


    def test_session_timeout_while_waiting_for_the_browser_subagent(self):
        w = self.worker()
        w.client, w.acp_sid, w._subagent_live = mock.Mock(), "s", True
        w.client.request.return_value = {"stopReason": "end_turn"}
        w._harvest = lambda: setattr(w, "created_ts", 0)        # time runs out during the wait
        w._run_turn("x")
        self.assertEqual(w.s.read()["state"], "timed_out")
        self.assertEqual(w.client.request.call_count, 1)        # no second prompt
        self.assertTrue(w.stop.is_set())


class ProcTests(unittest.TestCase):
    def spawn(self, code: str) -> subprocess.Popen:
        kw = {} if os.name == "nt" else {"start_new_session": True}
        p = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, **kw)
        self.addCleanup(lambda: (p.kill(), p.communicate()))
        return p

    @unittest.skipUnless(os.name == "nt", "taskkill is Windows only")
    def test_kill_tree_works_without_taskkill(self):
        for failure in ({"return_value": mock.Mock(returncode=1)}, {"side_effect": FileNotFoundError()},
                        {"side_effect": subprocess.TimeoutExpired("taskkill", 30)}):
            p = self.spawn("import subprocess, sys\n"
                           "c = subprocess.Popen([sys.executable, '-c', 'input()'], stdin=subprocess.PIPE)\n"
                           "print(c.pid, flush=True)\ninput()")
            child = int(p.stdout.readline())
            born = proc.start_time(child)
            with mock.patch.object(proc.subprocess, "run", **failure):
                proc.kill_tree(p.pid)
            p.wait(timeout=5)
            t0 = time.monotonic()
            while proc.pid_alive(child, born) and time.monotonic() - t0 < 5:
                time.sleep(0.05)
            self.assertFalse(proc.pid_alive(child, born), failure)

    @unittest.skipUnless(os.name == "nt", "pid 4 is the Windows kernel")
    def test_a_process_we_may_not_inspect_is_not_ours(self):
        self.assertTrue(proc.pid_alive(4))
        self.assertFalse(proc.pid_alive(4, 1))

    def test_an_exited_child_is_not_alive(self):
        p = self.spawn("input()")
        self.assertTrue(proc.pid_alive(p.pid))
        p.stdin.write(b"\n")
        p.stdin.flush()
        t0 = time.monotonic()
        while proc.pid_alive(p.pid) and time.monotonic() - t0 < 5:      # nobody calls p.wait()
            time.sleep(0.05)
        self.assertFalse(proc.pid_alive(p.pid))


class BrowserArgsTests(unittest.TestCase):
    def test_allowed_hosts_skip_the_proxy_and_the_resolver_block(self):
        a = BrowserHost("chrome", Path("h"), ["localhost", "127.0.0.1", "[::1]", "app.test"]).args()
        self.assertIn("--proxy-bypass-list=localhost,127.0.0.1,[::1],app.test", a)
        rules = next(x for x in a if x.startswith("--host-resolver-rules="))
        for h in ("localhost", "127.0.0.1", "::1", "[::1]", "app.test"):
            self.assertIn(f", EXCLUDE {h}", rules)


# --- whole sessions against the fake agy ------------------------------------------------------------

class LifecycleTests(AgentBase):
    def wait_worker_gone(self, sid: str) -> None:
        t0 = time.monotonic()
        while ops.status(self.cfg(), sid)["worker_running"]:
            self.assertLess(time.monotonic() - t0, 30)
            time.sleep(0.1)

    def test_report_retry_is_one_turn(self):
        cfg = self.cfg()
        sid = ops.start(cfg, task="FAKE_NOREPORT", profile="agent")["session_id"]
        res = self.settle(sid)
        types = [e["type"] for e in res["all_events"]]
        self.assertEqual((types.count("subturn_end"), types.count("turn_end"), res["turns"]), (1, 1, 1))

    def test_resume_does_not_repeat_denials(self):
        self.write_user_cfg(idle_timeout_s=1)
        cfg = self.cfg()
        sid = ops.start(cfg, task="FAKE_WRITE=.env:1 FAKE_WRITE=../e:1", profile="agent")["session_id"]
        self.assertEqual(self.settle(sid)["denied_count"], 2)
        self.wait_worker_gone(sid)
        self.assertTrue(ops.send(cfg, sid, "hello")["worker_restarted"])
        res = self.settle(sid)
        self.assertEqual((res["state"], res["denied_count"], res["turns"]), ("idle", 2, 2))
        events = Session(self.state / "agent", sid).read_events()
        self.assertTrue(any(e["type"] == "resumed" for e in events))
        self.assertNotIn("REPLAYED", json.dumps(events))

    def test_messages_sent_around_the_idle_exit_all_arrive(self):
        self.write_user_cfg(idle_timeout_s=1)
        cfg = self.cfg()
        sid = ops.start(cfg, task="x", profile="agent")["session_id"]
        self.settle(sid)
        for i, delay in enumerate((0.9, 1.2, 1.5, 1.8)):
            time.sleep(delay)
            ops.send(cfg, sid, f"msg{i}")
            self.assertEqual(self.settle(sid)["state"], "idle")
        users = [e["text"] for e in Session(self.state / "agent", sid).read_events() if e["type"] == "user"]
        self.assertEqual(users, [f"msg{i}" for i in range(4)])

    def test_resuming_after_a_crash_kills_what_the_worker_left_behind(self):
        cfg = self.cfg()
        sid = ops.start(cfg, task="x", profile="agent")["session_id"]
        self.settle(sid)
        s = Session(self.state / "agent", sid)
        old = s.read()
        os.kill(old["worker_pid"], signal.SIGTERM)              # only the worker: agy loses its parent
        self.wait_worker_gone(sid)
        kw = {} if os.name == "nt" else {"start_new_session": True}
        server = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], **kw)
        self.addCleanup(server.kill)
        s.update(**pid_fields("serve_pid", server.pid))
        self.assertTrue(ops.send(cfg, sid, "hello")["worker_restarted"])
        self.assertIsNotNone(server.wait(timeout=5))
        self.assertFalse(proc.pid_alive(old["agent_pid"], old["agent_pid_started"]))
        self.assertEqual(self.settle(sid)["state"], "idle")

    def test_broken_serve_fails_before_agy_starts(self):
        self.write_user_cfg(allow_serve_commands=["no-such-program-xyz"], serve_ready_timeout_s=5)
        cfg = self.cfg()
        sid = ops.start(cfg, task="x", profile="agent", serve="no-such-program-xyz",
                        url=f"http://127.0.0.1:{free_port()}/")["session_id"]
        res = self.settle(sid)
        self.assertEqual((res["state"], res["turns"]), ("failed", 0))
        self.assertIn("serve", res["error"])
        self.assertFalse((Session(self.state / "agent", sid).dir / "agy-stderr.log").exists())

    def test_serve_runs_and_is_stopped(self):
        port = free_port()
        serve = f"{Path(sys.executable).stem} -m http.server {port} --bind 127.0.0.1"
        self.write_user_cfg(allow_serve_commands=[f"{Path(sys.executable).stem} -m http.server *"])
        cfg = self.cfg()
        with mock.patch.dict(os.environ, {"PATH": str(Path(sys.executable).parent) + os.pathsep
                                          + os.environ["PATH"]}):
            sid = ops.start(cfg, task="x", profile="agent", serve=serve,
                            url=f"http://127.0.0.1:{port}/")["session_id"]
            res = self.settle(sid)
        self.assertEqual(res["state"], "idle", res)
        self.assertTrue(Session(self.state / "agent", sid).read()["serve_pid"])
        ops.close(cfg, sid)
        time.sleep(0.5)
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=1)


class ServeAndApplyTests(AgentBase):
    def test_serve_is_validated_before_anything_is_created(self):
        cfg = self.cfg()
        for bad in ("calc", "npm run dev; calc", "npm run dev && calc", "node -e x", "../x.cmd", "npm install",
                    f"python -m http.server -d {self.ws.as_posix()}", "python -m http.server -d ../.."):
            with self.assertRaisesRegex(BridgeError, "serve", msg=bad):
                ops.start(cfg, task="x", profile="ui-test", serve=bad)
        self.assertEqual(ops.list_sessions(cfg)["sessions"], [])
        for ok in ("npm run dev", "npm start", "pnpm dev", "yarn dev", "npx vite --port 3000", "uvicorn app:app",
                   "npm run dev -- --port=3000", "python -m http.server 8000"):
            ops._check_serve(cfg, cfg["agent"], ok)

    def test_serve_patterns_do_not_reach_gemini(self):
        self.assertNotIn("uvicorn *", self.cfg()["agent"]["allow_commands"])

    def session(self) -> tuple[str, Path]:
        with mock.patch.object(ops, "spawn_worker"):
            r = ops.start(self.cfg(), task="t", profile="agent")
        Session(self.state / "agent", r["session_id"]).update(state="idle")
        return r["session_id"], Path(r["worktree"])

    def test_apply_refuses_submodules(self):
        sid, wt = self.session()
        sub = wt / "sub"
        sub.mkdir()
        git(sub, "init", "-q")
        git(sub, "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "x", "--allow-empty")
        r = ops.apply(self.cfg(), sid)
        self.assertEqual(r["status"], "REJECTED", r)
        self.assertIn("sub", r["error"])

    def test_apply_refuses_symlinks(self):
        sid, wt = self.session()
        try:
            os.symlink("/etc/passwd", wt / "link")
        except OSError:
            self.skipTest("symlinks are not available here")
        git(wt, "config", "core.symlinks", "true")
        self.assertEqual(ops.apply(self.cfg(), sid)["status"], "REJECTED")

    def test_link_modes(self):
        raw = (b":100644 120000 aa bb T\0f\0:120000 120000 aa bb M\0retargeted\0:000000 160000 0 bb A\0sub\0"
               b":100644 100644 aa bb M\0plain\0:120000 000000 aa 0 D\0gone\0:120000 100644 aa bb T\0nolink\0")
        self.assertEqual(wt_mod.link_paths(raw), ["f", "retargeted", "sub"])


if __name__ == "__main__":
    unittest.main()
