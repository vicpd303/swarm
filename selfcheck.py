"""Swarm 자체 검사. 관리자 채팅이 Swarm을 고칠 때 테스트로 쓰고, 설치 직전에도 한 번 더 돌린다."""
import ast, json, re, shutil, subprocess, sys, tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PY = ["swarm.py", "swarm_ui.py", "accounts.py", "quota.py", "selfcheck.py"]


def main():
    bad = []
    for f in PY:
        p = HERE / f
        if not p.exists():
            bad.append(f"{f} 없음")
            continue
        try:
            ast.parse(p.read_text(encoding="utf-8"), filename=f, feature_version=(3, 9))
        except SyntaxError as e:
            bad.append(f"{f}:{e.lineno} 문법 오류(파이썬 3.9 기준): {e.msg}")
    html = (HERE / "swarm_ui.html").read_text(encoding="utf-8") if (HERE / "swarm_ui.html").exists() else ""
    if "<title>" not in html or "</html>" not in html:
        bad.append("swarm_ui.html이 온전하지 않음")
    node = shutil.which("node")
    if node and html:
        js = "\n;\n".join(re.findall(r"<script>(.*?)</script>", html, re.S))
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as t:
            t.write(js)
        r = subprocess.run([node, "--check", t.name], capture_output=True, text=True)
        Path(t.name).unlink(missing_ok=True)
        if r.returncode:
            bad.append("swarm_ui.html 스크립트 문법 오류:\n" + r.stderr.strip()[-1500:])
    if not bad:      # 화면 서버가 뜨는지까지
        r = subprocess.run([sys.executable, "-c", "import sys; sys.argv=['x']; sys.path.insert(0, %r); import swarm_ui, swarm, quota, accounts; print(swarm_ui.BUILD)" % str(HERE)],
                           capture_output=True, text=True, timeout=60)
        if r.returncode:
            bad.append("불러오기 실패:\n" + (r.stderr or r.stdout).strip()[-1500:])
    if bad:
        print("\n".join(bad))
        sys.exit(1)
    print("selfcheck 통과" + ("" if node else " (node가 없어서 화면 스크립트 문법 검사는 건너뜀)"))


if __name__ == "__main__":
    main()
