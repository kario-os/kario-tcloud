"""CAM (2019-01-16) through tccli, as far as a user that calls a few APIs needs it: the user (no console login), a
custom policy attached to it, its keys (two at most), and the account's ids. A policy document goes through a private
file (tccli's --cli-input-json), so it stays JSON text."""

import json

from . import Fail
from .cli import tccli


class CAM:
    def __init__(self, run, local):
        self.run, self.local = run, local

    def call(self, action, by_file=False, **params):
        return tccli(self.run, self.local, "cam", action, params, by_file=by_file)

    def account(self):
        """(the owner's UIN, the APPID): bucket names end with the APPID."""
        r = self.call("GetUserAppId")
        return str(r["OwnerUin"]), str(r["AppId"])

    def user(self, name):
        try:
            return self.call("GetUser", Name=name)
        except Fail as e:
            if "UserNotExist" in str(e):
                return None
            raise

    def add_user(self, name, remark):
        return self.call("AddUser", Name=name, Remark=remark, ConsoleLogin=0, UseApi=0)

    def policy(self, name):
        """The id of the custom policy named name, or None."""
        r = self.call("ListPolicies", Scope="Local", Keyword=name, Rp=200, Page=1)
        return next((int(p["PolicyId"]) for p in r.get("List") or [] if p["PolicyName"] == name), None)

    def policy_document(self, pid):
        return self.call("GetPolicy", PolicyId=pid).get("PolicyDocument") or "{}"

    def create_policy(self, name, document, description):
        return int(self.call("CreatePolicy", by_file=True, PolicyName=name, PolicyDocument=document,
                             Description=description)["PolicyId"])

    def update_policy(self, pid, document):
        self.call("UpdatePolicy", by_file=True, PolicyId=pid, PolicyDocument=document)

    def attached(self, uin):
        """The user's policies: {id: name}."""
        r = self.call("ListAttachedUserPolicies", TargetUin=uin, Rp=200, Page=1)
        return {int(p["PolicyId"]): p.get("PolicyName", "") for p in r.get("List") or []}

    def attach(self, pid, uin):
        self.call("AttachUserPolicy", PolicyId=pid, AttachUin=uin)

    def keys(self, uin):
        """The user's keys: AccessKeyId, Status (Active, Inactive), CreateTime."""
        return self.call("ListAccessKeys", TargetUin=uin).get("AccessKeys") or []

    def create_key(self, uin, description):
        """A new key: AccessKeyId and SecretAccessKey, which tccli prints once, on its standard output."""
        return self.call("CreateAccessKey", TargetUin=uin, Description=description)["AccessKey"]


def statements(document):
    """A policy's statements in a form two policies compare in (order, case of actions, a single value or a list)."""
    def items(v):
        return sorted(v if isinstance(v, list) else [v] if v else [])
    d = json.loads(document) if isinstance(document, str) else document
    return sorted((s.get("effect", "").lower(), [a.lower() for a in items(s.get("action"))], items(s.get("resource")),
                   json.dumps(s.get("condition"), sort_keys=True)) for s in d.get("statement") or [])
