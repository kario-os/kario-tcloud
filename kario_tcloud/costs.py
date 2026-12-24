"""What things cost a month: the cloud's price inquiries where it has some (InquiryPriceRunInstances,
InquiryPriceCreateDisks, the domains' DescribeDomainPriceList), else a project's price list; the buckets' storage by
class from coscli (ls, du). Questions only: nothing here buys or changes anything. call: a function (service, action,
**params) that asks tccli in the region, e.g. kario_tcloud.cvm.CVM.call."""

import re
from dataclasses import dataclass, field

from . import Fail

HOURS = 730  # a month


def money(x):
    return f"{x:>11.2f}" if x is not None else f"{'?':>11}"


def table_rows(text):
    """The cells of each row of a coscli table, its rules left out."""
    for line in text.splitlines():
        line = line.strip()
        if line and not set(line) <= set("+-=| "):
            yield [c.strip() for c in line.strip("|").split("|")]


def parse_size(s):
    """coscli's sizes ("1.14 MB") in bytes, its units taken as powers of 1024."""
    m = re.fullmatch(r"([\d.]+)\s*([KMGTP]?)i?B", s.strip(), re.I)
    return round(float(m[1]) * 1024 ** "BKMGTP".index(m[2].upper() or "B")) if m else None


@dataclass
class Bucket:
    name: str
    region: str
    classes: dict = field(default_factory=dict)  # storage class: (objects, bytes)

    def size_gb(self):
        return sum(b for _, b in self.classes.values()) / 2 ** 30

    def text(self):
        return ", ".join(f"{c} {n} objects {b / 2 ** 30:.2f} GB" for c, (n, b) in sorted(self.classes.items())) or "empty"


def cos_buckets(cos):
    """Every bucket of the account (coscli ls) with its storage classes' objects and bytes (coscli du); cos: a
    function that runs a coscli command and returns its text (kario_tcloud.cli.run_plain)."""
    out = []
    for cells in table_rows(cos(["coscli", "ls"])):
        if len(cells) < 2 or not re.fullmatch(r"[a-z0-9-]+-\d+", cells[0]) or not re.fullmatch(r"[a-z]+-[a-z]+(-\d+)?", cells[1]):
            continue
        b = Bucket(cells[0], cells[1])
        for c in table_rows(cos(["coscli", "du", f"cos://{b.name}", "-e", f"cos.{b.region}.myqcloud.com"])):
            if len(c) == 3 and re.fullmatch(r"[A-Z_]+", c[0]) and c[1].isdigit() and parse_size(c[2]) is not None:
                b.classes[c[0]] = (int(c[1]), parse_size(c[2]))
        out.append(b)
    return out


def disk_month(call, typ, size, hours=HOURS, gib_hour=None):
    """(CNY a month, from the list) of a pay-as-you-go disk: InquiryPriceCreateDisks, else gib_hour[typ] (CNY a GiB an
    hour, a project's list) and True."""
    try:
        p = call("cbs", "InquiryPriceCreateDisks", DiskType=typ, DiskSize=int(size),
                 DiskChargeType="POSTPAID_BY_HOUR", DiskCount=1).get("DiskPrice") or {}
        hourly = p.get("UnitPriceDiscount", p.get("UnitPrice"))
        if hourly is not None:
            return float(hourly) * hours, False
    except Fail:
        pass
    rate = (gib_hour or {}).get(typ)
    if rate is None:
        raise Fail(f"no price for a {typ} disk: the cloud quotes none and the price list has none")
    return float(rate) * int(size) * hours, True


def instance_hour(call, i, spot_max_price=None):
    """CNY an hour of an instance like i (DescribeInstances' item), with its system disk (InquiryPriceRunInstances);
    None when not quoted. A spot one at most spot_max_price."""
    try:
        spec = {"Placement": {"Zone": i["Placement"]["Zone"]}, "ImageId": i["ImageId"],
                "InstanceType": i["InstanceType"], "InstanceChargeType": i.get("InstanceChargeType") or "POSTPAID_BY_HOUR",
                "SystemDisk": {k: i["SystemDisk"][k] for k in ("DiskType", "DiskSize")}}
        if spec["InstanceChargeType"] == "SPOTPAID":
            spec["InstanceMarketOptions"] = {"MarketType": "spot", "SpotOptions": {
                "MaxPrice": str(spot_max_price), "SpotInstanceType": "one-time"}}
        p = call("cvm", "InquiryPriceRunInstances", **spec)["Price"]["InstancePrice"]
        hourly = p.get("UnitPriceDiscount", p.get("UnitPrice"))
        return float(hourly) if hourly is not None else None
    except (Fail, KeyError, TypeError):
        return None


RENEWS = {0: "renewed by hand", 1: "renews itself", 2: "left to expire"}


def domain_renewal(run, domain):
    """(the domain as the account lists it, or None; CNY a year to renew it, or None)."""
    r = run(["tccli", "domain", "DescribeDomainNameList", "--Offset", "0", "--Limit", "100"])
    dom = next((x for x in r.get("DomainSet") or [] if x.get("DomainName") == domain), None)
    if not dom:
        return None, None
    tld = dom.get("Tld") or "." + domain.split(".", 1)[1]
    p = run(["tccli", "domain", "DescribeDomainPriceList", "--TldList", f'["{tld}"]', "--Year", "[1]",
             "--Operation", '["renew"]'])
    hit = [x for x in p.get("PriceList") or [] if x.get("Operation") == "renew"]
    return dom, (float(hit[0].get("RealPrice", hit[0].get("Price"))) if hit else None)
