import contextlib
import io
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kario_tcloud import vendored

ROOT = Path(__file__).resolve().parent.parent


def git(d, *args):
    return subprocess.run(["git", "-C", str(d), "-c", "user.name=t", "-c", "user.email=t@example.org", *args],
                          capture_output=True, text=True, check=True).stdout.strip()


@unittest.skipUnless(shutil.which("git"), "git")
class VendoredTest(unittest.TestCase):
    """vendor.py copies the package with its LICENSE and pins it; python3 -m kario_tcloud.vendored finds a copy changed."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.src = self.tmp / "kario-tcloud"
        shutil.copytree(ROOT, self.src, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        git(self.src, "init", "-q")
        git(self.src, "add", "-A")
        git(self.src, "commit", "-qm", "one")
        self.dest = self.tmp / "project" / "deploy"
        self.dest.mkdir(parents=True)

    def vendor(self, *args, dest=True):
        return subprocess.run([sys.executable, str(self.src / "vendor.py"), *args, *([str(self.dest)] if dest else [])],
                              capture_output=True, text=True)

    def check(self, dest=None):
        return subprocess.run([sys.executable, "-m", "kario_tcloud.vendored"], capture_output=True, text=True,
                              cwd=dest or self.dest)

    def test_copied_pinned_and_checked(self):
        p = self.vendor("--url", "https://example.org/kario-tcloud.git")
        self.assertEqual(p.returncode, 0, p.stderr)
        lock = (self.dest / "kario-tcloud.lock").read_text()
        self.assertIn(f"commit={git(self.src, 'rev-parse', 'HEAD')}\n", lock)
        self.assertIn("url=https://example.org/kario-tcloud.git\n", lock)
        self.assertIn(f"version={(ROOT / 'VERSION').read_text().strip()}\n", lock)
        self.assertTrue((self.dest / "kario_tcloud" / "LICENSE").exists())
        self.assertFalse((self.dest / "kario_tcloud" / "__pycache__").exists())
        p = self.check()
        self.assertEqual(p.returncode, 0, p.stderr)
        (self.dest / "kario_tcloud" / "__pycache__").mkdir(exist_ok=True)
        (self.dest / "kario_tcloud" / "__pycache__" / "x.pyc").write_bytes(b"compiled")
        self.assertEqual(self.check().returncode, 0)
        with open(self.dest / "kario_tcloud" / "cvm.py", "a") as f:
            f.write("# changed here\n")
        p = self.check()
        self.assertEqual(p.returncode, 1)
        self.assertIn("change kario-tcloud and vendor it again", p.stderr)
        self.assertEqual(self.vendor().returncode, 0)
        self.assertIn("url=https://example.org/kario-tcloud.git\n", (self.dest / "kario-tcloud.lock").read_text())
        self.assertEqual(self.check().returncode, 0)

    def test_not_from_a_changed_checkout_nor_without_a_url(self):
        self.assertIn("no origin remote", self.vendor().stderr)
        (self.src / "VERSION").write_text("9\n")
        p = self.vendor("--url", "u")
        self.assertEqual(p.returncode, 1)
        self.assertIn("local changes", p.stderr)
        self.assertFalse((self.dest / "kario_tcloud").exists())
        self.assertIn("--projects", self.vendor("--url", "u", str(self.tmp)).stderr)

    def project(self, name, where="deploy/cloud", checkout=True):
        """A project with an older copy (the package one commit back: tat.py changed, zero.py gone) at where."""
        p = self.tmp / name
        (p / where).mkdir(parents=True)
        if checkout:
            git(p, "init", "-q")
            (p / "README").write_text("a project\n")
        old = self.tmp / "old"
        if not old.exists():
            shutil.copytree(self.src, old, ignore=shutil.ignore_patterns(".git"))
            git(old, "init", "-q")
            with open(old / "kario_tcloud" / "tat.py", "a") as f:
                f.write("# an older tat.py\n")
            (old / "kario_tcloud" / "zero.py").unlink()
            (old / "kario_tcloud" / "gone.py").write_text("# only in the older one\n")
            git(old, "add", "-A")
            git(old, "commit", "-qm", "old")
        r = subprocess.run([sys.executable, str(old / "vendor.py"), "--url", "https://example.org/kario-tcloud.git",
                            str(p / where)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        if checkout:
            git(p, "add", "-A")
            git(p, "commit", "-qm", "project")
        return p

    def test_every_project_again_and_what_changed(self):
        a, b = self.project("a"), self.project("b", where="tools", checkout=False)
        head = git(a, "rev-parse", "HEAD")
        p = self.vendor("--projects", str(a), str(b), dest=False)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        commit = git(self.src, "rev-parse", "HEAD")
        self.assertIn(f"at {commit[:12]} into 2 project(s); nothing committed", p.stdout)
        for proj, where in ((a, "deploy/cloud"), (b, "tools")):
            self.assertIn(f"{proj}: {where}: ", p.stdout)
            lock = (proj / where / "kario-tcloud.lock").read_text()
            self.assertIn(f"commit={commit}\n", lock)
            self.assertIn("url=https://example.org/kario-tcloud.git\n", lock)
            self.assertEqual(self.check(proj / where).returncode, 0)
        for line in ("  M kario_tcloud/tat.py", "  A kario_tcloud/zero.py", "  D kario_tcloud/gone.py",
                     "  M kario-tcloud.lock"):
            self.assertEqual(p.stdout.count(line + "\n"), 2, line)
        self.assertNotIn("kario_tcloud/cvm.py", p.stdout)
        self.assertEqual(git(a, "rev-parse", "HEAD"), head)
        self.assertIn("M deploy/cloud/kario_tcloud/tat.py", git(a, "status", "--porcelain"))
        p = self.vendor("--projects", str(a), dest=False)
        self.assertEqual(p.returncode, 0)
        self.assertIn(f"{a}: deploy/cloud: ", p.stdout)
        self.assertIn(f"at {commit[:12]}, unchanged", p.stdout)

    def test_projects_without_a_copy_or_with_one_changed_there(self):
        a = self.project("a")
        (self.tmp / "none").mkdir()
        with open(a / "deploy/cloud/kario_tcloud/cvm.py", "a") as f:
            f.write("# changed in the project\n")
        p = self.vendor("--projects", str(a), str(self.tmp / "none"), str(self.tmp / "missing"), dest=False)
        self.assertEqual(p.returncode, 1)
        self.assertIn(f"{a}: deploy/cloud: left as it is: ", p.stdout)
        self.assertIn("(--force: replaced)", p.stdout)
        self.assertIn(f"{self.tmp / 'none'}: no kario-tcloud.lock in its tree", p.stdout)
        self.assertIn(f"{self.tmp / 'missing'}: no such directory", p.stdout)
        self.assertIn("# changed in the project", (a / "deploy/cloud/kario_tcloud/cvm.py").read_text())
        p = self.vendor("--projects", "--force", str(a), dest=False)
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertIn("  M kario_tcloud/cvm.py", p.stdout)
        self.assertEqual(self.check(a / "deploy/cloud").returncode, 0)

    def test_make_update_projects(self):
        if not shutil.which("make"):
            self.skipTest("make")
        a = self.project("a")
        p = subprocess.run(["make", "-s", "-C", str(self.src), "update-projects"], capture_output=True, text=True)
        self.assertEqual(p.returncode, 2)
        self.assertIn('PROJECTS="DIR ..."', p.stderr)
        p = subprocess.run(["make", "-s", "-C", str(self.src), "update-projects", f"PROJECTS={a}",
                            f"PYTHON={sys.executable}"], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("  M kario_tcloud/tat.py", p.stdout)


class LatestTest(unittest.TestCase):
    """python3 -m kario_tcloud.vendored --latest: the lock's commit against its url's main, one line, never failing
    but with --strict; git ls-remote injected (no network)."""

    C = "a" * 40
    URL = "https://example.org/kario-tcloud.git"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.lock = self.tmp / "kario-tcloud.lock"
        self.lock.write_text(f"# a lock\nurl={self.URL}\ncommit={self.C}\nversion=0.1.0\nfiles=f\n")
        self.asked = []

    def remote(self, out=None, err=None):
        def ls_remote(url):
            self.asked.append(url)
            if err:
                raise err
            return out
        return ls_remote

    def run_main(self, *args, remote):
        o, e = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
            code = vendored.main(["--latest", *args, str(self.lock)], ls_remote=remote)
        return code, o.getvalue(), e.getvalue()

    def test_latest(self):
        code, out, err = self.run_main(remote=self.remote(f"{self.C}\trefs/heads/main\n"))
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, f"kario-tcloud 0.1.0 at {self.C[:12]} is the latest ({self.URL} main)\n")
        self.assertEqual(self.asked, [self.URL])

    def test_behind_warns_in_one_line(self):
        main = "b" * 40
        for args, want in (((), 0), (("--strict",), 1)):
            code, out, err = self.run_main(*args, remote=self.remote(f"{main}\trefs/heads/main\n"))
            self.assertEqual((code, out), (want, ""))
            self.assertEqual(err, f"kario-tcloud: warning: this copy is {self.C[:12]} (0.1.0) but {self.URL} main is "
                                  f"{main[:12]}: vendor main again (make cloud-kario-tcloud), unless this copy is not "
                                  "pushed yet\n")

    def test_offline_said_never_failing(self):
        for e in (OSError("fatal: unable to access 'https://example.org/': Could not resolve host:\n example.org"),
                  subprocess.TimeoutExpired(["git"], 20), FileNotFoundError("git")):
            for args in ((), ("--strict",)):
                code, out, err = self.run_main(*args, remote=self.remote(err=e))
                self.assertEqual((code, out), (0, ""), e)
                self.assertEqual(err.count("\n"), 1, err)
                self.assertIn(f"kario-tcloud: {self.URL} not reached (offline?): whether {self.C[:12]} is the latest "
                              "not checked", err)

    def test_no_main_no_url_no_lock(self):
        code, out, err = self.run_main("--strict", remote=self.remote(f"{'c' * 40}\trefs/heads/mainline\n"))
        self.assertEqual((code, out), (0, ""))
        self.assertIn("has no main", err)
        self.lock.write_text(f"commit={self.C}\n")
        code, out, err = self.run_main(remote=self.remote(""))
        self.assertEqual((code, self.asked), (0, [self.URL]))
        self.assertIn("has no url= or commit=", err)
        self.lock.unlink()
        self.assertEqual(self.run_main(remote=self.remote(""))[0], 0)
        self.assertEqual(self.run_main("--strict", remote=self.remote(""))[0], 2)

    def test_ls_remote_asks_git_without_a_prompt_through_https_proxy(self):
        calls = []

        def run(cmd, **kw):
            calls.append((cmd, kw))
            return subprocess.CompletedProcess(cmd, int(kw["env"].get("RC", 0)), f"{self.C}\trefs/heads/main\n",
                                               "warning: x\nfatal: could not read Username\n")

        with mock.patch.object(vendored.subprocess, "run", run), \
                mock.patch.dict(vendored.os.environ, {"HTTPS_PROXY": "http://proxy.example.org:8080"}):
            self.assertEqual(vendored.ls_remote(self.URL), f"{self.C}\trefs/heads/main\n")
        cmd, kw = calls[-1]
        self.assertEqual(cmd, ["git", "-c", "http.proxy=http://proxy.example.org:8080", "ls-remote", self.URL,
                               "refs/heads/main"])
        self.assertEqual((kw["env"]["GIT_TERMINAL_PROMPT"], kw["stdin"], kw["timeout"]), ("0", subprocess.DEVNULL, 20))
        env = {k: v for k, v in vendored.os.environ.items() if k not in ("HTTPS_PROXY", "https_proxy")}
        with mock.patch.object(vendored.subprocess, "run", run), \
                mock.patch.dict(vendored.os.environ, {**env, "RC": "128"}, clear=True):
            with self.assertRaisesRegex(OSError, "^fatal: could not read Username$"):
                vendored.ls_remote(self.URL)
        self.assertEqual(calls[-1][0], ["git", "ls-remote", self.URL, "refs/heads/main"])

    @unittest.skipUnless(shutil.which("git"), "git")
    def test_git_ls_remote_of_a_local_repository(self):
        repo = self.tmp / "upstream"
        repo.mkdir()
        git(repo, "init", "-q")
        (repo / "f").write_text("x\n")
        git(repo, "add", "f")
        git(repo, "commit", "-qm", "one")
        git(repo, "branch", "-M", "main")
        head = git(repo, "rev-parse", "HEAD")
        self.assertEqual(vendored.ls_remote(str(repo)), f"{head}\trefs/heads/main\n")
        self.lock.write_text(f"url={repo}\ncommit={head}\nversion=0.1.0\nfiles=f\n")
        p = subprocess.run([sys.executable, "-m", "kario_tcloud.vendored", "--latest", "--strict", str(self.lock)],
                           capture_output=True, text=True, cwd=ROOT)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("is the latest", p.stdout)
        git(repo, "commit", "-q", "--amend", "-m", "one, amended")
        p = subprocess.run([sys.executable, "-m", "kario_tcloud.vendored", "--latest", "--strict", str(self.lock)],
                           capture_output=True, text=True, cwd=ROOT)
        self.assertEqual(p.returncode, 1)
        self.assertIn("kario-tcloud: warning: this copy is", p.stderr)
        self.lock.write_text(f"url={self.tmp / 'nothing-there'}\ncommit={head}\n")
        p = subprocess.run([sys.executable, "-m", "kario_tcloud.vendored", "--latest", "--strict", str(self.lock)],
                           capture_output=True, text=True, cwd=ROOT)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("not reached (offline?)", p.stderr)
        self.assertEqual(p.stderr.count("\n"), 1)


if __name__ == "__main__":
    unittest.main()
