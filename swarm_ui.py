#!/usr/bin/env python3
"""swarm.py를 프로젝트별 탭으로 띄우고 진행 상황을 보는 로컬 화면.

  python3 swarm_ui.py                     # 지금 폴더의 프로젝트를 열고 브라우저 실행
  python3 swarm_ui.py ~/code/a ~/code/b   # 여러 프로젝트를 한 번에

스웜.app은 이 파일을 --app으로 실행한다. swarm.py와 같은 폴더에 둘 것. 이 컴퓨터(127.0.0.1)에서만 접속된다.
화면을 닫거나 이 서버를 꺼도 돌고 있는 작업은 계속된다.
"""
import argparse, base64, ctypes, hashlib, hmac, html, json, mimetypes, os, plistlib, re, secrets, select, shlex, shutil, signal, subprocess, sys, tempfile, threading, time, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PosixPath, WindowsPath
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

try:
    import pty
except ImportError:
    pty = None

import accounts, quota, swarm

_HOST_WIN = "nt" in sys.builtin_module_names
_SysPath = WindowsPath if _HOST_WIN else PosixPath


def _is_win():
    if _HOST_WIN:
        return os.name == "nt" and sys.platform == "win32"
    return os.name == "nt" or sys.platform == "win32"


def _is_frozen():
    return bool(getattr(sys, "frozen", False))


def _here():
    if _is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        return _SysPath(meipass) if meipass else _SysPath(sys.executable).resolve().parent
    return _SysPath(__file__).resolve().parent


def _platform_paths():
    home = _SysPath.home()
    if _is_win():
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        root = _SysPath(base) if base else (home / "AppData" / "Local")
        sup = root / "Swarm"
        return sup, sup / "logs" / "swarm-admin.log"
    return home / "Library" / "Application Support" / "Swarm", home / "Library" / "Logs" / "swarm-admin.log"


def _calc_build(here):
    chunks = []
    for f in ("swarm.py", "swarm_ui.py", "swarm_ui.html", "accounts.py", "quota.py"):
        p = here / f
        if p.is_file():
            chunks.append(p.read_bytes())
    if not chunks and _is_frozen():
        try:
            chunks.append(_SysPath(sys.executable).read_bytes()[:65536])
        except OSError:
            chunks.append(b"frozen")
    return hashlib.sha256(b"".join(chunks)).hexdigest()[:12]


HERE = _here()
_INIT_HERE = HERE


def _res_dir():
    return HERE if HERE != _INIT_HERE else _here()


_HOME = _SysPath.home()
CONF = _HOME / ".swarm-ui.json"
LIVE = _HOME / ".swarm-ui-run.json"      # 켜져 있는 화면의 주소. 본인만 읽을 수 있게 저장
BUILD = _calc_build(HERE)
SEEN = [time.time()]
CHATTING = set()
CANCELLED, CHAT_PROC = set(), {}      # 대화별 중단 표시와 지금 답하는 자식 프로세스. LOCK 아래에서만 바꾼다
TOKEN, LOCK, CHILDREN = os.environ.pop("SWARM_TOKEN", "") or secrets.token_urlsafe(24), threading.RLock(), {}
RESTARTED = os.environ.pop("SWARM_RESTART", "") == "1"
SELF = ("swarm.py", "swarm_ui.py", "swarm_ui.html", "accounts.py", "quota.py", "selfcheck.py")      # 앱에 들어가는 파일
SUPPORT, ADMIN_LOG = _platform_paths()
ADMIN_NOTE = ("\n\n(참고: 이 저장소는 Swarm 자신의 소스야. 병합되면 실행 중인 앱에 바로 설치되고 앱이 다시 시작돼. "
              "Python 3.9 표준 라이브러리만 쓰고, 화면은 swarm_ui.html 한 파일이야. 검사는 python3 selfcheck.py.)")
VENDOR = {n: c for n, (c, _) in swarm.ENGINES.items()}


class Bad(Exception):
    pass


# ---------- 프로젝트 목록 ----------
def load():
    try:
        c = json.loads(CONF.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        c = {}
    c = c if isinstance(c, dict) else {}
    if not isinstance(c.get("projects"), dict):
        c["projects"] = {}
    return c


def save(c):
    tmp = CONF.with_suffix(".tmp")
    tmp.write_text(json.dumps(c, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(CONF)


def add_project(path):
    p = Path(path.strip()).expanduser()
    if not p.is_dir():
        raise Bad(f"폴더를 찾을 수 없음: {p}")
    try:
        top = str(Path(swarm.git(p, "rev-parse", "--show-toplevel").strip()).resolve())
        swarm.git(top, "rev-parse", "HEAD")
    except swarm.SwarmError:
        raise Bad("커밋이 하나 이상 있는 git 저장소여야 함. 그 폴더에서 git init 후 첫 커밋을 만들 것")
    with LOCK:
        c = load()
        c["projects"].setdefault(top, {})
        save(c)
    return top


def project(q):
    p = q.get("p", "")
    if p not in load()["projects"]:
        raise Bad("등록되지 않은 프로젝트")
    return Path(p)


# ---------- 관리자 채팅: Swarm이 자기 자신을 고친다 ----------
def admin_path():
    for p, c in load()["projects"].items():
        if c.get("admin"):
            return p
    return None


def is_admin(root):
    a = admin_path()
    return bool(a) and _SysPath(root).parent == runs_dir(_SysPath(a))


def admin_log(text):
    try:
        ADMIN_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(ADMIN_LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("[%Y-%m-%d %H:%M:%S] ") + text.replace("\n", "\n    ") + "\n")
    except OSError:
        pass


def ensure_admin():
    """관리자 채팅이 쓸 Swarm 소스 저장소. 이미 등록된 Swarm 소스가 있으면 그걸, 없으면 앱 파일로 새로 만든다."""
    a = admin_path()
    if a:
        if (Path(a) / "selfcheck.py").exists() and "selfcheck" not in (load()["projects"][a].get("test") or ""):
            with LOCK:
                c = load()
                c["projects"][a].update(test="python3 selfcheck.py", setup="")
                save(c)
        return a
    c = load()
    pick = next((p for p in c["projects"] if all((Path(p) / f).exists() for f in ("swarm.py", "swarm_ui.py", "swarm_ui.html"))), None)
    if not pick:
        here = _res_dir()
        if _is_frozen() and not all((here / f).exists() for f in ("swarm.py", "swarm_ui.py", "swarm_ui.html")):
            return None
        src = SUPPORT / "src"
        try:
            if not (src / ".git").exists():
                src.mkdir(parents=True, exist_ok=True)
                for f in SELF:
                    if (here / f).exists():
                        shutil.copy2(here / f, src / f)
                (src / ".gitignore").write_text("__pycache__/\n*.pyc\n", encoding="utf-8")
                swarm.git(src, "init", "-q")
                swarm.git(src, "add", "-A")
                swarm.git(src, "-c", "user.name=Swarm", "-c", "user.email=swarm@localhost", "commit", "-qm", "Swarm 소스 시작")
            pick = str(src.resolve())
        except (OSError, swarm.SwarmError):
            return None
    with LOCK:
        c = load()
        conf = c["projects"].setdefault(pick, {})
        conf["admin"] = True
        if (Path(pick) / "selfcheck.py").exists() or not conf.get("test") or conf.get("test") == "true":
            conf["test"] = "python3 selfcheck.py" if (Path(pick) / "selfcheck.py").exists() else "python3 -m py_compile swarm.py swarm_ui.py accounts.py quota.py"
            conf["setup"] = ""
        save(c)
    d = runs_dir(Path(pick))
    if d.is_dir():      # 기능이 생기기 전의 작업은 다시 설치하지 않는다
        for r in d.iterdir():
            if r.is_dir() and not meta(r).get("install"):
                put_meta(r, install="skip")
    admin_log(f"관리자 채팅 저장소: {pick}")
    return pick


def chain(root):
    """같은 대화로 이어진 앞선 작업들(오래된 것부터)."""
    out, seen, r = [], {root.name}, root
    while True:
        p = meta(r).get("prev")
        if not p or p in seen or not (root.parent / p).is_dir():
            break
        seen.add(p)
        r = root.parent / p
        out.append(r)
    return out[::-1]


def round_of(r):
    ev = events(r)
    tasks, done = {}, None
    for e in ev:
        if e["k"] == "task":
            tasks[e["id"]] = e["stage"]
        if e["k"] == "phase" and e["name"] == "done":
            done = e
    return {"id": r.name, "goal": goal_of(r, ev), "status": status(r, ev), "chat": [c for c in chat_log(r) if c.get("who") in ("me", "bot")],
            "t": (ev[0]["t"] if ev else 0), "tasks": tasks, "done": {"t": done["t"], "merged": done.get("merged", 0), "total": done.get("total", 0)} if done else None}


SELFDEV = threading.Lock()
UPLOADS = SUPPORT / "uploads"
MAX_FILE = 20 * 1024 * 1024


def safe_name(n):
    n = re.sub(r"[\x00-\x1f/\\:]+", "_", str(n or "")).strip(" .")[:120]
    return n or "file"


def api_upload(q):
    """붙여넣기, 끌어다 놓기, + 로 고른 파일. 보내기 전까지 임시 폴더에 둔다."""
    try:
        data = base64.b64decode(str(q.get("data", "")), validate=True)
    except ValueError:
        raise Bad("파일을 읽지 못함")
    if not data:
        raise Bad("빈 파일")
    if len(data) > MAX_FILE:
        raise Bad("파일 하나는 20MB까지")
    key, name = secrets.token_hex(8), safe_name(q.get("name"))
    d = UPLOADS / key
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_bytes(data)
    for old in UPLOADS.iterdir():      # 하루 지난 임시 파일은 정리
        try:
            if old.is_dir() and time.time() - old.stat().st_mtime > 86400:
                shutil.rmtree(old)
        except OSError:
            pass
    return {"id": f"{key}/{name}", "name": name, "size": len(data), "type": str(q.get("type", ""))[:80]}


def take_files(root, ids):
    """올려둔 임시 파일을 대화 폴더로 옮긴다."""
    out = []
    dest = root / "files"
    for i in (ids or [])[:20]:
        m = re.fullmatch(r"([0-9a-f]{16})/([^/\\]+)", str(i))
        src = UPLOADS / m[1] / m[2] if m else None
        if not src or not src.is_file():
            continue
        dest.mkdir(exist_ok=True)
        n, k = src.name, 1
        while (dest / n).exists():
            stem, dot, ext = src.name.rpartition(".")
            n = f"{stem or src.name} ({k}){dot}{ext if stem else ''}"
            k += 1
        shutil.move(str(src), dest / n)
        try:
            src.parent.rmdir()
        except OSError:
            pass

        out.append({"name": n, "path": str((dest / n).resolve()), "size": (dest / n).stat().st_size, "type": mimetypes.guess_type(n)[0] or ""})
    return out


def files_note(files):
    return "" if not files else "\n\n[첨부 파일. 필요하면 이 경로에서 직접 열어봐]\n" + "\n".join(f"- {f['path']} ({f.get('type') or '파일'}, {max(1, f.get('size', 0) // 1024)}KB)" for f in files)


def self_install(repo, root):
    """관리자 작업이 병합되면: 검사 -> 지금 앱 파일 백업 -> 새 파일 설치 -> 소스 저장소 앞으로 -> 다시 시작."""
    if _is_frozen():
        root = _SysPath(root)
        root.mkdir(parents=True, exist_ok=True)
        put_meta(root, install="skip")
        admin_log(f"패키징된 앱이라 자동 설치 건너뜀: {root.name}")
        say(root, "bot", "패키징된 앱에서는 실행 파일을 직접 덮어쓸 수 없어서 자동 설치와 재시작은 건너뛰었어.", by="claude")
        return
    branch = f"swarm/{root.name}/integration"
    put_meta(root, install="doing")
    head, merged = None, False
    try:
        head = swarm.git(repo, "rev-parse", "HEAD").strip()
        ahead = subprocess.run(["git", "merge-base", "--is-ancestor", head, branch], cwd=repo, capture_output=True).returncode == 0
        src = branch
        if not ahead:      # 작업 중에 소스가 앞서 나갔으면 합쳐서 설치(되돌리기 방지)
            if swarm.git(repo, "status", "--porcelain", "--untracked-files=no").strip():
                raise swarm.SwarmError("소스 저장소에 커밋 안 된 변경이 있어서 이 결과를 합치지 못함")
            r = subprocess.run(["git", "-c", "user.name=Swarm", "-c", "user.email=swarm@localhost", "merge", "--no-ff", "--no-edit", "-q", branch],
                               cwd=repo, capture_output=True, text=True)
            if r.returncode:
                subprocess.run(["git", "merge", "--abort"], cwd=repo, capture_output=True)
                raise swarm.SwarmError("소스 저장소의 최신 변경과 충돌해서 합치지 못함:\n" + (r.stdout + r.stderr)[-800:])
            src, merged = "HEAD", True
        files = {}
        for f in SELF:
            try:
                files[f] = swarm.git(repo, "show", f"{src}:{f}")
            except swarm.SwarmError:
                pass
        if not all(f in files for f in ("swarm.py", "swarm_ui.py", "swarm_ui.html")):
            raise swarm.SwarmError("통합 브랜치에 필수 파일이 없음")
        changed = [f for f in files if not (HERE / f).exists() or (HERE / f).read_text(encoding="utf-8") != files[f]]
        if not changed:
            put_meta(root, install="same")
            say(root, "bot", "앱 파일은 바뀐 게 없어서 설치할 건 없었어.", by="claude")
            return
        with tempfile.TemporaryDirectory() as tmp:      # 설치 전에 새 파일만 모아 한 번 더 검사
            for f, s in files.items():
                (Path(tmp) / f).write_text(s, encoding="utf-8")
            if (Path(tmp) / "selfcheck.py").exists():
                r = subprocess.run([sys.executable, "selfcheck.py"], cwd=tmp, capture_output=True, text=True, timeout=120)
                if r.returncode:
                    raise swarm.SwarmError("설치 전 검사 실패:\n" + (r.stdout + r.stderr).strip()[-1500:])
        stamp = time.strftime("%Y%m%d-%H%M%S")
        bk = SUPPORT / "backups" / stamp
        bk.mkdir(parents=True, exist_ok=True)
        for f in SELF:
            if (HERE / f).exists():
                shutil.copy2(HERE / f, bk / f)
        for f in changed:
            t = HERE / (f + ".new")
            t.write_text(files[f], encoding="utf-8")
            os.replace(t, HERE / f)
        moved = " 소스 저장소의 최신 변경과 합쳐서 설치했어." if merged else ""
        try:      # 소스 저장소도 앞으로(작업 트리가 깨끗할 때만)
            if merged:
                raise StopIteration
            if not swarm.git(repo, "status", "--porcelain", "--untracked-files=no").strip():
                swarm.git(repo, "merge", "--ff-only", "-q", branch)
                moved = " 소스 저장소도 이 결과로 옮겼어."
            else:
                moved = " 소스 저장소에 커밋 안 된 변경이 있어서 저장소는 그대로 뒀어."
        except StopIteration:
            pass
        except swarm.SwarmError:
            moved = " 소스 저장소는 다른 변경이 있어서 그대로 뒀어."
        put_meta(root, install="done", backup=stamp)
        admin_log(f"설치 {root.name}: {', '.join(changed)} (백업 {bk})")
        say(root, "bot", f"검사를 통과해서 앱에 설치했어: {', '.join(changed)}.{moved} 앱을 다시 시작할게.", by="claude", install=stamp)
        threading.Timer(1.5, restart).start()
    except Exception as e:
        if merged and head:      # 합쳐 놓고 실패하면 원래대로
            subprocess.run(["git", "reset", "--hard", "-q", head], cwd=repo, capture_output=True)
        put_meta(root, install="fail")
        admin_log(f"설치 실패 {root.name}: {e}")
        say(root, "bot", f"앱에 설치하지 못했어. 지금 앱은 그대로야.\n{e}"[:1800], bad=True)


def restart():
    """같은 주소와 토큰으로 화면 서버를 새 코드로 다시 띄운다(돌고 있는 작업은 별도 프로세스라 계속됨)."""
    if _is_frozen():
        admin_log("패키징된 앱에서는 자동 재시작을 건너뜀")
        return
    os.environ["SWARM_TOKEN"], os.environ["SWARM_RESTART"] = TOKEN, "1"
    try:
        for s in list(SERVER):
            s.server_close()
    except OSError:
        pass
    term_close_all()
    if _is_win():
        subprocess.Popen([sys.executable, str(HERE / "swarm_ui.py"), *sys.argv[1:]],
                         creationflags=swarm._win_flags())
        os._exit(0)
    os.execv(sys.executable, [sys.executable, str(HERE / "swarm_ui.py"), *sys.argv[1:]])


def api_rollback(q):
    if _is_frozen():
        raise Bad("패키징된 앱에서는 설치 전 버전으로 되돌릴 수 없어")
    repo = project(q)
    if str(repo) != admin_path():
        raise Bad("관리자 채팅에서만 되돌릴 수 있음")
    root = run_root(repo, q.get("run"))
    stamp = meta(root).get("backup")
    bk = SUPPORT / "backups" / str(stamp or "")
    if not stamp or not bk.is_dir():
        raise Bad("백업을 찾을 수 없음")
    for f in SELF:
        if (bk / f).exists():
            shutil.copy2(bk / f, HERE / f)
    put_meta(root, install="rolled")
    admin_log(f"되돌림 {root.name}: 백업 {bk}")
    say(root, "bot", "설치 전 버전으로 되돌렸어. 앱을 다시 시작할게. 소스 저장소는 그대로라 필요하면 다시 고쳐달라고 해줘.", by="claude")
    threading.Timer(1.0, restart).start()
    return {}


def runs_dir(repo):
    return repo.parent / f"{repo.name}-swarm"


def run_root(repo, rid):
    if not re.fullmatch(r"[0-9]{4}-[0-9]{6}(-[0-9]+)?", rid or ""):
        raise Bad("잘못된 실행 이름")
    return runs_dir(repo) / rid


def new_id(repo):
    base, n = time.strftime("%m%d-%H%M%S"), 1
    rid = base
    while (runs_dir(repo) / rid).exists():
        n += 1
        rid = f"{base}-{n}"
    (runs_dir(repo) / rid).mkdir(parents=True)
    return rid


# ---------- 실행 상태 ----------
_K32 = None
_PID_OK = {}


def _k32():
    global _K32
    if _K32 is not None:
        return _K32
    if not hasattr(ctypes, "WinDLL"):
        return None
    try:
        dll = ctypes.WinDLL("kernel32")
        dll.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        dll.OpenProcess.restype = ctypes.c_void_p
        dll.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        dll.GetExitCodeProcess.restype = ctypes.c_int
        dll.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        dll.WaitForSingleObject.restype = ctypes.c_ulong
        dll.CloseHandle.argtypes = [ctypes.c_void_p]
        dll.CloseHandle.restype = ctypes.c_int
        _K32 = dll
    except OSError:
        return None
    return _K32


def _win_pid_alive(pid):
    if pid <= 0:
        return False
    k32 = _k32()
    if k32 is None:
        return None
    SYNCHRONIZE, QUERY = 0x00100000, 0x1000
    h = k32.OpenProcess(QUERY | SYNCHRONIZE, False, pid)
    has_sync = bool(h)
    if not h:
        h = k32.OpenProcess(QUERY, False, pid)
    if not h:
        return False
    try:
        code = ctypes.c_ulong()
        if not k32.GetExitCodeProcess(h, ctypes.byref(code)) or code.value != 259:
            return False
        if has_sync and k32.WaitForSingleObject(h, 0) == 0:
            return False
        return True
    finally:
        k32.CloseHandle(h)


def _is_worker_cmd(cmd, rid):
    return ("swarm.py" in cmd or "--swarm-worker" in cmd) and rid in cmd


def alive(root):
    child = CHILDREN.get(str(root))
    if child:
        return child.poll() is None
    try:      # 화면 서버를 다시 켠 경우: pid가 정말 이 실행인지 명령줄까지 확인
        pid = int((root / "run.pid").read_text())
    except (OSError, ValueError):
        return False
    if pid <= 0:
        return False
    if _is_win():
        fast = _win_pid_alive(pid)
        if fast is False:
            _PID_OK.pop((pid, str(root)), None)
            return False
        if fast is True and (pid, str(root)) in _PID_OK:
            return _PID_OK[(pid, str(root))]
        ok = None
        try:
            r = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5,
                creationflags=swarm._win_flags(new_group=False),
            )
            if r.returncode == 0:
                out = (r.stdout or "").strip()
                ok = bool(out) and _is_worker_cmd(out, root.name)
        except (OSError, subprocess.SubprocessError):
            pass
        if ok is None:
            try:
                r = subprocess.run(
                    ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5,
                    creationflags=swarm._win_flags(new_group=False),
                )
                line = (r.stdout or "").strip().lower()
                exe = re.split(r"[\\/]", sys.executable)[-1].rsplit(".", 1)[0].lower()
                ok = f'"{pid}"' in line and ("python" in line or (exe and exe in line))
            except (OSError, subprocess.SubprocessError):
                ok = False
        if fast is True:
            _PID_OK[(pid, str(root))] = ok
        return bool(ok)
    try:
        cmd = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True).stdout
        return _is_worker_cmd(cmd, root.name)
    except OSError:
        return False


def events(root):
    out = []
    try:
        with open(root / "events.jsonl", encoding="utf-8") as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass       # 쓰는 도중인 마지막 줄
    except OSError:
        pass
    return out


def status(root, ev):
    ph = [e for e in ev if e["k"] == "phase"]
    last = ph[-1] if ph else {"name": ""}
    if alive(root):
        return "running"
    n = last["name"]
    if not (root / "plan.json").exists() and not any(e["name"] == "run" for e in ph) and n in ("", "error", "stopped"):
        return "chat"      # 대화만 했거나 계획 세우기가 실패함: 계속 대화할 수 있다
    if n in ("error", "stopped") and (root / "plan.json").exists() and not any(e["name"] == "run" for e in ph):
        return "planned"      # 계획 수정이 실패하거나 멈춤: 고치기 전 계획이 그대로 유효
    if n == "planned":
        return "planned"
    if n == "done":
        return "done" if last["merged"] == last["total"] else "attention"
    return n if n in ("error", "stopped") else "error"


def meta(root):
    try:
        return json.loads((root / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def put_meta(root, **kw):
    (root / "meta.json").write_text(json.dumps({**meta(root), **kw}, ensure_ascii=False), encoding="utf-8")


def goal_of(root, ev):
    return meta(root).get("goal") or next((e["goal"] for e in ev if e.get("goal")), "터미널에서 실행한 작업")


def list_runs(repo):
    d = runs_dir(repo)
    if not d.is_dir():
        return []
    res = []
    found = [x for x in d.iterdir() if (x / "events.jsonl").exists() or (x / "meta.json").exists()]
    allm = {x.name: meta(x) for x in found}
    later = {m.get("prev") for m in allm.values() if m.get("prev")}
    found = [x for x in found if x.name not in later]      # 이어진 대화는 마지막 작업 하나로 보인다
    def head(x):
        seen = set()
        while allm.get(x.name, {}).get("prev") and x.name not in seen and (d / allm[x.name]["prev"]).is_dir():
            seen.add(x.name)
            x = d / allm[x.name]["prev"]
        return x
    found = sorted(found, key=lambda x: (x / "meta.json" if (x / "meta.json").exists() else x / "events.jsonl").stat().st_mtime,
                   reverse=True)
    metas = {r: meta(r) for r in found}
    found.sort(key=lambda r: not metas[r].get("pinned"))      # 고정 항목을 앞으로(안정 정렬이라 시각 순서 유지)
    for r in found[:30]:
        ev, m = events(r), metas[r]
        h0 = head(r)
        res.append({"id": r.name, "goal": goal_of(h0, events(h0)) if h0 != r else goal_of(r, ev), "status": status(r, ev),
                    "title": m.get("title") or allm.get(h0.name, {}).get("title") or None, "pinned": bool(m.get("pinned") or allm.get(h0.name, {}).get("pinned"))})
    return res


def spawn(repo, rid, args):
    root = run_root(repo, rid)
    cmd = ([sys.executable, "--swarm-worker", *args, "--run-id", rid] if _is_frozen()
           else [sys.executable, str(_res_dir() / "swarm.py"), *args, "--run-id", rid])
    popen_kw = {"creationflags": swarm._win_flags()} if _is_win() else {"start_new_session": True}
    with open(root / "console.log", "ab") as log:
        p = subprocess.Popen(cmd, cwd=str(repo), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                             env={**os.environ, "PYTHONUNBUFFERED": "1"}, **popen_kw)
    (root / "run.pid").write_text(str(p.pid), encoding="utf-8")
    CHILDREN[str(root)] = p


def tail(path, n=60_000):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - n))
            s = f.read().decode("utf-8", "replace")
            return s if size <= n else "(앞부분 생략)\n" + s.split("\n", 1)[-1]
    except OSError:
        return ""


def readable(text):
    """Claude의 stream-json을 사람이 읽을 줄로 바꾼다. 다른 CLI 출력은 그대로."""
    out = []
    for line in text.splitlines():
        try:
            d = json.loads(line)
            assert isinstance(d, dict) and "type" in d
        except (ValueError, AssertionError):
            out.append(line)
            continue
        it = d.get("item") if isinstance(d.get("item"), dict) else None
        if it and d["type"] == "item.completed":      # Codex --json
            if it.get("type") in ("agent_message", "reasoning") and it.get("text"):
                out.append(it["text"])
            elif it.get("type") == "command_execution":
                out.append("[명령] " + str(it.get("command", ""))[:200])
            elif it.get("type") == "file_change":
                out.append("[파일] " + ", ".join(str(c.get("path", "")) for c in it.get("changes", []) if isinstance(c, dict))[:200])
            continue
        if d["type"] == "assistant":
            for b in d.get("message", {}).get("content", []):
                if b.get("type") == "text":
                    out.append(b["text"])
                elif b.get("type") == "tool_use":
                    i = b.get("input", {})
                    out.append(f"[{b.get('name')}] " + str(i.get("file_path") or i.get("command") or i.get("pattern") or "")[:200])
    return "\n".join(out)


# ---------- 테스트/준비 명령 추정 ----------
GUESS = {}


def guess(repo):
    """커밋된 파일을 보고 정한 (테스트, 준비, 근거). 에이전트는 HEAD를 복사한 폴더에서 일하므로 커밋 안 된 파일은 보지 않는다."""
    try:
        head = swarm.git(repo, "rev-parse", "HEAD").strip()
        if GUESS.get(str(repo), ("",))[0] != head:
            GUESS[str(repo)] = (head, detect(repo))
        return GUESS[str(repo)][1]
    except (swarm.SwarmError, OSError):
        return "", "", ""


def detect(repo):
    files = [f for f in swarm.git(repo, "ls-tree", "-r", "--name-only", "-z", "HEAD").split("\0") if f]
    marks = ("package.json", "pyproject.toml", "requirements.txt", "Cargo.toml", "go.mod", "Package.swift", "Gemfile", "gradlew", "pom.xml", "Makefile")
    tops = [""] + sorted({f.split("/")[0] + "/" for f in files if f.count("/") == 1 and f.split("/")[1] in marks})
    for d in tops:                    # 맨 위 폴더 먼저, 없으면 한 단계 아래
        here = {f[len(d):] for f in files if f.startswith(d)}
        got = detect_dir(repo, d, here)
        if got:
            test, setup, why = got
            cd = f"cd {shlex.quote(d.rstrip('/'))} && " if d else ""
            return cd + test, cd + setup if setup else "", (d if d else "") + why
    py = sorted(f for f in files if f.endswith(".py") and "/" not in f)
    if py:      # 테스트는 없지만 파이썬 파일이 있으면 최소한 문법 검사
        return "python3 -m py_compile " + " ".join(shlex.quote(f) for f in py), "", "테스트가 없어서 파이썬 문법 검사로 확인"
    return "true", "", "테스트를 못 찾아서 리뷰로만 확인해"


def detect_dir(repo, d, here):
    read = lambda f: swarm.git(repo, "show", f"HEAD:{d}{f}")
    if "package.json" in here:
        try:
            pkg = json.loads(read("package.json"))
        except ValueError:
            pkg = {}
        pkg = pkg if isinstance(pkg, dict) else {}
        s, deps = pkg.get("scripts") or {}, {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
        pm, setup = next(((p, c) for f, p, c in (
            ("pnpm-lock.yaml", "pnpm", "pnpm install --frozen-lockfile"),
            ("yarn.lock", "yarn", "yarn install --immutable" if ".yarnrc.yml" in here else "yarn install --frozen-lockfile"),
            ("bun.lock", "bun", "bun install --frozen-lockfile"), ("bun.lockb", "bun", "bun install --frozen-lockfile"),
            ("package-lock.json", "npm", "npm ci"), ("npm-shrinkwrap.json", "npm", "npm ci")) if f in here), ("npm", "npm install" if deps else ""))
        if s.get("test") and "no test specified" not in s["test"]:
            test = "bun run test" if pm == "bun" else f"{pm} test"
            serves = "next" in deps or any(re.search(r"\bnext (start|build)|\.next\b|vite preview|next/dist/bin", read(f) if f.endswith((".js", ".mjs", ".cjs", ".ts")) else "")
                                           for f in sorted(here) if re.match(r"(tests?|__tests__|e2e)/", f))
            if serves and s.get("build") and "build" not in s["test"]:
                return f"{pm} run build && {test}", setup, "package.json의 test 스크립트. 빌드 결과로 검사해서 빌드부터 해"
            return test, setup, "package.json의 test 스크립트"
        for k in ("typecheck", "type-check", "check-types", "build", "lint", "check"):
            if s.get(k):
                return f"{pm} run {k}", setup, f"package.json에 test가 없어서 {k} 스크립트로 확인"
        if "typescript" in deps and "tsconfig.json" in here:
            return "npx tsc --noEmit", setup, "test 스크립트가 없어서 타입 검사로 확인"
    tests = any(re.search(r"(^|/)(test_[^/]*|[^/]*_test)\.py$", f) for f in here)
    if here & {"pyproject.toml", "requirements.txt", "setup.py"} or tests:
        run, setup = next(((a, b) for f, a, b in (("uv.lock", "uv run ", "uv sync"), ("poetry.lock", "poetry run ", "poetry install")) if f in here), ("", ""))
        if not run:
            inst = "-r requirements.txt" if "requirements.txt" in here else "-e ." if here & {"pyproject.toml", "setup.py"} else ""
            run = ".venv/bin/python -m "
            setup = f"python3 -m venv .venv && echo '*' > .venv/.gitignore && .venv/bin/pip install -q pytest {inst}".strip()
        if tests:
            return run + "pytest -q", setup, "파이썬 테스트 파일"
        return "python3 -m compileall -q -x '[.]venv' .", "", "파이썬 테스트가 없어서 문법만 확인"
    for f, test, setup, why in (
            ("Cargo.toml", "cargo test", "", "Cargo.toml"), ("go.mod", "go test ./...", "", "go.mod"),
            ("Package.swift", "swift test" if any(x.startswith("Tests/") for x in here) else "swift build", "", "Package.swift"),
            ("gradlew", "./gradlew test", "", "gradlew"), ("pom.xml", "mvn -q test", "", "pom.xml")):
        if f in here:
            return test, setup, why
    if "Gemfile" in here and any(x.startswith("spec/") for x in here):
        return "bundle exec rspec", "bundle install", "Gemfile과 spec 폴더"
    if "Makefile" in here and re.search(r"^test:", read("Makefile"), re.M):
        return "make test", "", "Makefile의 test"
    proj = next((x.split("/")[0] for x in sorted(here) if re.match(r"[^/]+\.xcodeproj/", x)), None)
    if proj:
        return f"xcodebuild -quiet -project {shlex.quote(proj)} -alltargets build CODE_SIGNING_ALLOWED=NO", "", "Xcode 프로젝트가 빌드되는지 확인"


# ---------- API ----------
def api_finish_setup(q):
    with LOCK:
        c = load()
        c["setup_done"] = True
        save(c)
    return {"setup_done": True}


def api_projects(q):
    c = load()
    res = []
    for p, conf in c["projects"].items():
        repo = Path(p)
        rs = list_runs(repo) if repo.is_dir() else []
        st = "running" if any(r["status"] == "running" for r in rs) else (rs[0]["status"] if rs else "idle")
        res.append({"path": p, "name": conf.get("title") or repo.name, "status": st, "runs": rs, "admin": bool(conf.get("admin")),
                    **dict(zip(("test", "setup", "why"), (conf["test"], conf.get("setup", ""), "지난번에 쓴 명령") if conf.get("test") else guess(repo) if repo.is_dir() else ("", "", "")))})
    return {"projects": res, "build": BUILD, "agents": agents(), "setup_done": c.get("setup_done") is True}


def api_run(q):
    repo = project(q)
    root = run_root(repo, q.get("run"))
    ev = events(root)
    plan = None
    try:
        plan = json.loads((root / "plan.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    for e in ev:
        if e["k"] == "call":
            e["vendor"] = VENDOR.get(e["engine"], "")
            if e["st"] == "ok" and "-review-" in e["id"]:
                try:
                    e["verdict"] = json.loads(e["out"])["verdict"]
                except (ValueError, KeyError):
                    pass
            e.pop("out", None)
        if e["k"] == "test":
            e.pop("out", None)
    return {"id": root.name, "goal": goal_of(root, ev), "title": meta(root).get("title") or None, "status": status(root, ev), "events": ev, "plan": plan,
            "earlier": [round_of(r) for r in chain(root)][-12:], "admin": is_admin(root), "install": meta(root).get("install"),
            "owners": [*swarm.BUILD, *(e for e in swarm.ENGINES if e not in swarm.BUILD)], "chat": chat_log(root), "thinking": str(root) in CHATTING, "console": tail(root / "console.log", 8000), "now": time.time()}


def api_log(q):
    root = run_root(project(q), q.get("run"))
    name, final = q.get("id", ""), ""
    if name.startswith("test:"):
        _, tid, n = name.split(":")
        return {"live": "", "final": next((e["out"] for e in events(root) if e["k"] == "test" and e["id"] == tid and str(e["n"]) == n), "실행 중")}
    base = (root / "logs").resolve()
    f = (base / name).resolve()
    if base not in f.parents:
        raise Bad("잘못된 로그")
    for e in events(root):
        if e["k"] == "call" and e["id"] == name:
            final = e.get("out") or e.get("msg") or ""
    return {"live": readable(tail(f.with_suffix(".live"), 400_000))[-60_000:], "final": final}


def api_diff(q):
    repo = project(q)
    root = run_root(repo, q.get("run"))
    b = f"swarm/{root.name}/integration"
    return {"diff": swarm.git(repo, "diff", "--stat", "-p", f"HEAD...{b}")[:300_000]}


def api_add(q):
    return {"path": add_project(q.get("path", ""))}


def api_new_project(q):
    name = q.get("name", "")
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]*", name):
        raise Bad("이름에는 영문, 숫자, -, _만 쓸 수 있어")
    base = Path.home() / "Swarm"
    base.mkdir(exist_ok=True)
    n = 1
    while True:
        path = base / (name or f"untitled-{n}")
        try:
            path.mkdir()
            break
        except FileExistsError:
            if name:
                raise Bad("같은 이름의 폴더가 이미 있어")
            n += 1
    swarm.git(path, "init")
    commit = ("commit", "--allow-empty", "-m", "init")
    try:
        swarm.git(path, *commit)
    except swarm.SwarmError:
        if all(swarm.git(path, "var", key, check=False) == 0 for key in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT")):
            raise
        swarm.git(path, "-c", "user.name=Swarm", "-c", "user.email=swarm@localhost", *commit)
    return {"path": add_project(str(path))}


def api_dirs(q):
    """앱 안에서 폴더를 고를 때 쓰는 하위 폴더 목록. git 저장소를 먼저 보여준다."""
    if q.get("path", "").strip():
        p = Path(q["path"].strip()).expanduser()
    else:
        last = [Path(x).parent for x in reversed(load()["projects"])]
        p = next((d for d in last + [Path.home() / n for n in ("code", "Developer", "Projects", "dev")] if d.is_dir()), Path.home())
    if not p.is_dir():
        raise Bad(f"폴더를 찾을 수 없음: {p}")
    p, res = p.resolve(), []
    try:
        with os.scandir(p) as it:
            for e in it:
                try:
                    if not e.name.startswith(".") and e.is_dir():
                        res.append({"name": e.name, "path": e.path, "git": os.path.exists(os.path.join(e.path, ".git"))})
                except OSError:
                    pass
    except PermissionError:
        if _is_win():
            raise Bad(f"이 폴더에 접근할 권한이 없음: {p}")
        raise Bad(f"macOS가 이 폴더를 막고 있음: {p}. 시스템 설정 > 개인정보 보호 및 보안 > 파일 및 폴더에서 허용할 것")
    res.sort(key=lambda d: (not d["git"], d["name"].lower()))
    return {"path": str(p), "up": str(p.parent) if p.parent != p else None, "home": str(Path.home()), "git": (p / ".git").exists(), "dirs": res[:1000]}


def api_remove(q):
    with LOCK:
        c = load()
        c["projects"].pop(q.get("p"), None)
        save(c)
    return {}


def api_plan(q):
    repo, goal = project(q), q.get("goal", "").strip()
    if not goal:
        raise Bad("할 일을 입력할 것")
    rid = new_id(repo)
    (run_root(repo, rid) / "meta.json").write_text(json.dumps({"goal": goal}, ensure_ascii=False), encoding="utf-8")
    spawn(repo, rid, ["plan", " " + goal if goal.startswith("-") else goal] + ([] if q.get("scout", True) else ["--no-scout"]))
    return {"run": rid}


def put_plan(root, plan):
    tmp = root / "plan.json.tmp"
    tmp.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(root / "plan.json")


def api_start(q):
    repo, test, setup = project(q), str(q.get("test") or "").strip(), str(q.get("setup") or "").strip()
    root = run_root(repo, q.get("run"))
    if not test:
        raise Bad("테스트 명령을 입력할 것. 예: npm test")
    try:
        swarm.validate(q["plan"])
    except swarm.SwarmError as e:
        raise Bad(f"계획 오류: {e}")
    with LOCK:
        if alive(root):
            raise Bad("이미 실행 중")
        c = load()
        conf = c["projects"][str(repo)]
        conf.pop("test", None), conf.pop("setup", None)
        if (test, setup) != guess(repo)[:2]:      # 직접 고친 것만 기억한다. 그래야 저장소가 바뀌면 추정도 따라간다
            conf.update(test=test, setup=setup)
        save(c)
        rid, goal, base = root.name, goal_of(root, events(root)), meta(root).get("base")
        if (root / "wt").exists():      # 이미 실행한 계획이면 새 실행으로
            rid = new_id(repo)
            root = run_root(repo, rid)
            put_meta(root, goal=goal, **({"base": base} if base else {}), **({"work": meta(run_root(repo, q["run"])).get("work")} if meta(run_root(repo, q["run"])).get("work") else {}))
        put_plan(root, {**q["plan"], "test": test, "setup": setup})
        spawn(repo, rid, ["run", str(root / "plan.json"), f"--test={test}"] + ([f"--setup={setup}"] if setup else []) + ([f"--base={base}"] if base else []))
    return {"run": rid}


# ---------- 채팅 ----------
ACTIONS = {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["service", "tool", "args", "summary"], "properties": {
    "service": {"type": "string"}, "tool": {"type": "string"}, "args": {"type": "string"}, "summary": {"type": "string"}}}}
CHAT_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["kind", "reply", "task", "instruction", "actions"], "properties": {"actions": ACTIONS,
    "kind": {"type": "string", "enum": ["answer", "change"]}, "reply": {"type": "string"},
    "task": {"type": "string"}, "instruction": {"type": "string"}}}


def chat_log(root):
    out = []
    try:
        for x in (root / "chat.jsonl").read_text(encoding="utf-8").splitlines():
            out.append(json.loads(x))
    except (OSError, ValueError):
        pass
    return out


def say(root, who, text, **kw):
    with LOCK, open(root / "chat.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"t": time.time(), "who": who, "text": text, **kw}, ensure_ascii=False) + "\n")
    if who in ("me", "bot") and is_admin(root):
        admin_log(f"{root.name} {'나' if who == 'me' else 'Swarm'}: {text[:4000]}" + (f" [{kw['did']}]" if kw.get("did") else ""))


def summary(root, ev, st):
    tasks = {}
    for e in ev:
        if e["k"] == "task":
            tasks.setdefault(e["id"], {}).update(stage=e["stage"], why=e.get("why", ""))
        elif e["k"] == "call" and e["st"] != "start" and e["task"]:
            tasks.setdefault(e["task"], {}).setdefault("calls", []).append(
                f"{e['id'].split('/')[-1]}: " + str(e.get("out") or e.get("msg") or "")[-700:])
    for t in tasks.values():
        t["calls"] = t.get("calls", [])[-4:]
    errors = [e["msg"] for e in ev if e["k"] == "phase" and e["name"] == "error"]
    return json.dumps({"상태": st, "작업별": tasks, "오류": errors[-1:]}, ensure_ascii=False)


WHO = {"claude": "opus", "codex": "astra", "agy": "neon", "grok": "grok"}


# ---------- 에이전트: 이름, 아이콘, 모델, 지시를 저장해 두고 끌어다 쓰는 역할 ----------
def agents():
    a = load().get("agents")
    return a if isinstance(a, list) else []


def agent_of(to):
    if isinstance(to, str) and to.startswith("agent:"):
        return next((a for a in agents() if a.get("id") == to[6:]), None)
    return None


def engines_for(to, model=None):
    a = agent_of(to)
    if a:
        out = [a["model"]] + [e for e in swarm.tiers("plan") if e != a["model"]] if a.get("model") in swarm.ENGINES else swarm.tiers("plan")
    else:
        out = [WHO[to]] if to in WHO else swarm.tiers("plan")
    if isinstance(model, str) and model in WHO:      # 사용자가 고른 모델을 맨 앞에, 나머지에서는 빼서 중복 없이
        out = [WHO[model]] + [e for e in out if e != WHO[model]]
    return out


def agent_note(to):
    a = agent_of(to)
    return "" if not a else f"\n\n[이번 요청은 '{a['name']}' 에이전트에게 왔어. 이 역할과 지시를 따라]\n{a.get('prompt') or '(지시 없음)'}"


def api_agent_save(q):
    name = str(q.get("name", "")).strip()[:40]
    if not name:
        raise Bad("이름을 입력할 것")
    model = q.get("model") if q.get("model") in swarm.ENGINES else ""
    icon = str(q.get("icon", "")).strip()
    if icon.startswith("pi:"):              # 기본 아이콘 키
        if not re.fullmatch(r"[a-z]{1,16}", icon[3:]):
            raise Bad("아이콘 형식이 맞지 않음")
    elif icon.startswith("data:"):          # 업로드 이미지
        if len(icon) > 120000 or not re.fullmatch(r"data:image/(png|jpeg|webp);base64,[A-Za-z0-9+/=]+", icon):
            raise Bad("아이콘 형식이 맞지 않음")
    else:
        icon = icon[:4] or name[:1]
    color = q.get("color") if re.fullmatch(r"#[0-9a-fA-F]{6}", str(q.get("color", ""))) else "#6c9bff"
    with LOCK:
        c = load()
        lst = c.setdefault("agents", [])
        aid = str(q.get("id") or "")
        a = next((x for x in lst if x.get("id") == aid), None)
        if not a:
            if len(lst) >= 24:
                raise Bad("에이전트는 24개까지")
            a = {"id": secrets.token_hex(4)}
            lst.append(a)
        a.update(name=name, icon=icon, color=color, model=model, prompt=str(q.get("prompt", ""))[:4000])
        if isinstance(q.get("order"), list):      # 끌어서 순서 바꾸기
            pos = {k: i for i, k in enumerate(q["order"])}
            lst.sort(key=lambda x: pos.get(x["id"], 999))
        save(c)
    return {"agents": agents(), "id": a["id"]}


def api_agent_order(q):
    with LOCK:
        c = load()
        pos = {k: i for i, k in enumerate(q.get("order") or [])}
        c.setdefault("agents", []).sort(key=lambda x: pos.get(x.get("id"), 999))
        save(c)
    return {"agents": agents()}


def api_agent_delete(q):
    with LOCK:
        c = load()
        c["agents"] = [a for a in c.get("agents", []) if a.get("id") != q.get("id")]
        save(c)
    return {"agents": agents()}
JOB = {"claude": "계획, 리뷰", "codex": "구현", "agy": "수정, 보조 리뷰", "grok": "정찰"}


def api_crew(q):
    """CLI 하나의 로그인 상태를 지금 다시 확인한다. 화면이 네 개를 동시에 부르고 끝나는 대로 보여준다."""
    c = q.get("cli")
    if c not in swarm.CLIS:
        raise Bad("모르는 CLI")
    login = None
    try:
        state, text = swarm.subscription(c, True)
        login = state      # models로 바꾸기 전의 로그인 상태를 저장한다
        if c == "agy" and state in ("ok", "unknown"):      # 모델 이름이 바뀌면 호출이 전부 실패하므로 미리 알려준다
            have = swarm.sh(["agy", "models"], Path.home(), timeout=30, env=swarm.clean_env())[1].split()
            gone = [m for a, m in swarm.ENGINES.values() if a == "agy" and m not in have]
            if have and gone:
                state, text = "models", "쓸 수 없는 모델: " + ", ".join(gone)
    except (swarm.SwarmError, OSError, subprocess.TimeoutExpired):
        state, text, login = "unknown", "응답이 없어서 확인하지 못함", None
    if login in ("ok", "api", "out", "missing"):      # 확인하지 못했으면 이전 값을 그대로 둔다
        with LOCK:
            conf = load()
            subs = conf.get("subs")
            if not isinstance(subs, dict):
                subs = conf["subs"] = {}
            subs[c] = login
            save(conf)
    return {"cli": c, "job": JOB[c], "login": swarm.LOGIN[c], "state": state, "text": text}


# ---------- 사용량과 모델 순서 ----------
ROLE_NAME = {"scout": "정찰", "plan": "계획과 채팅", "build": "구현", "review": "리뷰", "fix": "수정"}


def api_usage(q):
    snap, data = quota.snapshot(bool(q.get("force"))), quota._read()
    roles = []
    for r in ROLE_NAME:
        base = swarm.base_order(r)
        flat = base if r != "review" else [e for t in base for e in t]
        eff = swarm.tiers(r)
        eff_flat = eff if r != "review" else [e for t in eff for e in t]
        why = {e: w for e, _, w in quota.order(flat, swarm.vendor, data) if w}
        roles.append({"role": r, "name": ROLE_NAME[r], "base": base, "now": eff, "why": why, "moved": eff_flat != flat,
                      "custom": r in swarm.setting()[0]})
    return {"usage": snap, "roles": roles, "auto": swarm.setting()[1], "full": swarm.full(), "engines": {k: v[0] for k, v in swarm.ENGINES.items()}, "now": time.time()}


def api_order(q):
    with LOCK:
        c = load()
        o = c.setdefault("order", {})
        if "auto" in q:
            c["auto"] = bool(q["auto"])
        if "full" in q:
            c["full"] = bool(q["full"])
        r = q.get("role")
        if r:
            if r not in ROLE_NAME:
                raise Bad("모르는 역할")
            v = q.get("order")
            if v is None:
                o.pop(r, None)      # 기본값으로
            elif r == "review":
                if not (isinstance(v, list) and v and all(isinstance(t, list) and t and all(e in swarm.ENGINES for e in t) for t in v)):
                    raise Bad("리뷰 순서 형식 오류")
                o[r] = v
            else:
                if not (isinstance(v, list) and v and all(e in swarm.ENGINES for e in v)):
                    raise Bad("순서 형식 오류")
                o[r] = list(dict.fromkeys(v))
        save(c)
    return api_usage({})


def api_plugins(q):
    """CLI 하나(또는 gh)에 연결된 플러그인의 지금 상태. 프로젝트마다 설정이 다를 수 있어 그 폴더에서 묻는다."""
    c = q.get("cli")
    cwd = project(q) if q.get("p") else Path.home()
    try:
        if c == "gh":
            if not shutil.which("gh"):
                return {"cli": c, "items": []}
            rc, out, err = swarm.sh(["gh", "auth", "status", "--hostname", "github.com"], cwd, timeout=30)
            who = re.search(r"account (\S+)", out + err)
            return {"cli": c, "items": [["github", "ok", f"{who[1]} 계정" if who else "연결됨"] if rc == 0 else ["github", "auth", "로그인 필요"]]}
        if c not in swarm.CLIS:
            raise Bad("모르는 CLI")
        return {"cli": c, "items": swarm.plugins(c, cwd), "mcp": mcp_caps(c)}
    except (swarm.SwarmError, OSError, subprocess.TimeoutExpired, KeyError, TypeError) as e:
        return {"cli": c, "items": [], "err": type(e).__name__}


# ---------- 앱 안에서 CLI별 MCP 추가·삭제. 설정 파일은 읽지 않고 각 CLI 명령만 부른다 ----------
MCP_CAPS, MCP_LOCK = {}, threading.Lock()
MCP_NAME = re.compile(r"[A-Za-z0-9_-]+")


def mcp_caps(cli):
    """{"add", "remove", "url": bool, "why": 안 될 때 이유}. agy·grok·codex는 --help 결과로 판단하고 메모리에 캐시한다."""
    if not shutil.which(cli):      # 설치는 나중에 할 수 있어 캐시하지 않는다
        return {"add": False, "remove": False, "url": False, "why": f"{cli}가 설치돼 있지 않음"}
    with MCP_LOCK:
        if cli in MCP_CAPS:
            return MCP_CAPS[cli]
        if cli == "claude":
            res = {"add": True, "remove": True, "url": True, "form": "transport", "why": ""}
        else:
            def helps(*sub):
                try:
                    rc, out, err = swarm.sh([cli, "mcp", *sub, "--help"], Path.home(), timeout=20, env=swarm.clean_env())
                except (OSError, subprocess.SubprocessError):
                    return ""
                return out + err if rc == 0 else ""
            add, rm = helps("add"), helps("remove")
            ok_add = bool(re.search(r"\bmcp\s+add\b", add, re.I))
            ok_rm = bool(re.search(r"\bmcp\s+remove\b", rm, re.I))
            if not (ok_add and ok_rm):      # 하위 명령 도움말이 없으면 mcp 도움말의 명령 목록에서 찾는다
                top = helps()
                ok_add = ok_add or bool(re.search(r"^\s+add\b", top, re.M))
                ok_rm = ok_rm or bool(re.search(r"^\s+remove\b", top, re.M))
                add = add or (top if ok_add else "")
            # URL 추가: `--transport http <name> <url>`(claude·grok식), `--type http <name> <url>`(agy식),
            # `<name> --url <url>`(codex식) 중 도움말에 보이는 쪽. 하나도 안 보이면 URL 추가는 끈다
            http = bool(re.search(r"\bhttp\b", add, re.I))
            form = ("transport" if http and re.search(r"--transport\b", add) else "type" if http and re.search(r"--type\b", add)
                    else "url" if re.search(r"--url\b", add) else "")
            url = bool(ok_add and http and form)      # http 전송이 도움말에 보일 때만 URL 추가를 켠다
            why = "" if ok_add and ok_rm else f"{cli} mcp {'add' if not ok_add else 'remove'} 명령을 지원하지 않음"
            res = {"add": ok_add, "remove": ok_rm, "url": url, "form": form if url else "", "why": why}
        MCP_CAPS[cli] = res
        return res


def mcp_check(q):
    cli, name = q.get("cli"), q.get("name")
    if cli not in swarm.CLIS:
        raise Bad("모르는 CLI")
    if not isinstance(name, str) or not MCP_NAME.fullmatch(name) or name.startswith("-") or len(name) > 100:
        raise Bad("이름은 영문, 숫자, -, _만 쓸 수 있음")
    return cli, name


# CLI 출력에 섞인 토큰·비밀값은 가려서 돌려준다
MCP_SECRET = [re.compile(r"(?i)\b(bearer|basic|token)(\s*[:=]?\s+)[^\s'\"]+"),
              re.compile(r"(?i)\b([A-Za-z0-9_-]*(?:token|secret|password|passwd|api[_-]?key|apikey|auth[A-Za-z_-]*|key))(\s*[:=]\s*['\"]?)[^\s'\",]+"),
              re.compile(r"\b(sk|pk|ghp|gho|ghs|ghu|github_pat|xox[abposr]|ntn|secret)([-_])[A-Za-z0-9_-]{8,}")]


def mcp_mask(t):
    for r in MCP_SECRET:
        t = r.sub(lambda m: m[1] + m[2] + "***", t)
    return t


def mcp_run(q, cmd):
    cwd = project(q) if q.get("p") else Path.home()
    try:
        rc, out, err = swarm.sh(cmd, cwd, timeout=60, env=swarm.clean_env())
    except (OSError, subprocess.SubprocessError) as e:
        rc, out, err = 1, "", type(e).__name__
    return {"ok": rc == 0, "out": mcp_mask(out.strip())[-2000:], "err": mcp_mask(err.strip())[-2000:]}


def api_mcp_add(q):
    cli, name = mcp_check(q)
    url, command = q.get("url"), q.get("command")
    if url and command:
        raise Bad("명령과 URL 중 하나만 넣을 것")
    if url:
        u = urlparse(url) if isinstance(url, str) else None
        if not u or u.scheme != "https" or not u.netloc or len(url) > 2000 or re.search(r"[\s\x00-\x1f]", url):
            raise Bad("URL은 https:// 주소만 쓸 수 있음")
        tail = [name, url]
    else:
        if not isinstance(command, str) or len(command) > 4000:
            raise Bad("명령을 입력할 것")
        try:
            args = shlex.split(command)
        except ValueError:
            raise Bad("명령의 따옴표가 맞지 않음")
        if not args or not args[0].strip():      # "''"처럼 따옴표만 있는 빈 명령도 거절
            raise Bad("명령을 입력할 것")
        tail = [name, "--", *args]
    caps = mcp_caps(cli)
    if not caps["add"]:
        return {"ok": False, "disabled": True, "why": caps["why"], "out": "", "err": caps["why"]}
    if url and not caps["url"]:
        why = f"{cli}는 URL(http 전송) 추가를 지원하지 않음"
        return {"ok": False, "disabled": True, "why": why, "out": "", "err": why}
    if url and caps.get("form") == "url":
        return mcp_run(q, [cli, "mcp", "add", name, "--url", url])
    return mcp_run(q, [cli, "mcp", "add", *(["--" + caps.get("form", "transport"), "http"] if url else []), *tail])


def api_mcp_remove(q):
    cli, name = mcp_check(q)
    caps = mcp_caps(cli)
    if not caps["remove"]:
        return {"ok": False, "disabled": True, "why": caps["why"], "out": "", "err": caps["why"]}
    return mcp_run(q, [cli, "mcp", "remove", name])


# 아이콘은 이 Mac에 설치된 앱에서 읽는다. (번들 ID, 앱 이름) 앞에 있는 것부터 찾는다
APPS = {"claude": (("com.anthropic.claudefordesktop",), ("Claude",)),
        "codex": (("com.openai.codex",), ("Codex", "ChatGPT")),
        "agy": (("com.google.antigravity",), ("Antigravity",)),
        "grok": (("ai.x.grok",), ("Grok Build", "Grok", "Grok Bot"))}
ICONS = {}
JXA = """ObjC.import('AppKit');function run(a){const i=$.NSWorkspace.sharedWorkspace.iconForFile(a[0]);
const r=$.NSBitmapImageRep.alloc.initWithBitmapDataPlanesPixelsWidePixelsHighBitsPerSampleSamplesPerPixelHasAlphaIsPlanarColorSpaceNameBytesPerRowBitsPerPixel($(),256,256,8,4,true,false,$('NSCalibratedRGBColorSpace'),0,0);
$.NSGraphicsContext.setCurrentContext($.NSGraphicsContext.graphicsContextWithBitmapImageRep(r));
i.drawInRectFromRectOperationFraction($.NSMakeRect(0,0,256,256),$.NSMakeRect(0,0,0,0),2,1);
r.representationUsingTypeProperties(4,$.NSDictionary.dictionary).writeToFileAtomically($(a[1]),true)}"""


def installed():
    res = []
    for d in (Path("/Applications"), Path.home() / "Applications"):
        for app in [*d.glob("*.app"), *d.glob("*/*.app")]:
            try:
                info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
                res.append((app, str(info.get("CFBundleIdentifier")), str(info.get("CFBundleIconFile") or "")))
            except Exception:      # 남이 만든 앱의 Info.plist라 어떤 식으로든 깨져 있을 수 있다. 그 앱만 건너뛴다
                pass
    return res


def icon_png(app, icns):
    """앱 아이콘을 PNG로. macOS가 보여주는 아이콘을 먼저 쓰고, 안 되면 앱 안의 icns 파일을 변환한다."""
    src = app / "Contents/Resources" / (icns if icns.endswith(".icns") else icns + ".icns")
    with tempfile.TemporaryDirectory() as t:
        out = Path(t) / "i.png"
        why = ""
        for cmd in (["osascript", "-l", "JavaScript", "-e", JXA, str(app), str(out)], ["sips", "-s", "format", "png", "-Z", "256", str(src), "--out", str(out)]):
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
                b = out.read_bytes() if out.exists() else b""
                if b.startswith(b"\x89PNG"):
                    return b
                why += f" {cmd[0]}: {(r.stderr or r.stdout).strip()[:160]}"
            except (OSError, subprocess.TimeoutExpired) as e:
                why += f" {cmd[0]}: {type(e).__name__}"
        raise Bad(why.strip())


# 서비스 아이콘: 설치된 앱에서 읽고, 없으면 그 서비스 홈페이지의 아이콘을 받는다
SVC = {"github": (("com.github.GitHubClient",), ("GitHub Desktop",), ("https://github.com/fluidicon.png", "https://github.githubassets.com/favicons/favicon.png", "https://github.com/apple-touch-icon.png")),
       "notion": (("notion.id",), ("Notion",), ("https://www.notion.com/apple-touch-icon.png", "https://www.notion.so/images/logo-ios.png", "https://www.notion.com/favicon.ico")),
       "linear": (("com.linear",), ("Linear",), ("https://linear.app/apple-touch-icon.png", "https://linear.app/favicon.ico")),
       "sentry": ((), ("Sentry",), ("https://sentry.io/apple-touch-icon.png", "https://sentry.io/favicon.ico"))}
SVC_ICONS = {}


def api_svcicons(q):
    if not SVC_ICONS:
        have = installed() if sys.platform == "darwin" else []
        for s, (ids, names, urls) in SVC.items():
            hit = [a for i in ids for a in have if a[1] == i] + [a for n in names for a in have if a[0].stem == n]
            b = None
            try:
                b = icon_png(hit[0][0], hit[0][2]) if hit else None
            except Bad:
                pass
            for u in () if b else urls:
                try:
                    with urlopen(Request(u, headers={"User-Agent": "Mozilla/5.0 swarm-app"}), timeout=8, context=accounts._ctx()) as r:
                        got = r.read(1_000_000)
                    if got.startswith((b"\x89PNG", b"\0\0\1\0")):
                        b = got
                        break
                except (OSError, ValueError):
                    pass
            if b:
                kind = "png" if b.startswith(b"\x89PNG") else "x-icon"
                SVC_ICONS[s] = f"data:image/{kind};base64," + base64.b64encode(b).decode()
    return {"icons": SVC_ICONS}


def api_icons(q):
    miss = {}
    if sys.platform == "darwin" and not ICONS:
        have = installed()
        for c, (ids, names) in APPS.items():
            hit = [a for i in ids for a in have if a[1] == i] + [a for n in names for a in have if a[0].stem == n]
            if not hit:
                continue
            try:
                ICONS[c] = "data:image/png;base64," + base64.b64encode(icon_png(hit[0][0], hit[0][2])).decode()
            except Bad as e:
                miss[c] = str(e)
    return {"icons": ICONS, "miss": miss}


# ---------- 밖에 쓰기(노션 글, 깃헙 이슈와 PR): 모델은 제안만 하고, 사용자가 내용을 보고 누르면 앱이 그대로 실행한다 ----------
GH_WRITE = {("issue", x) for x in ("create", "comment", "edit", "close", "reopen")} | {("pr", x) for x in ("create", "comment", "edit", "ready", "close", "reopen")}
ACTING = set()


def write_help(repo, root):
    """지금 쓸 수 있는 곳만 모델에게 알려준다."""
    out = []
    for s in accounts.connected():
        try:
            w = [t for t, ro in accounts.tools(s).items() if not ro]
            out.append(f"  - service={s}, tool은 {', '.join(w)} 중 하나, args는 그 도구의 입력을 담은 JSON 객체")
        except accounts.AccountError:
            pass
    if swarm.github_ready(repo):
        out.append(f"  - service=github, tool=gh, args는 gh 뒤에 올 인자의 JSON 문자열 배열. {', '.join(sorted(' '.join(x) for x in GH_WRITE))}만 됨. "
                   f"본문은 --body로. 이번 결과로 PR을 만들 때는 --head swarm/{root.name}/integration 을 쓰면 앱이 브랜치도 올려 줌")
    if not out:
        return "- actions: 빈 배열. 쓸 수 있게 연결된 서비스가 없어. 밖에 써 달라고 하면 왼쪽 위 플러그인에서 계정을 연결하라고 해."
    return ("- actions: 사용자가 노션에 쓰기, 이슈나 PR 만들기처럼 밖에 쓰는 일을 시켰을 때만 채워(그때 kind=answer). 아니면 빈 배열. 쓰기 도구를 직접 부르지 마. "
            "네가 적은 내용을 사용자가 보고 실행을 누르면 앱이 그대로 보내. 그러니 했다고 말하지 말고, 자리표시자 없이 완성된 내용을 적어.\n"
            "  summary는 무엇을 어디에 하는지 한 줄.\n" + "\n".join(out))


def clean_actions(raw):
    """(쓸 수 있는 제안, 버린 이유)"""
    ok, bad = [], []
    for a in raw if isinstance(raw, list) else []:
        try:
            s, tool, args = a["service"], a["tool"], json.loads(a["args"])
            if s == "github":
                assert isinstance(args, list) and all(isinstance(x, str) for x in args) and tuple(args[:2]) in GH_WRITE, "허용되지 않은 gh 명령"
                assert not any(re.match(r"--body-file|-[A-Za-z]*F|--web|-w$|--editor|-e$|--recover", x) for x in args[2:]), "허용되지 않은 gh 옵션"
            else:
                assert s in accounts.connected() and accounts.tools(s).get(tool) is False and isinstance(args, dict), "연결되지 않은 서비스거나 없는 도구"
            ok.append({"id": secrets.token_hex(6), "service": s, "tool": tool, "args": args, "summary": str(a["summary"])[:300]})
        except (AssertionError, KeyError, TypeError, ValueError, accounts.AccountError) as e:
            bad.append(str(e) or "형식 오류")
    return ok[:10], bad


def say_with(root, r, by, **kw):
    acts, bad = clean_actions(r.get("actions"))
    if bad:
        kw["did"] = "; ".join(filter(None, [kw.get("did"), f"제안 {len(bad)}개는 쓸 수 없어서 뺐어: {bad[0]}"]))
    if acts:
        kw["actions"] = acts
    if r.get("agent"):
        kw["agent"] = r["agent"]
    m = say(root, "bot", r["reply"], by=by, **kw)
    if acts and swarm.full():      # 모든 권한 위임: 제안을 바로 실행
        repo = root.parent.parent / root.parent.name[:-len("-swarm")]
        for a in acts:
            try:
                do_act(repo, root, a["id"], True)
            except Bad:
                pass
    return m


def api_act(q):
    """화면에서 누른 제안 하나를 실행하거나 접는다. 실행할 내용은 화면이 아니라 저장된 제안에서 읽는다."""
    repo = project(q)
    return do_act(repo, run_root(repo, q.get("run")), str(q.get("id")), q.get("ok"))


def do_act(repo, root, aid, yes):
    log = chat_log(root)
    act = next((a for m in log if m.get("who") == "bot" for a in m.get("actions") or [] if a["id"] == aid), None)
    if not act:
        raise Bad("없는 제안")
    with LOCK:
        if aid in ACTING or any(m.get("ref") == aid and m.get("st") != "fail" for m in log):
            raise Bad("이미 처리했어")
        ACTING.add(aid)
    try:
        if not yes:
            say(root, "act", "안 하기로 함", ref=aid, st="no")
            return {}
        try:
            if act["service"] == "github":
                args = act["args"]
                head = next((args[i + 1] for i, x in enumerate(args[:-1]) if x in ("--head", "-H")), "")
                if args[:2] == ["pr", "create"] and re.fullmatch(r"swarm/[\w-]+/integration", head):
                    swarm.git(repo, "push", "-u", "origin", head)
                rc, out, err = swarm.sh(["gh", *args], repo, timeout=120, env={**swarm.clean_env(), "GH_PROMPT_DISABLED": "1"})
                if rc:
                    raise swarm.SwarmError((err or out).strip()[:500])
            else:
                out = accounts.use(act["service"], act["tool"], act["args"])
            url = re.search(r"https://[^\s\"'<>)\\\]]+", out)
            say(root, "act", "했어", ref=aid, st="ok", url=url[0] if url else "")
        except (swarm.SwarmError, accounts.AccountError, OSError) as e:
            say(root, "act", str(e)[:500], ref=aid, st="fail")
        return {}
    finally:
        ACTING.discard(aid)


# ---------- 계정 연결 ----------
LOGINS = {}


def api_accounts(q):
    if "s" not in q:
        return {"services": {sid: name for sid, (name, _) in accounts.SERVICES.items()}}
    s = q.get("s")
    if s not in accounts.SERVICES:
        raise Bad("모르는 서비스")
    if s not in accounts.connected():
        w = LOGINS.get(s) or {}
        return {"s": s, "state": "wait" if w.get("wait") and time.time() - w["t"] < 900 else "off", "text": w.get("err", "")}
    try:
        t = accounts.tools(s, True)
        return {"s": s, "state": "ok", "text": f"읽기 {sum(t.values())}개, 쓰기 {len(t) - sum(t.values())}개 기능"}
    except accounts.AccountError as e:
        return {"s": s, "state": "fail", "text": str(e)}


def api_connect(q):
    s = q.get("s")
    if s not in accounts.SERVICES:
        raise Bad("모르는 서비스")
    try:
        url = accounts.begin(s, f"http://localhost:{SERVER[0].server_port}/oauth/callback")
    except (accounts.AccountError, ValueError, KeyError) as e:
        raise Bad(f"연결을 시작하지 못했어. {e}")
    LOGINS[s] = {"wait": True, "t": time.time()}
    if not webbrowser.open(url):
        raise Bad("브라우저를 열지 못했어")
    return {}


def api_disconnect(q):
    if q.get("s") not in accounts.SERVICES:
        raise Bad("모르는 서비스")
    accounts.disconnect(q["s"])
    LOGINS.pop(q["s"], None)
    return {}


def oauth_callback(q):
    """로그인을 마친 브라우저가 돌아오는 곳. state가 맞아야만 받는다."""
    sid = (accounts.PENDING.get(q.get("state", "")) or {}).get("sid")
    if not sid:
        return "만료된 요청이야. 스웜에서 연결을 다시 눌러줘."
    name = accounts.SERVICES[sid][0]
    try:
        if not q.get("code"):
            accounts.PENDING.pop(q["state"], None)
            raise accounts.AccountError("로그인을 취소했어")
        accounts.finish(q["state"], q["code"])
        LOGINS[sid] = {}
        return f"{name} 연결됐어. 이 창은 닫고 스웜으로 돌아가."
    except (accounts.AccountError, ValueError, KeyError) as e:
        LOGINS[sid] = {"t": time.time(), "err": str(e)[:200]}
        return f"{name} 연결에 실패했어. {e}"


NAME = {"opus": "Opus 5.5", "astra": "Astra", "sol": "Sol", "neon": "Neon", "carbon": "Carbon", "helium": "Helium", "orchestrator": "Orchestrator", "grok": "Grok 4.7"}
EDIT_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["kind", "reply", "actions", "tasks", "context", "test", "setup", "review", "checks"], "properties": {"actions": ACTIONS, "context": {"type": "string"},
    "kind": {"type": "string", "enum": ["answer", "edit"]}, "reply": {"type": "string"}, "tasks": swarm.PLAN_SCHEMA["properties"]["tasks"],
    "test": {"type": "string"}, "setup": {"type": "string"},
    "review": {"type": "array", "items": {"type": "string"}}, "checks": {"type": "array", "items": {"type": "string"}}}}


class Cancelled(Exception):
    pass


def _term(p):
    if _is_win():
        swarm.kill_tree(p, force=False)
        return
    try:
        os.killpg(p.pid, signal.SIGTERM)      # sh가 새 세션으로 띄우므로 pgid == pid
    except (OSError, AttributeError):
        pass


def chat_track(root):
    """swarm.sh의 track 콜백. 이미 중단된 대화면 등록하자마자 멈춘다."""
    k = str(root)

    def track(p):
        with LOCK:
            if p is None:
                CHAT_PROC.pop(k, None)
                return
            CHAT_PROC[k] = p
            dead = k in CANCELLED
        if dead:
            _term(p)
    return track


def cancel_chat(root):
    """답하는 중이면 중단 표시를 세우고 자식 프로세스 그룹을 멈춘다. 답하는 중이 아니면 False."""
    k = str(root)
    with LOCK:
        if k not in CHATTING:
            return False
        CANCELLED.add(k)
        p = CHAT_PROC.get(k)
    if p is not None:
        _term(p)
    return True


def cancelled(root):
    with LOCK:
        return str(root) in CANCELLED


def chat_call(root, *a):
    """swarm.call을 중단 가능하게 부른다. 돌아온 뒤 중단됐으면 결과나 오류 대신 Cancelled."""
    try:
        r = swarm.call(*a, track=chat_track(root))
    except BaseException:
        if cancelled(root):
            raise Cancelled()
        raise
    if cancelled(root):
        raise Cancelled()
    return r


def edit_plan(repo, root, text, to, model=None):
    """실행 전 계획을 말로 고친다. 모델이 고친 전체를 돌려주면 검사한 뒤 바로 바꾼다. 실행은 사용자가 누를 때만 된다."""
    old = json.loads((root / "plan.json").read_text(encoding="utf-8"))
    g = guess(repo)
    now = {"tasks": old["tasks"], "context": old.get("context") or "", "test": old.get("test") or g[0], "setup": old.get("setup", g[1]), "review": old.get("review") or [], "checks": old.get("checks") or []}
    said = "\n".join(f"{'사용자' if m['who'] == 'me' else '너'}: {m['text']}" for m in chat_log(root)[-8:])
    prompt = f"""너는 여러 코딩 모델에게 일을 나눠 맡기는 앱의 담당자야. 아직 실행하지 않은 계획을 사용자의 말대로 고쳐. 파일은 읽기만 해.
마지막 말이 질문, 의견, 설명 요청이면 kind=answer로 대화하듯 답해. 계획을 바꾸라고 분명히 말했을 때만 kind=edit. 어느 쪽이든 나머지 칸에는 (고친) 전체 값을 채워. 부탁하지 않은 것은 한 글자도 바꾸지 마.
- reply: 친근한 반말. edit면 바꾼 것만 1~2문장, answer면 필요한 만큼.
- tasks: 작업 목록. owner는 {', '.join(f'{k}({v})' for k, v in NAME.items())} 중 하나. "코덱스"는 astra, "클로드"는 opus, "제미나이"나 "agy"는 carbon, "그록"은 grok. paths에 와일드카드 금지.
- context: 모든 모델에게 같이 넘기는 참고 자료. 노션이나 깃헙 내용을 참고하라고 하면 직접 읽어서, 필요한 내용을 출처 제목이나 링크와 함께 사실 그대로 옮겨 적어. 읽지 못했으면 지어내지 말고 reply에서 못 읽었다고 해.
- test: 작업마다 돌릴 확인 명령. setup: 그 전에 한 번 돌릴 준비 명령(없으면 빈 문자열). 명령을 바꾸라고 하면 저장소에 실제로 있는 스크립트인지 확인해.
- review: 먼저 쓸 리뷰 모델 목록(같은 이름 사용). 빈 목록이면 자동. 코드를 쓴 회사의 모델은 리뷰에서 자동으로 빠진다.
- checks: 리뷰에서 꼭 볼 것을 한 줄씩.
{write_help(repo, root)}
목표: {goal_of(root, events(root))}
<now>
{json.dumps(now, ensure_ascii=False, indent=1)}
</now>
<chat>
{said}
</chat>"""
    err = ""
    for e in engines_for(to, model):
        try:
            (root / "logs").mkdir(exist_ok=True)
            new = chat_call(root, e, prompt, swarm.based_on(repo, meta(root).get("base")), root / "logs" / f"edit-{int(time.time() * 1000)}-{e}.log", False, EDIT_SCHEMA, True)
            assert isinstance(new, dict) and new.get("kind") in ("answer", "edit") and isinstance(new.get("reply"), str), "형식 오류"
            by = swarm.ENGINES[e][0]
            if new["kind"] == "answer":
                return say_with(root, new, by)
            out = {**old, "tasks": swarm.validate(new), "context": str(new.get("context") or "").strip(), "test": str(new["test"]).strip() or now["test"], "setup": str(new["setup"]).strip(),
                   "review": [x for x in new["review"] if x in swarm.ENGINES], "checks": [str(x).strip() for x in new["checks"] if str(x).strip()]}
            break
        except (swarm.SwarmError, AssertionError, KeyError, TypeError) as x:
            err = str(x)
    else:
        return say(root, "bot", f"고치지 못해서 계획을 그대로 뒀어. {err}", bad=True)
    with LOCK:
        if str(root) in CANCELLED:
            raise Cancelled()
        if alive(root):
            return say(root, "bot", "그사이 실행이 시작돼서 바꾸지 못했어. 지금 말하면 실행 중인 작업에 전달할게.", bad=True)
        put_plan(root, out)
    say_with(root, new, by, did=changes(now, out) or "바뀐 것 없음")


def changes(a, b):
    """모델의 말이 아니라 실제로 달라진 값을 비교해서 알려준다."""
    A, B, res = {t["id"]: t for t in a["tasks"]}, {t["id"]: t for t in b["tasks"]}, []
    res += [f"{i} 뺌" for i in A if i not in B] + [f"{i} 추가" for i in B if i not in A]
    for i in A.keys() & B.keys():
        if A[i]["owner"] != B[i]["owner"]:
            res.append(f"{i} 담당 {NAME[B[i]['owner']]}")
        res += [f"{i} {w}" for k, w in (("goal", "목표"), ("paths", "경로"), ("acceptance", "완료 조건"), ("depends_on", "순서")) if A[i][k] != B[i][k]]
    if a["context"] != b["context"]:
        res.append("참고 자료" if b["context"] else "참고 자료 뺌")
    if a["test"] != b["test"]:
        res.append(f"테스트 명령 {b['test']}")
    if a["setup"] != b["setup"]:
        res.append(f"준비 명령 {b['setup'] or '없음'}")
    if a["review"] != b["review"]:
        res.append("리뷰 " + (", ".join(NAME[x] for x in b["review"]) or "자동"))
    if a["checks"] != b["checks"]:
        res.append(f"검토 사항 {len(b['checks'])}개")
    return "바뀐 것: " + ", ".join(res) if res else ""


def answer(repo, root, text, to, edit=False, model=None):
    engines = engines_for(to, model)
    ag = agent_of(to)
    by = "claude"
    try:
        ev = events(root)
        st = status(root, ev)
        if (edit or st == "planned") and st != "running" and (root / "plan.json").exists():
            return edit_plan(repo, root, text, to, model=model)
        does = {"chat": "코드베이스를 살펴보고 작업 계획을 세움. 사용자가 계획을 보고 실행을 눌러야 코드가 바뀜", "planned": "계획을 고침", "running": "아직 끝나지 않은 작업의 다음 모델 호출에 지시로 전달"}.get(st, "지금 결과 위에서 이어 할 새 작업의 계획을 만듦")
        try:
            plan = (root / "plan.json").read_text(encoding="utf-8")
        except OSError:
            plan = "(아직 없음)"
        said = "\n".join(f"{'사용자' if m['who'] == 'me' else '너'}: {m['text']}" + files_note(m.get("files")) for m in chat_log(root)[-20:] if m["who"] in ("me", "bot"))
        prompt = f"""너는 '스웜'이야. 사용자의 컴퓨터에 있는 Codex, Claude Code, Antigravity(agy), Grok Build를 각 구독으로 지휘하는 총괄 AI이고, 사용자와는 평범한 AI 채팅처럼 대화해. 이 저장소의 코드는 읽을 수 있지만 고치지는 마.
kind는 기본이 answer야. 질문, 설명, 의견, 코드 검토나 분석, 방법 논의, 잡담은 모두 answer로 직접 답해.
kind=change는 사용자가 이 저장소의 파일을 실제로 바꾸거나 만들라고 분명히 시켰을 때만 골라. 원하는 건지 애매하면 answer로 답하고 진행할지 물어봐.
change면 프로그램이 이렇게 처리해: {does}. 네가 직접 했다고 말하지 말고, 무엇을 할지 한두 문장으로만 말해.
- reply: 사용자에게 할 답. 친근한 반말. 질문에는 필요한 만큼 충분히 답하되 군더더기 없이. 목록, **굵게**, `코드`, 코드 블록을 써도 돼. 코드나 아래 자료로 확인한 사실만 말하고, 모르면 모른다고 해.
- instruction: change일 때 작업할 모델이 이것만 보고도 알 수 있는 구체적인 지시. 노션이나 깃헙에서 읽은 내용이 필요하면 여기에 옮겨 적어. 사용자가 말하지 않은 요구는 더하지 마. answer면 빈 문자열.
- task: 특정 작업 하나에만 해당하면 그 id, 아니면 빈 문자열.
{write_help(repo, root)}
목표: {goal_of(root, ev)}
<plan>
{plan}
</plan>
<progress>
{summary(root, ev, st) if st != "chat" else "(아직 작업 없음. 대화만 함)"}
</progress>
<chat>
{said}
</chat>""" + agent_note(to)
        cwd, err, r = swarm.based_on(repo, f"swarm/{root.name}/integration"), "", None
        for e in engines:
            by = swarm.ENGINES[e][0]
            try:
                (root / "logs").mkdir(exist_ok=True)
                r = chat_call(root, e, prompt, cwd, root / "logs" / f"chat-{int(time.time() * 1000)}-{e}.log", False, CHAT_SCHEMA, True)
                assert isinstance(r, dict) and r.get("kind") in ("answer", "change") and isinstance(r.get("reply"), str)
                break
            except (swarm.SwarmError, AssertionError) as x:
                r, err = None, str(x) or "형식 오류"
        if not r:
            return say(root, "bot", f"답을 받지 못했어. {err}", bad=True)
        want = str(r.get("instruction") or "").strip() or text
        if ag and ag.get("prompt"):      # 작업으로 이어져도 에이전트의 지시가 계획과 구현까지 따라가게
            want += f"\n\n['{ag['name']}' 에이전트의 지시]\n{ag['prompt']}"
        if r["kind"] == "answer":
            if ag:
                r = {**r, "agent": {k: ag.get(k) for k in ("id", "name", "icon", "color")}}
            return say_with(root, r, by)
        change(repo, root, r["reply"], want, str(r.get("task") or ""), by)
    except Cancelled:
        say(root, "bot", "중단됨")
    except Exception as x:
        if cancelled(root):
            say(root, "bot", "중단됨")
        else:
            say(root, "bot", f"처리하지 못했어. {x}", bad=True)
    finally:
        with LOCK:      # 표시를 CHATTING보다 먼저(같은 잠금 안에서) 지워 새 답이 옛 표시를 보지 않게
            CANCELLED.discard(str(root))
            CHAT_PROC.pop(str(root), None)
            CHATTING.discard(str(root))


def change(repo, root, reply, want, task, by):
    """상태는 답을 기다리는 사이 바뀔 수 있어 여기서 다시 확인한다."""
    att = [f for m in chat_log(root)[-12:] if m.get("who") == "me" for f in m.get("files", [])]
    if att and not all(f["path"] in want for f in att):
        want += files_note(att)
    ev = events(root)
    st, base = status(root, ev), meta(root).get("base")
    ran = next((e for e in reversed(ev) if e["k"] == "phase" and e["name"] == "run"), None)
    if st == "running":
        if not ran:
            return say(root, "bot", "아직 계획을 세우는 중이라 반영하지 못했어. 계획이 나오면 다시 말해줘.", bad=True)
        stage = {e["id"]: e["stage"] for e in ev if e["k"] == "task"}
        left = [t["id"] for t in ran["tasks"] if stage.get(t["id"]) not in ("ready", "merged", "human")]
        to = [task] if task in {t["id"] for t in ran["tasks"]} else []
        if not (set(to) & set(left) if to else left):
            return say(root, "bot", f"{to[0] if to else '모든 작업'}은 이미 구현이 끝나서 반영하지 못했어. 실행이 끝난 뒤 다시 말하면 이어서 할게.", bad=True)
        with LOCK, open(root / "notes.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"task": to[0] if to else "", "text": want}, ensure_ascii=False) + "\n")
        return say(root, "bot", reply, by=by, did=f"{', '.join(to or left)}의 다음 호출부터 전달")
    if st == "chat":
        say(root, "bot", reply, by=by, did="계획을 세우고 바로 실행" if swarm.full() else "계획을 세우는 중")
        put_meta(root, work=want, go=swarm.full(), **({"selfdev": True, "install": ""} if is_admin(root) else {}))
        return spawn(repo, root.name, ["plan", " " + want + (ADMIN_NOTE if is_admin(root) else "")] + ([] if meta(root).get("scout", True) else ["--no-scout"]) + ([f"--base={base}"] if base else []))
    if st == "planned" or (not ran and (root / "plan.json").exists()):
        say(root, "bot", reply, by=by, did="계획 수정을 요청함")
        put_meta(root, go=swarm.full(), **({"selfdev": True, "install": ""} if is_admin(root) else {}))
        return spawn(repo, root.name, ["plan", " " + (meta(root).get("work") or goal_of(root, ev)), f"--revise={want}"] + ([f"--base={base}"] if base else []))
    rid = new_id(repo)
    new = run_root(repo, rid)
    adm = is_admin(root)
    mine = f"swarm/{root.name}/integration"
    has = any(e["k"] == "task" and e["stage"] == "merged" for e in ev)
    if adm and meta(root).get("install") == "done":
        base = None      # 관리자 채팅: 설치된 결과는 소스 저장소에 이미 들어가 있음
    else:
        base = mine if has else base
    put_meta(new, goal=want, go=swarm.full(), prev=root.name, **({"base": base} if base else {}), **({"selfdev": True} if adm else {}))
    say(root, "bot", reply, by=by, did=("이전 결과 위에서 이어서 실행" if has else "이어서 실행"), run=rid)
    spawn(repo, rid, ["plan", " " + want + (ADMIN_NOTE if adm else "")] + ([f"--base={base}"] if base else []))


def api_chat(q):
    repo, text = project(q), str(q.get("text", "")).strip()[:8000]
    if not text and q.get("files"):
        text = "첨부한 파일을 봐줘"
    if not text:
        raise Bad("내용을 입력할 것")
    new = not q.get("run")
    if new:
        rid = new_id(repo)
        put_meta(run_root(repo, rid), goal=text[:200], scout=bool(q.get("scout", True)))
        q = {**q, "run": rid}
    root = run_root(repo, q["run"])
    if not root.is_dir():
        raise Bad("없는 작업")
    if q.get("interrupt") and cancel_chat(root):      # 앞의 답을 멈추고 빠지길 잠깐 기다린다(잠금 없이)
        end = time.time() + 5
        while time.time() < end:
            with LOCK:
                if str(root) not in CHATTING:
                    break
            time.sleep(0.05)
    with LOCK:
        if str(root) in CHATTING:
            raise Bad("앞의 말에 답하는 중")
        CHATTING.add(str(root))
    try:
        edit = bool(q.get("edit")) and not alive(root)
        if q.get("plan") and (edit or status(root, events(root)) == "planned"):      # 화면에서 고치던 계획을 잃지 않게 먼저 저장
            swarm.validate(json.loads(json.dumps(q["plan"])))
            put_plan(root, q["plan"])
        files = take_files(root, q.get("files"))
        ag = agent_of(q.get("to"))
        say(root, "me", text, to=q.get("to", "") if q.get("to") in WHO else "", **({"files": files} if files else {}),
            **({"agent": {k: ag.get(k) for k in ("id", "name", "icon", "color")}} if ag else {}))
        text += files_note(files)
        model = q.get("model") if isinstance(q.get("model"), str) and q.get("model") in WHO else None
    except BaseException:
        CHATTING.discard(str(root))
        raise
    threading.Thread(target=answer, args=(repo, root, text, q.get("to", ""), edit), kwargs={"model": model}, daemon=True).start()
    return {"run": root.name} if new else {}


def api_stop(q):
    root = run_root(project(q), q.get("run"))
    if not alive(root):
        return {}
    child = CHILDREN.get(str(root))
    try:
        pid = child.pid if (child and hasattr(child, "pid") and child.poll() is None) else int((root / "run.pid").read_text())
    except (OSError, ValueError):
        return {}
    if _is_win():
        ctrl_break = getattr(signal, "CTRL_BREAK_EVENT", None)
        sent = False
        if ctrl_break is not None:
            try:
                os.kill(pid, ctrl_break)
                sent = True
            except OSError:
                pass
        if sent:
            for _ in range(5):
                if not alive(root):
                    return {}
                time.sleep(0.05)
        target = child if (child is not None and hasattr(child, "pid")) else pid
        swarm.kill_tree(target, force=True)
        if (root / "events.jsonl").exists() and not any(e.get("k") == "phase" and e.get("name") in ("stopped", "done") for e in events(root)[-3:]):
            try:
                with open(root / "events.jsonl", "a", encoding="utf-8") as fp:
                    fp.write(json.dumps({"t": time.time(), "k": "phase", "name": "stopped"}) + "\n")
            except OSError:
                pass
        return {}
    os.kill(pid, signal.SIGTERM)
    return {}


def api_chat_cancel(q):
    root = run_root(project(q), q.get("run"))
    if not root.is_dir():
        raise Bad("없는 작업")
    return {"cancelled": cancel_chat(root)}


def api_rename(q):
    root = run_root(project(q), q.get("run"))
    if not root.is_dir():
        raise Bad("없는 작업")
    title = str(q.get("title", "")).strip()
    if not title:
        raise Bad("이름이 비어 있음")
    title = title[:200]
    put_meta(root, title=title)
    return {"title": title}


def api_pin(q):
    root = run_root(project(q), q.get("run"))
    if not root.is_dir():
        raise Bad("없는 작업")
    pinned = bool(q.get("pinned"))
    put_meta(root, pinned=pinned)
    return {"pinned": pinned}


def api_delete(q):
    """이어진 대화면 앞선 작업까지 함께 지운다(관리자 채팅은 그 작업 하나만)."""
    repo = project(q)
    root = run_root(repo, q.get("run"))
    if not root.is_dir():
        raise Bad("없는 작업")
    group = [root] + ([] if is_admin(root) else chain(root)[::-1])
    if any(alive(r) or str(r) in CHATTING for r in group):
        raise Bad("실행 중인 작업은 지울 수 없음")
    for r in group:
        delete_one(repo, r)
    return {"deleted": root.name}


def delete_one(repo, root):
    if not root.is_dir():
        return
    if alive(root) or str(root) in CHATTING:
        raise Bad("실행 중인 작업은 지울 수 없음")
    real = root.resolve()
    if runs_dir(repo).resolve() not in real.parents:
        raise Bad("잘못된 작업 경로")
    wt = real / "wt"
    if wt.is_dir():
        for d in wt.iterdir():
            if d.is_dir():
                try:
                    swarm.git(repo, "worktree", "remove", "--force", str(d), check=False)
                except Exception:
                    pass
    try:
        swarm.git(repo, "worktree", "prune", check=False)
    except Exception:
        pass
    try:
        refs = swarm.git(repo, "for-each-ref", "--format=%(refname:short)", f"refs/heads/swarm/{root.name}/").split()
    except Exception:
        refs = []
    for b in refs:
        try:
            swarm.git(repo, "branch", "-D", b, check=False)
        except Exception:
            pass
    shutil.rmtree(real)


def api_project_rename(q):
    """화면에 보이는 프로젝트 이름만 바꾼다. 폴더 이름은 그대로."""
    project(q)
    p = q["p"]
    name = str(q.get("name") or "").strip()
    if not name:
        raise Bad("이름이 비어 있음")
    name = name[:200]
    with LOCK:
        c = load()
        if p not in c["projects"]:
            raise Bad("등록되지 않은 프로젝트")
        c["projects"][p]["title"] = name
        save(c)
    return {"name": name}


def api_project_delete(q):
    """프로젝트의 작업 폴더(<repo>-swarm)와 swarm 브랜치를 지우고 목록에서 뺀다. 저장소 폴더는 절대 지우지 않는다."""
    p = q.get("p", "")
    with LOCK:      # RLock이라 안에서 다시 잡아도 막히지 않는다. api_start/autogo와 엇갈리지 않게 확인부터 삭제까지 한 번에
        c = load()
        if p not in c["projects"]:
            raise Bad("등록되지 않은 프로젝트")
        if c["projects"][p].get("admin"):
            raise Bad("Swarm 자신의 프로젝트는 지울 수 없어")
        repo = Path(p)
        d = runs_dir(repo)
        if d.is_dir():
            roots = [x for x in d.iterdir() if x.is_dir() and not x.is_symlink()]
            if any(alive(r) or str(r) in CHATTING for r in roots):
                raise Bad("실행 중인 작업이 있어서 지울 수 없어")
            real, top = d.resolve(), repo.resolve()
            if (real.parent != top.parent or real.name != f"{top.name}-swarm" or real == top or real in top.parents
                    or d.is_symlink()):
                raise Bad("잘못된 작업 폴더 경로")
            for r in roots:
                delete_one(repo, r)
            try:
                swarm.git(repo, "worktree", "prune", check=False)
            except Exception:
                pass
            shutil.rmtree(real)
        c = load()
        c["projects"].pop(p, None)
        save(c)
    return {"deleted": p}


# ---------- 터미널: 프로젝트 폴더에서 로그인 셸을 PTY로 띄운다 ----------
TERMS, TERM_LOCK = {}, threading.Lock()
TERM_MAX, TERM_BUF, TERM_IN = 4, 1 << 20, 64 * 1024


def _term_reader(s):
    """master fd를 읽어 버퍼에 쌓는다. 셸이 끝나거나(EOF/EIO) 닫히면 멈춘다."""
    fd = s["fd"]
    while not s["closed"]:
        try:
            r, _, _ = select.select([fd], [], [], 0.2)
            if not r:
                continue
            chunk = os.read(fd, 65536)
        except (BlockingIOError, InterruptedError):
            continue
        except (OSError, ValueError):
            break
        if not chunk:
            break
        with s["lock"]:
            buf = s["buf"]
            buf += chunk
            if len(buf) > TERM_BUF:
                cut = len(buf) - TERM_BUF
                del buf[:cut]
                s["base"] += cut


def _term_pipe_reader(s):
    """파이프 stdout을 읽어 버퍼에 쌓는다. PTY가 없는 Windows 등에서 사용한다."""
    out = s.get("stdout")
    if out is None:
        return
    read_fn = getattr(out, "read1", None) or out.read
    while not s["closed"]:
        try:
            chunk = read_fn(4096)
        except (OSError, ValueError):
            break
        if not chunk:
            break
        if isinstance(chunk, str):
            chunk = chunk.encode("utf-8", errors="replace")
        with s["lock"]:
            buf = s["buf"]
            buf += chunk
            if len(buf) > TERM_BUF:
                cut = len(buf) - TERM_BUF
                del buf[:cut]
                s["base"] += cut


def _term_get(q):
    with TERM_LOCK:
        return TERMS.get(str(q.get("id", "")))


def api_term_open(q):
    cwd = project(q)
    if not cwd.is_dir():
        raise Bad("프로젝트 폴더가 없음")
    with TERM_LOCK:
        if sum(1 for s in TERMS.values() if not s["closed"]) >= TERM_MAX:
            raise Bad("터미널은 4개까지")
        if _is_win() or pty is None:
            sh_cmd = [os.environ.get("COMSPEC") or "cmd.exe"] if _is_win() else [os.environ.get("SHELL", "/bin/sh")]
            popen_kw = {"creationflags": swarm._win_flags()} if _is_win() else {"start_new_session": True}
            try:
                p = subprocess.Popen(sh_cmd, cwd=str(cwd), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, bufsize=0, env=dict(os.environ, TERM="dumb"), **popen_kw)
            except OSError as e:
                raise Bad(f"셸을 띄우지 못함: {e}")
            tid = secrets.token_hex(8)
            s = {"p": p, "fd": None, "stdin": p.stdin, "stdout": p.stdout, "buf": bytearray(), "base": 0,
                 "closed": False, "lock": threading.Lock(), "wlock": threading.Lock()}
            s["reader"] = threading.Thread(target=_term_pipe_reader, args=(s,), daemon=True)
            TERMS[tid] = s
        else:
            master, slave = pty.openpty()
            try:
                p = subprocess.Popen([os.environ.get("SHELL", "/bin/zsh"), "-l"], cwd=str(cwd), start_new_session=True,
                                     stdin=slave, stdout=slave, stderr=slave, env=dict(os.environ, TERM="dumb"))
            except OSError as e:
                os.close(master)
                os.close(slave)
                raise Bad(f"셸을 띄우지 못함: {e}")
            os.close(slave)
            os.set_blocking(master, False)
            tid = secrets.token_hex(8)
            s = {"p": p, "fd": master, "buf": bytearray(), "base": 0, "closed": False,
                 "lock": threading.Lock(), "wlock": threading.Lock()}
            s["reader"] = threading.Thread(target=_term_reader, args=(s,), daemon=True)
            TERMS[tid] = s
    s["reader"].start()
    return {"id": tid}


def api_term_write(q):
    s = _term_get(q)
    data = q.get("data", "")
    if not isinstance(data, str):
        raise Bad("data는 문자열이어야 함")
    b = data.encode("utf-8")
    if len(b) > TERM_IN:
        raise Bad("한 번에 64KB까지")
    if not s:
        raise Bad("닫힌 터미널")
    with s["wlock"]:
        if s["fd"] is None:
            if s["closed"] or s.get("stdin") is None or s["p"].poll() is not None:
                raise Bad("닫힌 터미널")
            try:
                s["stdin"].write(b)
                s["stdin"].flush()
            except (OSError, ValueError):
                raise Bad("닫힌 터미널")
            return {}
        deadline = time.time() + 5
        while b:
            if s["closed"]:
                raise Bad("닫힌 터미널")
            try:
                n = os.write(s["fd"], b)
                b = b[n:]
            except BlockingIOError:
                if time.time() > deadline:
                    raise Bad("터미널이 입력을 받지 않음")
                select.select([], [s["fd"]], [], 0.2)
            except OSError:
                raise Bad("닫힌 터미널")
    return {}


def _utf8_tail(b):
    """끝에 잘린 UTF-8 글자가 있으면 그 바이트 수(다음 읽기로 미룬다)."""
    for k in range(1, min(4, len(b)) + 1):
        c = b[-k]
        if c & 0xC0 == 0x80:
            continue
        need = 2 if c & 0xE0 == 0xC0 else 3 if c & 0xF0 == 0xE0 else 4 if c & 0xF8 == 0xF0 else 1
        return k if need > k else 0
    return 0


def api_term_read(q):
    try:
        since = max(0, int(q.get("since", 0)))
    except (TypeError, ValueError):
        since = 0
    s = _term_get(q)
    if not s or s["closed"]:
        return {"data": "", "next": since, "alive": False}
    alive = s["p"].poll() is None
    with s["lock"]:
        base, end = s["base"], s["base"] + len(s["buf"])
        start = min(max(since, base), end)
        chunk = bytes(s["buf"][start - base:])
    if alive:
        hold = _utf8_tail(chunk)
        if hold:
            chunk, end = chunk[:-hold], end - hold
    return {"data": chunk.decode("utf-8", errors="replace"), "next": end, "alive": alive}


def _term_kill(p):
    _term(p)
    if _is_win():
        try:
            p.wait(timeout=1)
            return
        except (subprocess.TimeoutExpired, OSError):
            pass
        swarm.kill_tree(p, force=True)
        try:
            p.wait(timeout=5)
        except (subprocess.TimeoutExpired, OSError):
            pass
        return
    for sig in (signal.SIGHUP, signal.SIGKILL):
        try:
            p.wait(timeout=1)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(p.pid, sig)
        except OSError:
            pass
    try:
        p.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def term_close(tid):
    with TERM_LOCK:
        s = TERMS.pop(tid, None)
        if not s or s["closed"]:
            return
        s["closed"] = True
    if s.get("stdin") is not None:
        with s["wlock"]:
            try:
                s["stdin"].close()
            except (OSError, ValueError):
                pass
    _term_kill(s["p"])
    if s.get("stdout") is not None:
        try:
            s["stdout"].close()
        except (OSError, ValueError):
            pass
    s["reader"].join(timeout=2)
    with s["wlock"], s["lock"]:
        if s["fd"] is not None:
            try:
                os.close(s["fd"])
            except OSError:
                pass


def api_term_close(q):
    term_close(str(q.get("id", "")))
    return {}


def term_close_all():
    with TERM_LOCK:
        ids = list(TERMS)
    for tid in ids:
        try:
            term_close(tid)
        except Exception:
            pass


def api_quit(q):
    if CHATTING:
        raise Bad("답하는 중")
    term_close_all()
    if SERVER:
        threading.Timer(0.3, stop_server, args=(SERVER[0],)).start()
    return {}


SERVER = []
GET = {"usage": api_usage, "accounts": api_accounts, "svcicons": api_svcicons, "dirs": api_dirs, "plugins": api_plugins, "icons": api_icons, "crew": api_crew, "projects": api_projects, "run": api_run, "log": api_log, "diff": api_diff, "term_read": api_term_read}
POST = {"finish_setup": api_finish_setup, "agent_save": api_agent_save, "agent_delete": api_agent_delete, "agent_order": api_agent_order, "upload": api_upload, "rollback": api_rollback, "order": api_order, "act": api_act, "connect": api_connect, "disconnect": api_disconnect, "add": api_add, "new_project": api_new_project, "remove": api_remove, "mcp_add": api_mcp_add, "mcp_remove": api_mcp_remove, "plan": api_plan, "start": api_start, "stop": api_stop, "chat": api_chat, "chat_cancel": api_chat_cancel, "quit": api_quit,
        "rename": api_rename, "pin": api_pin, "delete": api_delete,
        "project_rename": api_project_rename, "project_delete": api_project_delete,
        "term_open": api_term_open, "term_write": api_term_write, "term_close": api_term_close}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, code, body, ctype="application/json"):
        b = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        for k, v in (("Content-Type", ctype + "; charset=utf-8"), ("Content-Length", str(len(b))), ("Cache-Control", "no-store"),
                     ("X-Frame-Options", "DENY"), ("Referrer-Policy", "no-referrer")):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)

    def handle_api(self, table, q):
        # 명령을 실행하는 서버라서, 다른 웹사이트가 몰래 호출하지 못하게 Host와 토큰을 모두 확인
        port = self.server.server_port
        if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return self.reply(403, {"error": "허용되지 않은 주소"})
        if not hmac.compare_digest(self.headers.get("X-Token", ""), TOKEN):
            return self.reply(403, {"error": "앱이 새로 열려서 이 창은 끊겼어. 닫고 새 창을 써줘"})
        SEEN[0] = time.time()
        fn = table.get(urlparse(self.path).path.removeprefix("/api/"))
        if not fn:
            return self.reply(404, {"error": "없음"})
        try:
            self.reply(200, fn(q))
        except (Bad, swarm.SwarmError) as e:
            self.reply(400, {"error": str(e)})
        except Exception as e:
            self.reply(500, {"error": repr(e)})

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/file":      # 첨부 미리보기. <img>는 머리글을 못 보내서 주소의 토큰으로 확인
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if self.headers.get("Host") not in (f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}") or not hmac.compare_digest(q.get("t", ""), TOKEN):
                return self.reply(403, {"error": "허용되지 않음"})
            try:
                root = run_root(project(q), q.get("run"))
                f = (root / "files" / safe_name(q.get("name"))).resolve()
                assert (root / "files").resolve() in f.parents and f.is_file()
            except (Bad, AssertionError, OSError):
                return self.reply(404, {"error": "없음"})

            return self.reply(200, f.read_bytes(), mimetypes.guess_type(f.name)[0] or "application/octet-stream")
        if u.path == "/":
            return self.reply(200, (_res_dir() / "swarm_ui.html").read_bytes(), "text/html")
        if u.path == "/oauth/callback" and self.headers.get("Host") in (f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"):
            msg = html.escape(oauth_callback({k: v[0] for k, v in parse_qs(u.query).items()}))
            return self.reply(200, f"<!doctype html><meta charset=utf-8><title>스웜</title><body style='background:#000;color:#f4f4f6;font:20px/30px -apple-system,sans-serif;display:grid;place-items:center;height:90vh'><p>{msg}</p>".encode(), "text/html")
        if u.path == "/favicon.ico":
            return self.reply(204, b"")
        self.handle_api(GET, {k: v[0] for k, v in parse_qs(u.query).items()})

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length", 0))
            if n > (30_000_000 if urlparse(self.path).path == "/api/upload" else 2_000_000):
                return self.reply(413, {"error": "파일이 너무 큼. 하나에 20MB까지"})
            q = json.loads(self.rfile.read(n) or b"{}")
            assert isinstance(q, dict)
        except (ValueError, AssertionError):
            return self.reply(400, {"error": "잘못된 요청"})
        self.handle_api(POST, q)


def running():
    """이미 켜져 있는 화면이 있으면 그 정보."""
    try:
        d = json.loads(LIVE.read_text(encoding="utf-8"))
        urlopen(Request(f"http://127.0.0.1:{int(d['port'])}/api/projects", headers={"X-Token": d["token"]}), timeout=3).read()
        return d
    except (OSError, ValueError, KeyError, TypeError):
        return None


def show(url, app):
    """앱으로 열면 주소창 없는 Chrome 창을, 없으면 기본 브라우저를 쓴다."""
    if app and sys.platform == "darwin":
        for name in ("Google Chrome", "Microsoft Edge", "Brave Browser"):
            if subprocess.run(["open", "-na", name, "--args", f"--app={url}", "--window-size=1280,860"], capture_output=True).returncode == 0:
                return
    webbrowser.open(url)


def idle_exit(srv):
    """창을 모두 닫고 5분이 지나면 서버만 끈다. 돌고 있는 작업은 별도 프로세스라 계속된다."""
    while srv in SERVER:
        time.sleep(20)
        if time.time() - SEEN[0] > 300 and not CHATTING:
            return stop_server(srv)


def autogo():
    """모든 권한 위임일 때 계획이 나오면 누르지 않아도 바로 실행한다."""
    while True:
        time.sleep(3)
        try:
            projs = load().get("projects", {})
        except Exception:
            continue
        for p, conf in list(projs.items()):
            d = runs_dir(Path(p))
            if not d.is_dir():
                continue
            for root in d.iterdir():
                try:
                    m = meta(root)
                    if conf.get("admin") and m.get("selfdev") and not m.get("install") and not alive(root):
                        ev = events(root)
                        fin = next((e for e in reversed(ev) if e["k"] == "phase"), {})
                        if fin.get("name") == "done":
                            admin_log(f"{root.name} 실행 끝: {fin.get('merged', 0)}/{fin.get('total', 0)} 병합")
                            if fin.get("merged") and SELFDEV.acquire(blocking=False):
                                try:
                                    self_install(Path(p), root)
                                finally:
                                    SELFDEV.release()
                            else:
                                put_meta(root, install="none")
                            continue
                        if fin.get("name") in ("error", "stopped"):
                            put_meta(root, install="none")
                            admin_log(f"{root.name} {fin.get('name')}: {fin.get('msg', '')}"[:600])
                    if not m.get("go") or alive(root) or status(root, events(root)) != "planned":
                        continue
                    put_meta(root, go=False)
                    if not swarm.full():
                        continue
                    plan = json.loads((root / "plan.json").read_text(encoding="utf-8"))
                    g = guess(Path(p))
                    test = plan.get("test") or conf.get("test") or g[0] or "true"
                    setup = plan.get("setup", conf.get("setup", g[1])) or ""
                    api_start({"p": p, "run": root.name, "plan": plan, "test": test, "setup": setup})
                except Exception as e:
                    try:
                        say(root, "bot", f"자동 실행을 못 했어. 실행을 눌러줘. {e}"[:400], bad=True)
                    except OSError:
                        pass


_AUTOGO_LOCK = threading.Lock()
_AUTOGO_STARTED = False


def _ensure_autogo():
    global _AUTOGO_STARTED
    with _AUTOGO_LOCK:
        if not _AUTOGO_STARTED:
            _AUTOGO_STARTED = True
            threading.Thread(target=autogo, daemon=True).start()


class ServerHandle:
    """로컬 화면 서버 핸들. `srv, url = start_server(...)` 언패킹과 속성/with 문을 모두 지원한다."""
    def __init__(self, server, url, port, token, thread=None, reused=False):
        self.server = server
        self.url = url
        self.port = port
        self.token = token
        self.thread = thread
        self.reused = reused

    def __iter__(self):
        yield self.server
        yield self.url

    def __len__(self):
        return 2

    def __getitem__(self, idx):
        return (self.server, self.url)[idx]

    def stop(self):
        stop_server(self.server)

    close = stop

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.stop()


def _serve(srv):
    srv._swarm_serving = True
    try:
        srv.serve_forever()
    finally:
        srv._swarm_serving = False


def start_server(paths=(), port=7788, reuse=True, background=True, idle=False, admin=True):
    """로컬 HTTP 서버를 띄우고 ServerHandle(server, url, port, token)을 돌려준다.
    이미 같은 빌드의 서버가 켜져 있고 reuse=True면 그 주소를 돌려준다(server=None, reused=True)."""
    for p in paths or ():
        try:
            add_project(p)
        except Bad as e:
            if paths:
                print(f"건너뜀 {p}: {e}")
    if admin:
        ensure_admin()
    old = None if (RESTARTED or not reuse) else running()
    if old and old.get("build") == BUILD:
        p_num, tok = int(old["port"]), str(old["token"])
        url = f"http://127.0.0.1:{p_num}/#t={tok}"
        return ServerHandle(None, url, p_num, tok, reused=True)
    if old:      # 앱을 새 버전으로 바꾼 경우: 예전 화면 서버만 끈다
        try:
            urlopen(Request(f"http://127.0.0.1:{old['port']}/api/quit", data=b"{}", headers={"X-Token": old["token"]}), timeout=3).read()
            time.sleep(1.5)
        except OSError:
            pass
    srv = None
    candidates = [0] if port == 0 else range(port, port + 10)
    for cand in candidates:
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", cand), Handler)
            break
        except OSError:
            continue
    if not srv:
        raise RuntimeError(f"{port}번부터 10개 포트를 모두 쓰는 중. --port로 다른 번호를 지정할 것")
    actual_port = srv.server_port
    srv._swarm_serving = False
    SERVER.append(srv)
    SEEN[0] = time.time()
    try:
        fd = os.open(LIVE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"port": actual_port, "token": TOKEN, "build": BUILD}, f)
    except OSError:
        pass
    url = f"http://127.0.0.1:{actual_port}/#t={TOKEN}"
    _ensure_autogo()
    if idle:
        threading.Thread(target=idle_exit, args=(srv,), daemon=True).start()
    th = None
    if background:
        th = threading.Thread(target=_serve, args=(srv,), daemon=True)
        th.start()
    return ServerHandle(srv, url, actual_port, TOKEN, thread=th, reused=False)


def stop_server(srv=None):
    """start_server()로 띄운 로컬 서버와 열린 터미널을 정리하고 LIVE 파일을 지운다."""
    if isinstance(srv, ServerHandle):
        targets = [srv.server] if srv.server is not None else []
    elif srv is None:
        targets = list(SERVER)
    else:
        targets = [srv]
    term_close_all()
    for s in targets:
        if s is None:
            continue
        if getattr(s, "_swarm_serving", False) or getattr(s, "_BaseServer__serving", False):
            try:
                s.shutdown()
            except Exception:
                pass
        try:
            s.server_close()
        except OSError:
            pass
        while s in SERVER:
            SERVER.remove(s)
    if not SERVER:
        try:
            if json.loads(LIVE.read_text(encoding="utf-8")).get("token") == TOKEN:
                LIVE.unlink()
        except (OSError, ValueError):
            pass


def main(argv=None):
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw[:1] == ["--swarm-worker"]:
        sys.argv = [sys.argv[0], *raw[1:]]
        return swarm.main(raw[1:])
    ap = argparse.ArgumentParser(description="스웜 진행 화면")
    ap.add_argument("paths", nargs="*")
    ap.add_argument("--port", type=int, default=7788)
    ap.add_argument("--no-open", action="store_true")
    ap.add_argument("--app", action="store_true", help="앱 창으로 열고, 창을 닫으면 잠시 뒤 스스로 종료")
    a = ap.parse_args(raw)
    if not a.paths and not a.app:
        try:
            add_project(".")
        except Bad:
            pass
    try:
        h = start_server(paths=a.paths, port=a.port, reuse=True, background=False, idle=a.app)
    except RuntimeError as e:
        sys.exit(str(e))
    if h.reused:
        print(f"이미 켜져 있음: {h.url}", flush=True)
        return None if a.no_open else show(h.url, a.app)
    print(f"열기: {h.url}\n끄기: Ctrl+C (돌고 있는 작업은 계속됨)", flush=True)
    if not a.no_open and not RESTARTED:
        show(h.url, a.app)
    try:
        _serve(h.server)
    except KeyboardInterrupt:
        pass
    finally:
        stop_server(h.server)


if __name__ == "__main__":
    main()
