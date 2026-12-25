"""Windows 호환 프로세스 제어, swarm_ui 터미널/경로/서버 헬퍼 및 PyInstaller frozen 지원 단위 테스트."""
import ast
import contextlib
import importlib.util
import io
import json
import os
import queue
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.request import Request, urlopen

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

_OWN_TMP_HOME = None
_ORIG_HOME = os.environ.get("HOME")
if "swarm_ui" not in sys.modules:
    _OWN_TMP_HOME = tempfile.mkdtemp(prefix="swarm-win-home-")
    os.environ["HOME"] = _OWN_TMP_HOME

import swarm  # noqa: E402
import swarm_ui  # noqa: E402

GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
}


def tearDownModule():
    if _OWN_TMP_HOME:
        shutil.rmtree(_OWN_TMP_HOME, ignore_errors=True)
        if _ORIG_HOME is not None:
            os.environ["HOME"] = _ORIG_HOME


def _init_git_repo(repo):
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, env=GIT_ENV, check=True, capture_output=True)
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, env=GIT_ENV, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, env=GIT_ENV, check=True, capture_output=True)


def _load_swarm_ui_copy(mod_name):
    spec = importlib.util.spec_from_file_location(mod_name, str(ROOT_DIR / "swarm_ui.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@contextlib.contextmanager
def _mock_windows_env(extra_env=None):
    # macOS/Linux에서 os.name을 'nt'로 바꾸면 pathlib.Path()가 WindowsPath 인스턴스화를 시도해
    # NotImplementedError를 내므로 기본 윈도우 분기 모킹은 sys.platform='win32'를 쓴다.
    env_delta = dict(extra_env or {})
    with mock.patch.object(sys, "platform", "win32"):
        if env_delta:
            with mock.patch.dict(os.environ, env_delta, clear=False):
                yield
        else:
            yield


@contextlib.contextmanager
def _mock_posix_env():
    with mock.patch.object(sys, "platform", "darwin"):
        yield


@contextlib.contextmanager
def _without_posix_kill():
    """Windows 런타임처럼 os.killpg, signal.SIGKILL, signal.SIGHUP이 아예 없는 상태를 재현한다."""
    saved_sig = {}
    for name in ("SIGKILL", "SIGHUP"):
        if hasattr(signal, name):
            saved_sig[name] = getattr(signal, name)
            delattr(signal, name)
    had_killpg = hasattr(os, "killpg")
    orig_killpg = getattr(os, "killpg", None)
    if had_killpg:
        delattr(os, "killpg")
    try:
        yield
    finally:
        for name, val in saved_sig.items():
            setattr(signal, name, val)
        if had_killpg:
            setattr(os, "killpg", orig_killpg)


class _CapturableStringIO:
    def __init__(self):
        self.data = ""
        self.closed = False

    def write(self, s):
        if self.closed:
            raise OSError("closed")
        self.data += s
        return len(s)

    def flush(self):
        pass

    def close(self):
        self.closed = True


class _BlockingTextStream:
    """kill/terminate가 불릴 때까지 읽기를 블로킹해 타임아웃 경로를 재현한다."""
    def __init__(self, initial=""):
        self._initial = initial
        self._yielded = False
        self.done = threading.Event()

    def __iter__(self):
        if self._initial and not self._yielded:
            self._yielded = True
            yield self._initial
        self.done.wait(timeout=3.0)


class _FakeTextPopen:
    def __init__(self, pid=4242, rc=0, out="", err="", hang=False):
        self.pid = pid
        self._rc = rc
        self._hang = hang
        self._alive = True
        self.killed = 0
        self.terminated = 0
        self.stdin = _CapturableStringIO()
        if hang:
            self.stdout = _BlockingTextStream(out)
            self.stderr = _BlockingTextStream(err)
        else:
            self.stdout = io.StringIO(out)
            self.stderr = io.StringIO(err)
            self._alive = False

    def poll(self):
        return None if self._alive else self._rc

    def release(self):
        self._alive = False
        if self._hang:
            self.stdout.done.set()
            self.stderr.done.set()

    def kill(self):
        self.killed += 1
        self._rc = -9
        self.release()

    def terminate(self):
        self.terminated += 1
        self._rc = -15
        self.release()

    def wait(self, timeout=None):
        if self._hang and self._alive:
            raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout or 0)
        return self._rc


class _FakeByteOutStream:
    def __init__(self, initial=b""):
        self.q = queue.Queue()
        self.closed = False
        if initial:
            self.q.put(initial)

    def push(self, b):
        if not self.closed:
            self.q.put(b)

    def read1(self, n=4096):
        if self.closed and self.q.empty():
            return b""
        try:
            item = self.q.get(timeout=2.0)
        except queue.Empty:
            return b""
        if item is None:
            return b""
        return item[:n]

    read = read1

    def close(self):
        if not self.closed:
            self.closed = True
            self.q.put(None)


class _FakeByteInStream:
    def __init__(self, out_stream):
        self.out = out_stream
        self.written = bytearray()
        self.closed = False

    def write(self, b):
        if self.closed:
            raise OSError("stdin closed")
        self.written += b
        self.out.push(b"echo:" + b)
        return len(b)

    def flush(self):
        if self.closed:
            raise OSError("stdin closed")

    def close(self):
        self.closed = True


class _FakeCmdProc:
    def __init__(self, pid=7777, banner=b"Microsoft Windows\r\nC:\\repo>"):
        self.pid = pid
        self._alive = True
        self.killed = 0
        self.terminated = 0
        self.stdout = _FakeByteOutStream(banner)
        self.stdin = _FakeByteInStream(self.stdout)

    def poll(self):
        return None if self._alive else 0

    def terminate(self):
        self.terminated += 1
        self._alive = False
        self.stdout.close()

    def kill(self):
        self.killed += 1
        self._alive = False
        self.stdout.close()

    def wait(self, timeout=None):
        if self._alive:
            raise subprocess.TimeoutExpired("cmd.exe", timeout or 0)
        return 0


class StdlibAndSyntaxTest(unittest.TestCase):
    def test_py39_syntax_and_no_pywebview_import(self):
        for fname in ("swarm.py", "swarm_ui.py"):
            src = (ROOT_DIR / fname).read_text(encoding="utf-8")
            tree = ast.parse(src, filename=fname, feature_version=(3, 9))
            imported = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        imported.add(alias.name.split(".")[0])
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imported.add(node.module.split(".")[0])
            self.assertNotIn("webview", imported, f"{fname} must not import webview")
            self.assertNotIn("pywebview", imported, f"{fname} must not import pywebview")


class SwarmProcessWinCompatTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="swarm-proc-test-")).resolve()
        self.settings = self.tmp / "settings.json"
        self.settings.write_text(json.dumps({"full": True}), encoding="utf-8")

    def tearDown(self):
        swarm.PROCS.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_sh_windows_flags_and_which_resolution(self):
        calls = []

        def fake_popen(cmd, **kw):
            calls.append((cmd, kw))
            return _FakeTextPopen(pid=1111, rc=0, out="v1.0\n")

        with _mock_windows_env(), \
                mock.patch.object(swarm.shutil, "which", return_value=r"C:\Users\me\AppData\Roaming\npm\claude.cmd") as m_which, \
                mock.patch.object(swarm.subprocess, "Popen", side_effect=fake_popen):
            rc, out, err = swarm.sh(["claude", "--version"], self.tmp)

        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "v1.0")
        self.assertEqual(err, "")
        m_which.assert_called_with("claude")
        cmd, kw = calls[0]
        self.assertEqual(cmd, [r"C:\Users\me\AppData\Roaming\npm\claude.cmd", "--version"])
        self.assertNotIn("start_new_session", kw)
        expected_flags = swarm.WIN_CREATE_NEW_PROCESS_GROUP | swarm.WIN_CREATE_NO_WINDOW
        self.assertEqual(kw.get("creationflags"), expected_flags)

    def test_sh_posix_uses_start_new_session(self):
        calls = []

        def fake_popen(cmd, **kw):
            calls.append((cmd, kw))
            return _FakeTextPopen(pid=2222, rc=0, out="ok\n")

        with _mock_posix_env(), \
                mock.patch.object(swarm.shutil, "which", return_value="/usr/local/bin/claude"), \
                mock.patch.object(swarm.subprocess, "Popen", side_effect=fake_popen):
            rc, out, _ = swarm.sh(["claude", "--version"], self.tmp)

        self.assertEqual(rc, 0)
        self.assertEqual(calls[0][0], ["/usr/local/bin/claude", "--version"])
        self.assertIs(calls[0][1].get("start_new_session"), True)
        self.assertNotIn("creationflags", calls[0][1])

    def test_clis_and_gh_with_cmd_bat_wrappers_and_elevate(self):
        wrappers = {
            "claude": r"C:\npm\claude.cmd",
            "codex": r"C:\npm\codex.cmd",
            "agy": r"C:\tools\agy.bat",
            "grok": r"C:\tools\grok.cmd",
            "gh": r"C:\Program Files\GitHub CLI\gh.bat",
        }
        outputs = {
            wrappers["claude"]: '{"type":"result","status":"SUCCESS","result":"ans-claude"}\n',
            wrappers["codex"]: '{"type":"item.completed","item":{"type":"agent_message","text":"ans-codex"}}\n',
            wrappers["agy"]: '{"status":"SUCCESS","response":"ans-agy"}\n',
            wrappers["grok"]: '{"status":"SUCCESS","text":"ans-grok"}\n',
            wrappers["gh"]: "Logged in to github.com\n",
        }
        recorded = []

        def fake_popen(cmd, **kw):
            recorded.append((list(cmd), dict(kw)))
            return _FakeTextPopen(pid=3000 + len(recorded), rc=0, out=outputs.get(cmd[0], ""))

        auth_ok = {c: ("ok", "구독") for c in swarm.CLIS}
        with _mock_windows_env(), \
                mock.patch.object(swarm, "SETTINGS", self.settings), \
                mock.patch.dict(swarm.AUTH, auth_ok, clear=True), \
                mock.patch.object(swarm.quota, "busy", side_effect=lambda *_: contextlib.nullcontext()), \
                mock.patch.object(swarm.quota, "after_call"), \
                mock.patch.object(swarm.shutil, "which", side_effect=lambda name, **_: wrappers.get(name)), \
                mock.patch.object(swarm.subprocess, "Popen", side_effect=fake_popen):
            r_claude = swarm.call("opus", "hello", self.tmp, self.tmp / "logs" / "c.log", write=True, schema=None)
            r_codex = swarm.call("astra", "hello", self.tmp, self.tmp / "logs" / "x.log", write=True, schema=None)
            r_agy = swarm.call("neon", "hello", self.tmp, self.tmp / "logs" / "a.log", write=False, schema=None)
            r_grok = swarm.call("grok", "hello", self.tmp, self.tmp / "logs" / "g.log", write=False, schema=None)
            gh_ok = swarm.github_ready(self.tmp)

        self.assertEqual(r_claude, "ans-claude")
        self.assertEqual(r_codex, "ans-codex")
        self.assertEqual(r_agy, "ans-agy")
        self.assertEqual(r_grok, "ans-grok")
        self.assertTrue(gh_ok)
        self.assertEqual(len(recorded), 5)

        expected_flags = swarm.WIN_CREATE_NEW_PROCESS_GROUP | swarm.WIN_CREATE_NO_WINDOW
        for cmd, kw in recorded:
            self.assertNotIn("start_new_session", kw)
            self.assertEqual(kw.get("creationflags"), expected_flags)

        # 1) claude (.cmd) + model + elevate()
        c_cmd = recorded[0][0]
        self.assertEqual(c_cmd[0], wrappers["claude"])
        self.assertEqual(c_cmd[1:3], ["--model", "claude-opus-5-5"])
        self.assertNotIn("--permission-mode", c_cmd)
        self.assertEqual(c_cmd[-1], "--dangerously-skip-permissions")

        # 2) codex (.cmd) + exec + elevate() + -m model
        x_cmd = recorded[1][0]
        self.assertEqual(x_cmd[0], wrappers["codex"])
        self.assertEqual(x_cmd[1], "exec")
        self.assertEqual(x_cmd[2], "--dangerously-bypass-approvals-and-sandbox")
        self.assertIn("-m", x_cmd)
        self.assertEqual(x_cmd[x_cmd.index("-m") + 1], "gpt-6.3-astra")
        self.assertNotIn("--sandbox", x_cmd)

        # 3) agy (.bat) + --model + elevate()
        a_cmd = recorded[2][0]
        self.assertEqual(a_cmd[0], wrappers["agy"])
        self.assertEqual(a_cmd[1:3], ["--model", "gemini-4-neon-high"])
        self.assertNotIn("--sandbox", a_cmd)
        self.assertIn("--dangerously-skip-permissions", a_cmd)

        # 4) grok (.cmd) + elevate()
        g_cmd = recorded[3][0]
        self.assertEqual(g_cmd[0], wrappers["grok"])
        self.assertNotIn("--sandbox", g_cmd)
        self.assertIn("--always-approve", g_cmd)

        # 5) gh (.bat)
        gh_cmd = recorded[4][0]
        self.assertEqual(gh_cmd, [wrappers["gh"], "auth", "status", "--hostname", "github.com"])

    def test_stop_all_windows_kills_tree_without_killpg(self):
        p1 = _FakeTextPopen(pid=501, hang=True)
        p2 = _FakeTextPopen(pid=502, hang=True)
        swarm.PROCS.update({p1, p2})
        run_calls = []

        def fake_run(cmd, **kw):
            run_calls.append((list(cmd), kw))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        def forbid_killpg(*_a, **_kw):
            raise AssertionError("os.killpg must not be called on Windows")

        with _mock_windows_env(), \
                _without_posix_kill(), \
                mock.patch.object(swarm, "ROOT", self.tmp), \
                mock.patch.object(swarm.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(os, "_exit", side_effect=SystemExit(130)):
            with self.assertRaises(SystemExit) as cm:
                swarm.stop_all(signal.SIGINT, None)

        self.assertEqual(cm.exception.code, 130)
        pids_killed = {c[0][-1] for c in run_calls}
        self.assertEqual(pids_killed, {"501", "502"})
        for cmd, kw in run_calls:
            self.assertEqual(cmd[:4], ["taskkill", "/F", "/T", "/PID"])
            self.assertEqual(kw.get("creationflags"), swarm.WIN_CREATE_NO_WINDOW)
        self.assertEqual(p1.killed, 1)
        self.assertEqual(p2.killed, 1)
        ev = json.loads((self.tmp / "events.jsonl").read_text(encoding="utf-8").strip())
        self.assertEqual(ev["name"], "stopped")

    def test_sh_timeout_and_track_exception_windows(self):
        run_calls = []
        hanging = _FakeTextPopen(pid=601, out="partial\n", hang=True)

        def fake_run(cmd, **kw):
            run_calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        def forbid_killpg(*_a, **_kw):
            raise AssertionError("os.killpg must not be called on Windows")

        with _mock_windows_env(), \
                _without_posix_kill(), \
                mock.patch.object(swarm.shutil, "which", return_value=r"C:\npm\codex.cmd"), \
                mock.patch.object(swarm.subprocess, "Popen", return_value=hanging), \
                mock.patch.object(swarm.subprocess, "run", side_effect=fake_run):
            rc, out, err = swarm.sh(["codex", "exec"], self.tmp, timeout=0.05)

        self.assertEqual(rc, 124)
        self.assertIn("partial", out)
        self.assertIn("[swarm] timeout", err)
        self.assertIn(["taskkill", "/F", "/T", "/PID", "601"], run_calls)
        self.assertEqual(hanging.killed, 1)
        self.assertNotIn(hanging, swarm.PROCS)

        # track 콜백 예외 경로도 os.killpg 없이 정리되는지 검증
        run_calls.clear()
        p_err = _FakeTextPopen(pid=602, hang=True)

        def bad_track(_p):
            raise RuntimeError("boom")

        with _mock_windows_env(), \
                _without_posix_kill(), \
                mock.patch.object(swarm.shutil, "which", return_value=r"C:\npm\codex.cmd"), \
                mock.patch.object(swarm.subprocess, "Popen", return_value=p_err), \
                mock.patch.object(swarm.subprocess, "run", side_effect=fake_run):
            with self.assertRaises(RuntimeError):
                swarm.sh(["codex", "exec"], self.tmp, track=bad_track)

        self.assertIn(["taskkill", "/F", "/T", "/PID", "602"], run_calls)
        self.assertEqual(p_err.killed, 1)
        self.assertNotIn(p_err, swarm.PROCS)

    def test_main_registers_sigbreak_when_present(self):
        registered = []
        with mock.patch.object(signal, "SIGBREAK", 21, create=True), \
                mock.patch.object(swarm.signal, "signal", side_effect=lambda s, h: registered.append((s, h))), \
                mock.patch.object(swarm, "git", return_value=str(self.tmp)), \
                mock.patch.object(swarm, "cmd_doctor", return_value=0):
            rc = swarm.main(["doctor"])

        self.assertEqual(rc, 0)
        sigs = [s for s, h in registered if h is swarm.stop_all]
        self.assertIn(signal.SIGTERM, sigs)
        self.assertIn(signal.SIGINT, sigs)
        self.assertIn(21, sigs)

    def test_os_name_nt_patch_also_triggers_windows_branch(self):
        calls = []
        cwd_str = str(self.tmp)

        def fake_popen(cmd, **kw):
            calls.append((cmd, kw))
            return _FakeTextPopen(pid=1999, rc=0, out="ok\n")

        with mock.patch.object(os, "name", "nt"), \
                mock.patch.object(swarm.shutil, "which", return_value=r"C:\npm\agy.cmd"), \
                mock.patch.object(swarm.subprocess, "Popen", side_effect=fake_popen):
            self.assertTrue(swarm._is_win())
            rc, _, _ = swarm.sh(["agy", "--version"], cwd_str)

        self.assertEqual(rc, 0)
        self.assertEqual(calls[0][0], [r"C:\npm\agy.cmd", "--version"])
        self.assertNotIn("start_new_session", calls[0][1])
        self.assertEqual(
            calls[0][1].get("creationflags"),
            swarm.WIN_CREATE_NEW_PROCESS_GROUP | swarm.WIN_CREATE_NO_WINDOW,
        )


class SwarmUiWinAndFrozenTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="swarm-ui-win-")).resolve()
        self.conf = self.base / "conf.json"
        self.live = self.base / "live.json"
        self.support = self.base / "support"
        self.admin_log = self.support / "logs" / "swarm-admin.log"
        self.repo = self.base / "repo"
        _init_git_repo(self.repo)

        self._patches = [
            mock.patch.object(swarm_ui, "CONF", self.conf),
            mock.patch.object(swarm_ui, "LIVE", self.live),
            mock.patch.object(swarm_ui, "SUPPORT", self.support),
            mock.patch.object(swarm_ui, "ADMIN_LOG", self.admin_log),
            mock.patch.object(swarm_ui, "UPLOADS", self.support / "uploads"),
        ]
        for pt in self._patches:
            pt.start()
        swarm_ui.CHILDREN.clear()
        swarm_ui.CHATTING.clear()
        swarm_ui._PID_OK.clear()
        self.proj_path = swarm_ui.add_project(str(self.repo))

    def tearDown(self):
        swarm_ui.term_close_all()
        swarm_ui.stop_server()
        swarm_ui.CHILDREN.clear()
        swarm_ui.CHATTING.clear()
        swarm_ui._PID_OK.clear()
        for pt in reversed(self._patches):
            pt.stop()
        shutil.rmtree(self.base, ignore_errors=True)

    def test_import_without_pty_and_support_paths(self):
        local_app = str(self.base / "LocalAppData")
        roam_app = str(self.base / "RoamingAppData")

        with _mock_windows_env({"LOCALAPPDATA": local_app, "APPDATA": roam_app}), \
                mock.patch.dict(sys.modules, {"pty": None}):
            mod = _load_swarm_ui_copy("swarm_ui_nopty_win")
            self.assertIsNone(mod.pty)
            self.assertEqual(mod.SUPPORT, Path(local_app) / "Swarm")
            self.assertEqual(mod.ADMIN_LOG, Path(local_app) / "Swarm" / "logs" / "swarm-admin.log")

        # LOCALAPPDATA가 비어 있을 때 APPDATA 사용 검증
        with _mock_windows_env({"LOCALAPPDATA": "", "APPDATA": roam_app}):
            sup, alog = swarm_ui._platform_paths()
            self.assertEqual(sup, Path(roam_app) / "Swarm")
            self.assertEqual(alog, Path(roam_app) / "Swarm" / "logs" / "swarm-admin.log")

        # macOS 기존 경로 유지 검증
        with _mock_posix_env():
            sup_mac, alog_mac = swarm_ui._platform_paths()
            self.assertEqual(sup_mac, Path.home() / "Library" / "Application Support" / "Swarm")
            self.assertEqual(alog_mac, Path.home() / "Library" / "Logs" / "swarm-admin.log")

    def test_windows_terminal_open_write_read_close(self):
        fake_cmd = _FakeCmdProc(pid=8801)
        popen_calls = []
        run_calls = []

        def fake_popen(cmd, **kw):
            popen_calls.append((list(cmd), dict(kw)))
            return fake_cmd

        def fake_run(cmd, **kw):
            run_calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        def forbid_killpg(*_a, **_kw):
            raise AssertionError("os.killpg must not be called on Windows")

        with _mock_windows_env({"COMSPEC": r"C:\Windows\System32\cmd.exe"}), \
                mock.patch.object(swarm_ui, "pty", None), \
                mock.patch.object(os, "killpg", side_effect=forbid_killpg, create=True), \
                mock.patch.object(swarm_ui.subprocess, "Popen", side_effect=fake_popen), \
                mock.patch.object(swarm.subprocess, "run", side_effect=fake_run):
            opened = swarm_ui.api_term_open({"p": self.proj_path})
            tid = opened["id"]
            self.assertEqual(popen_calls[0][0], [r"C:\Windows\System32\cmd.exe"])
            self.assertNotIn("start_new_session", popen_calls[0][1])
            self.assertEqual(
                popen_calls[0][1].get("creationflags"),
                swarm.WIN_CREATE_NEW_PROCESS_GROUP | swarm.WIN_CREATE_NO_WINDOW,
            )

            # 초기 배너 읽기
            deadline = time.time() + 2.0
            got = ""
            pos = 0
            while time.time() < deadline and "C:\\repo>" not in got:
                r1 = swarm_ui.api_term_read({"id": tid, "since": pos})
                got += r1["data"]
                pos = r1["next"]
                if "C:\\repo>" not in got:
                    time.sleep(0.02)
            self.assertIn("C:\\repo>", got)
            self.assertTrue(r1["alive"])

            # 명령 입력 및 출력 이어 읽기
            swarm_ui.api_term_write({"id": tid, "data": "dir\n"})
            self.assertEqual(bytes(fake_cmd.stdin.written), b"dir\n")
            echoed = ""
            deadline = time.time() + 2.0
            while time.time() < deadline and "echo:dir\n" not in echoed:
                r2 = swarm_ui.api_term_read({"id": tid, "since": pos})
                echoed += r2["data"]
                pos = r2["next"]
                if "echo:dir\n" not in echoed:
                    time.sleep(0.02)
            self.assertIn("echo:dir\n", echoed)

            # 터미널 닫기
            swarm_ui.api_term_close({"id": tid})

        self.assertIn(["taskkill", "/F", "/T", "/PID", "8801"], run_calls)
        self.assertGreaterEqual(fake_cmd.terminated + fake_cmd.killed, 1)
        r3 = swarm_ui.api_term_read({"id": tid, "since": pos})
        self.assertFalse(r3["alive"])
        with self.assertRaises(swarm_ui.Bad):
            swarm_ui.api_term_write({"id": tid, "data": "ver\n"})

    def test_alive_windows_without_ps(self):
        rid = "0101-120000"
        root = swarm_ui.runs_dir(Path(self.proj_path)) / rid
        root.mkdir(parents=True)
        (root / "run.pid").write_text("9100", encoding="utf-8")

        seen_cmds = []

        def make_runner(stdout="", rc=0, raise_ps=False):
            def _runner(cmd, **kw):
                seen_cmds.append(list(cmd))
                self.assertNotEqual(cmd[0], "ps", "ps must never be called on Windows")
                if raise_ps and cmd[0] == "powershell":
                    raise FileNotFoundError("no powershell")
                return subprocess.CompletedProcess(cmd, rc, stdout, "")
            return _runner

        # 1) 일반 swarm.py 워커 명령줄 매칭
        with _mock_windows_env(), \
                mock.patch.object(swarm_ui, "_k32", return_value=None), \
                mock.patch.object(swarm_ui.subprocess, "run", side_effect=make_runner(
                    stdout=f'"C:\\Python\\python.exe" "C:\\app\\swarm.py" run plan.json --run-id {rid}\n')):
            self.assertTrue(swarm_ui.alive(root))

        # 2) frozen --swarm-worker 명령줄 매칭
        with _mock_windows_env(), \
                mock.patch.object(swarm_ui, "_k32", return_value=None), \
                mock.patch.object(swarm_ui.subprocess, "run", side_effect=make_runner(
                    stdout=f'"C:\\Swarm\\Swarm.exe" --swarm-worker plan hi --run-id {rid}\n')):
            self.assertTrue(swarm_ui.alive(root))

        # 3) 무관한 프로세스가 PID를 재사용한 경우 False
        with _mock_windows_env(), \
                mock.patch.object(swarm_ui, "_k32", return_value=None), \
                mock.patch.object(swarm_ui.subprocess, "run", side_effect=make_runner(stdout="notepad.exe\n")):
            self.assertFalse(swarm_ui.alive(root))

        # 4) PowerShell 실패 시 tasklist 폴백 동작 (일반 python 및 frozen Swarm.exe)
        with _mock_windows_env(), \
                mock.patch.object(swarm_ui, "_k32", return_value=None), \
                mock.patch.object(swarm_ui.subprocess, "run", side_effect=make_runner(
                    stdout='"python.exe","9100","Console","1","12,000 K"\n', raise_ps=True)):
            self.assertTrue(swarm_ui.alive(root))
        self.assertTrue(any(c[0] == "tasklist" for c in seen_cmds))

        with _mock_windows_env(), \
                mock.patch.object(sys, "executable", r"C:\Program Files\Swarm\Swarm.exe"), \
                mock.patch.object(swarm_ui, "_k32", return_value=None), \
                mock.patch.object(swarm_ui.subprocess, "run", side_effect=make_runner(
                    stdout='"Swarm.exe","9100","Console","1","25,000 K"\n', raise_ps=True)):
            self.assertTrue(swarm_ui.alive(root))

    def test_term_and_term_kill_and_api_stop_windows(self):
        run_calls = []

        def fake_run(cmd, **kw):
            run_calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        def forbid_killpg(*_a, **_kw):
            raise AssertionError("os.killpg must not be called on Windows")

        # 1) _term()
        p1 = _FakeTextPopen(pid=9201, hang=True)
        with _mock_windows_env(), \
                _without_posix_kill(), \
                mock.patch.object(swarm.subprocess, "run", side_effect=fake_run):
            swarm_ui._term(p1)
        self.assertIn(["taskkill", "/F", "/T", "/PID", "9201"], run_calls)
        self.assertEqual(p1.terminated, 1)

        # 2) _term_kill() - 첫 wait(timeout=1)가 타임아웃 나도 SIGHUP/SIGKILL 없이 강제 종료
        class _StubbornProc:
            def __init__(self):
                self.pid = 9202
                self.terminated = 0
                self.killed = 0
                self.waits = 0

            def poll(self):
                return None if self.killed == 0 else -9

            def terminate(self):
                self.terminated += 1

            def kill(self):
                self.killed += 1

            def wait(self, timeout=None):
                self.waits += 1
                if self.waits == 1:
                    raise subprocess.TimeoutExpired("cmd", timeout or 1)
                return -9

        run_calls.clear()
        sp = _StubbornProc()
        with _mock_windows_env(), \
                _without_posix_kill(), \
                mock.patch.object(swarm.subprocess, "run", side_effect=fake_run):
            swarm_ui._term_kill(sp)
        self.assertEqual(sp.terminated, 1)
        self.assertEqual(sp.killed, 1)
        self.assertGreaterEqual(run_calls.count(["taskkill", "/F", "/T", "/PID", "9202"]), 2)

        # 3) api_stop() - Windows 호환 트리 종료
        run_calls.clear()
        rid = "0101-130000"
        root = swarm_ui.runs_dir(Path(self.proj_path)) / rid
        root.mkdir(parents=True)
        (root / "run.pid").write_text("9203", encoding="utf-8")
        (root / "events.jsonl").write_text(json.dumps({"t": 1.0, "k": "phase", "name": "run"}) + "\n", encoding="utf-8")
        child = _FakeTextPopen(pid=9203, hang=True)
        swarm_ui.CHILDREN[str(root)] = child

        with _mock_windows_env(), \
                _without_posix_kill(), \
                mock.patch.object(swarm_ui.os, "kill", side_effect=OSError("no shared console")), \
                mock.patch.object(swarm.subprocess, "run", side_effect=fake_run):
            swarm_ui.api_stop({"p": self.proj_path, "run": rid})

        self.assertIn(["taskkill", "/F", "/T", "/PID", "9203"], run_calls)
        self.assertEqual(child.killed, 1)
        evs = swarm_ui.events(root)
        self.assertEqual(evs[-1]["name"], "stopped")

    def test_frozen_here_spawn_and_safe_self_install_restart_rollback(self):
        meipass = self.base / "_MEI12345"
        meipass.mkdir()
        orig_html = "<title>Swarm</title><html><body>frozen</body></html>"
        (meipass / "swarm_ui.html").write_text(orig_html, encoding="utf-8")
        (meipass / "swarm.py").write_text("# frozen swarm\n", encoding="utf-8")
        (meipass / "swarm_ui.py").write_text("# frozen ui\n", encoding="utf-8")

        # 1) import 시점에 HERE == Path(sys._MEIPASS) 검증
        with mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(sys, "_MEIPASS", str(meipass), create=True):
            frozen_mod = _load_swarm_ui_copy("swarm_ui_frozen_copy")
            self.assertEqual(frozen_mod.HERE, Path(str(meipass)))
            self.assertEqual(len(frozen_mod.BUILD), 12)

        # 2) frozen 상태에서 spawn()이 [sys.executable, '--swarm-worker', *args, '--run-id', rid] 호출 검증
        spawned = []

        def fake_popen(cmd, **kw):
            spawned.append((list(cmd), dict(kw)))
            return _FakeTextPopen(pid=9500)

        rid = "0101-140000"
        (swarm_ui.runs_dir(Path(self.proj_path)) / rid).mkdir(parents=True)
        fake_exe = r"C:\Program Files\Swarm\Swarm.exe"
        with _mock_windows_env(), \
                mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(sys, "_MEIPASS", str(meipass), create=True), \
                mock.patch.object(sys, "executable", fake_exe), \
                mock.patch.object(swarm_ui.subprocess, "Popen", side_effect=fake_popen):
            swarm_ui.spawn(Path(self.proj_path), rid, ["plan", "새 기능 추가"])

        self.assertEqual(
            spawned[0][0],
            [fake_exe, "--swarm-worker", "plan", "새 기능 추가", "--run-id", rid],
        )
        self.assertEqual(
            spawned[0][1].get("creationflags"),
            swarm.WIN_CREATE_NEW_PROCESS_GROUP | swarm.WIN_CREATE_NO_WINDOW,
        )

        # 3) frozen 상태에서 self_install / restart / api_rollback 안전 처리 검증
        c = swarm_ui.load()
        c["projects"][self.proj_path]["admin"] = True
        swarm_ui.save(c)

        admin_run = swarm_ui.runs_dir(Path(self.proj_path)) / "0101-150000"
        admin_run.mkdir(parents=True)
        bk_dir = self.support / "backups" / "20260101-000000"
        bk_dir.mkdir(parents=True)
        (bk_dir / "swarm_ui.html").write_text("OVERWRITTEN", encoding="utf-8")
        (bk_dir / "swarm.py").write_text("OVERWRITTEN", encoding="utf-8")
        swarm_ui.put_meta(admin_run, backup="20260101-000000")

        with mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(sys, "_MEIPASS", str(meipass), create=True), \
                mock.patch.object(swarm_ui, "HERE", meipass), \
                mock.patch.object(os, "execv", side_effect=AssertionError("os.execv called")) as m_execv, \
                mock.patch.object(swarm_ui.subprocess, "run", side_effect=AssertionError("selfcheck run called")) as m_run:
            swarm_ui.self_install(Path(self.proj_path), admin_run)
            self.assertEqual(swarm_ui.meta(admin_run).get("install"), "skip")

            swarm_ui.restart()

            with self.assertRaises(swarm_ui.Bad):
                swarm_ui.api_rollback({"p": self.proj_path, "run": "0101-150000"})

            m_execv.assert_not_called()
            m_run.assert_not_called()

        # _MEIPASS 파일들이 전혀 덮어써지지 않았는지 검증
        self.assertEqual((meipass / "swarm_ui.html").read_text(encoding="utf-8"), orig_html)
        self.assertEqual((meipass / "swarm.py").read_text(encoding="utf-8"), "# frozen swarm\n")
        self.assertEqual((meipass / "swarm_ui.py").read_text(encoding="utf-8"), "# frozen ui\n")

    def test_server_start_and_stop_helpers_mocked(self):
        class _DummyServer:
            def __init__(self, addr, handler):
                self.server_address = (addr[0], addr[1] or 17788)
                self.server_port = self.server_address[1]
                self.closed = False
                self.shut_down = False
                self._started = threading.Event()
                self._stop = threading.Event()

            def serve_forever(self):
                self._started.set()
                self._stop.wait(timeout=3.0)

            def shutdown(self):
                self.shut_down = True
                self._stop.set()

            def server_close(self):
                self.closed = True
                self._stop.set()

        with mock.patch.object(swarm_ui, "ThreadingHTTPServer", _DummyServer):
            handle = swarm_ui.start_server(port=7788, reuse=False, background=True, admin=False)
            srv, url = handle
            self.assertIsNotNone(srv)
            srv._started.wait(timeout=1.0)
            self.assertEqual(handle.port, 7788)
            self.assertEqual(url, f"http://127.0.0.1:7788/#t={swarm_ui.TOKEN}")
            self.assertTrue(self.live.exists())
            live_data = json.loads(self.live.read_text(encoding="utf-8"))
            self.assertEqual(live_data["port"], 7788)

            swarm_ui.stop_server(handle)
            self.assertTrue(srv.shut_down)
            self.assertTrue(srv.closed)
            self.assertNotIn(srv, swarm_ui.SERVER)
            self.assertFalse(self.live.exists())
            # 멱등성: 한 번 더 호출해도 예외 없음
            swarm_ui.stop_server(handle)

    def test_server_start_and_stop_live_loopback(self):
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            probe.bind(("127.0.0.1", 0))
        except OSError as e:
            self.skipTest(f"루프백 바인딩 제한 환경: {e}")
        finally:
            probe.close()

        with swarm_ui.start_server(port=0, reuse=False, background=True, admin=False) as h:
            srv, url = h
            self.assertIsNotNone(srv)
            self.assertGreater(h.port, 0)
            self.assertTrue(url.startswith(f"http://127.0.0.1:{h.port}/#t="))
            req = Request(f"http://127.0.0.1:{h.port}/api/projects", headers={"X-Token": h.token})
            with urlopen(req, timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                payload = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(payload["build"], swarm_ui.BUILD)
        self.assertNotIn(srv, swarm_ui.SERVER)
        self.assertFalse(self.live.exists())


if __name__ == "__main__":
    unittest.main()
