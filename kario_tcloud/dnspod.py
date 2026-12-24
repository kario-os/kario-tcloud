"""DNSPod (Tencent Cloud's DNS) records through tccli, and the names and texts as DNSPod writes them."""

import re
from dataclasses import dataclass

from . import Fail
from .cli import tccli


@dataclass
class Record:
    id: int
    name: str
    type: str
    value: str


class DNSPod:
    # DNSPod's API names the default resolution line only by its Chinese name; it must be sent verbatim.
    LINE = "默认"

    def __init__(self, run):
        self.run = run

    def call(self, action, **params):
        return tccli(self.run, None, "dnspod", action, params)

    def records(self, domain):
        """The zone's records; none when it has none (DNSPod answers NoDataOfRecord then)."""
        try:
            r = self.call("DescribeRecordList", Domain=domain)
        except Fail as e:
            if "NoDataOfRecord" in str(e):
                return []
            raise
        return [Record(x["RecordId"], x["Name"], x["Type"], x["Value"]) for x in r.get("RecordList") or []]

    def set_a(self, domain, name, ip, ttl, rec=None):
        """name's A record at ip: rec changed, or a new one; its id."""
        return self.set_record(domain, name, "A", ip, ttl, rec)

    def set_record(self, domain, name, typ, value, ttl, rec=None, mx=None):
        args = {"Domain": domain, "SubDomain": name, "RecordType": typ, "RecordLine": self.LINE, "Value": value, "TTL": ttl}
        if mx is not None:
            args["MX"] = mx
        if rec:
            self.call("ModifyRecord", RecordId=rec.id, **args)
            return rec.id
        return self.call("CreateRecord", **args)["RecordId"]

    def delete(self, domain, rid):
        self.call("DeleteRecord", Domain=domain, RecordId=rid)

    def at(self, domain, ips, names=None):
        """The A records at one of ips (under one of names, when given)."""
        return [r for r in self.records(domain) if r.type == "A" and r.value in ips and (names is None or r.name in names)]


def relative(fqdn, zone):
    """The record name of fqdn in the zone, as DNSPod writes it."""
    fqdn, zone = fqdn.rstrip(".").lower(), zone.lower()
    if fqdn == zone:
        return "@"
    if fqdn.endswith("." + zone):
        return fqdn[: -len(zone) - 1]
    raise Fail(f"{fqdn} is not in the zone {zone}")


def txt(value):
    """A TXT record's text, whether it comes quoted or in quoted parts."""
    if value.startswith('"'):
        return "".join(part.replace('\\"', '"') for part in re.findall(r'"((?:[^"\\]|\\.)*)"', value))
    return value
