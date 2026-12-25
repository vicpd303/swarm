"""프로젝트 이름 바꾸기/삭제 API 동작 테스트. 임시 HOME과 임시 git 저장소만 쓴다."""
import os, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
_TMP_HOME = tempfile.mkdtemp(prefix="swarm-home-")
_OLD_HOME = os.environ.get("HOME")
os.environ["HOME"] = _TMP_HOME      # swarm_ui가 불러올 때 CONF를 정하므로 import 전에 바꾼다
sys.path.insert(0, str(HERE))
import swarm_ui  # noqa: E402

GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def git(cwd, *a):
    return subprocess.run(["git", *a], cwd=cwd, env=GIT_ENV, check=True, capture_output=True, text=True).stdout


def tearDownModule():
    shutil.rmtree(_TMP_HOME, ignore_errors=True)
    if _OLD_HOME is not None:
        os.environ["HOME"] = _OLD_HOME


class Fake:
    def poll(self):
        return None      # 살아 있는 자식 프로세스 흉내


class ProjectApiTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="swarm-proj-")).resolve()
        swarm_ui.CONF = self.base / "conf.json"
        self.assertTrue(str(swarm_ui.CONF).startswith(str(self.base)))
        self.repo = self.base / "myrepo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        (self.repo / "a.txt").write_text("hello", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "init")
        self.p = swarm_ui.add_project(str(self.repo))
        swarm_ui.CHILDREN.clear()
        swarm_ui.CHATTING.clear()

    def tearDown(self):
        swarm_ui.CHILDREN.clear()
        swarm_ui.CHATTING.clear()
        shutil.rmtree(self.base, ignore_errors=True)

    def make_run(self, rid, worktree=True):
        root = swarm_ui.runs_dir(Path(self.p)) / rid
        (root / "wt").mkdir(parents=True)
        (root / "meta.json").write_text('{"goal": "g"}', encoding="utf-8")
        if worktree:
            git(self.repo, "worktree", "add", "-q", "-b", f"swarm/{rid}/t1", str(root / "wt" / "t1"))
            git(self.repo, "branch", f"swarm/{rid}/integration")
        return root

    def entry(self):
        return next(x for x in swarm_ui.api_projects({})["projects"] if x["path"] == self.p)

    # ---------- 이름 바꾸기 ----------
    def test_registered(self):
        self.assertIs(swarm_ui.POST["project_rename"], swarm_ui.api_project_rename)
        self.assertIs(swarm_ui.POST["project_delete"], swarm_ui.api_project_delete)
        self.assertIs(swarm_ui.POST["rename"], swarm_ui.api_rename)
        self.assertIs(swarm_ui.POST["delete"], swarm_ui.api_delete)

    def test_default_name(self):
        self.assertEqual(self.entry()["name"], "myrepo")

    def test_rename(self):
        swarm_ui.api_project_rename({"p": self.p, "name": "  새 이름  "})
        self.assertEqual(swarm_ui.load()["projects"][self.p]["title"], "새 이름")
        self.assertEqual(self.entry()["name"], "새 이름")
        self.assertTrue(self.repo.is_dir())
        self.assertEqual(Path(self.p).name, "myrepo")

    def test_rename_bad(self):
        with self.assertRaises(swarm_ui.Bad):
            swarm_ui.api_project_rename({"p": self.p, "name": "   "})
        with self.assertRaises(swarm_ui.Bad):
            swarm_ui.api_project_rename({"p": self.p})
        with self.assertRaises(swarm_ui.Bad):
            swarm_ui.api_project_rename({"p": str(self.base / "nope"), "name": "x"})
        self.assertNotIn("title", swarm_ui.load()["projects"][self.p])

    def test_rename_truncate(self):
        swarm_ui.api_project_rename({"p": self.p, "name": "가" * 201})
        self.assertEqual(swarm_ui.load()["projects"][self.p]["title"], "가" * 200)

    # ---------- 삭제 ----------
    def assert_untouched(self, roots):
        self.assertIn(self.p, swarm_ui.load()["projects"])
        for r in roots:
            self.assertTrue(r.is_dir())

    def test_delete_refuses_running_beyond_30(self):
        roots = [self.make_run(f"0101-{i:06d}", worktree=(i == 0)) for i in range(35)]
        late = roots[-1]
        os.utime(late / "meta.json", (1, 1))      # 가장 오래된 것 → list_runs의 30개 밖
        self.assertNotIn(late.name, [r["id"] for r in swarm_ui.list_runs(Path(self.p))])
        swarm_ui.CHILDREN[str(late)] = Fake()
        with self.assertRaises(swarm_ui.Bad) as cm:
            swarm_ui.api_project_delete({"p": self.p})
        self.assertEqual(str(cm.exception), "실행 중인 작업이 있어서 지울 수 없어")
        self.assert_untouched(roots)
        self.assertTrue((roots[0] / "wt" / "t1").is_dir())

    def test_delete_refuses_chatting(self):
        roots = [self.make_run("0101-000001"), self.make_run("0101-000002", worktree=False)]
        swarm_ui.CHATTING.add(str(roots[1]))
        with self.assertRaises(swarm_ui.Bad) as cm:
            swarm_ui.api_project_delete({"p": self.p})
        self.assertEqual(str(cm.exception), "실행 중인 작업이 있어서 지울 수 없어")
        self.assert_untouched(roots)

    def test_delete_admin(self):
        root = self.make_run("0101-000001")
        c = swarm_ui.load()
        c["projects"][self.p]["admin"] = True
        swarm_ui.save(c)
        with self.assertRaises(swarm_ui.Bad):
            swarm_ui.api_project_delete({"p": self.p})
        self.assert_untouched([root, root / "wt" / "t1"])
        self.assertIn("swarm/0101-000001/t1", git(self.repo, "branch", "--list", "swarm/*"))

    def test_delete_unregistered(self):
        with self.assertRaises(swarm_ui.Bad):
            swarm_ui.api_project_delete({"p": str(self.base / "nope")})

    def test_delete_ok(self):
        self.make_run("0101-000001")
        self.make_run("0101-000002")
        git(self.repo, "branch", "keep-me")
        d = swarm_ui.runs_dir(Path(self.p))
        swarm_ui.api_project_delete({"p": self.p})
        self.assertFalse(d.exists())
        self.assertNotIn(str(d), git(self.repo, "worktree", "list"))
        self.assertEqual(git(self.repo, "branch", "--list", "swarm/*").strip(), "")
        self.assertIn("keep-me", git(self.repo, "branch", "--list"))
        self.assertNotIn(self.p, swarm_ui.load()["projects"])
        self.assertTrue(self.repo.is_dir())
        self.assertEqual((self.repo / "a.txt").read_text(encoding="utf-8"), "hello")
        self.assertTrue((self.repo / ".git").exists())

    def test_delete_without_runs_dir(self):
        self.assertFalse(swarm_ui.runs_dir(Path(self.p)).exists())
        swarm_ui.api_project_delete({"p": self.p})
        self.assertNotIn(self.p, swarm_ui.load()["projects"])
        self.assertTrue((self.repo / "a.txt").exists())


if __name__ == "__main__":
    unittest.main()
