import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# The projects kario-tcloud was taken from, their accounts, machines and owner: settings of theirs, never
# kario-tcloud's.
NAMES = re.compile("|".join(["ka" + "rio", "follow" + "app", "dra" + "gon-quant", "hong" + "yan", "fei" + "qian",
                             "xin" + "cui", "chess" + "kid", "xue" + "qi", "com" + "0do", r"10\.144\.", "125605" + "8128", "op8h" + "24xy",
                             "1h3n" + "4a9u", "/home/" + "carlos", "跟" + "仓"]), re.I)
# The one exception: the package's own name, kario_tcloud (kario-tcloud for the repository, kario-tcloud.git, and its
# lock, kario-tcloud.lock), as a whole word, and the make target and variable every project copies it with
# (cloud-kario-tcloud, KARIO_TCLOUD). Not a host, an address or a longer name built on it: those are a project's again.
OWN = re.compile(r"(?<![\w.-])(?:ka" + r"rio(?:_tcloud(?![\w-])|-tcloud(?![\w-]|\.(?!(?:git|lock)\b)\w))"
                 r"|cloud-ka" + r"rio-tcloud(?![\w.-])|KA" + r"RIO_TCLOUD(?![\w-]))")


def named(line):
    """Whether line names a project, the package's own name aside."""
    return bool(NAMES.search(OWN.sub("", line)))


class Neutral(unittest.TestCase):
    """Nothing of a project's built in: names, accounts, addresses and ids are the caller's settings. Every file is
    read, the tests and the documents too."""

    def test_no_project_names(self):
        hits = []
        for p in sorted(ROOT.rglob("*")):
            rel = p.relative_to(ROOT)
            if not p.is_file() or {".git", "__pycache__"} & set(rel.parts) or p.suffix == ".pyc":
                continue
            for i, line in enumerate(p.read_text(errors="replace").splitlines(), 1):
                if named(line):
                    hits.append(f"{rel}:{i}: {line.strip()[:100]}")
        self.assertEqual(hits, [])

    def test_own_name_only(self):
        k = "ka" + "rio"
        for line in [f"import {k}_tcloud", f"python3 -m {k}_tcloud.vendored", f"DEST/{k}_tcloud.part",
                     f"DEST/{k}-tcloud.lock", f"https://example.org/{k}-tcloud.git", f"# {k}-tcloud",
                     f"calls {k}-tcloud.", f"| `cloud-{k}-tcloud` | at `{k.upper()}_TCLOUD`'s commit",
                     f"make cloud-{k}-tcloud {k.upper()}_TCLOUD=<checkout>"]:
            self.assertFalse(named(line), line)
        for line in [k, f"{k}-os/{k}-tcloud", f"/srv/{k}/{k}_tcloud", f"{k}-tcloud.example.org", f"www.{k}-tcloud",
                     f"{k}-tcloud-xfer", f"{k}_tcloud_bucket", f"my-{k}-tcloud", f"{k.upper()}_TCLOUD_DIR",
                     f"{k}_tcloud and {k}.cloud", f"my-cloud-{k}-tcloud", f"cloud-{k}-tcloud.example.org",
                     f"{k}-cloud-up", f"{k.upper()}_TCLOUD_HOME", f"X{k.upper()}_TCLOUD"]:
            self.assertTrue(named(line), line)


if __name__ == "__main__":
    unittest.main()
