"""The zero check: asked of the cloud, whatever of an environment is still billed after it was taken down. Its
instances by the tag and by the ids its records name (the state, the log of what was destroyed), their disks and the
disks' snapshots, elastic IPs bound to them, at their addresses or idle, load balancers and private images by name,
DNS records at their addresses, and the objects (every version and delete marker of a versioned bucket) and unfinished
uploads in its buckets. Only Describe calls. across asks it of every environment of a project, each in its own
region, and finds the project's instances in every region that no environment accounts for."""

import time

from . import Fail
from .cvm import GONE


def leftovers(cvm, env, ids, ips, disks, dns=None, domain=None, buckets=(), count=None, images="", balancers=""):
    """(left, lines): left [(kind, text)] of what still bills, lines what was asked and found. cvm: a
    kario_tcloud.cvm.CVM (its tag); ids, ips, disks: the recorded instances, their addresses and disks; dns, domain: a DNSPod and its
    zone; buckets: full names, count(name) (objects, bytes, uploads: kario_tcloud.cos.COS.count) or None; images, balancers: name prefixes."""
    left, lines = [], []
    disks = set(disks)
    vms = {v.id: v for v in cvm.find(env)}
    for i in sorted(set(ids) - set(vms)):
        v = cvm.get(i)
        if v:
            vms[v.id] = v
    for v in vms.values():
        disks |= set(v.disks)
        if v.state != "launch_failed":
            left.append(("VM", f"{v.id} {v.state}"))
    lines.append(f"VMs tagged {cvm.tag}={env} or recorded ({', '.join(sorted(ids)) or 'none recorded'}): "
                 + (", ".join(f"{v.id} {v.state}" for v in vms.values()) or "none"))
    ds = []
    if ids:
        ds += cvm.call("cbs", "DescribeDisks", Filters=[{"Name": "instance-id", "Values": sorted(ids)}]).get("DiskSet") or []
    if disks:
        ds += cvm.call("cbs", "DescribeDisks", Filters=[{"Name": "disk-id", "Values": sorted(disks)}]).get("DiskSet") or []
    ds = list({d["DiskId"]: d for d in ds}.values())
    left += [("disk", f"{d['DiskId']} {d.get('DiskState')}") for d in ds]
    lines.append(f"disks of them ({', '.join(sorted(disks)) or 'none recorded'}): "
                 + (", ".join(f"{d['DiskId']} {d.get('DiskState')}" for d in ds) or "none"))
    snaps = (cvm.call("cbs", "DescribeSnapshots", Filters=[{"Name": "disk-id", "Values": sorted(disks)}])
             .get("SnapshotSet") or []) if disks else []
    left += [("snapshot", s["SnapshotId"]) for s in snaps]
    lines.append("snapshots of those disks: " + (", ".join(s["SnapshotId"] for s in snaps) or "none"))
    eips = cvm.call("vpc", "DescribeAddresses", Limit=100).get("AddressSet") or []
    mine = [a for a in eips if a.get("InstanceId") in ids or a.get("AddressIp") in ips
            or a.get("AddressStatus") == "UNBIND"]
    left += [("elastic IP", f"{a['AddressId']} {a.get('AddressIp')} {a.get('AddressStatus')}") for a in mine]
    lines.append("elastic IPs bound to them, at their addresses or idle: "
                 + (", ".join(f"{a['AddressId']} {a.get('AddressStatus')}" for a in mine) or "none")
                 + f" ({len(eips)} in the region)")
    clbs = cvm.call("clb", "DescribeLoadBalancers", Limit=100).get("LoadBalancerSet") or []
    ours = [b for b in clbs if (balancers and (b.get("LoadBalancerName") or "").startswith(balancers))
            or any(t.get("TagKey") == cvm.tag for t in b.get("Tags") or [])]
    left += [("load balancer", b["LoadBalancerId"]) for b in ours]
    lines.append(f"load balancers {f'named {balancers}* or ' if balancers else ''}tagged: "
                 + (", ".join(b["LoadBalancerId"] for b in ours) or "none") + f" ({len(clbs)} in the region)")
    if images:
        imgs = cvm.call("cvm", "DescribeImages", Filters=[{"Name": "image-type", "Values": ["PRIVATE_IMAGE"]}],
                        Limit=100).get("ImageSet") or []
        ours = [m for m in imgs if (m.get("ImageName") or "").startswith(images)]
        left += [("image", m["ImageId"]) for m in ours]
        lines.append(f"private images named {images}*: " + (", ".join(m["ImageId"] for m in ours) or "none"))
    if dns is not None and domain:
        try:
            recs = [r for r in dns.records(domain) if r.type == "A" and r.value in ips]
            left += [("DNS record", f"{r.name}.{domain} A {r.value}") for r in recs]
            lines.append(f"DNS records of {domain} at {', '.join(sorted(ips)) or 'their addresses'}: "
                         + (", ".join(f"{r.name} A {r.value}" for r in recs) or "none"))
        except Fail as e:
            lines.append(f"DNS: not asked ({e})")
    else:
        lines.append("DNS: not asked (no domain)")
    for b in buckets:
        n = count(b)
        if n is None:
            lines.append(f"cos://{b}: no such bucket")
            continue
        if n[0] or n[2]:
            left.append(("bucket", f"cos://{b} {n[1]} bytes in {n[0]} objects, {n[2]} unfinished uploads"))
        lines.append(f"cos://{b}: {n[0]} objects, {n[1]} bytes, {n[2]} unfinished uploads")
    return left, lines


def check(cvm, env, ids, ips, disks, sleep, wait=300, **kw):
    """leftovers, asked again every 15 s for up to wait seconds while an instance or a disk is still going away."""
    for _ in range(max(1, wait // 15)):
        left, lines = leftovers(cvm, env, ids, ips, disks, **kw)
        if not any(k in ("VM", "disk") for k, _ in left):
            break
        sleep(15)
    return left, lines


def across(fleet, envs, keep=(), sleep=None, wait=300, everywhere=False):
    """The zero check of a project's environments, each in its own region, and of every region they name.
    fleet: a kario_tcloud.fleet.Fleet; envs: {name: check's arguments as keywords (ids, ips, disks, and any of dns,
    domain, buckets, count, images, balancers; cvm when not fleet.cvm(name))}; keep: the environments meant to run,
    whose servers are listed, not checked. Each environment of envs not in keep is checked as check() does; then
    the instances carrying the fleet's tag key in every region (fleet.regions(everywhere)) that are not kept and
    that no check found are what still bills too: a server made on another machine, or of an environment no longer
    in the settings. (left, lines): left [(env, kind, text)] of what still bills, lines [(env, line)] what was asked
    and found ("" for the regions' line)."""
    sleep = sleep or time.sleep
    regions = fleet.regions(everywhere)
    servers = fleet.servers(regions)
    left, lines, seen = [], [], set()
    for name in sorted(set(envs) | set(keep)):
        mine = [s for s in servers if s.env == name]
        if name in keep:
            seen |= {s.vm.id for s in mine}
            lines.append((name, "kept, meant to run: " + (", ".join(
                f"{s.vm.id} {s.vm.state} {s.vm.ip or '-'} in {s.region}" for s in mine) or "no server found")))
            continue
        kw = dict(envs[name])
        c = kw.pop("cvm", None) or fleet.cvm(name)
        ids, ips, disks = (set(kw.pop(k, ())) for k in ("ids", "ips", "disks"))
        found, asked = check(c, name, ids, ips, disks, sleep, wait, **kw)
        left += [(name, k, t) for k, t in found]
        lines += [(name, f"{c.c['region']}: {line}") for line in asked]
        seen |= ids | {s.vm.id for s in mine if s.region == c.c["region"]}
    strays = [s for s in servers if s.env not in keep and s.vm.id not in seen]
    left += [(s.env, "VM", f"{s.vm.id} {s.vm.state} in {s.region}, tagged {fleet.tag}={s.env}")
             for s in strays if s.vm.state not in GONE]
    lines.append(("", f"instances tagged {fleet.tag} in {', '.join(regions)}: " + (", ".join(
        f"{s.vm.id} {s.env} {s.vm.state} in {s.region}" for s in servers) or "none")))
    return left, lines
