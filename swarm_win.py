"""Windows 앱 진입점: 로컬 서버를 띄우고 pywebview 창으로 스웜 화면을 연다.

frozen 실행 파일에서 swarm_ui.spawn()은 자식 작업을
[sys.executable, '--swarm-worker', *args, '--run-id', rid]로 띄운다.
그 경우에는 창(webview)이나 swarm_ui를 불러오지 않고 swarm.main()으로 바로 넘긴다.
webview는 main() 안에서만 import하므로 pywebview가 없어도 이 모듈은 import된다.
"""
import sys
import webbrowser
from urllib.parse import urlsplit

LOCAL_HOSTS = ("127.0.0.1", "localhost")
WINDOW_TITLE = "Swarm"
WINDOW_WIDTH = 1280
WINDOW_HEIGHT = 860


def is_local_url(url):
    """호스트가 127.0.0.1 또는 localhost이면 True."""
    try:
        host = urlsplit(str(url or "")).hostname
    except ValueError:
        return False
    return (host or "").lower() in LOCAL_HOSTS


def is_external_url(url):
    """로컬이 아닌 http/https 링크이면 True."""
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return False
    return parts.scheme.lower() in ("http", "https") and bool(parts.hostname) and not is_local_url(url)


def handle_navigation(url, opener=None):
    """창 안에서 url로 이동하려 할 때의 정책.

    외부 http/https 링크면 기본 브라우저로 열고 False(창 이동 막기)를 돌려준다.
    그 밖의 링크(로컬 서버 등)는 True(창에 그대로 둠)를 돌려준다.
    """
    if is_external_url(url):
        (opener or webbrowser.open)(url)
        return False
    return True


def attach_link_policy(window, home_url):
    """창 이벤트에 링크 정책을 연결한다. 외부 페이지로 넘어가면 브라우저로 열고 앱 주소로 되돌린다."""
    events = getattr(window, "events", None)
    loaded = getattr(events, "loaded", None)
    if loaded is None:
        return None

    def _on_loaded(*_args):
        try:
            current = window.get_current_url()
        except Exception:
            return
        if current and not handle_navigation(current):
            try:
                window.load_url(home_url)
            except Exception:
                pass

    try:
        loaded += _on_loaded
    except TypeError:
        return None
    return _on_loaded


def _run_worker(rest):
    import swarm

    sys.argv = [sys.argv[0], *rest]
    return swarm.main(rest)


def _run_app():
    import swarm_ui

    handle = swarm_ui.start_server(reuse=True, background=True)
    try:
        import webview

        settings = getattr(webview, "settings", None)
        if isinstance(settings, dict):
            settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True
        window = webview.create_window(WINDOW_TITLE, handle.url, width=WINDOW_WIDTH, height=WINDOW_HEIGHT)
        attach_link_policy(window, handle.url)
        webview.start()
    finally:
        swarm_ui.stop_server(handle)
    return None


def main(argv=None):
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw[:1] == ["--swarm-worker"]:
        return _run_worker(raw[1:])
    return _run_app()


if __name__ == "__main__":
    sys.exit(main())
