"""COS buckets through COS's XML API, signed as COS documents it (q-sign-algorithm=sha1,
https://cloud.tencent.com/document/product/436/7778), with a temporary key from STS that may use only the buckets
asked for so far (Buckets), never written down. Presigned URLs open one object for a while; a bucket is made private,
with a lifecycle rule when asked; emptied, counted, or read whole into a tar with each object checked.

TCLOUD_COS_ENDPOINT (e.g. http://127.0.0.1:9000/{bucket}) points every bucket at a stand-in."""

import base64
import hashlib
import hmac
import json
import os
import re
import shutil
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

from . import Fail
from .cli import tccli
from .settings import sha256

URL_SECONDS = 3600
STS_SECONDS = 7200


class Creds:
    def __init__(self, sid, skey, token, until):
        self.sid, self.skey, self.token, self.until = sid, skey, token, until


def quote(s):
    return urllib.parse.quote(str(s), safe="-_.~")


def strip_ns(root):
    for e in root.iter():
        if "}" in e.tag:
            e.tag = e.tag.split("}", 1)[1]
    return root


def expire_rule(rule_id, days):
    """A lifecycle configuration: every object, and every unfinished upload, deleted days after it was made."""
    return (f"<LifecycleConfiguration><Rule><ID>{rule_id}</ID><Filter></Filter><Status>Enabled</Status>"
            f"<Expiration><Days>{int(days)}</Days></Expiration><AbortIncompleteMultipartUpload>"
            f"<DaysAfterInitiation>{int(days)}</DaysAfterInitiation></AbortIncompleteMultipartUpload></Rule>"
            "</LifecycleConfiguration>")


class COS:
    """One bucket (its full name, with the APPID); creds: a function that returns valid Creds."""

    def __init__(self, bucket, region, creds, now=time.time, endpoint=None, sleep=time.sleep):
        self.bucket, self.region, self._creds, self.now, self.sleep = bucket, region, creds, now, sleep
        tpl = endpoint or os.environ.get("TCLOUD_COS_ENDPOINT") or "https://{bucket}.cos.{region}.myqcloud.com"
        self.base = tpl.format(bucket=bucket, region=region).rstrip("/")

    def url(self, key=""):
        if key.startswith("/") or any(ord(ch) < 32 for ch in key):
            raise Fail(f"{key!r}: not an object key")
        return f"{self.base}/{urllib.parse.quote(key, safe='/-_.~')}"

    def auth(self, method, url, params, headers, seconds):
        c = self._creds()
        start = int(self.now()) - 60
        kt = f"{start};{start + 60 + seconds}"
        sign_key = hmac.new(c.skey.encode(), kt.encode(), hashlib.sha1).hexdigest()

        def pairs(d):
            p = sorted((quote(k).lower(), quote(v)) for k, v in d.items())
            return ";".join(k for k, _ in p), "&".join(f"{k}={v}" for k, v in p)
        plist, pstr = pairs(params)
        hlist, hstr = pairs({k.lower(): v for k, v in headers.items()})
        path = urllib.parse.unquote(urllib.parse.urlparse(url).path) or "/"
        http = f"{method.lower()}\n{path}\n{pstr}\n{hstr}\n"
        s2s = f"sha1\n{kt}\n{hashlib.sha1(http.encode()).hexdigest()}\n"
        sig = hmac.new(sign_key.encode(), s2s.encode(), hashlib.sha1).hexdigest()
        return (f"q-sign-algorithm=sha1&q-ak={c.sid}&q-sign-time={kt}&q-key-time={kt}"
                f"&q-header-list={hlist}&q-url-param-list={plist}&q-signature={sig}"), c

    def presign(self, method, key, seconds=URL_SECONDS):
        """A URL that does method (GET, PUT) on key for seconds, without any other key."""
        url = self.url(key)
        c = self._creds()
        params = {"x-cos-security-token": c.token} if c.token else {}
        a, _ = self.auth(method, url, params, {}, seconds)
        q = a + "".join(f"&{quote(k)}={quote(v)}" for k, v in params.items())
        return f"{url}?{q}"

    def request(self, method, key="", params=None, body=None, headers=None, out=None, ok=(200, 204)):
        """(status, body); out: the body into that file object instead. A 5xx or a broken connection is tried again
        (four times in all)."""
        url = self.url(key)
        params = params or {}
        headers = dict(headers or {})
        host = urllib.parse.urlparse(url).netloc
        a, c = self.auth(method, url, params, {"host": host}, 900)
        headers["Authorization"] = a
        if c.token:
            headers["x-cos-security-token"] = c.token
        full = url + ("?" + "&".join(f"{quote(k)}={quote(v)}" if v != "" else quote(k) for k, v in params.items())
                      if params else "")
        data = body
        if hasattr(body, "read"):
            headers["Content-Length"] = str(os.fstat(body.fileno()).st_size)
        elif body is not None:
            headers["Content-Length"] = str(len(body))
        elif method in ("PUT", "POST"):
            data, headers["Content-Length"] = b"", "0"
        for attempt in range(4):
            if hasattr(body, "seek"):
                body.seek(0)
            if out is not None and hasattr(out, "seek"):
                out.seek(0)
                out.truncate()
            req = urllib.request.Request(full, data=data, method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=600) as r:
                    if out is not None:
                        shutil.copyfileobj(r, out, 1 << 20)
                        return r.status, b""
                    return r.status, r.read()
            except urllib.error.HTTPError as e:
                with e:
                    body = e.read()
                if e.code in ok:
                    return e.code, body
                text = body.decode(errors="replace")
                if e.code >= 500 and attempt < 3:
                    self.sleep(2 * (attempt + 1))
                    continue
                return e.code, text.encode()
            except (urllib.error.URLError, OSError) as e:
                if attempt < 3:
                    self.sleep(2 * (attempt + 1))
                    continue
                raise Fail(f"cos://{self.bucket}/{key}: {method}: {e}") from None
        raise Fail(f"cos://{self.bucket}/{key}: {method}: no answer")

    def check(self, what, status, body, ok=(200, 204)):
        if status not in ok:
            raise Fail(f"cos://{self.bucket}{'/' + what if what else ''}: HTTP {status}: {body[:300].decode(errors='replace')}")

    def exists(self):
        s, b = self.request("HEAD", ok=(200, 404, 403))
        if s == 403:
            raise Fail(f"cos://{self.bucket}: HTTP 403 (another account's name, or the key may not see it)")
        return s == 200

    def create(self, lifecycle=None):
        """The bucket, private (one of this account's already there is kept); lifecycle: its rules (XML), set."""
        s, b = self.request("PUT", headers={"x-cos-acl": "private"}, ok=(200, 409))
        if s == 409 and b"BucketAlreadyOwnedByYou" not in b:
            raise Fail(f"cos://{self.bucket}: {b[:300].decode(errors='replace')}")
        if lifecycle:
            self.set_lifecycle(lifecycle)

    def set_lifecycle(self, rules):
        rule = rules.encode() if isinstance(rules, str) else rules
        md5 = base64.b64encode(hashlib.md5(rule).digest()).decode()
        # A bucket just made answers InvalidArgument to its rule for a few seconds.
        for attempt in range(6):
            s, b = self.request("PUT", params={"lifecycle": ""}, body=rule,
                                headers={"Content-MD5": md5, "Content-Type": "application/xml"})
            if s in (200, 204) or attempt == 5:
                break
            self.sleep(5)
        self.check("?lifecycle", s, b)

    def lifecycle(self):
        """The bucket's lifecycle rules (XML text), or "" when it has none."""
        s, b = self.request("GET", params={"lifecycle": ""}, ok=(200, 404))
        return b.decode(errors="replace") if s == 200 else ""

    def put(self, key, path):
        with open(path, "rb") as f:
            self.check(key, *self.request("PUT", key, body=f))

    def get(self, key, path):
        with open(path, "wb") as f:
            s, b = self.request("GET", key, out=f, ok=(200,))
        self.check(key, s, b, ok=(200,))

    def delete(self, key, version=None):
        """key deleted. In a bucket with versioning on that only adds a delete marker: the old versions stay, billed,
        until each is deleted by its id (version, from versions())."""
        self.check(key, *self.request("DELETE", key, params={"versionId": version} if version else None))

    def versioning(self):
        """The bucket's versioning: "Enabled", "Suspended", or "" when it was never turned on."""
        s, b = self.request("GET", params={"versioning": ""}, ok=(200,))
        self.check("?versioning", s, b, ok=(200,))
        return strip_ns(ET.fromstring(b)).findtext("Status") or ""

    def versions(self, prefix=""):
        """[(key, version id, size, delete marker)] of every version and delete marker the bucket keeps, by key, the
        newest first, every page."""
        out, key_marker, version_marker = [], "", ""
        while True:
            p = {"versions": "", "max-keys": "1000"}
            if prefix:
                p["prefix"] = prefix
            if key_marker:
                p["key-marker"], p["version-id-marker"] = key_marker, version_marker
            s, b = self.request("GET", params=p, ok=(200,))
            self.check("?versions", s, b, ok=(200,))
            root = strip_ns(ET.fromstring(b))
            out += [(e.findtext("Key"), e.findtext("VersionId"), int(e.findtext("Size") or 0), e.tag == "DeleteMarker")
                    for e in root if e.tag in ("Version", "DeleteMarker")]
            if (root.findtext("IsTruncated") or "false") != "true":
                return out
            key_marker, version_marker = root.findtext("NextKeyMarker") or "", root.findtext("NextVersionIdMarker") or ""
            if not key_marker:
                raise Fail(f"cos://{self.bucket}?versions: a page more, but no marker to ask for it")

    def list(self, prefix=""):
        """[(key, size, etag)] of the current objects, every page (a versioned bucket's old versions: versions())."""
        out, marker = [], ""
        while True:
            p = {"max-keys": "1000"}
            if prefix:
                p["prefix"] = prefix
            if marker:
                p["marker"] = marker
            s, b = self.request("GET", params=p, ok=(200,))
            self.check("", s, b, ok=(200,))
            root = strip_ns(ET.fromstring(b))
            for c in root.findall("Contents"):
                out.append((c.findtext("Key"), int(c.findtext("Size") or 0), (c.findtext("ETag") or "").strip('"')))
            if (root.findtext("IsTruncated") or "false") != "true":
                return out
            marker = root.findtext("NextMarker") or (out[-1][0] if out else "")

    def uploads(self):
        """[(key, upload id)] of the unfinished multipart uploads (billed as storage until aborted)."""
        s, b = self.request("GET", params={"uploads": ""}, ok=(200,))
        self.check("?uploads", s, b, ok=(200,))
        root = strip_ns(ET.fromstring(b))
        return [(u.findtext("Key"), u.findtext("UploadId")) for u in root.findall("Upload")]

    def abort(self, key, upload_id):
        self.check(key, *self.request("DELETE", key, params={"uploadId": upload_id}))

    def count(self):
        """(objects, bytes, unfinished uploads), or None when there is no such bucket. In a bucket that ever had
        versioning on, the objects are every version and delete marker it keeps: the old versions bill as storage, and
        the bucket cannot be deleted while it has any."""
        if not self.exists():
            return None
        if self.versioning():
            vs = self.versions()
            return len(vs), sum(size for _, _, size, _ in vs), len(self.uploads())
        objs = self.list()
        return len(objs), sum(s for _, s, _ in objs), len(self.uploads())

    def empty(self):
        """Every object deleted (in a bucket that ever had versioning on, every version and delete marker, each by its
        id) and every unfinished upload aborted; how many. No such bucket: 0."""
        if not self.exists():
            return 0
        n = 0
        if self.versioning():
            before = None
            while vs := self.versions():
                if vs == before:
                    raise Fail(f"cos://{self.bucket}: its versions are still there after they were deleted")
                for key, version, _, _ in vs:
                    self.delete(key, version)
                n, before = n + len(vs), vs
        else:
            for key, _, _ in self.list():
                self.delete(key)
                n += 1
        for key, uid in self.uploads():
            self.abort(key, uid)
            n += 1
        return n

    def dump(self, out, listing):
        """Every object into a tar on out (named by its key), each checked against its listed size and, for a single
        upload, its ETag (MD5) as read; listing (a path) gets sha256sum's lines of them."""
        tmp = Path(tempfile.mkdtemp(prefix="tcloud-dump-"))
        try:
            with tarfile.open(fileobj=out, mode="w|") as t, open(listing, "w") as lst:
                for key, size, etag in self.list():
                    if key.endswith("/") and size == 0:
                        continue
                    f = tmp / "o"
                    self.get(key, f)
                    data_md5 = hashlib.md5(f.read_bytes()).hexdigest()
                    if f.stat().st_size != size or ("-" not in etag and etag and etag != data_md5):
                        raise Fail(f"cos://{self.bucket}/{key}: read {f.stat().st_size} bytes, not the {size} listed, "
                                   "or not its ETag")
                    info = tarfile.TarInfo(key)
                    info.size, info.mtime, info.mode = size, int(self.now()), 0o600
                    with open(f, "rb") as r:
                        t.addfile(info, r)
                    lst.write(f"{sha256(f)}  {key}\n")
                    f.unlink()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


def resources(region, appid, buckets):
    """CAM's resources for every object of buckets (names with the APPID)."""
    return [f"qcs::cos:{region}:uid/{appid}:{b}{s}" for b in buckets for s in ("", "/", "/*")]


def sts_key(run, local, region, appid, buckets, name, seconds=STS_SECONDS, now=time.time):
    """A temporary key (STS GetFederationToken, of the account tccli is logged in as) that may do anything to the
    buckets and nothing else, for seconds."""
    if not buckets:
        raise Fail("an STS key for no bucket")
    policy = {"version": "2.0", "statement": [{"effect": "allow", "action": ["name/cos:*"],
                                               "resource": resources(region, appid, buckets)}]}
    r = tccli(run, local, "sts", "GetFederationToken",
              {"Name": name, "Policy": json.dumps(policy), "DurationSeconds": seconds}, region=region)
    c = r["Credentials"]
    return Creds(c["TmpSecretId"], c["TmpSecretKey"], c.get("Token", ""), now() + seconds - 200)


class Buckets:
    """The account's buckets in one region, each through an STS key for the buckets used so far (a new bucket asks
    for a new key); name: the key's name in the account's records (STS's Name)."""

    def __init__(self, run, local, region, name, now=time.time, sleep=time.sleep):
        self.run, self.local, self.region, self.sts_name, self.now, self.sleep = run, local, region, name, now, sleep
        self.scope, self._creds, self._appid = [], None, None

    def appid(self):
        if self._appid is None:
            self._appid = str(tccli(self.run, self.local, "cam", "GetUserAppId", {})["AppId"])
        return self._appid

    def name(self, bucket):
        """bucket's full name: with -<APPID> when it has none."""
        return bucket if re.fullmatch(r".+-\d{6,}", bucket) else f"{bucket}-{self.appid()}"

    def creds(self):
        if self._creds is None or self._creds.until - self.now() < 300:
            self._creds = sts_key(self.run, self.local, self.region, self.appid(), self.scope, self.sts_name, now=self.now)
        return self._creds

    def __call__(self, bucket):
        """A COS client of bucket, its key scoped to it and the buckets before."""
        name = self.name(bucket)
        if name not in self.scope:
            self.scope.append(name)
            self._creds = None
        return COS(name, self.region, self.creds, now=self.now, sleep=self.sleep)
