import importlib.util
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import accounts
import quota


class FakeFcntl:
    LOCK_SH = 1
    LOCK_EX = 2
    LOCK_NB = 4
    LOCK_UN = 8

    def __init__(self):
        self.events = []

    def flock(self, fd, operation):
        self.events.append(("flock", fd, operation))


class FakeMsvcrt:
    LK_UNLCK = 0
    LK_LOCK = 1
    LK_NBLCK = 2

    def __init__(self, fail_lock=False):
        self.fail_lock = fail_lock
        self.events = []

    def locking(self, fd, mode, nbytes):
        st = os.fstat(fd)
        pos = os.lseek(fd, 0, os.SEEK_CUR)
        self.events.append(("locking", fd, mode, nbytes, st.st_size, pos))
        if self.fail_lock and mode == self.LK_LOCK:
            raise OSError("lock failed")


def _load_module_as_win32(name, path, fake_msvcrt):
    spec = importlib.util.spec_from_file_location("_win32_test_" + name, str(path))
    mod = importlib.util.module_from_spec(spec)
    with mock.patch.object(sys, "platform", "win32"):
        with mock.patch.dict(sys.modules, {"fcntl": None, "msvcrt": fake_msvcrt}):
            spec.loader.exec_module(mod)
    return mod


def _load_module_as_posix(name, path, fake_fcntl):
    spec = importlib.util.spec_from_file_location("_posix_test_" + name, str(path))
    mod = importlib.util.module_from_spec(spec)
    with mock.patch.object(sys, "platform", "darwin"):
        with mock.patch.dict(sys.modules, {"fcntl": fake_fcntl, "msvcrt": None}):
            spec.loader.exec_module(mod)
    return mod


class _QueueReader:
    def __init__(self, q):
        self._q = q
        self.closed = False

    def readline(self):
        if self.closed:
            return ""
        item = self._q.get()
        return "" if item is None else item

    def close(self):
        self.closed = True
        self._q.put(None)


class _RpcWriter:
    def __init__(self, on_message):
        self._buf = ""
        self._on_message = on_message
        self.closed = False

    def write(self, data):
        if self.closed:
            raise OSError("closed stdin")
        self._buf += data
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line.strip():
                self._on_message(json.loads(line))
        return len(data)

    def flush(self):
        if self.closed:
            raise OSError("closed stdin")

    def close(self):
        self.closed = True


class FakeCodexProc:
    def __init__(self, rate_limits_result=None, hang_on_read=False):
        self.sent = []
        self._out_q = queue.Queue()
        self.stdout = _QueueReader(self._out_q)
        self.stdin = _RpcWriter(self._handle)
        self.killed = False
        self.waited = False
        self._result = rate_limits_result
        self._hang = hang_on_read

    def _handle(self, msg):
        self.sent.append(msg)
        if msg.get("id") == 0 and msg.get("method") == "initialize":
            self._out_q.put("not-json-noise\n")
            self._out_q.put(json.dumps({"jsonrpc": "2.0", "id": 0, "result": {"protocolVersion": "2"}}) + "\n")
        elif msg.get("id") == 1 and msg.get("method") == "account/rateLimits/read":
            if not self._hang:
                self._out_q.put(json.dumps({"jsonrpc": "2.0", "method": "notifications/status", "params": {}}) + "\n")
                self._out_q.put(json.dumps({"jsonrpc": "2.0", "id": 1, "result": self._result}) + "\n")

    def kill(self):
        self.killed = True
        self._out_q.put(None)

    def wait(self, timeout=None):
        self.waited = True
        return 0


class WinCompatLockTests(unittest.TestCase):
    def _verify_win32_module_lock(self, name, filename):
        fake = FakeMsvcrt()
        mod = _load_module_as_win32(name, ROOT / filename, fake)
        self.assertIsNone(mod.fcntl)
        self.assertIs(mod.msvcrt, fake)

        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "store.json"
            lock_path = Path(str(store) + ".lock")
            # Pre-create an empty 0-byte lock file to verify 1-byte guarantee.
            lock_path.write_bytes(b"")
            self.assertEqual(lock_path.stat().st_size, 0)
            mod.STORE = store

            real_close = os.close

            def tracked_close(fd):
                fake.events.append(("close", fd))
                return real_close(fd)

            with mock.patch.object(sys, "platform", "win32"):
                with mock.patch.dict(sys.modules, {"fcntl": None, "msvcrt": fake}):
                    with mock.patch.object(os, "close", side_effect=tracked_close):
                        with mod._locked() as d:
                            self.assertEqual(d, {})
                            d["sample"] = {"ok": True, "n": 1}

            self.assertEqual(json.loads(store.read_text(encoding="utf-8")), {"sample": {"ok": True, "n": 1}})
            self.assertEqual(lock_path.stat().st_size, 1)

            lock_events = [e for e in fake.events if e[0] == "locking"]
            self.assertEqual(len(lock_events), 2)
            _, lock_fd, mode1, nbytes1, size1, pos1 = lock_events[0]
            _, unlock_fd, mode2, nbytes2, size2, pos2 = lock_events[1]
            self.assertEqual(lock_fd, unlock_fd)
            self.assertEqual((mode1, nbytes1, size1, pos1), (FakeMsvcrt.LK_LOCK, 1, 1, 0))
            self.assertEqual((mode2, nbytes2, size2, pos2), (FakeMsvcrt.LK_UNLCK, 1, 1, 0))

            # Verify LK_UNLCK happened strictly before os.close(lock_fd).
            lock_fd_ops = [e[0] if e[0] == "close" else (e[0], e[2]) for e in fake.events if e[1] == lock_fd]
            self.assertEqual(
                lock_fd_ops,
                [("locking", FakeMsvcrt.LK_LOCK), ("locking", FakeMsvcrt.LK_UNLCK), "close"],
            )

            # Second lock roundtrip reads existing data and keeps lock file 1 byte.
            fake.events.clear()
            with mock.patch.object(sys, "platform", "win32"):
                with mock.patch.dict(sys.modules, {"fcntl": None, "msvcrt": fake}):
                    with mod._locked() as d2:
                        self.assertEqual(d2["sample"]["n"], 1)
                        d2["sample"]["n"] = 2
            self.assertEqual(json.loads(store.read_text(encoding="utf-8"))["sample"]["n"], 2)
            self.assertEqual(lock_path.stat().st_size, 1)

            # Fresh non-existent lock file is also created and padded to 1 byte before locking.
            lock_path.unlink()
            fake.events.clear()
            with mock.patch.object(sys, "platform", "win32"):
                with mock.patch.dict(sys.modules, {"fcntl": None, "msvcrt": fake}):
                    with mod._locked() as d_fresh:
                        d_fresh["sample"]["fresh_lock"] = True
            self.assertEqual(lock_path.stat().st_size, 1)
            self.assertEqual(fake.events[0][4], 1)

            # Exception inside _locked() block still unlocks before close and preserves store.
            fake.events.clear()
            with mock.patch.object(sys, "platform", "win32"):
                with mock.patch.dict(sys.modules, {"fcntl": None, "msvcrt": fake}):
                    with mock.patch.object(os, "close", side_effect=tracked_close):
                        with self.assertRaises(RuntimeError):
                            with mod._locked() as d3:
                                d3["sample"]["n"] = 999
                                raise RuntimeError("abort write")
            self.assertEqual(json.loads(store.read_text(encoding="utf-8"))["sample"]["n"], 2)
            err_ops = [e[0] if e[0] == "close" else (e[0], e[2]) for e in fake.events if e[1] == fake.events[0][1]]
            self.assertEqual(
                err_ops,
                [("locking", FakeMsvcrt.LK_LOCK), ("locking", FakeMsvcrt.LK_UNLCK), "close"],
            )

    def test_accounts_win32_import_without_fcntl_and_locked_msvcrt(self):
        self._verify_win32_module_lock("accounts", "accounts.py")

    def test_quota_win32_import_without_fcntl_and_locked_msvcrt(self):
        self._verify_win32_module_lock("quota", "quota.py")

    def test_win32_lock_failure_closes_fd_without_unlock(self):
        fake = FakeMsvcrt(fail_lock=True)
        mod = _load_module_as_win32("accounts_fail", ROOT / "accounts.py", fake)
        with tempfile.TemporaryDirectory() as tmp:
            mod.STORE = Path(tmp) / "store.json"
            real_close = os.close

            def tracked_close(fd):
                fake.events.append(("close", fd))
                return real_close(fd)

            with mock.patch.object(sys, "platform", "win32"):
                with mock.patch.dict(sys.modules, {"fcntl": None, "msvcrt": fake}):
                    with mock.patch.object(os, "close", side_effect=tracked_close):
                        with self.assertRaises(OSError):
                            with mod._locked():
                                pass

            lock_fd = fake.events[0][1]
            ops = [e[0] if e[0] == "close" else (e[0], e[2]) for e in fake.events if e[1] == lock_fd]
            self.assertEqual(ops, [("locking", FakeMsvcrt.LK_LOCK), "close"])

    @unittest.skipIf(sys.platform == "win32", "POSIX flock check")
    def test_posix_flock_still_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(accounts, "STORE", Path(tmp) / "acc.json"):
                with accounts._locked() as d:
                    d["notion"] = {"access": "tok"}
                self.assertEqual(accounts._read(), {"notion": {"access": "tok"}})
            with mock.patch.object(quota, "STORE", Path(tmp) / "quota.json"):
                with quota._locked() as d:
                    d["codex"] = {"probed": 123}
                self.assertEqual(quota._read(), {"codex": {"probed": 123}})

    def test_posix_import_and_flock_with_mocked_fcntl(self):
        for name, filename in (("accounts", "accounts.py"), ("quota", "quota.py")):
            with self.subTest(module=name):
                fake_fcntl = FakeFcntl()
                mod = _load_module_as_posix(name, ROOT / filename, fake_fcntl)
                self.assertIs(mod.fcntl, fake_fcntl)
                self.assertIsNone(mod.msvcrt)
                with tempfile.TemporaryDirectory() as tmp:
                    store = Path(tmp) / "store.json"
                    mod.STORE = store
                    with mock.patch.object(sys, "platform", "darwin"):
                        with mock.patch.dict(sys.modules, {"fcntl": fake_fcntl, "msvcrt": None}):
                            with mod._locked() as d:
                                d["ok"] = True
                    self.assertEqual(json.loads(store.read_text(encoding="utf-8")), {"ok": True})
                    self.assertEqual(len(fake_fcntl.events), 1)
                    self.assertEqual(fake_fcntl.events[0][2], FakeFcntl.LOCK_EX)


class QuotaProbeCompatTests(unittest.TestCase):
    def test_probe_codex_uses_thread_and_queue_without_select_and_saves_limits(self):
        self.assertFalse(hasattr(quota, "select"))
        proc = FakeCodexProc(
            rate_limits_result={
                "rateLimits": {
                    "primary": {"usedPercent": 25, "windowDurationMins": 300, "resetsAt": 1900000000},
                    "secondary": {"usedPercent": 50, "windowDurationMins": 10080, "resetsAt": 1900600000},
                }
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "quota.json"
            with mock.patch.object(quota, "STORE", store):
                with mock.patch.dict(sys.modules, {"select": None}):
                    with mock.patch.object(quota.shutil, "which", return_value="/usr/local/bin/codex") as m_which:
                        with mock.patch.object(quota.subprocess, "Popen", return_value=proc) as m_popen:
                            with mock.patch.object(quota.queue, "Queue", wraps=queue.Queue) as m_queue:
                                with mock.patch.object(quota.threading, "Thread", wraps=threading.Thread) as m_thread:
                                    quota.probe_codex(force=True)

            m_which.assert_called_once_with("codex")
            m_popen.assert_called_once()
            self.assertGreaterEqual(m_queue.call_count, 1)
            self.assertGreaterEqual(m_thread.call_count, 1)
            self.assertTrue(proc.killed)
            self.assertEqual([m.get("method") for m in proc.sent], ["initialize", "initialized", "account/rateLimits/read"])

            saved = json.loads(store.read_text(encoding="utf-8"))
            win = saved["codex"]["win"]
            self.assertAlmostEqual(win["5시간"]["used"], 0.25)
            self.assertEqual(win["5시간"]["span"], 5 * 3600)
            self.assertAlmostEqual(win["주간"]["used"], 0.50)
            self.assertEqual(win["주간"]["span"], 7 * 86400)

    def test_probe_codex_timeout_kills_process(self):
        proc = FakeCodexProc(hang_on_read=True)
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "quota.json"
            with mock.patch.object(quota, "STORE", store):
                with mock.patch.object(quota.shutil, "which", return_value="/usr/local/bin/codex"):
                    with mock.patch.object(quota.subprocess, "Popen", return_value=proc):
                        quota.probe_codex(force=True, timeout=0.08)

            self.assertTrue(proc.killed)
            saved = json.loads(store.read_text(encoding="utf-8"))
            self.assertEqual(saved["codex"]["win"], {})

    def test_probe_codex_uses_which_cmd_bat_and_create_no_window_on_win32(self):
        for ext in (".cmd", ".bat"):
            with self.subTest(ext=ext):
                fake_msvcrt = FakeMsvcrt()
                codex_path = r"C:\Users\dev\AppData\Roaming\npm\codex" + ext
                proc = FakeCodexProc(
                    rate_limits_result={
                        "rateLimits": {"primary": {"usedPercent": 10, "windowDurationMins": 300, "resetsAt": 1900000000}}
                    }
                )
                with tempfile.TemporaryDirectory() as tmp:
                    store = Path(tmp) / "quota.json"
                    with mock.patch.object(quota, "STORE", store):
                        with mock.patch.object(sys, "platform", "win32"):
                            with mock.patch.object(quota, "msvcrt", None):
                                with mock.patch.dict(sys.modules, {"msvcrt": fake_msvcrt}):
                                    with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-should-strip"}):
                                        with mock.patch.object(quota.shutil, "which", return_value=codex_path) as m_which:
                                            with mock.patch.object(quota.subprocess, "Popen", return_value=proc) as m_popen:
                                                quota.probe_codex(force=True)

                    m_which.assert_called_once_with("codex")
                    args, kwargs = m_popen.call_args
                    self.assertEqual(args[0], [codex_path, "app-server"])
                    self.assertEqual(kwargs.get("creationflags"), getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
                    self.assertNotIn("OPENAI_API_KEY", kwargs["env"])
                    saved = json.loads(store.read_text(encoding="utf-8"))
                    self.assertAlmostEqual(saved["codex"]["win"]["5시간"]["used"], 0.10)

    def test_probe_agy_uses_which_cmd_bat_and_create_no_window_on_win32(self):
        for ext in (".cmd", ".bat"):
            with self.subTest(ext=ext):
                fake_msvcrt = FakeMsvcrt()
                agy_path = r"C:\Users\dev\AppData\Local\Programs\Antigravity\bin\agy" + ext
                fake_out = json.dumps(
                    {
                        "quotas": [
                            {"group": "Gemini", "window": "5h", "used_percent": 30, "reset_at": 1900000000},
                            {"group": "Gemini", "window": "7d", "remaining_percent": 60, "reset_at": 1900600000},
                        ]
                    }
                )
                cp = subprocess.CompletedProcess(args=[agy_path, "usage", "--json"], returncode=0, stdout=fake_out, stderr="")
                with tempfile.TemporaryDirectory() as tmp:
                    store = Path(tmp) / "quota.json"
                    with mock.patch.object(quota, "STORE", store):
                        with mock.patch.object(sys, "platform", "win32"):
                            with mock.patch.object(quota, "msvcrt", None):
                                with mock.patch.dict(sys.modules, {"msvcrt": fake_msvcrt}):
                                    with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "gk-should-strip"}):
                                        with mock.patch.object(quota.shutil, "which", return_value=agy_path) as m_which:
                                            with mock.patch.object(quota.subprocess, "run", return_value=cp) as m_run:
                                                quota.probe_agy(force=True)

                    m_which.assert_called_once_with("agy")
                    args, kwargs = m_run.call_args
                    self.assertEqual(args[0], [agy_path, "usage", "--json"])
                    self.assertEqual(kwargs.get("creationflags"), getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
                    self.assertNotIn("GEMINI_API_KEY", kwargs["env"])
                    saved = json.loads(store.read_text(encoding="utf-8"))
                    self.assertAlmostEqual(saved["agy"]["win"]["5시간"]["used"], 0.30)
                    self.assertAlmostEqual(saved["agy"]["win"]["주간"]["used"], 0.40)

    def test_probes_omit_creationflags_on_posix_and_skip_when_missing(self):
        fake_fcntl = FakeFcntl()
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "quota.json"
            with mock.patch.object(quota, "STORE", store):
                with mock.patch.object(sys, "platform", "darwin"):
                    with mock.patch.object(quota, "fcntl", None):
                        with mock.patch.dict(sys.modules, {"fcntl": fake_fcntl}):
                            with mock.patch.object(quota.shutil, "which", return_value=None):
                                with mock.patch.object(quota.subprocess, "Popen") as m_popen:
                                    with mock.patch.object(quota.subprocess, "run") as m_run:
                                        quota.probe_codex(force=True)
                                        quota.probe_agy(force=True)
                                        m_popen.assert_not_called()
                                        m_run.assert_not_called()

                            cp = subprocess.CompletedProcess(args=["/opt/bin/agy", "usage", "--json"], returncode=0, stdout="{}", stderr="")
                            with mock.patch.object(quota.shutil, "which", return_value="/opt/bin/agy"):
                                with mock.patch.object(quota.subprocess, "run", return_value=cp) as m_run:
                                    quota.probe_agy(force=True)
                                    args, kwargs = m_run.call_args
                                    self.assertEqual(args[0], ["/opt/bin/agy", "usage", "--json"])
                                    self.assertNotIn("creationflags", kwargs)

                            proc = FakeCodexProc(
                                rate_limits_result={
                                    "rateLimits": {"primary": {"usedPercent": 15, "windowDurationMins": 300, "resetsAt": 1900000000}}
                                }
                            )
                            with mock.patch.object(quota.shutil, "which", return_value="/opt/bin/codex"):
                                with mock.patch.object(quota.subprocess, "Popen", return_value=proc) as m_popen:
                                    quota.probe_codex(force=True)
                                    args, kwargs = m_popen.call_args
                                    self.assertEqual(args[0], ["/opt/bin/codex", "app-server"])
                                    self.assertNotIn("creationflags", kwargs)

                            self.assertGreaterEqual(len(fake_fcntl.events), 2)


if __name__ == "__main__":
    unittest.main()
