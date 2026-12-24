import gzip
import io
import os
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from kario_tcloud import Fail, archive
from kario_tcloud.cos import COS, URL_SECONDS, Buckets, Creds, expire_rule

from tests.fake import APPID, SID, SKEY, TOKEN, FakeCOS, FakeTencent


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.server = FakeCOS()
        self.endpoint = self.server.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        os.environ["TCLOUD_COS_ENDPOINT"] = self.endpoint
        self.addCleanup(os.environ.pop, "TCLOUD_COS_ENDPOINT", None)
        self.env = dict(os.environ, no_proxy="127.0.0.1", NO_PROXY="127.0.0.1")
        for k in ("http_proxy", "HTTP_PROXY"):
            self.env.pop(k, None)
        os.environ["no_proxy"] = os.environ["NO_PROXY"] = "127.0.0.1"
        self.cloud = FakeTencent()
        self.b = Buckets(self.cloud, self.tmp / "state", "ap-guangzhou", "proj-tool", sleep=lambda s: None)


class COSTest(Base):
    def curl(self, *args):
        return subprocess.run(["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", *args], capture_output=True,
                              text=True, env=self.env).stdout

    def test_a_private_bucket_with_its_rule_and_presigned_urls_for_an_hour(self):
        c = self.b("proj-xfer-test")
        self.assertEqual(c.bucket, f"proj-xfer-test-{APPID}")
        self.assertFalse(c.exists())
        c.create(expire_rule("proj-rule", 1))
        self.assertTrue(c.exists())
        self.assertIn(("PUT", c.bucket, ""), [(m, b, k) for m, b, k, _ in self.server.log])
        self.assertIn("<ID>proj-rule</ID>", c.lifecycle())
        self.assertIn("<Expiration><Days>1</Days></Expiration>", c.lifecycle())
        put, get = c.presign("PUT", "a/probe"), c.presign("GET", "a/probe")
        self.assertEqual(self.curl("-T", "/dev/null", put), "200")
        self.assertEqual(self.curl(get), "200")
        self.assertEqual(self.curl(get.replace("q-signature=", "q-signature=0")), "403")
        self.server.now = lambda: time.time() + 2 * URL_SECONDS
        self.assertEqual(self.curl(get), "403")

    def test_objects_put_got_listed_deleted_with_any_key(self):
        c = self.b("proj-data")
        c.create()
        f = self.tmp / "f"
        f.write_bytes(b"x" * 3000)
        for key in ("photos/Ä b.jpg", "a+b=c.txt", "plain"):
            c.put(key, f)
        self.assertEqual(sorted(k for k, _, _ in c.list()), ["a+b=c.txt", "photos/Ä b.jpg", "plain"])
        self.assertEqual([k for k, _, _ in c.list("photos/")], ["photos/Ä b.jpg"])
        c.get("photos/Ä b.jpg", self.tmp / "g")
        self.assertEqual((self.tmp / "g").read_bytes(), b"x" * 3000)
        c.delete("plain")
        self.assertEqual(len(c.list()), 2)
        with self.assertRaisesRegex(Fail, "HTTP 404"):
            c.get("plain", self.tmp / "h")
        with self.assertRaisesRegex(Fail, "not an object key"):
            c.url("/abs")

    def test_count_dump_empty(self):
        c = self.b("proj-chat")
        c.create()
        name = c.bucket
        for k in ("a/1.jpg", "b.ogg"):
            self.server.objects[(name, k)] = k.encode() * 10
        self.server.uploads[(name, "c.part")] = "up-1"
        self.assertEqual(c.count(), (2, 120, 1))
        out, lst = io.BytesIO(), self.tmp / "list"
        c.dump(out, lst)
        with redirect_stdout(io.StringIO()) as said:
            self.assertEqual(archive.main(["--want", str(lst)], stdin=io.BytesIO(gzip.compress(out.getvalue()))), 0)
        self.assertIn("each the same SHA-256 as the node's 2", said.getvalue())
        self.assertEqual(c.empty(), 3)
        self.assertEqual(c.count(), (0, 0, 0))
        self.assertIsNone(self.b("proj-gone").count())
        self.assertEqual(self.b("proj-gone").empty(), 0)

    def test_a_versioned_bucket_is_counted_and_emptied_version_by_version(self):
        c = self.b("proj-backup")
        c.create()
        name = c.bucket
        self.server.objects[(name, "old")] = b"before"
        put = c.request("PUT", params={"versioning": ""},
                        body=b"<VersioningConfiguration><Status>Enabled</Status></VersioningConfiguration>")
        c.check("?versioning", *put)
        self.assertEqual(c.versioning(), "Enabled")
        plain = self.b("proj-plain")
        plain.create()
        self.assertEqual(plain.versioning(), "")
        f = self.tmp / "f"
        for body in (b"1", b"22", b"333"):
            f.write_bytes(body)
            c.put("backups/latest", f)
        c.delete("old")
        self.server.uploads[(name, "c.part")] = "up-1"
        self.assertEqual([k for k, _, _ in c.list()], ["backups/latest"])
        vs = c.versions()
        self.assertEqual([(k, size, marker) for k, _, size, marker in vs],
                         [("backups/latest", 3, False), ("backups/latest", 2, False), ("backups/latest", 1, False),
                          ("old", 0, True), ("old", 6, False)])
        self.assertEqual(c.count(), (5, 12, 1))
        c.delete("backups/latest", vs[0][1])
        f.write_bytes(b"")
        c.get("backups/latest", f)
        self.assertEqual(f.read_bytes(), b"22")
        with self.assertRaisesRegex(Fail, "HTTP 409"):
            c.check("", *c.request("DELETE"))
        self.assertEqual(c.empty(), 5)
        self.assertEqual(c.count(), (0, 0, 0))
        self.assertEqual(c.versions(), [])
        c.check("", *c.request("DELETE"))
        self.assertFalse(c.exists())

    def test_versions_come_page_by_page(self):
        c = self.b("proj-backup")
        c.create()
        self.server.versioning[c.bucket] = "Enabled"
        for i in range(5):
            self.server.keep(c.bucket, f"k{i % 2}", b"x" * i)
        real = c.request
        pages = []

        def small(method, key="", params=None, **kw):
            if params and "versions" in params:
                params = dict(params, **{"max-keys": "2"})
                pages.append(params.get("key-marker", ""))
            return real(method, key, params, **kw)
        c.request = small
        self.assertEqual(len(c.versions()), 5)
        self.assertEqual(len(pages), 3)
        self.assertEqual(c.empty(), 5)
        self.assertEqual(self.server.history, {})

    def test_a_changed_object_fails_the_dump(self):
        c = self.b("proj-chat")
        c.create()
        self.server.objects[(c.bucket, "a")] = b"abc"
        real = c.list
        c.list = lambda prefix="": [(k, s + 1, e) for k, s, e in real(prefix)]
        with self.assertRaisesRegex(Fail, "not the 4 listed"):
            c.dump(io.BytesIO(), self.tmp / "list")

    def test_the_sts_key_names_only_the_buckets_used(self):
        self.b("proj-one").exists()
        self.b("proj-two").exists()
        self.b("proj-one").exists()
        self.assertEqual(len(self.cloud.sts), 2)
        name, pol, seconds = self.cloud.sts[-1]
        self.assertEqual((name, seconds), ("proj-tool", 7200))
        res = pol["statement"][0]["resource"]
        self.assertEqual(res, [f"qcs::cos:ap-guangzhou:uid/{APPID}:proj-{b}-{APPID}{s}" for b in ("one", "two")
                               for s in ("", "/", "/*")])
        self.assertEqual(self.b.name(f"x-{APPID}"), f"x-{APPID}")

    def test_a_server_error_is_tried_again_and_a_dead_end_fails(self):
        c = COS("b-1250000000", "ap-guangzhou", lambda: Creds(SID, SKEY, TOKEN, 0), endpoint="http://127.0.0.1:9/{bucket}",
                sleep=lambda s: None)
        with self.assertRaisesRegex(Fail, "HEAD"):
            c.exists()


if __name__ == "__main__":
    unittest.main()
