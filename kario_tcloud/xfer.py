"""A command on an instance through TAT with its stdin and stdout of any size, sealed both ways: TAT carries the
command (at most 64 KB) and the last 24 KB of its output, a transfer bucket in COS what is larger, through presigned
URLs. Whatever goes either way is sealed for the other end (openssl: a fresh AES-256 key wrapped with the receiver's
RSA key; the instance's key never leaves it, this machine's is a file of the caller's), so neither TAT's records nor
the bucket hold a secret in the clear; a presigned URL, which TAT's records do keep, opens one object for an hour.

The transfer bucket is made private when missing, with a rule that deletes what is left in it after a day; each
object is deleted once read. On the instance: bash, openssl, curl, base64, sha256sum (cloud-init's images have them).
TCLOUD_XFER_DIR and TCLOUD_XFER_PATH, in the instance's environment, move its directory and put tools first on its
PATH (a stand-in's)."""

import base64
import hashlib
import io
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

from . import Fail
from .cos import URL_SECONDS, expire_rule
from .settings import sha256
from .tat import b64

IN_INLINE = 16 * 1024     # a sealed stdin up to this goes in the command, a larger one through the bucket
OUT_INLINE = 10 * 1024    # a sealed stdout up to this comes back in TAT's output (its last 24 KB), a larger one through the bucket
OAEP = ["-pkeyopt", "rsa_padding_mode:oaep", "-pkeyopt", "rsa_oaep_md:sha256"]
ENC = ["-aes-256-cbc", "-pbkdf2", "-iter", "1000"]
MARK = "TCLOUD-XFER"

# The instance's side of each call: its key made once (it stays there), the input checked and unsealed straight into
# the script, the script's stdout sealed for this machine as it comes; one line back (the last of TAT's output). The
# script runs with the umask the command started with: its files are the caller's, 077 is for this side's own. What
# the script leaves of its stdin is read after it, so that the unsealing ends whole whatever the script reads.
NODE = r"""
set -u
U=$(umask)
export PATH=${TCLOUD_XFER_PATH:+$TCLOUD_XFER_PATH:}/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin HOME=/root
umask 077
D=${TCLOUD_XFER_DIR:-@DIR@}
mkdir -p "$D" && chmod 700 "$D"
find "$D" -maxdepth 1 -name 'out-*' -mmin +720 -delete 2>/dev/null
b() { printf %s "$1" | base64 -d; }
reply() { printf '\n@MARK@ %s\n' "$*"; exit 0; }
seal() {
	p=$(openssl rand -hex 32) || return 1
	printf 'KX1\n'
	printf %s "$p" | openssl pkeyutl -encrypt -pubin -inkey "$1" @OAEP@ | base64 -w0 && printf '\n' &&
		openssl enc -e @ENC@ -salt -pass fd:3 3< <(printf '%s\n' "$p")
}
unseal() {
	IFS= read -r h && [ "$h" = KX1 ] && IFS= read -r w || return 1
	p=$(printf %s "$w" | base64 -d | openssl pkeyutl -decrypt -inkey "$1" @OAEP@) || return 1
	openssl enc -d @ENC@ -pass fd:3 3< <(printf '%s\n' "$p")
}
[ -s "$D/key.pem" ] || openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -out "$D/key.pem" 2>/dev/null ||
	reply fail "no key"
fp=$(openssl pkey -in "$D/key.pem" -pubout -outform DER | sha256sum | cut -c1-64)
[ "$fp" = "$X_FP" ] || reply key "$(openssl pkey -in "$D/key.pem" -pubout | base64 -w0)"
OUT=$D/out-$X_ID
if [ "$X_MODE" = push ]; then
	[ -f "$OUT" ] || reply fail "no output $X_ID"
	curl -fsS --retry 3 -T "$OUT" -o /dev/null "$(b "$X_URL")" || reply fail "the upload failed"
	rm -f "$OUT"
	reply pushed
fi
LP=$D/lp-$X_ID IN=$D/in-$X_ID ERR=$D/err-$X_ID
trap 'rm -f "$LP" "$IN" "$ERR"' EXIT
b "$X_LP" > "$LP"
case $X_IN in
none) : > "$IN" ;;
inline) b "$X_DATA" > "$IN" ;;
url) curl -fsS --retry 3 -o "$IN" "$(b "$X_URL")" || reply fail "the download failed" ;;
esac
[ "$X_IN" = none ] || [ "$(sha256sum < "$IN" | cut -c1-64)" = "$X_SUM" ] || reply fail "the input's checksum"
script=$(b "$X_SCRIPT")
args=()
while IFS= read -r -d '' a; do args+=("$a"); done < <(b "$X_ARGS")
user() { umask "$U"; bash -c "$script" bash ${args[@]+"${args[@]}"}; s=$?; cat > /dev/null; return $s; }
if [ "$X_IN" = none ]; then
	user < /dev/null 2> "$ERR" | seal "$LP" > "$OUT"
	st=(0 "${PIPESTATUS[@]}")
elif [ "$X_SEALED" = 1 ]; then
	unseal "$D/key.pem" < "$IN" | user 2> "$ERR" | seal "$LP" > "$OUT"
	st=("${PIPESTATUS[@]}")
else
	user < "$IN" 2> "$ERR" | seal "$LP" > "$OUT"
	st=(0 "${PIPESTATUS[@]}")
fi
rm -f "$IN"
[ "${st[0]}" = 0 ] || reply fail "the input did not unseal"
[ "${st[2]}" = 0 ] || reply fail "the output was not sealed"
size=$(stat -c %s "$OUT") sum=$(sha256sum < "$OUT" | cut -c1-64)
meta=$(tail -c 4096 "$ERR" | seal "$LP" | base64 -w0)
if [ "$size" -le "$X_INLINE" ]; then
	data=$(base64 -w0 < "$OUT")
	rm -f "$OUT"
else
	data=-
fi
reply done "${st[1]}" "$size" "$sum" "$meta" "$data"
"""


def node_script(node_dir):
    return (NODE.replace("@OAEP@", " ".join(OAEP)).replace("@ENC@", " ".join(ENC)).replace("@MARK@", MARK)
            .replace("@DIR@", node_dir))


def openssl(args, data=None, **kw):
    p = subprocess.run(["openssl"] + args, input=data, capture_output=True, **kw)
    if p.returncode != 0:
        raise Fail(f"openssl {args[0]}: {p.stderr.decode(errors='replace').strip()}")
    return p.stdout


def fingerprint(pub_pem):
    return hashlib.sha256(openssl(["pkey", "-pubin", "-outform", "DER"], pub_pem)).hexdigest()


def has_fd(f):
    try:
        f.fileno()
        return True
    except (AttributeError, OSError, io.UnsupportedOperation):
        return False


def run_piped(cmd, src, dst, r):
    """cmd with src (bytes or a binary file object) on its stdin, its stdout into dst, fd r passed."""
    kw = {"stdin": src} if not isinstance(src, bytes) and has_fd(src) else \
        {"input": src if isinstance(src, bytes) else src.read()}
    q = subprocess.run(cmd, stdout=dst if has_fd(dst) else subprocess.PIPE, stderr=subprocess.PIPE,
                       pass_fds=(r,), **kw)
    if not has_fd(dst) and q.stdout:
        dst.write(q.stdout)
    return q


def seal(pub_path, src, dst):
    """src (a binary file object or bytes) sealed for pub_path's key into dst (a binary file object)."""
    p = secrets.token_hex(32).encode()
    wrapped = openssl(["pkeyutl", "-encrypt", "-pubin", "-inkey", str(pub_path)] + OAEP, p)
    dst.write(b"KX1\n" + base64.b64encode(wrapped) + b"\n")
    dst.flush()
    r, w = os.pipe()
    os.write(w, p + b"\n")
    os.close(w)
    try:
        q = run_piped(["openssl", "enc", "-e"] + ENC + ["-salt", "-pass", f"fd:{r}"], src, dst, r)
    finally:
        os.close(r)
    if q.returncode != 0:
        raise Fail(f"openssl enc: {q.stderr.decode(errors='replace').strip()}")


def unseal(key_path, path, dst):
    """The sealed file path opened with key_path's key, into dst (a binary file object)."""
    with open(path, "rb") as f:
        head, line = f.readline(), f.readline()
    if head != b"KX1\n" or not line.endswith(b"\n"):
        raise Fail(f"{path}: not sealed (no KX1 header)")
    p = openssl(["pkeyutl", "-decrypt", "-inkey", str(key_path)] + OAEP, base64.b64decode(line))
    r, w = os.pipe()
    os.write(w, p + b"\n")
    os.close(w)
    try:
        with open(path, "rb", buffering=0) as f:
            f.seek(len(head) + len(line))
            q = run_piped(["openssl", "enc", "-d"] + ENC + ["-pass", f"fd:{r}"], f, dst, r)
    finally:
        os.close(r)
    if q.returncode != 0:
        raise Fail(f"{path}: did not unseal ({q.stderr.decode(errors='replace').strip()})")


def private_key(path):
    """An RSA key at path, made (mode 600) when there is none; path."""
    path = Path(path)
    if not path.exists():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        part = path.with_name(path.name + ".part")
        part.unlink(missing_ok=True)
        old = os.umask(0o077)
        try:
            openssl(["genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:3072", "-out", str(part)])
        finally:
            os.umask(old)
        part.replace(path)
    return path


class Xfer:
    """tat: a kario_tcloud.tat.TAT; buckets: a kario_tcloud.cos.Buckets; transfer: the transfer bucket's name; keys:
    this machine's directory for its key (own_key, local.pem by default) and the instances' public keys; node_dir:
    the instance's directory."""

    def __init__(self, tat, buckets, transfer, keys, node_dir="/var/lib/tcloud/xfer", own_key=None, err=sys.stderr):
        self.tat, self.buckets, self.transfer, self.err = tat, buckets, transfer, err
        self.dir = Path(keys)
        self.own = Path(own_key) if own_key else self.dir / "local.pem"
        self.node = node_script(node_dir)
        self._ensured = False

    def cos(self):
        """The transfer bucket, made private with its one-day rule when missing."""
        c = self.buckets(self.transfer)
        if not self._ensured:
            if not c.exists():
                c.create(expire_rule("tcloud-xfer", 1))
                print(f"xfer: cos://{c.bucket} made (private; what is left in it is deleted after a day)", file=self.err)
            self._ensured = True
        return c

    def own_pub(self):
        return openssl(["pkey", "-in", str(private_key(self.own)), "-pubout"])

    def node_pub_file(self, instance):
        return self.dir / f"node-{instance}.pub"

    def node_call(self, instance, timeout, **x):
        """The node script with X_ variables; the reply's words. A key the instance does not have: its key fetched
        once (None)."""
        pubf = self.node_pub_file(instance)
        for attempt in range(2):
            fp = fingerprint(pubf.read_bytes()) if pubf.exists() else "none"
            v = {"X_FP": fp, "X_ID": x.get("X_ID") or uuid.uuid4().hex, "X_INLINE": str(OUT_INLINE), **x}
            head = "".join(f"{k}='{val}'\n" for k, val in v.items())
            st, rc, out = self.tat.invoke(instance, head + self.node, timeout)
            line = next((ln for ln in reversed(out.splitlines()) if ln.startswith(MARK + " ")), None)
            if line is None:
                raise Fail(f"TAT on {instance}: {st} (exit {rc}), no answer: {out.strip()[-500:]}")
            words = line.split()[1:]
            if words[0] == "key":
                if attempt or x.get("X_MODE") == "push":
                    raise Fail(f"{instance}: its key changed while a transfer was under way; run it again")
                self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                pubf.write_bytes(base64.b64decode(words[1]))
                return None
            if words[0] == "fail":
                raise Fail(f"on {instance}: {' '.join(words[1:])}")
            return words
        raise Fail("unreachable")

    def ensure_node_key(self, instance):
        if not self.node_pub_file(instance).exists():
            self.node_call(instance, 120, X_MODE="none", X_IN="none", X_SCRIPT=b64("true"), X_ARGS="", X_LP="",
                           X_SEALED="0")
        return self.node_pub_file(instance)

    def run(self, instance, script, args=(), stdin=None, obj=None, timeout=3600, out=None, err=None):
        """SCRIPT as root on instance with ARGS; stdin: a binary file object, sealed on the way; obj: (key, sha256) of
        a file in the transfer bucket that is its stdin as it is (not sealed: no secret in it). Its stdout into out,
        its stderr into err; its exit code."""
        out = out or sys.stdout.buffer
        err = err or self.err
        tmp = Path(tempfile.mkdtemp(prefix="tcloud-xfer-"))
        call = uuid.uuid4().hex
        put_key = None
        try:
            x = {"X_ID": call, "X_MODE": "run", "X_SCRIPT": b64(script), "X_ARGS": b64(b"".join(a.encode() + b"\0" for a in args)),
                 "X_LP": b64(self.own_pub()), "X_SEALED": "0", "X_IN": "none"}
            if stdin is not None:
                pub = self.ensure_node_key(instance)
                sealed = tmp / "in"
                with open(sealed, "wb") as f:
                    seal(pub, stdin, f)
                x["X_SUM"], x["X_SEALED"] = sha256(sealed), "1"
                if sealed.stat().st_size <= IN_INLINE:
                    x["X_IN"], x["X_DATA"] = "inline", b64(sealed.read_bytes())
                else:
                    put_key = f"in/{call}"
                    self.cos().put(put_key, sealed)
                    x["X_IN"], x["X_URL"] = "url", b64(self.cos().presign("GET", put_key))
            elif obj is not None:
                self.ensure_node_key(instance)
                x["X_IN"], x["X_URL"], x["X_SUM"] = "url", b64(self.cos().presign("GET", obj[0])), obj[1]
            words = self.node_call(instance, timeout, **x)
            if words is None and x["X_SEALED"] == "1":
                raise Fail(f"{instance}: its key changed while a transfer was under way; run it again")
            if words is None:
                words = self.node_call(instance, timeout, **x)
                if words is None:
                    raise Fail(f"{instance}: no key")
            rc, size, sum_, meta, data = int(words[1]), int(words[2]), words[3], words[4], words[5]
            sealed_out = tmp / "out"
            if data != "-":
                sealed_out.write_bytes(base64.b64decode(data))
            else:
                key = f"out/{call}"
                self.node_call(instance, 900, X_ID=call, X_MODE="push", X_URL=b64(self.cos().presign("PUT", key)))
                try:
                    self.cos().get(key, sealed_out)
                finally:
                    self.cos().delete(key)
            if sealed_out.stat().st_size != size or sha256(sealed_out) != sum_:
                raise Fail(f"{instance}: the output arrived changed ({sealed_out.stat().st_size} bytes, not {size})")
            (tmp / "meta").write_bytes(base64.b64decode(meta))
            with open(tmp / "err", "wb") as f:
                unseal(private_key(self.own), tmp / "meta", f)
            unseal(private_key(self.own), sealed_out, out)
            out.flush()
            e = (tmp / "err").read_bytes()
            if e:
                err.write(e.decode(errors="replace"))
                err.flush()
            return rc
        finally:
            if put_key:
                try:
                    self.cos().delete(put_key)
                except Fail as e:
                    print(f"xfer: {e} (the bucket's rule deletes it after a day)", file=self.err)
            shutil.rmtree(tmp, ignore_errors=True)

    def url(self, method, key, seconds=URL_SECONDS):
        return self.cos().presign(method, key, seconds)
