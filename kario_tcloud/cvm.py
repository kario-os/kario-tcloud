"""CVM instances and their security group through tccli: made, stopped, started and destroyed when they are billed
by the hour (pay-as-you-go) or spot; a prepaid one only read (its expiry, renewal, refund and the account's balance):
create refuses to buy one, stop and destroy refuse to touch one. An instance made here carries a tag, KEY=<env>, by
which it is found again; destroy takes only an instance with its environment's tag (or one the caller owns, e.g.
adopted). Lighthouse instances are read only (found by the same tag). A CVM of an environment that is a tenant on
another project's host (tenant: what it is a tenant on, kario_tcloud.tenant) makes, stops, starts and destroys
nothing.

The settings (a project's TOML table): region, zone, instance_type, image, disk_type, disk_gb, bandwidth_mbps,
login_key (a key pair id, optional), spot_max_price (CNY an hour, for spot)."""

import time
import uuid
from dataclasses import dataclass, field

from . import Fail
from .cli import tccli

HOURLY, SPOT, PREPAID = "POSTPAID_BY_HOUR", "SPOTPAID", "PREPAID"
DESTROYABLE = (HOURLY, SPOT)
GONE = ("shutdown", "terminating", "launch_failed")


@dataclass
class VM:
    id: str
    name: str
    state: str
    ip: str
    tags: dict = field(default_factory=dict)
    created: str = ""
    charge: str = ""
    # The cloud's own termination protection (DisableApiTermination).
    protected: bool = False
    # A prepaid instance's (ExpiredTime, RenewFlag, IsolatedSource).
    expires: str = ""
    renew: str = ""
    isolated: str = ""
    # The last asynchronous operation and how it went (LatestOperation, LatestOperationState).
    op: str = ""
    op_state: str = ""
    disks: list = field(default_factory=list)
    zone: str = ""

    @property
    def region(self):
        """The zone's region: ap-guangzhou of ap-guangzhou-6."""
        return self.zone.rsplit("-", 1)[0] if self.zone else ""


@dataclass
class Quote:
    """A price: amount is what is paid at once (prepaid), hourly the instance's price an hour (hourly, spot),
    traffic the price of a GB out."""
    amount: float | None = None
    original: float | None = None
    hourly: float | None = None
    traffic: float | None = None


class CVM:
    def __init__(self, cfg, run, tag, description="", sleep=time.sleep, tenant=""):
        self.c, self.run, self.tag, self.description, self.sleep = cfg, run, tag, description, sleep
        self.tenant = tenant

    def refuse_tenant(self, what):
        """Fail when this CVM's environment is a tenant on another project's host."""
        if self.tenant:
            raise Fail(f"{self.tenant}, a host of another project's: kario-tcloud does not {what} an instance for it")

    def call(self, service, action, **params):
        return tccli(self.run, None, service, action, params, region=self.c["region"])

    def where(self):
        return f"Tencent Cloud {self.c['zone']}, {self.c['instance_type']}"

    @staticmethod
    def vm(i):
        """A VM from DescribeInstances' InstanceSet item."""
        return VM(id=i["InstanceId"], name=i.get("InstanceName", ""), state=i["InstanceState"].lower(),
                  ip=(i.get("PublicIpAddresses") or [""])[0],
                  tags={t["Key"]: t["Value"] for t in i.get("Tags") or []},
                  created=i.get("CreatedTime", ""), charge=i.get("InstanceChargeType", ""),
                  protected=bool(i.get("DisableApiTermination")),
                  expires=i.get("ExpiredTime") or "", renew=i.get("RenewFlag") or "",
                  isolated="" if i.get("IsolatedSource") in (None, "", "NOTISOLATED") else i["IsolatedSource"],
                  op=i.get("LatestOperation") or "", op_state=i.get("LatestOperationState") or "",
                  disks=[d["DiskId"] for d in [i.get("SystemDisk") or {}] + (i.get("DataDisks") or []) if d.get("DiskId")],
                  zone=(i.get("Placement") or {}).get("Zone", ""))

    def get(self, vid):
        s = self.call("cvm", "DescribeInstances", InstanceIds=[vid]).get("InstanceSet") or []
        return self.vm(s[0]) if s else None

    def find(self, env):
        """The instances tagged with env."""
        r = self.call("cvm", "DescribeInstances", Filters=[{"Name": f"tag:{self.tag}", "Values": [env]}])
        return [self.vm(i) for i in r.get("InstanceSet") or []]

    def find_all(self):
        """Every environment's instances (the tag's key)."""
        r = self.call("cvm", "DescribeInstances", Filters=[{"Name": "tag-key", "Values": [self.tag]}], Limit=100)
        return [self.vm(i) for i in r.get("InstanceSet") or []]

    def firewall_id(self, name):
        r = self.call("vpc", "DescribeSecurityGroups", Filters=[{"Name": "security-group-name", "Values": [name]}])
        s = r.get("SecurityGroupSet") or []
        return s[0]["SecurityGroupId"] if s else ""

    def firewall(self, name, tcp):
        """The security group name, made if missing, with the TCP ports tcp and ICMP open and all egress."""
        sg = self.firewall_id(name)
        if not sg:
            sg = self.call("vpc", "CreateSecurityGroup", GroupName=name,
                           GroupDescription=self.description or name)["SecurityGroup"]["SecurityGroupId"]
        have = self.call("vpc", "DescribeSecurityGroupPolicies", SecurityGroupId=sg)["SecurityGroupPolicySet"]

        def has(rules, proto, port=None):
            return any(r["Protocol"].upper() == proto and r.get("CidrBlock") == "0.0.0.0/0" and r["Action"] == "ACCEPT"
                       and (port is None or r.get("Port") == port) for r in rules)

        ingress = [{"Protocol": "TCP", "Port": str(p), "CidrBlock": "0.0.0.0/0", "Action": "ACCEPT"}
                   for p in tcp if not has(have["Ingress"], "TCP", str(p))]
        if not has(have["Ingress"], "ICMP"):
            ingress.append({"Protocol": "ICMP", "CidrBlock": "0.0.0.0/0", "Action": "ACCEPT"})
        if ingress:
            self.call("vpc", "CreateSecurityGroupPolicies", SecurityGroupId=sg, SecurityGroupPolicySet={"Ingress": ingress})
        if not has(have["Egress"], "ALL"):
            self.call("vpc", "CreateSecurityGroupPolicies", SecurityGroupId=sg,
                      SecurityGroupPolicySet={"Egress": [{"Protocol": "ALL", "CidrBlock": "0.0.0.0/0", "Action": "ACCEPT"}]})
        return sg

    def spec(self, name, env, sg, user_data, protected=False, spot=False):
        """RunInstances' parameters: billed by the hour, or spot (at most spot_max_price an hour, one-time: the
        cloud may reclaim it); the traffic billed by the GB either way. protected: the cloud's termination
        protection."""
        c = self.c
        p = {"Placement": {"Zone": c["zone"]}, "InstanceChargeType": HOURLY,
             "InstanceType": c["instance_type"], "ImageId": c["image"],
             "SystemDisk": {"DiskType": c["disk_type"], "DiskSize": c["disk_gb"]},
             "InternetAccessible": {"InternetChargeType": "TRAFFIC_POSTPAID_BY_HOUR",
                                    "InternetMaxBandwidthOut": c["bandwidth_mbps"], "PublicIpAssigned": True},
             "InstanceName": name, "UserData": user_data,
             "TagSpecification": [{"ResourceType": "instance", "Tags": [{"Key": self.tag, "Value": env}]}]}
        if spot:
            if not c.get("spot_max_price"):
                raise Fail("a spot instance needs spot_max_price (CNY an hour) in the settings")
            p["InstanceChargeType"] = SPOT
            p["InstanceMarketOptions"] = {"MarketType": "spot", "SpotOptions": {
                "MaxPrice": str(c["spot_max_price"]), "SpotInstanceType": "one-time"}}
        if sg:
            p["SecurityGroupIds"] = [sg]
        if c.get("login_key"):
            p["LoginSettings"] = {"KeyIds": [c["login_key"]]}
        if protected:
            p["DisableApiTermination"] = True
        return p

    @staticmethod
    def parse_quote(p, prepaid):
        i, b = p.get("InstancePrice") or {}, p.get("BandwidthPrice") or {}

        def first(d, *keys):
            return next((d[k] for k in keys if d.get(k) is not None), None)
        q = Quote(traffic=first(b, "UnitPriceDiscount", "UnitPrice"))
        if prepaid:
            if first(i, "DiscountPrice", "OriginalPrice") is not None:
                q.amount = round(first(i, "DiscountPrice", "OriginalPrice") + (first(b, "DiscountPrice", "OriginalPrice") or 0), 2)
                q.original = round((i.get("OriginalPrice") or 0) + (b.get("OriginalPrice") or 0), 2)
        else:
            q.hourly = first(i, "UnitPriceDiscount", "UnitPrice")
        return q

    def quote(self, spec):
        """The price of spec (InquiryPriceRunInstances: a question, nothing bought), of any billing."""
        keys = ("Placement", "ImageId", "InstanceChargeType", "InstanceChargePrepaid", "InstanceMarketOptions",
                "InstanceType", "SystemDisk", "InternetAccessible")
        p = self.call("cvm", "InquiryPriceRunInstances", **{k: spec[k] for k in keys if k in spec})["Price"]
        return self.parse_quote(p, spec["InstanceChargeType"] == PREPAID)

    def quote_renew(self, vid, months):
        """What renewing a prepaid instance for months would cost (a question, nothing paid)."""
        p = self.call("cvm", "InquiryPriceRenewInstances", InstanceIds=[vid], InstanceChargePrepaid={"Period": months})["Price"]
        return self.parse_quote(p, True)

    def refund(self, vid):
        """(CNY, the cloud's detail) of returning a prepaid instance now (a question, nothing returned)."""
        r = (self.call("cvm", "InquiryPriceTerminateInstances", InstanceIds=[vid]).get("InstanceRefundsSet") or [{}])[0]
        return r.get("Refunds"), r.get("PriceDetail") or ""

    def balance(self):
        """The account's available balance in CNY (the cloud answers in fen)."""
        return self.run(["tccli", "billing", "DescribeAccountBalance"])["RealBalance"] / 100

    def dry_run(self, spec):
        """The cloud checks spec (RunInstances DryRun); Fail when it would refuse."""
        try:
            self.call("cvm", "RunInstances", DryRun=True, **spec)
        except Fail as e:
            if "DryRunOperation" not in str(e):
                raise

    def create(self, spec):
        """An hourly or spot instance from spec; its id. A prepaid one is never bought here."""
        self.refuse_tenant("make")
        if spec.get("InstanceChargeType") not in DESTROYABLE:
            raise Fail(f"{spec.get('InstanceChargeType')}: kario-tcloud makes instances billed by the hour or spot only")
        return self.call("cvm", "RunInstances", ClientToken=str(uuid.uuid4()), **spec)["InstanceIdSet"][0]

    def _vm(self, vm):
        if isinstance(vm, VM):
            return vm
        v = self.get(vm)
        if v is None:
            raise Fail(f"no instance {vm} in {self.c['region']}")
        return v

    def stop(self, vm):
        """Stopped without charging (the disk stays billed, the address goes back to the pool); a prepaid instance
        is refused: it is paid until it expires, running or not."""
        self.refuse_tenant("stop")
        vm = self._vm(vm)
        if vm.charge == PREPAID:
            raise Fail(f"{vm.id} is prepaid: stopping it saves nothing; kario-tcloud does not stop it")
        self.call("cvm", "StopInstances", InstanceIds=[vm.id], StopType="SOFT_FIRST", StoppedMode="STOP_CHARGING")

    def start(self, vid):
        self.refuse_tenant("start")
        self.call("cvm", "StartInstances", InstanceIds=[vid])

    def destroy(self, vm, env, owned=False):
        """Destroys an hourly or spot instance carrying the tag of env (or owned by the caller: adopted). A prepaid
        one, an instance billed otherwise and another's are refused: a prepaid instance would only go to the
        recycle bin, and is returned in the console under the cloud's refund rules."""
        self.refuse_tenant("destroy")
        vm = self._vm(vm)
        if vm.charge not in DESTROYABLE:
            raise Fail(f"{vm.id} is billed {vm.charge or 'unknown'}, not by the hour or spot: kario-tcloud does not destroy it")
        if not owned and vm.tags.get(self.tag) != env:
            raise Fail(f"{vm.id} does not carry the tag {self.tag}={env}: left alone")
        self.call("cvm", "TerminateInstances", InstanceIds=[vm.id])

    def protect(self, vid, on):
        """The cloud's termination protection: while on, TerminateInstances fails
        (UnsupportedOperation.InstancesProtected), whoever calls it."""
        self.call("cvm", "ModifyInstancesAttribute", InstanceIds=[vid], DisableApiTermination=on)

    def set_bandwidth(self, vid, mbps):
        """The most Mbps out (traffic billed by the GB: a higher cap costs nothing more)."""
        self.call("cvm", "ResetInstancesInternetMaxBandwidth", InstanceIds=[vid],
                  InternetAccessible={"InternetMaxBandwidthOut": mbps})

    def wait_running(self, vid, timeout=600):
        """The instance running with a public address."""
        for _ in range(timeout // 5):
            vm = self.get(vid)
            if vm and vm.state == "launch_failed":
                raise Fail(f"{vid} failed to launch")
            if vm and vm.state == "running" and vm.ip:
                return vm
            self.sleep(5)
        raise Fail(f"{vid} not running with an address after {timeout} s")

    def wait_state(self, vid, state, timeout=300):
        for _ in range(timeout // 5):
            vm = self.get(vid)
            if vm and vm.state == state:
                return vm
            self.sleep(5)
        raise Fail(f"{vid} not {state} after {timeout} s")

    def wait_gone(self, vid, timeout=300):
        for _ in range(timeout // 5):
            vm = self.get(vid)
            if vm is None or vm.state in GONE:
                return
            self.sleep(5)
        raise Fail(f"{vid} still there after {timeout} s")


class Lighthouse:
    """Lighthouse instances (a bundle of CPU, memory, disk and traffic bought for months in the console), found by
    the same tag; read only."""

    def __init__(self, cfg, run, tag):
        self.c, self.run, self.tag = cfg, run, tag

    def call(self, action, **params):
        return tccli(self.run, None, "lighthouse", action, params, region=self.c["region"])

    def where(self):
        return f"Tencent Cloud Lighthouse {self.c['region']}"

    @staticmethod
    def vm(i):
        return VM(id=i["InstanceId"], name=i.get("InstanceName", ""), state=i["InstanceState"].lower(),
                  ip=(i.get("PublicAddresses") or [""])[0],
                  tags={t["Key"]: t["Value"] for t in i.get("Tags") or []},
                  created=i.get("CreatedTime", ""), charge=i.get("InstanceChargeType", PREPAID))

    def get(self, vid):
        s = self.call("DescribeInstances", InstanceIds=[vid]).get("InstanceSet") or []
        return self.vm(s[0]) if s else None

    def find(self, env):
        r = self.call("DescribeInstances", Filters=[{"Name": f"tag:{self.tag}", "Values": [env]}])
        return [self.vm(i) for i in r.get("InstanceSet") or []]
