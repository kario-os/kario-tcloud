"""Stand-ins for kario-tcloud's tests: a fake tccli (cvm, vpc, cbs, clb, dnspod, cam, sts, tat, billing, domain) in
memory, whose TAT can run each command here with bash as an instance would (Node), and a COS stand-in that checks
COS's own signatures (headers and presigned URLs) with the fake key."""

import base64
import hashlib
import hmac
import http.server
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

from kario_tcloud import Fail

SID, SKEY, TOKEN = "AKIDfake", "fake-secret-key", "fake-token"
APPID = 1250000000


class Node:
    """An instance here: its xfer directory and a bin first on its PATH."""

    def __init__(self, tmp):
        self.dir, self.bin, self.home = Path(tmp) / "node-xfer", Path(tmp) / "node-bin", Path(tmp) / "node-root"
        for d in (self.dir, self.bin, self.home):
            d.mkdir(exist_ok=True)

    def tool(self, name, body):
        p = self.bin / name
        p.write_text("#!/bin/bash\n" + body + "\n")
        p.chmod(0o755)

    def env(self):
        e = dict(os.environ, TCLOUD_XFER_DIR=str(self.dir), TCLOUD_XFER_PATH=str(self.bin), TCLOUD_TAT_DIR=str(self.home),
                 no_proxy="127.0.0.1", NO_PROXY="127.0.0.1")
        for k in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY"):
            e.pop(k, None)
        e["PATH"] = f"{self.bin}:{e['PATH']}"
        return e


class FakeTencent:
    def __init__(self, node=None):
        self.node, self.calls = node, []
        self.vms, self.sgs, self.records, self.disks = {}, {}, {}, {}
        self.snapshots, self.eips, self.clbs, self.images, self.lighthouses = [], [], [], [], []
        self.users, self.policies, self.attached, self.keys, self.sts = {}, {}, {}, {}, []
        self.contents, self.outputs, self.inv = [], [], {}
        self.agent, self.balance, self.timeout = "Online", 123456, False
        self.n = 0
        self.ips = (f"203.0.113.{i}" for i in range(10, 250))
        # the regions DescribeRegions lists; an instance lives in the region it was made in (--region), and
        # DescribeInstances asked in another region does not see it
        self.regions, self.region = ["ap-guangzhou", "ap-hongkong", "eu-frankfurt"], None

    def __call__(self, cmd):
        assert cmd[0] == "tccli", cmd
        rest, args = cmd[3:], {}
        self.region = None
        if "--region" in rest:
            i = rest.index("--region")
            self.region = rest[i + 1]
            rest = rest[:i] + rest[i + 2:]
        if "--cli-input-json" in rest:
            path = rest[rest.index("--cli-input-json") + 1].removeprefix("file://")
            args = json.loads(Path(path).read_text())
            self.by_file = (path, oct(os.stat(path).st_mode & 0o777))
        else:
            for k, v in zip(rest[::2], rest[1::2]):
                try:
                    args[k[2:]] = json.loads(v)
                except ValueError:
                    args[k[2:]] = v
        self.calls.append((cmd[1], cmd[2], args))
        return getattr(self, f"{cmd[1]}_{cmd[2]}")(args)

    def actions(self):
        return [a for _, a, _ in self.calls]

    def new_id(self, prefix):
        self.n += 1
        return f"{prefix}-{self.n:08d}"

    # ---- cvm, cbs ----
    def cvm_DescribeRegions(self, a):
        return {"RegionSet": [{"Region": r, "RegionState": "AVAILABLE"} for r in self.regions]}

    def cvm_DescribeInstances(self, a):
        out = []
        for v in self.vms.values():
            if "InstanceIds" in a and v["InstanceId"] not in a["InstanceIds"]:
                continue
            if self.region and v["region"] and v["region"] != self.region:
                continue
            ok = True
            for f in a.get("Filters") or []:
                if f["Name"] == "tag-key":
                    ok &= any(t["Key"] in f["Values"] for t in v["Tags"])
                else:
                    ok &= any(t["Key"] == f["Name"].removeprefix("tag:") and t["Value"] in f["Values"] for t in v["Tags"])
            if not ok:
                continue
            if v["InstanceState"] == "PENDING":
                v["InstanceState"], v["PublicIpAddresses"] = "RUNNING", [next(self.ips)]
            elif v["InstanceState"] == "STOPPING":
                v["InstanceState"] = "STOPPED"
            elif v["InstanceState"] == "TERMINATING":
                v["InstanceState"] = "GONE"  # listed once more while it goes, then no longer
            elif v["InstanceState"] == "GONE":
                continue
            out.append({k: x for k, x in v.items() if k not in ("run", "region")})
            out[-1]["InstanceState"] = out[-1]["InstanceState"].replace("GONE", "TERMINATING")
        return {"InstanceSet": out, "TotalCount": len(out)}

    def cvm_RunInstances(self, a):
        if a.get("DryRun"):
            raise Fail("tccli cvm RunInstances: code:DryRunOperation")
        vid = self.new_id("ins")
        did = "disk-" + vid.split("-")[1]
        self.vms[vid] = {"InstanceId": vid, "InstanceName": a["InstanceName"], "InstanceState": "PENDING",
                         "PublicIpAddresses": None, "InstanceChargeType": a["InstanceChargeType"],
                         "Tags": a["TagSpecification"][0]["Tags"], "CreatedTime": "2026-12-01T08:00:00Z",
                         "Placement": a["Placement"], "ImageId": a["ImageId"], "InstanceType": a["InstanceType"],
                         "SystemDisk": {"DiskId": did, "DiskType": a["SystemDisk"]["DiskType"],
                                        "DiskSize": a["SystemDisk"]["DiskSize"]},
                         "DisableApiTermination": bool(a.get("DisableApiTermination")), "run": a,
                         "region": self.region}
        self.disks[did] = {"DiskId": did, "DiskState": "ATTACHED", "InstanceId": vid}
        return {"InstanceIdSet": [vid]}

    def cvm_StopInstances(self, a):
        for vid in a["InstanceIds"]:
            self.vms[vid]["InstanceState"], self.vms[vid]["PublicIpAddresses"] = "STOPPING", None
        return {}

    def cvm_StartInstances(self, a):
        for vid in a["InstanceIds"]:
            self.vms[vid]["InstanceState"] = "PENDING"
        return {}

    def cvm_TerminateInstances(self, a):
        for vid in a["InstanceIds"]:
            if self.vms[vid]["DisableApiTermination"]:
                raise Fail("tccli cvm TerminateInstances: UnsupportedOperation.InstancesProtected")
            self.vms[vid]["InstanceState"] = "TERMINATING"
            for d in [d for d in self.disks.values() if d["InstanceId"] == vid]:
                del self.disks[d["DiskId"]]
        return {}

    def cvm_ModifyInstancesAttribute(self, a):
        for vid in a["InstanceIds"]:
            self.vms[vid]["DisableApiTermination"] = a["DisableApiTermination"]
        return {}

    def cvm_ResetInstancesInternetMaxBandwidth(self, a):
        for vid in a["InstanceIds"]:
            self.vms[vid]["run"]["InternetAccessible"]["InternetMaxBandwidthOut"] = a["InternetAccessible"]["InternetMaxBandwidthOut"]
        return {}

    def cvm_InquiryPriceRunInstances(self, a):
        if a["InstanceChargeType"] == "PREPAID":
            return {"Price": {"InstancePrice": {"DiscountPrice": 140.0, "OriginalPrice": 150.0},
                              "BandwidthPrice": {"UnitPriceDiscount": 0.8}}}
        hourly = 0.05 if a["InstanceChargeType"] == "SPOTPAID" else 0.27
        return {"Price": {"InstancePrice": {"UnitPriceDiscount": hourly}, "BandwidthPrice": {"UnitPriceDiscount": 0.8}}}

    def cvm_InquiryPriceRenewInstances(self, a):
        return {"Price": {"InstancePrice": {"DiscountPrice": 140.0 * a["InstanceChargePrepaid"]["Period"]}}}

    def cvm_InquiryPriceTerminateInstances(self, a):
        return {"InstanceRefundsSet": [{"Refunds": 12.5, "PriceDetail": "pro rata"}]}

    def cvm_DescribeImages(self, a):
        return {"ImageSet": self.images}

    def billing_DescribeAccountBalance(self, a):
        return {"RealBalance": self.balance}

    def cbs_DescribeDisks(self, a):
        f = (a.get("Filters") or [None])[0]
        if f is None:
            return {"DiskSet": list(self.disks.values())}
        key = {"instance-id": "InstanceId", "disk-id": "DiskId"}[f["Name"]]
        return {"DiskSet": [d for d in self.disks.values() if d[key] in f["Values"]]}

    def cbs_DescribeSnapshots(self, a):
        return {"SnapshotSet": [s for s in self.snapshots if s["DiskId"] in a["Filters"][0]["Values"]]}

    def cbs_InquiryPriceCreateDisks(self, a):
        if a["DiskType"] == "CLOUD_BSSD":
            raise Fail("tccli cbs InquiryPriceCreateDisks: InvalidParameterValue")
        return {"DiskPrice": {"UnitPriceDiscount": 0.0004 * a["DiskSize"]}}

    def lighthouse_DescribeInstances(self, a):
        out = [v for v in self.lighthouses if ("InstanceIds" not in a or v["InstanceId"] in a["InstanceIds"])
               and all(any(t["Key"] == f["Name"].removeprefix("tag:") and t["Value"] in f["Values"] for t in v["Tags"])
                       for f in a.get("Filters") or [])]
        return {"InstanceSet": out, "TotalCount": len(out)}

    # ---- vpc, clb ----
    def vpc_DescribeSecurityGroups(self, a):
        name = a["Filters"][0]["Values"][0]
        return {"SecurityGroupSet": [{"SecurityGroupId": k} for k, v in self.sgs.items() if v["name"] == name]}

    def vpc_CreateSecurityGroup(self, a):
        sg = self.new_id("sg")
        self.sgs[sg] = {"name": a["GroupName"], "description": a["GroupDescription"], "Ingress": [], "Egress": []}
        return {"SecurityGroup": {"SecurityGroupId": sg}}

    def vpc_DescribeSecurityGroupPolicies(self, a):
        sg = self.sgs[a["SecurityGroupId"]]
        return {"SecurityGroupPolicySet": {"Ingress": sg["Ingress"], "Egress": sg["Egress"]}}

    def vpc_CreateSecurityGroupPolicies(self, a):
        for k, v in a["SecurityGroupPolicySet"].items():
            self.sgs[a["SecurityGroupId"]][k] += v
        return {}

    def vpc_DescribeAddresses(self, a):
        return {"AddressSet": self.eips}

    def clb_DescribeLoadBalancers(self, a):
        return {"LoadBalancerSet": self.clbs}

    # ---- dnspod ----
    def record(self, name, typ, value):
        rid = 1000 + len(self.records)
        self.records[rid] = {"RecordId": rid, "Name": name, "Type": typ, "Value": value}
        return rid

    def dnspod_DescribeRecordList(self, a):
        if not self.records:
            raise Fail("tccli dnspod DescribeRecordList: ResourceNotFound.NoDataOfRecord")
        return {"RecordList": list(self.records.values())}

    def dnspod_CreateRecord(self, a):
        assert a["RecordLine"] == "默认", a
        return {"RecordId": self.record(a["SubDomain"], a["RecordType"], a["Value"])}

    def dnspod_ModifyRecord(self, a):
        assert a["RecordLine"] == "默认", a
        self.records[a["RecordId"]].update(Name=a["SubDomain"], Type=a["RecordType"], Value=a["Value"])
        return {}

    def dnspod_DeleteRecord(self, a):
        del self.records[a["RecordId"]]
        return {}

    # ---- cam, sts ----
    def cam_GetUserAppId(self, a):
        return {"AppId": APPID, "OwnerUin": "100000000001"}

    def cam_GetUser(self, a):
        if a["Name"] not in self.users:
            raise Fail("tccli cam GetUser: ResourceNotFound.UserNotExist")
        return self.users[a["Name"]]

    def cam_AddUser(self, a):
        uin = 200000000000 + len(self.users)
        self.users[a["Name"]] = {"Name": a["Name"], "Uin": uin, "ConsoleLogin": a["ConsoleLogin"]}
        return {"Uin": uin}

    def cam_ListPolicies(self, a):
        return {"List": [{"PolicyId": pid, "PolicyName": p["name"]} for pid, p in self.policies.items()
                         if a["Keyword"] in p["name"]]}

    def cam_CreatePolicy(self, a):
        pid = 300 + len(self.policies)
        self.policies[pid] = {"name": a["PolicyName"], "document": a["PolicyDocument"]}
        return {"PolicyId": pid}

    def cam_GetPolicy(self, a):
        return {"PolicyDocument": self.policies[a["PolicyId"]]["document"]}

    def cam_UpdatePolicy(self, a):
        self.policies[a["PolicyId"]]["document"] = a["PolicyDocument"]
        return {}

    def cam_ListAttachedUserPolicies(self, a):
        return {"List": [{"PolicyId": p, "PolicyName": self.policies[p]["name"]} for p in self.attached.get(a["TargetUin"], [])]}

    def cam_AttachUserPolicy(self, a):
        self.attached.setdefault(a["AttachUin"], []).append(a["PolicyId"])
        return {}

    def cam_ListAccessKeys(self, a):
        return {"AccessKeys": self.keys.get(a["TargetUin"], [])}

    def cam_CreateAccessKey(self, a):
        k = {"AccessKeyId": f"AKID{len(self.keys)}", "SecretAccessKey": "s3cr3t", "Status": "Active"}
        self.keys.setdefault(a["TargetUin"], []).append(k)
        return {"AccessKey": k}

    def sts_GetFederationToken(self, a):
        pol = a["Policy"] if isinstance(a["Policy"], dict) else json.loads(a["Policy"])
        self.sts.append((a["Name"], pol, a["DurationSeconds"]))
        return {"Credentials": {"TmpSecretId": SID, "TmpSecretKey": SKEY, "Token": TOKEN}, "ExpiredTime": 0}

    # ---- tat ----
    def tat_DescribeAutomationAgentStatus(self, a):
        return {"AutomationAgentSet": [{"InstanceId": a["InstanceIds"][0], "AgentStatus": self.agent}]}

    def tat_RunCommand(self, a):
        assert len(a["Content"]) <= 64 * 1024
        content = base64.b64decode(a["Content"]).decode()
        self.contents.append(content)
        inv = f"inv-{len(self.inv)}"
        if self.timeout:
            self.inv[inv] = ("TIMEOUT", None, b"partial\n")
        elif self.node:
            p = subprocess.run(["bash", "-c", content], capture_output=True, env=self.node.env(), timeout=120)
            out = (p.stdout + p.stderr)[-24 * 1024:]
            self.inv[inv] = ("SUCCESS" if p.returncode == 0 else "FAILED", p.returncode, out)
        else:
            self.inv[inv] = ("SUCCESS", 0, b"status: done\n")
        self.outputs.append(self.inv[inv][2])
        return {"InvocationId": inv}

    def tat_DescribeInvocationTasks(self, a):
        inv = a["Filters"][0]["Values"][0]
        st, rc, out = self.inv[inv]
        return {"InvocationTaskSet": [{"TaskStatus": st, "TaskResult": {"ExitCode": rc, "Output": base64.b64encode(out).decode()}}]}

    # ---- domain ----
    def domain_DescribeDomainNameList(self, a):
        return {"DomainSet": [{"DomainName": "example.org", "ExpirationDate": "2027-11-25", "AutoRenew": 1}]}

    def domain_DescribeDomainPriceList(self, a):
        return {"PriceList": [{"Tld": a["TldList"][0], "Year": 1, "Operation": "renew", "Price": 90, "RealPrice": 84}]}


class FakeCOS(http.server.ThreadingHTTPServer):
    """Path-style /<bucket>/<key>, COS's q-sign-algorithm=sha1 checked in the Authorization header or the query
    (with its x-cos-security-token), objects in memory; ?lifecycle, ?uploads, listing, deleting a bucket. With
    ?versioning on, as COS keeps them: every PUT a new version, a DELETE without versionId a delete marker, the old
    versions in ?versions (max-keys at a time, key-marker and version-id-marker after), gone only by their id."""

    def __init__(self):
        self.objects, self.buckets, self.uploads, self.lifecycles, self.log = {}, set(), {}, {}, []
        # versioning: {bucket: "Enabled" or "Suspended"}; history: {(bucket, key): [(version id, body or None for
        # a delete marker)], oldest first} of a bucket that had versioning on
        self.versioning, self.history, self.next_version = {}, {}, 0
        self.now = time.time
        super().__init__(("127.0.0.1", 0), Handler)

    def keep(self, bucket, key, body):
        """A new version (body None: a delete marker) of key in a bucket that has versioning on."""
        self.next_version += 1
        self.history.setdefault((bucket, key), []).append((f"v{self.next_version}", body))
        self.current(bucket, key)

    def current(self, bucket, key):
        """objects as the newest version of key says: its body, or no object under a delete marker."""
        versions = self.history.get((bucket, key)) or []
        if versions and versions[-1][1] is not None:
            self.objects[(bucket, key)] = versions[-1][1]
        else:
            self.objects.pop((bucket, key), None)
        if not versions:
            self.history.pop((bucket, key), None)

    def versions(self, bucket, prefix):
        """[(key, version id, body or None, latest)] by key, the newest first: a bucket that never had versioning on
        lists its objects as version "null"."""
        if bucket not in self.versioning:
            return [(k, "null", v, True) for (b, k), v in sorted(self.objects.items()) if b == bucket and k.startswith(prefix)]
        out = []
        for (b, k), vs in sorted(self.history.items()):
            if b == bucket and k.startswith(prefix):
                out += [(k, vid, body, i == 0) for i, (vid, body) in enumerate(reversed(vs))]
        return out

    def start(self):
        threading.Thread(target=self.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self.server_address[1]}/{{bucket}}"


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def signed(self, method, path, params):
        q = dict(params)
        a = self.headers.get("Authorization")
        if a:
            auth = dict(urllib.parse.parse_qsl(a, keep_blank_values=True))
            token = self.headers.get("x-cos-security-token")
        else:
            auth = {k: q.pop(k) for k in list(q) if k.startswith("q-")}
            token = q.get("x-cos-security-token")
        if auth.get("q-sign-algorithm") != "sha1" or auth.get("q-ak") != SID or token != TOKEN:
            return False
        start, end = map(int, auth["q-key-time"].split(";"))
        if not start <= self.server.now() <= end:
            return False
        plist = [k for k in auth["q-url-param-list"].split(";") if k]
        hlist = [k for k in auth["q-header-list"].split(";") if k]
        if sorted(plist) != sorted(k.lower() for k in q):
            return False

        def enc(s):
            return urllib.parse.quote(s, safe="-_.~")
        pstr = "&".join(f"{enc(k).lower()}={enc(q[k])}" for k in sorted(q, key=lambda k: enc(k).lower()))
        hv = {k.lower(): v for k, v in self.headers.items()}
        hstr = "&".join(f"{k}={enc(hv.get(k, ''))}" for k in sorted(hlist))
        http_s = f"{method.lower()}\n{urllib.parse.unquote(path)}\n{pstr}\n{hstr}\n"
        s2s = f"sha1\n{auth['q-sign-time']}\n{hashlib.sha1(http_s.encode()).hexdigest()}\n"
        sk = hmac.new(SKEY.encode(), auth["q-key-time"].encode(), hashlib.sha1).hexdigest()
        return hmac.compare_digest(hmac.new(sk.encode(), s2s.encode(), hashlib.sha1).hexdigest(), auth["q-signature"])

    def handle_any(self, method):
        u = urllib.parse.urlsplit(self.path)
        params = dict(urllib.parse.parse_qsl(u.query, keep_blank_values=True))
        parts = u.path.lstrip("/").split("/", 1)
        bucket, key = parts[0], urllib.parse.unquote(parts[1]) if len(parts) > 1 else ""
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)) if method in ("PUT", "POST") else b""
        self.server.log.append((method, bucket, key, body))
        if not self.signed(method, u.path, params):
            return self.answer(403, b"<Error><Code>SignatureDoesNotMatch</Code></Error>")
        if method == "PUT" and not key and not {"lifecycle", "versioning"} & set(params):
            self.server.buckets.add(bucket)
            return self.answer(200)
        if bucket not in self.server.buckets:
            return self.answer(404, b"<Error><Code>NoSuchBucket</Code></Error>")
        if not key:
            if method == "HEAD":
                return self.answer(200)
            if method == "DELETE" and not params:
                if any(b == bucket for b, _ in self.server.objects) or any(b == bucket for b, _ in self.server.history):
                    return self.answer(409, b"<Error><Code>BucketNotEmpty</Code></Error>")
                self.server.buckets.discard(bucket)
                return self.answer(204)
            if "versioning" in params:
                if method == "PUT":
                    status = re.search(rb"<Status>(\w+)</Status>", body).group(1).decode()
                    if bucket not in self.server.versioning:
                        for (b, k), v in list(self.server.objects.items()):
                            if b == bucket:
                                self.server.history[(b, k)] = [("null", v)]
                    self.server.versioning[bucket] = status
                    return self.answer(200)
                status = self.server.versioning.get(bucket)
                return self.answer(200, (f"<VersioningConfiguration><Status>{status}</Status></VersioningConfiguration>"
                                         if status else "<VersioningConfiguration/>").encode())
            if "versions" in params:
                items = self.server.versions(bucket, params.get("prefix", ""))
                if params.get("key-marker"):
                    at = [(k, vid) for k, vid, _, _ in items].index((params["key-marker"], params["version-id-marker"]))
                    items = items[at + 1:]
                page, more = items[:int(params.get("max-keys", 1000))], len(items) > int(params.get("max-keys", 1000))
                xml = "".join(
                    f"<DeleteMarker><Key>{k}</Key><VersionId>{vid}</VersionId><IsLatest>{str(latest).lower()}</IsLatest>"
                    "</DeleteMarker>" if body is None else
                    f"<Version><Key>{k}</Key><VersionId>{vid}</VersionId><IsLatest>{str(latest).lower()}</IsLatest>"
                    f"<Size>{len(body)}</Size></Version>" for k, vid, body, latest in page)
                if more:
                    xml += f"<NextKeyMarker>{page[-1][0]}</NextKeyMarker><NextVersionIdMarker>{page[-1][1]}</NextVersionIdMarker>"
                return self.answer(200, f"<ListVersionsResult><IsTruncated>{str(more).lower()}</IsTruncated>{xml}"
                                        "</ListVersionsResult>".encode())
            if "lifecycle" in params:
                if method == "PUT":
                    self.server.lifecycles[bucket] = body
                    return self.answer(200)
                if bucket in self.server.lifecycles:
                    return self.answer(200, self.server.lifecycles[bucket])
                return self.answer(404, b"<Error><Code>NoSuchLifecycleConfiguration</Code></Error>")
            if "uploads" in params:
                ups = "".join(f"<Upload><Key>{k}</Key><UploadId>{i}</UploadId></Upload>"
                              for (b, k), i in self.server.uploads.items() if b == bucket)
                return self.answer(200, f"<ListMultipartUploadsResult>{ups}</ListMultipartUploadsResult>".encode())
            items = sorted((k, v) for (b, k), v in self.server.objects.items()
                           if b == bucket and k.startswith(params.get("prefix", "")))
            xml = "".join(f"<Contents><Key>{k}</Key><Size>{len(v)}</Size><ETag>\"{hashlib.md5(v).hexdigest()}\"</ETag>"
                          "</Contents>" for k, v in items)
            return self.answer(200, f"<ListBucketResult><IsTruncated>false</IsTruncated>{xml}</ListBucketResult>".encode())
        versioned = self.server.versioning.get(bucket) == "Enabled"
        if method == "PUT":
            if versioned:
                self.server.keep(bucket, key, body)
            else:
                self.server.objects[(bucket, key)] = body
            return self.answer(200)
        if method == "DELETE":
            if "uploadId" in params:
                self.server.uploads.pop((bucket, key), None)
            elif "versionId" in params and (bucket, key) in self.server.history:
                self.server.history[(bucket, key)] = [v for v in self.server.history[(bucket, key)]
                                                      if v[0] != params["versionId"]]
                self.server.current(bucket, key)
            elif versioned:
                self.server.keep(bucket, key, None)
            else:
                self.server.objects.pop((bucket, key), None)
            return self.answer(204)
        if (bucket, key) not in self.server.objects:
            return self.answer(404, b"<Error><Code>NoSuchKey</Code></Error>")
        return self.answer(200, self.server.objects[(bucket, key)] if method == "GET" else b"")

    def answer(self, code, body=b""):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        self.handle_any("GET")

    def do_PUT(self):
        self.handle_any("PUT")

    def do_DELETE(self):
        self.handle_any("DELETE")

    def do_HEAD(self):
        self.handle_any("HEAD")


# ---- a host for kario_tcloud.tenant's tenant.sh ----

HOST_TOOLS = {
    # enable links a unit into multi-user.target.wants; disable, as systemd's, fails whole when one unit has no file
    "systemctl": r'''u=$TENANT_ROOT/etc/systemd/system
case $1 in
is-active) [ "${2:-}" = -q ] && { [ "${FAKE_CADDY:-active}" = active ]; exit; }; echo "${FAKE_CADDY:-active}" ;;
show) echo 0 ;;
reload) [ "${FAKE_RELOAD:-0}" = 0 ] ;;
enable) mkdir -p "$u/multi-user.target.wants"; for x in "${@:2}"; do case $x in -*) ;; *) [[ $x == *.* ]] || x=$x.service
  ln -sf "/etc/systemd/system/$x" "$u/multi-user.target.wants/$x" ;; esac; done ;;
disable) for x in "${@:2}"; do case $x in -*) ;; *) [ -f "$u/$x" ] || { echo "Unit file $x does not exist." >&2; exit 1; } ;; esac; done
  for x in "${@:2}"; do rm -f "$u"/*.wants/"$x"; done ;;
esac''',
    "caddy": r'''case $1 in
validate) [ -f "$FAKE_STATE/caddy-refuses" ] && { echo "Error: adapting config: bad site" >&2; exit 1; }
  for f in "$TENANT_ROOT"/etc/caddy/sites/*; do [ -f "$f" ] && echo "site $(basename "$f")" >> "$FAKE_LOG"; done; exit 0 ;;
version) echo v2.6.2 ;;
esac''',
    "kubectl": r'''a="$*"
case $a in
"version --client") echo "Client Version: v1.37.2" ;;
"get nodes" | "get nodes --no-headers") for i in $(seq "${FAKE_NODES:-1}"); do echo "node$i Ready"; done ;;
"get nodes -o jsonpath="*) echo -n 10.42.0.0/24 ;;
"get ingressclass traefik -o name") echo ingressclass.networking.k8s.io/traefik ;;
"get namespace "*" -o jsonpath="*) [ -f "$FAKE_STATE/ns" ] || { echo "NotFound" >&2; exit 1; }; cat "$FAKE_STATE/ns" ;;
"get ingress -A -o jsonpath="*) printf '%b' "${FAKE_INGRESSES:-}" ;;
"get ingressroute.traefik.io -A -o jsonpath="*) ;;
"get clusterissuer -o jsonpath="*) echo -n "${FAKE_ISSUERS:-}" ;;
"get clusterissuer "*) echo -n True ;;
"apply --server-side --field-manager="*" -f -") n=$(ls "$FAKE_STATE" | grep -c '^applied' || true)
  cat > "$FAKE_STATE/applied.$n"
  if grep -q '^kind: Namespace' "$FAKE_STATE/applied.$n"; then
    sed -n 's/^ *app.kubernetes.io\/managed-by: //p' "$FAKE_STATE/applied.$n" | head -n 1 | tr -d '\n' > "$FAKE_STATE/ns"
  fi
  echo "applied $n" ;;
"-n "*" create secret tls "*) echo "kind: Secret"; echo "metadata: {name: ${a#* tls }}" ;;
"label --local -f - "*) cat; echo "label: $*" ;;
"delete namespace "*) rm -f "$FAKE_STATE/ns" ;;
"get namespace -l "*) sel=${a#get namespace -l app.kubernetes.io/managed-by=}; sel=${sel%%,*}
  [ -f "$FAKE_STATE/ns" ] && [ "$(cat "$FAKE_STATE/ns")" = "$sel" ] && echo namespace/tenant ;;
*) echo "kubectl stand-in: $a" >&2; exit 1 ;;
esac''',
    "apt-get": r'''case " $* " in
*" install -s "*) if [ -n "${FAKE_APT_SIM:-}" ]; then printf '%b\n' "$FAKE_APT_SIM"; else
  for p in "$@"; do case $p in -*|install) ;; *) echo "Inst $p (1.0-1 Ubuntu:24.04/noble [amd64])"; echo "Conf $p (1.0-1)" ;; esac; done; fi ;;
*" install "*) for p in "$@"; do case $p in -*|install|*=*) ;; *) echo "$p" >> "$FAKE_STATE/installed" ;; esac; done ;;
*" purge -s "*) for p in "$@"; do case $p in -*|purge|*=*) ;; *) echo "Purg $p [1]" ;; esac; done
  [ -z "${FAKE_PURGE_EXTRA:-}" ] || echo "Purg $FAKE_PURGE_EXTRA [1]" ;;
*" purge "*) [ -z "${FAKE_PURGE_FAILS:-}" ] || { echo "E: Could not get lock /var/lib/dpkg/lock-frontend" >&2; exit 100; }
  for p in "$@"; do case $p in -*|purge|*=*) ;; *) sed -i "/^$p\$/d" "$FAKE_STATE/installed" ;; esac; done ;;
esac''',
    "dpkg": 'grep -qx "${!#}" "$FAKE_STATE/installed" 2>/dev/null',
    "dpkg-query": r'''case $* in
*Status-Abbrev*) while read -r p; do echo "ii  $p"; done < "$FAKE_STATE/installed" ;;
*) echo -n 1.0-1 ;;
esac''',
    "ss": r'''port=${2##*:}; v=FAKE_LISTEN_$port; [ -z "${!v:-}" ] || echo "LISTEN 0 511 *:$port *:* users:((\"${!v}\",pid=4242,fd=3))"''',
    "ps": 'echo "${FAKE_PORT_UNIT:-}"',
    "ip": r'''case $* in
"-4 -o addr show") echo "2: eth0    inet 172.19.0.12/20 brd 172.19.15.255 scope global eth0"
  [ "${FAKE_CNI:-up}" = down ] || echo "4: cni0    inet 10.42.0.1/24 brd 10.42.0.255 scope global cni0" ;;
"-4 route get 1.1.1.1") echo "1.1.1.1 via 172.19.0.1 dev eth0 src 172.19.0.12 uid 0" ;;
esac''',
    "curl": r'''out=""; while [ $# -gt 0 ]; do [ "$1" != -o ] || { out=$2; shift; }; shift; done
[ -z "${FAKE_CURL_FAILS:-}" ] || exit 7
if [ -n "$out" ]; then echo '{"ok":true}' > "$out"; else echo '{"ok":true}'; fi''',
    "journalctl": "true",
}


class FakeHost:
    """A host here for tenant.sh: a directory standing in for / (TENANT_ROOT), this user as the tenant's
    (TENANT_OWNER), stand-ins for what would change this machine or needs a host (HOST_TOOLS) that log what they are
    asked (FAKE_LOG) and answer from a state directory (FAKE_STATE) and FAKE_* settings. run is
    kario_tcloud.remote.Remote.run's: the script run by bash here, as the host would run it."""

    def __init__(self, tmp):
        tmp = Path(tmp)
        self.root, self.bin, self.state, self.log = tmp / "root", tmp / "host-bin", tmp / "host-state", tmp / "host.log"
        for d in (self.root / "etc", self.root / "proc", self.bin, self.state):
            d.mkdir(parents=True, exist_ok=True)
        (self.root / "etc/os-release").write_text('ID=ubuntu\nVERSION_ID="24.04"\n')
        (self.root / "proc/meminfo").write_text("MemTotal:  3809584 kB\nMemAvailable:  2317672 kB\n")
        (self.state / "installed").write_text("python3\ncurl\n")
        for name, body in HOST_TOOLS.items():
            p = self.bin / name
            p.write_text(f'#!/bin/bash\necho "{name} $*" >> "$FAKE_LOG"\n{body}\n')
            p.chmod(0o755)
        self.me = subprocess.run(["id", "-un"], capture_output=True, text=True, check=True).stdout.strip()
        self.over = {}
        self.xfer_bucket = ""

    def env(self, **over):
        e = {k: v for k, v in os.environ.items() if not k.startswith(("FAKE_", "TENANT_", "T_"))}
        e.update(PATH=f"{self.bin}:{os.environ['PATH']}", TENANT_ROOT=str(self.root), TENANT_OWNER=self.me,
                 FAKE_LOG=str(self.log), FAKE_STATE=str(self.state), **self.over, **over)
        return e

    def run(self, script, args=(), stdin=None, timeout=None, out=None, err=None):
        data = stdin if isinstance(stdin, bytes) or stdin is None else stdin.read()
        p = subprocess.run(["bash", "-c", script, "bash", *args], input=data or b"", capture_output=True,
                           env=self.env(), timeout=timeout or 120)
        (out if out is not None else sys.stdout.buffer).write(p.stdout)
        (err if err is not None else sys.stderr).write(p.stderr.decode(errors="replace"))
        return p.returncode

    def calls(self, name):
        return [x for x in self.log.read_text().splitlines() if x.startswith(name + " ")] if self.log.exists() else []

    def read(self, path):
        return (self.root / path.lstrip("/")).read_text()

    def exists(self, path):
        return (self.root / path.lstrip("/")).exists()

    def record(self, path):
        f = self.root / path.lstrip("/")
        return dict(line.split("=", 1) for line in f.read_text().splitlines()) if f.exists() else {}
