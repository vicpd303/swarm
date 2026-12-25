"""swarm_win.py (Windows 진입점) 단위 테스트. 실제 서버나 창은 띄우지 않는다."""
import ast
import builtins
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

# swarm_ui를 import하기 전에 HOME을 임시 디렉터리로 바꾼다.
if "swarm_ui" not in sys.modules:
    os.environ["HOME"] = tempfile.mkdtemp(prefix="swarm-win-entry-home-")

import swarm  # noqa: E402
import swarm_ui  # noqa: E402
import swarm_win  # noqa: E402

SRC_PATH = ROOT_DIR / "swarm_win.py"


class _ImportWatcher:
    """builtins.__import__를 감싸 import된 최상위 모듈 이름을 기록한다."""

    def __init__(self):
        self.names = []
        self._orig = builtins.__import__

    def __call__(self, name, globals=None, locals=None, fromlist=(), level=0):
        if level == 0:
            self.names.append(name.split(".")[0])
        return self._orig(name, globals, locals, fromlist, level)


def _fake_webview():
    mod = types.ModuleType("webview")
    mod.create_window = mock.MagicMock(name="create_window")
    mod.start = mock.MagicMock(name="start")
    mod.settings = {}
    return mod


class WorkerBranchTest(unittest.TestCase):
    def test_worker_dispatches_to_swarm_main_without_webview(self):
        watcher = _ImportWatcher()
        sys.modules.pop("webview", None)
        before = set(sys.modules)
        with mock.patch.dict(sys.modules), \
                mock.patch.object(sys, "argv", ["Swarm.exe", "--swarm-worker", "a", "--run-id", "r"]), \
                mock.patch("builtins.__import__", watcher), \
                mock.patch.object(swarm, "main", return_value=7) as sm, \
                mock.patch.object(swarm_ui, "start_server") as ss:
            rv = swarm_win.main(["--swarm-worker", "a", "--run-id", "r"])
            argv_seen = list(sys.argv)
            added = set(sys.modules) - before
        self.assertEqual(rv, 7)
        sm.assert_called_once_with(["a", "--run-id", "r"])
        ss.assert_not_called()
        self.assertEqual(argv_seen, ["Swarm.exe", "a", "--run-id", "r"])
        self.assertNotIn("webview", added)
        self.assertNotIn("webview", watcher.names)
        self.assertNotIn("swarm_ui", watcher.names)
        self.assertIn("swarm", watcher.names)

    def test_worker_uses_sys_argv_when_argv_none(self):
        with mock.patch.dict(sys.modules), \
                mock.patch.object(sys, "argv", ["Swarm.exe", "--swarm-worker", "x"]), \
                mock.patch.object(swarm, "main", return_value=0) as sm, \
                mock.patch.object(swarm_ui, "start_server") as ss:
            swarm_win.main()
        sm.assert_called_once_with(["x"])
        ss.assert_not_called()


class AppBranchTest(unittest.TestCase):
    def setUp(self):
        self.handle = mock.MagicMock(name="handle")
        self.handle.url = "http://127.0.0.1:7788/?t=tok"
        self.handle.reused = False

    def _run(self, webview_mod):
        order = []
        webview_mod.start.side_effect = webview_mod.start.side_effect or (lambda *a, **k: order.append("start"))
        with mock.patch.dict(sys.modules, {"webview": webview_mod}), \
                mock.patch.object(swarm_ui, "start_server", return_value=self.handle) as ss, \
                mock.patch.object(swarm_ui, "stop_server", side_effect=lambda h: order.append("stop")) as st, \
                mock.patch.object(swarm_ui, "show") as show, \
                mock.patch.object(swarm, "main") as sm:
            try:
                swarm_win.main([])
            finally:
                self.ss, self.st, self.show, self.sm, self.order = ss, st, show, sm, order

    def test_starts_server_and_window(self):
        wv = _fake_webview()
        self._run(wv)
        self.ss.assert_called_once()
        _, kwargs = self.ss.call_args
        self.assertTrue(kwargs.get("reuse"))
        self.assertTrue(kwargs.get("background"))
        wv.create_window.assert_called_once()
        args, kwargs = wv.create_window.call_args
        self.assertEqual(args[0], "Swarm")
        url = args[1] if len(args) > 1 else kwargs.get("url")
        self.assertEqual(url, self.handle.url)
        self.assertEqual(kwargs.get("width"), 1280)
        self.assertEqual(kwargs.get("height"), 860)
        wv.start.assert_called_once()
        self.st.assert_called_once_with(self.handle)
        self.assertEqual(self.order, ["start", "stop"])
        self.show.assert_not_called()
        self.sm.assert_not_called()

    def test_stop_server_called_when_start_raises(self):
        wv = _fake_webview()
        wv.start.side_effect = RuntimeError("boom")
        with self.assertRaises(RuntimeError):
            self._run(wv)
        self.ss.assert_called_once()
        self.st.assert_called_once_with(self.handle)

    def test_works_with_magicmock_module(self):
        wv = mock.MagicMock(name="webview")
        wv.start.side_effect = None
        self._run(wv)
        wv.create_window.assert_called_once()
        self.assertEqual(wv.create_window.call_args[0][:2], ("Swarm", self.handle.url))
        wv.start.assert_called_once()
        self.st.assert_called_once_with(self.handle)

    def test_reused_handle_passed_to_stop_server(self):
        self.handle.reused = True
        wv = _fake_webview()
        self._run(wv)
        self.st.assert_called_once_with(self.handle)

    def test_link_policy_attached_to_window(self):
        wv = _fake_webview()
        window = mock.MagicMock(name="window")
        handlers = []

        class _Event:
            def __iadd__(self, fn):
                handlers.append(fn)
                return self

        window.events.loaded = _Event()
        wv.create_window.return_value = window
        self._run(wv)
        self.assertEqual(len(handlers), 1)
        window.get_current_url.return_value = "https://example.com/x"
        with mock.patch("webbrowser.open") as wo:
            handlers[0]()
        wo.assert_called_once_with("https://example.com/x")
        window.load_url.assert_called_once_with(self.handle.url)
        window.load_url.reset_mock()
        window.get_current_url.return_value = "http://127.0.0.1:7788/#t=x"
        with mock.patch("webbrowser.open") as wo:
            handlers[0]()
        wo.assert_not_called()
        window.load_url.assert_not_called()


class LinkPolicyTest(unittest.TestCase):
    def test_is_local_url(self):
        self.assertTrue(swarm_win.is_local_url("http://127.0.0.1:7788/#t=x"))
        self.assertTrue(swarm_win.is_local_url("http://localhost:7788/"))
        self.assertTrue(swarm_win.is_local_url("http://LOCALHOST/"))
        self.assertFalse(swarm_win.is_local_url("https://example.com"))
        self.assertFalse(swarm_win.is_local_url("http://github.com"))
        self.assertFalse(swarm_win.is_local_url("http://127.0.0.1.evil.com/"))
        self.assertFalse(swarm_win.is_local_url(""))
        self.assertFalse(swarm_win.is_local_url(None))

    def test_external_links_open_in_browser(self):
        for url in ("https://example.com", "http://github.com"):
            with mock.patch("webbrowser.open") as wo:
                allowed = swarm_win.handle_navigation(url)
            self.assertFalse(allowed, url)
            wo.assert_called_once_with(url)

    def test_local_links_stay_in_window(self):
        for url in ("http://127.0.0.1:7788/#t=x", "http://localhost:7788/"):
            with mock.patch("webbrowser.open") as wo:
                allowed = swarm_win.handle_navigation(url)
            self.assertTrue(allowed, url)
            wo.assert_not_called()

    def test_non_http_links_not_opened(self):
        for url in ("about:blank", "javascript:void(0)", "file:///C:/x"):
            with mock.patch("webbrowser.open") as wo:
                swarm_win.handle_navigation(url)
            wo.assert_not_called()


class SourceTest(unittest.TestCase):
    def test_py39_syntax_and_no_toplevel_webview_import(self):
        src = SRC_PATH.read_text(encoding="utf-8")
        tree = ast.parse(src, filename="swarm_win.py", feature_version=(3, 9))
        top = set()
        for node in tree.body:
            if isinstance(node, ast.Import):
                top.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                top.add(node.module.split(".")[0])
        self.assertNotIn("webview", top)
        self.assertNotIn("pywebview", top)
        self.assertNotIn("swarm_ui", top)

    def test_import_without_pywebview(self):
        with mock.patch.dict(sys.modules, {"webview": None}):
            sys.modules.pop("swarm_win", None)
            import swarm_win as fresh  # noqa: F401
            self.assertTrue(callable(fresh.main))


if __name__ == "__main__":
    unittest.main()
