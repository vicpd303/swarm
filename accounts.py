"""서비스 계정 연결. 한 번 로그인하면 스웜 전체가 쓴다.

각 서비스의 공식 원격 MCP 서버에 OAuth(PKCE)로 로그인한다. 비밀번호는 서비스 웹사이트에서만 입력하고 스웜은 보지 않는다.
받은 토큰은 이 컴퓨터의 ~/.swarm-accounts.json(본인만 읽기)에만 두고, 그 서비스 주소로만 보낸다.
"""
import base64, contextlib, hashlib, json, os, secrets, ssl, sys, tempfile, time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

if sys.platform == "win32":
    import msvcrt
    fcntl = None
else:
    import fcntl
    msvcrt = None

SERVICES = {
    "notion": ("Notion", "https://mcp.notion.com/mcp"),
    "linear": ("Linear", "https://mcp.linear.app/mcp"),
    "sentry": ("Sentry", "https://mcp.sentry.dev/mcp"),
    "atlassian": ("Atlassian", "https://mcp.atlassian.com/v1/mcp"),
    "vercel": ("Vercel", "https://mcp.vercel.com"),
    "stripe": ("Stripe", "https://mcp.stripe.com"),
    "intercom": ("Intercom", "https://mcp.intercom.com/mcp"),
    "monday": ("monday.com", "https://mcp.monday.com/mcp"),
}
STORE = Path.home() / ".swarm-accounts.json"
PENDING, TOOLS = {}, {}


class AccountError(Exception):
    pass


def _ctx():
    c = ssl.create_default_context()
    if not c.cert_store_stats()["x509_ca"] and os.path.exists("/etc/ssl/cert.pem"):      # python.org 파이썬은 인증서가 비어 있을 수 있다
        c.load_verify_locations("/etc/ssl/cert.pem")
    return c


def http(url, body=None, headers=(), form=False, timeout=30):
    """(헤더, 본문). https만 허용(테스트용 127.0.0.1 제외)."""
    u = urlparse(url)
    if u.scheme != "https" and u.hostname != "127.0.0.1":
        raise AccountError("안전하지 않은 주소")
    h = {"User-Agent": "swarm-app/1.0", "Accept": "application/json", **dict(headers)}
    data = None
    if body is not None:
        data = urlencode(body).encode() if form else json.dumps(body).encode()
        h["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
    try:
        with urlopen(Request(url, data=data, headers=h), timeout=timeout, context=_ctx() if u.scheme == "https" else None) as r:
            return r.headers, r.read().decode("utf-8", "replace")
    except HTTPError as e:
        x = AccountError(f"{u.hostname} 응답 {e.code}: {e.read().decode('utf-8', 'replace')[:300]}")
        x.code = e.code
        raise x
    except (URLError, OSError) as e:
        raise AccountError(f"{u.hostname}에 연결하지 못함: {getattr(e, 'reason', e)}")


def _read():
    try:
        return json.loads(STORE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


@contextlib.contextmanager
def _locked():
    """화면과 실행 중인 작업이 동시에 토큰을 갱신하면 한쪽이 무효가 되므로 한 번에 하나만."""
    fd = os.open(str(STORE) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    locked, m = False, None
    try:
        if sys.platform == "win32":
            m = msvcrt if msvcrt is not None else __import__("msvcrt")
            if os.fstat(fd).st_size == 0:
                try:
                    os.write(fd, b"\x00")
                except OSError:
                    pass
            os.lseek(fd, 0, os.SEEK_SET)
            m.locking(fd, m.LK_LOCK, 1)
            locked = True
        else:
            f = fcntl if fcntl is not None else __import__("fcntl")
            f.flock(fd, f.LOCK_EX)
        d = _read()
        yield d
        t = str(STORE) + ".tmp"
        with os.fdopen(os.open(t, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fp:
            json.dump(d, fp)
        os.replace(t, STORE)
    finally:
        try:
            if locked:
                os.lseek(fd, 0, os.SEEK_SET)
                m.locking(fd, m.LK_UNLCK, 1)
        finally:
            os.close(fd)


def connected():
    return [s for s in SERVICES if s in _read()]


# ---------- 로그인 ----------
def discover(url):
    u = urlparse(url)
    base = f"{u.scheme}://{u.netloc}"
    auth = base
    for path in (f"/.well-known/oauth-protected-resource{u.path}", "/.well-known/oauth-protected-resource"):
        try:
            auth = json.loads(http(base + path)[1])["authorization_servers"][0].rstrip("/")
            break
        except (AccountError, ValueError, KeyError, IndexError, TypeError):
            pass
    a = urlparse(auth)
    for cand in dict.fromkeys((f"{a.scheme}://{a.netloc}/.well-known/oauth-authorization-server{a.path.rstrip('/')}", auth + "/.well-known/oauth-authorization-server")):
        try:
            m = json.loads(http(cand)[1])
            return m["authorization_endpoint"], m["token_endpoint"], m["registration_endpoint"]
        except (AccountError, ValueError, KeyError, TypeError):
            pass
    raise AccountError("이 서비스의 로그인 정보를 찾지 못함")


def begin(sid, redirect):
    """브라우저로 열 로그인 주소."""
    name, url = SERVICES[sid]
    auth, token, reg = discover(url)
    c = json.loads(http(reg, {"client_name": "Swarm", "redirect_uris": [redirect], "grant_types": ["authorization_code", "refresh_token"],
                              "response_types": ["code"], "token_endpoint_auth_method": "none"})[1])
    ver, state = secrets.token_urlsafe(48), secrets.token_urlsafe(24)
    for k in [k for k, v in PENDING.items() if v["sid"] == sid or time.time() - v["t"] > 900]:
        PENDING.pop(k)
    PENDING[state] = {"sid": sid, "t": time.time(), "ver": ver, "redirect": redirect, "token": token, "client": c["client_id"], "secret": c.get("client_secret")}
    if urlparse(auth).scheme != "https" and urlparse(auth).hostname != "127.0.0.1":
        raise AccountError("안전하지 않은 로그인 주소")
    chal = base64.urlsafe_b64encode(hashlib.sha256(ver.encode()).digest()).rstrip(b"=").decode()
    return auth + ("&" if "?" in auth else "?") + urlencode({"response_type": "code", "client_id": c["client_id"], "redirect_uri": redirect, "state": state,
                                                              "code_challenge": chal, "code_challenge_method": "S256", "resource": url})


def _grant(rec, body):
    b = {**body, "client_id": rec["client"], "resource": SERVICES[rec["sid"]][1]}
    if rec.get("secret"):
        b["client_secret"] = rec["secret"]
    t = json.loads(http(rec["token"], b, form=True)[1])
    if not t.get("access_token"):
        raise AccountError("로그인 토큰을 받지 못함")
    return {"sid": rec["sid"], "token": rec["token"], "client": rec["client"], "secret": rec.get("secret"), "access": t["access_token"],
            "refresh": t.get("refresh_token") or rec.get("refresh"), "exp": time.time() + float(t.get("expires_in") or 3600)}


def finish(state, code):
    p = PENDING.pop(state, None)
    if not p or time.time() - p["t"] > 900:
        raise AccountError("만료된 로그인 요청. 스웜에서 다시 연결을 누를 것")
    rec = _grant(p, {"grant_type": "authorization_code", "code": code, "redirect_uri": p["redirect"], "code_verifier": p["ver"]})
    with _locked() as d:
        d[p["sid"]] = rec
    TOOLS.pop(p["sid"], None)
    return p["sid"]


def disconnect(sid):
    with _locked() as d:
        d.pop(sid, None)
    TOOLS.pop(sid, None)


def access(sid, left=60):
    """유효한 토큰. 남은 시간이 left초보다 짧으면 갱신."""
    r = _read().get(sid)
    if not r:
        raise AccountError("연결 안 됨")
    if r["exp"] - time.time() > left:
        return r["access"]
    with _locked() as d:
        r = d.get(sid)
        if not r:
            raise AccountError("연결 안 됨")
        if r["exp"] - time.time() <= left:
            if not r.get("refresh"):
                if r["exp"] > time.time():
                    return r["access"]
                raise AccountError("로그인이 만료됨. 다시 연결할 것")
            try:
                r = d[sid] = _grant(r, {"grant_type": "refresh_token", "refresh_token": r["refresh"]})
            except AccountError as e:
                if getattr(e, "code", 0) in (400, 401):
                    raise AccountError("로그인이 만료됨. 다시 연결할 것")
                raise
        return r["access"]


# ---------- MCP ----------
class Session:
    def __init__(self, sid):
        self.url, self.n = SERVICES[sid][1], 0
        self.h = {"Authorization": "Bearer " + access(sid), "Accept": "application/json, text/event-stream"}
        r = self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "Swarm", "version": "1.0"}})
        self.h["MCP-Protocol-Version"] = r.get("protocolVersion", "2025-06-18")
        http(self.url, {"jsonrpc": "2.0", "method": "notifications/initialized"}, self.h)

    def rpc(self, method, params, timeout=60):
        self.n += 1
        h, text = http(self.url, {"jsonrpc": "2.0", "id": self.n, "method": method, "params": params}, self.h, timeout=timeout)
        if h.get("Mcp-Session-Id"):
            self.h["Mcp-Session-Id"] = h["Mcp-Session-Id"]
        if "text/event-stream" in h.get("Content-Type", ""):
            parts = ["\n".join(x[5:].lstrip() for x in ev.splitlines() if x.startswith("data:")) for ev in text.replace("\r\n", "\n").split("\n\n")]
        else:
            parts = [text]
        for x in parts:
            try:
                m = json.loads(x)
            except ValueError:
                continue
            if isinstance(m, dict) and m.get("id") == self.n:
                if m.get("error"):
                    raise AccountError(str(m["error"].get("message"))[:300])
                return m.get("result") or {}
        raise AccountError("서비스가 답하지 않음")


READ = ("get", "list", "search", "read", "fetch", "query", "find")


def tools(sid, fresh=False):
    """{도구 이름: 읽기 전용인지}. 서비스가 읽기 전용이라고 밝혔거나, 밝히지 않았으면 이름이 읽기인 것만 True."""
    old = TOOLS.get(sid)
    if old and not fresh and time.time() - old[0] < 300:
        return old[1]
    s, res, cur = Session(sid), {}, None
    while True:
        r = s.rpc("tools/list", {"cursor": cur} if cur else {})
        for t in r.get("tools", []):
            a = t.get("annotations") or {}
            words = t["name"].lower().replace("_", "-").split("-")
            words = words[1:] if words[0] == sid else words
            res[t["name"]] = a["readOnlyHint"] is True if "readOnlyHint" in a else bool(words) and words[0] in READ
        cur = r.get("nextCursor")
        if not cur:
            break
    TOOLS[sid] = (time.time(), res)
    return res


def use(sid, tool, args):
    """쓰기 도구 실행. 사용자가 화면에서 내용을 보고 누른 것만 여기로 온다."""
    if tool not in tools(sid):
        raise AccountError(f"{SERVICES[sid][0]}에 없는 도구: {tool}")
    r = Session(sid).rpc("tools/call", {"name": tool, "arguments": args}, timeout=120)
    text = "\n".join(c.get("text", "") for c in r.get("content", []) if c.get("type") == "text")
    if r.get("isError"):
        raise AccountError(text[:500] or "서비스가 거절함")
    return text


@contextlib.contextmanager
def for_claude():
    """Claude에게 넘길 (설정 파일, 허용할 읽기 도구, 서비스 이름, 쓰기 도구). 파일에는 토큰이 있어서 호출이 끝나면 지운다."""
    servers, rules, names, writes = {}, [], [], {}
    for sid in connected():
        try:
            ts = tools(sid)
            servers["swarm_" + sid] = {"type": "http", "url": SERVICES[sid][1], "headers": {"Authorization": "Bearer " + access(sid, 1800)}}
        except AccountError:
            continue
        rules += [f"mcp__swarm_{sid}__{t}" for t, ro in ts.items() if ro]
        writes[sid] = [t for t, ro in ts.items() if not ro]
        names.append(SERVICES[sid][0])
    if not servers:
        yield None, [], [], {}
        return
    fd, path = tempfile.mkstemp(prefix="swarm-", suffix=".json")      # mkstemp는 본인만 읽기로 만든다
    try:
        with os.fdopen(fd, "w") as f:
            json.dump({"mcpServers": servers}, f)
        yield path, rules, names, writes
    finally:
        os.unlink(path)
