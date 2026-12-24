import hashlib
import io
import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from kario_tcloud import archive

ROOT = Path(__file__).resolve().parent.parent


def targz(files, dirs=()):
    b = io.BytesIO()
    with tarfile.open(fileobj=b, mode="w:gz") as t:
        for d in dirs:
            info = tarfile.TarInfo(d)
            info.type = tarfile.DIRTYPE
            t.addfile(info)
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    return b.getvalue()


def check(data, *args):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = archive.main(list(args), stdin=io.BytesIO(data))
    return rc, out.getvalue(), err.getvalue()


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.files = {"./vol/a.key": b"k" * 100, "./vol/sub/b.json": b"{}"}
        self.data = targz(self.files, ["./vol"])
        self.want = self.tmp / "want"
        self.want.write_text("".join(f"{hashlib.sha256(v).hexdigest()}  {k}\n" for k, v in self.files.items()))

    def test_every_file_against_the_list(self):
        rc, out, _ = check(self.data, "--name", "v.tar.gz.gpg", "--want", str(self.want))
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "v.tar.gz.gpg: 3 entries, 2 files, 102 bytes, each the same SHA-256 as the node's 2")

    def test_missing_extra_and_different_files_fail(self):
        for files in ({"./vol/a.key": b"k" * 100}, dict(self.files, **{"./vol/c": b"c"}),
                      dict(self.files, **{"./vol/a.key": b"K" * 100})):
            rc, _, err = check(targz(files), "--want", str(self.want))
            self.assertEqual(rc, 1, files)
            self.assertRegex(err, r"(missing|not expected|different): vol/")

    def test_a_directory_as_it_is_now(self):
        d = self.tmp / "local"
        (d / "x").mkdir(parents=True)
        (d / "x" / "s").write_bytes(b"secret")
        rc, out, _ = check(targz({"local/x/s": b"secret"}), "--want-dir", str(d))
        self.assertEqual(rc, 0)
        self.assertIn("each the same SHA-256 as local's 1", out)
        (d / "x" / "s").write_bytes(b"changed")
        self.assertEqual(check(targz({"local/x/s": b"secret"}), "--want-dir", str(d))[0], 1)

    def test_empty_or_not_a_whole_archive(self):
        self.assertIn("empty", check(targz({}))[2])
        self.assertIn("not a whole gzipped tar", check(self.data[:-20])[2])
        self.assertEqual(check(b"plain text")[0], 1)

    def test_as_a_program(self):
        p = subprocess.run([sys.executable, "-m", "kario_tcloud.archive", "--want", str(self.want)], input=self.data,
                           capture_output=True, cwd=ROOT)
        self.assertEqual(p.returncode, 0, p.stderr)


if __name__ == "__main__":
    unittest.main()
