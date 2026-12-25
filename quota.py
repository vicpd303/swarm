"""구독별 남은 사용량과, 그에 따라 모델 순서를 정하는 규칙.

어디서 알아내나 (토큰을 따로 쓰지 않는 방법만):
- Claude: 스웜이 부를 때마다 나오는 stream-json의 rate_limit_event (5시간, 주간 사용률)
- Codex: `codex exec --json`의 token_count 이벤트 (rate_limits.primary 5시간, secondary 주간)
- agy: 공식 명령 `agy usage --json` (토큰을 쓰지 않음). 출력 형식이 문서에 없어 구조를 보고 찾는다
- Grok: 남은 양을 알려주는 명령이 없다. 스웜이 쓴 횟수와 한도 오류만 기록한다
자격 증명은 읽지 않는다.
"""
import contextlib, json, os, queue, re, shutil, subprocess, sys, threading, time
from pathlib import Path

if sys.platform == "win32":
    import msvcrt
    fcntl = None
else:
    import fcntl
    msvcrt = None

STORE = Path.home() / ".swarm-quota.json"
VENDORS = ("claude", "codex", "agy", "grok")
WEEK, FIVE = 7 * 86400, 5 * 3600
LIMIT_WORDS = re.compile(r"usage limit|rate.?limit|quota|limit reached|hit your limit|too many requests|\b429\b|exhausted|한도", re.I)


def _read():
    try:
        d = json.loads(STORE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


@contextlib.contextmanager
def _locked():
    """여러 실행이 동시에 쓰므로 한 번에 하나만."""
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


def _v(d, v):
    return d.setdefault(v, {"win": {}, "hist": [], "calls": [], "active": {}})


def _ts(x):
    """초, 밀리초, ISO 문자열 -> 초"""
    if isinstance(x, (int, float)):
        return x / 1000 if x > 1e11 else float(x)
    if isinstance(x, str):
        try:
            from datetime import datetime
            return datetime.fromisoformat(x.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None


def _frac(x):
    """0~1 또는 0~100 -> 0~1"""
    if not isinstance(x, (int, float)):
        return None
    x = x / 100 if x > 1.0001 else x
    return max(0.0, min(1.0, x))


def save(vendor, windows, src):
    """windows: {이름: (사용률 0~1, 초기화 시각|None, 길이초)}"""
    if not windows:
        return
    now = time.time()
    with _locked() as d:
        v = _v(d, vendor)
        for name, (used, reset, span) in windows.items():
            v["win"][name] = {"used": round(used, 4), "reset": reset, "span": span, "src": src, "at": now}
        v.pop("blocked", None) if max(u for u, _, _ in windows.values()) < 0.98 else None
        left = remaining(v)
        if left is not None:
            v["hist"] = [h for h in v["hist"] if now - h[0] < WEEK][-1500:] + [[round(now), round(left, 4)]]


# ---------- 읽어 오기 ----------
def from_claude(out):
    win = {}
    for line in out.splitlines():
        if "rate_limit_event" not in line:
            continue
        try:
            info = json.loads(line).get("rate_limit_info") or {}
        except ValueError:
            continue
        for k, w in (info.get("unifiedWindows") or {}).items():
            span = FIVE if k == "five_hour" else WEEK if k.startswith("seven_day") and "overage" not in k else None
            u = _frac((w or {}).get("utilization"))
            if span and u is not None:
                win["5시간" if span == FIVE else "주간"] = (u, _ts(w.get("resetsAt")), span)
        if not win and _frac(info.get("utilization")) is not None and info.get("rateLimitType") in ("five_hour", "seven_day"):
            span = FIVE if info["rateLimitType"] == "five_hour" else WEEK
            win["5시간" if span == FIVE else "주간"] = (_frac(info["utilization"]), _ts(info.get("resetsAt")), span)
    save("claude", win, "cli")


def from_codex(out):
    last = None
    for line in out.splitlines():
        if "rate_limits" in line:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            stack = [d]
            while stack:
                x = stack.pop()
                if isinstance(x, dict):
                    if isinstance(x.get("rate_limits"), dict):
                        last = x["rate_limits"]
                    stack += x.values()
                elif isinstance(x, list):
                    stack += x
    if not last:
        return
    win, now = {}, time.time()
    for k in ("primary", "secondary"):
        w = last.get(k) or {}
        u = _frac(w.get("used_percent"))
        if u is None:
            continue
        span = int(w.get("window_minutes") or (300 if k == "primary" else 10080)) * 60
        reset = _ts(w.get("resets_at")) or (now + w["resets_in_seconds"] if isinstance(w.get("resets_in_seconds"), (int, float)) else None)
        win["5시간" if span <= 6 * 3600 else "주간" if span >= 6 * 86400 else f"{round(span / 3600)}시간"] = (u, reset, span)
    save("codex", win, "cli")


def parse_agy(data):
    """`agy usage --json` 결과에서 (모델 그룹, 창, 사용률, 초기화)를 찾는다. 형식이 공개돼 있지 않아 키 이름으로 추정."""
    rows = []

    def walk(x, group=""):
        if isinstance(x, list):
            for y in x:
                walk(y, group)
            return
        if not isinstance(x, dict):
            return
        keys = {k.lower(): k for k in x}
        g = next((str(x[keys[k]]) for k in ("group", "modelgroup", "model_group", "model", "name", "label") if k in keys and isinstance(x[keys[k]], str)), group)
        used = left = None
        for k, orig in keys.items():
            val = x[orig]
            if not isinstance(val, (int, float)) or isinstance(val, bool):
                continue
            if re.search(r"remain|left|available", k) and re.search(r"pct|percent|fraction|ratio|^remaining$|^left$", k):
                left = _frac(val)
            elif re.search(r"used|usage|consumed|utili", k) and re.search(r"pct|percent|fraction|ratio|utili", k):
                used = _frac(val)
        if left is not None or used is not None:
            span_txt = " ".join(str(x[o]) for k, o in keys.items() if re.search(r"window|period|limit|type|duration|interval", k))
            span = FIVE if re.search(r"5\s*h|five|hour|300", span_txt, re.I) else WEEK if re.search(r"week|7\s*d|seven|10080", span_txt, re.I) else None
            reset = next((_ts(x[o]) for k, o in keys.items() if re.search(r"reset|refresh|renew", k) and _ts(x[o])), None)
            rows.append((g, span, used if used is not None else 1 - left, reset))
        for k, v in x.items():
            if isinstance(v, (dict, list)):
                walk(v, g)
    walk(data)
    return rows


def _codex_windows(res):
    """app-server의 account/rateLimits/read 응답에서 창들을 찾는다(키 이름이 camelCase/snake_case 둘 다 올 수 있음)."""
    win, now, stack = {}, time.time(), [res]
    while stack:
        x = stack.pop()
        if isinstance(x, dict):
            up = x.get("usedPercent", x.get("used_percent"))
            if isinstance(up, (int, float)):
                mins = x.get("windowDurationMins", x.get("window_minutes", x.get("windowMinutes")))
                span = int(mins) * 60 if isinstance(mins, (int, float)) and mins else None
                reset = _ts(x.get("resetsAt", x.get("resets_at")))
                if span:
                    name = "5시간" if span <= 6 * 3600 else "주간" if span >= 6 * 86400 else f"{round(span / 3600)}시간"
                    if name not in win or _frac(up) > win[name][0]:
                        win[name] = (_frac(up), reset, span)
            stack += [v for v in x.values() if isinstance(v, (dict, list))]
        elif isinstance(x, list):
            stack += x
    return win


def _popen_kw():
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)} if sys.platform == "win32" else {}


def probe_codex(force=False, timeout=20):
    """codex app-server에 남은 한도만 물어본다(모델 호출 없음, 인증 파일은 codex가 직접 읽음). 1분에 한 번만."""
    exe = shutil.which("codex")
    v = _read().get("codex", {})
    if not exe or (not force and time.time() - v.get("probed", 0) < 60):
        return
    with _locked() as d:
        _v(d, "codex")["probed"] = time.time()
    try:
        p = subprocess.Popen([exe, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             text=True, encoding="utf-8", errors="replace",
                             env={k: x for k, x in os.environ.items() if not re.search(r"OPENAI.*KEY", k)},
                             **_popen_kw())
    except OSError:
        return
    q = queue.Queue()

    def reader():
        try:
            while p.stdout is not None:
                line = p.stdout.readline()
                if not line:
                    break
                q.put(line)
        except (OSError, ValueError):
            pass
        finally:
            q.put(None)

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    try:
        def send(m):
            p.stdin.write(json.dumps(m) + "\n")
            p.stdin.flush()
        send({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"clientInfo": {"name": "swarm", "title": "Swarm", "version": "2"}}})
        end, asked, res = time.time() + timeout, False, None
        while True:
            rem = end - time.time()
            if rem <= 0:
                break
            try:
                line = q.get(timeout=min(0.5, rem))
            except queue.Empty:
                continue
            if line is None:
                break
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if not isinstance(m, dict):
                continue
            if m.get("id") == 0 and not asked:
                send({"jsonrpc": "2.0", "method": "initialized"})
                send({"jsonrpc": "2.0", "id": 1, "method": "account/rateLimits/read"})
                asked = True
            elif m.get("id") == 1:
                res = m.get("result")
                break
        if res:
            save("codex", _codex_windows(res), "cli")
    except (OSError, ValueError):
        pass
    finally:
        try:
            if p.stdin:
                p.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            p.kill()
        except OSError:
            pass
        try:
            p.wait(timeout=1)
        except Exception:
            pass
        t.join(timeout=0.2)
        if not t.is_alive() and p.stdout:
            try:
                p.stdout.close()
            except (OSError, ValueError):
                pass


PROBING = set()


def probe_all(force=False):
    """agy, codex 한도를 뒤에서 새로 읽는다. 화면 요청을 막지 않게 스레드로."""
    def go(name, fn):
        try:
            fn(force)
        finally:
            PROBING.discard(name)
    for name, fn in (("agy", probe_agy), ("codex", probe_codex)):
        if name not in PROBING:
            PROBING.add(name)
            threading.Thread(target=go, args=(name, fn), daemon=True).start()


def probe_agy(force=False):
    """토큰을 쓰지 않는 공식 명령. 너무 자주 부르지 않게 1분에 한 번만."""
    exe = shutil.which("agy")
    v = _read().get("agy", {})
    if not exe or (not force and time.time() - v.get("probed", 0) < 60):
        return
    with _locked() as d:
        _v(d, "agy")["probed"] = time.time()
    try:
        r = subprocess.run([exe, "usage", "--json"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                           env={k: x for k, x in os.environ.items() if not re.search(r"(GEMINI|GOOGLE).*KEY", k)},
                           **_popen_kw())
        rows = parse_agy(json.loads(r.stdout))
    except (OSError, ValueError, TypeError, subprocess.TimeoutExpired):
        rows = []
    win = {}
    for g, span, used, reset in rows:      # 여러 모델 그룹이면 스웜이 쓰는 Gemini 쪽, 없으면 가장 빡빡한 것
        name = "5시간" if span == FIVE else "주간" if span == WEEK else "한도"
        prefer = bool(re.search(r"gemini", g, re.I))
        old = win.get(name)
        if not old or (prefer and not old[3]) or (prefer == old[3] and used > old[0]):
            win[name] = (used, reset, span or WEEK, prefer)
    save("agy", {k: v[:3] for k, v in win.items()}, "cli")


def after_call(vendor, rc, out, err):
    """호출이 끝날 때마다. 한도 오류면 막힘으로 표시."""
    now = time.time()
    if vendor == "claude":
        from_claude(out)
    elif vendor == "codex":
        from_codex(out)
    with _locked() as d:
        v = _v(d, vendor)
        v["calls"] = [c for c in v["calls"] if now - c < WEEK][-2000:] + [round(now)]
        if vendor == "grok":      # Grok은 남은 양 대신 호출마다 비용(달러 환산)을 준다
            m = re.findall(r'"total_cost_usd"\s*:\s*([0-9.]+)', out)
            if m:
                v["cost"] = [c for c in v.get("cost", []) if now - c[0] < WEEK][-2000:] + [[round(now), float(m[-1])]]
        if rc and LIMIT_WORDS.search((err + out)[-4000:]):
            m = re.search(r"(?:reset|try again|retry)[^0-9]{0,40}(\d+)\s*(h|hour|시간|m|min|분)", err + out, re.I)
            at = re.search(r"(?:try again|reset\w*)\s+(?:at\s+)?(\d{1,2}):(\d{2})\s*([AP]M)?", err + out, re.I)
            if m:
                wait = int(m[1]) * (3600 if m[2][0] in "h시" else 60)
            elif at:      # "try again at 10:52 AM" 같은 시각(이 컴퓨터 시간대)
                hh = int(at[1]) % 12 + (12 if (at[3] or "").upper() == "PM" else 0) if at[3] else int(at[1])
                lt = time.localtime(now)
                t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hh, int(at[2]), 0, 0, 0, -1))
                wait = t - now if t > now else t + 86400 - now
            else:
                wait = 3600
            v["blocked"] = now + wait


@contextlib.contextmanager
def busy(vendor):
    """지금 이 구독으로 도는 호출 수. 화면에서 물이 끓는 세기로 쓴다."""
    key = f"{os.getpid()}-{time.time()}"
    with _locked() as d:
        _v(d, vendor)["active"][key] = time.time()
    try:
        yield
    finally:
        with _locked() as d:
            _v(d, vendor)["active"].pop(key, None)


# ---------- 남은 양과 순서 ----------
def remaining(v):
    """가장 빡빡한 창의 남은 비율(0~1). 모르면 None. 초기화 시각이 지난 창은 비었다고 본다."""
    now, left = time.time(), []
    for w in v.get("win", {}).values():
        used = 0.0 if w.get("reset") and w["reset"] < now else w["used"]
        left.append(1 - used)
    if v.get("blocked", 0) > now:
        left.append(0.0)
    return min(left) if left else None


def pressure(v):
    """0이면 여유, 1 이상이면 아끼는 게 좋음, 2면 쓰지 말 것.
    5시간 창은 곧 풀리니 많이 썼을 때만, 주간 창은 시간 대비 얼마나 앞서 쓰고 있는지로 본다."""
    now = time.time()
    if v.get("blocked", 0) > now:
        return 2.0
    p = 0.0
    for w in v.get("win", {}).values():
        if w.get("reset") and w["reset"] < now:
            continue
        if w["used"] >= 0.95:
            return 2.0
        if w.get("span", WEEK) <= 6 * 3600:
            p = max(p, max(0.0, w["used"] - 0.6) * 2)          # 60% 넘게 쓰면 조금씩 미룸
        else:
            span = w.get("span") or WEEK
            gone = 1 - max(0.0, min(1.0, ((w.get("reset") or now) - now) / span))   # 주간 창이 지난 비율
            p = max(p, max(0.0, w["used"] - gone) * 1.5)        # 일정보다 앞서 쓴 만큼
    return round(p, 3)


STEP = 0.35      # 원래 순서 한 칸의 무게. 압박이 이보다 크면 다음 모델이 앞선다


def order(engines, vendor_of, data=None):
    """원래 순서를 품질 선호로 보고, 남은 양에 따라 조정한다. [(엔진, 점수, 이유)]"""
    data = _read() if data is None else data
    res = []
    for i, e in enumerate(dict.fromkeys(engines)):
        v = data.get(vendor_of(e), {})
        p = pressure(v)
        why = "막힘" if p >= 2 else "아끼는 중" if p >= STEP else ""
        res.append((e, i * STEP + p, why))
    return sorted(res, key=lambda x: x[1])


def snapshot(force=False):
    probe_all(force)
    d, now = _read(), time.time()
    out = {}
    for name in VENDORS:
        v = d.get(name, {})
        active = sum(1 for t in v.get("active", {}).values() if now - t < 3600)
        wins = []
        for k, w in sorted(v.get("win", {}).items(), key=lambda x: x[1].get("span", 0)):
            expired = bool(w.get("reset") and w["reset"] < now)
            wins.append({"name": k, "left": 1.0 if expired else round(1 - w["used"], 4), "reset": w.get("reset"), "span": w.get("span"),
                         "src": w["src"], "at": w["at"], "expired": expired})
        calls = v.get("calls", [])
        out[name] = {"windows": wins, "left": remaining(v), "pressure": pressure(v), "active": active,
                     "blocked": v["blocked"] if v.get("blocked", 0) > now else None,
                     "hist": v.get("hist", [])[-400:], "calls_day": sum(1 for c in calls if now - c < 86400),
                     "calls_week": len(calls), "calls": calls[-300:],
                     "cost_week": round(sum(c for t, c in v.get("cost", []) if now - t < WEEK), 4),
                     "cost_day": round(sum(c for t, c in v.get("cost", []) if now - t < 86400), 4),
                     "probing": name in PROBING}
    return out
