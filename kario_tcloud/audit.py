"""Logs of what was done to the cloud, one JSON object a line in a private file: when, and (by default) who
(user@host), with the fields the caller gives (e.g. env, action, id). An audit log of guarded operations and a log of
what was destroyed, which the zero check reads back, are both such logs."""

import getpass
import json
import os
import socket
from datetime import datetime, timedelta, timezone
from pathlib import Path


def utcnow():
    return datetime.now(timezone.utc)


def parse_time(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def who():
    return f"{getpass.getuser()}@{socket.gethostname()}"


class Log:
    def __init__(self, path, now=utcnow, by=True):
        self.path, self.now, self.by = Path(path), now, by

    def write(self, **fields):
        """A line: time, the fields, and by (who) unless the fields have one or the log takes none; the line."""
        line = {"time": self.now().isoformat(timespec="seconds"), **fields}
        if self.by:
            line.setdefault("by", who())
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as f:
            f.write(json.dumps(line) + "\n")
        self.path.chmod(0o600)
        return line

    def read(self, days=None, **match):
        """The lines whose fields equal match's, written in the last days (all when None); a line that does not
        parse is skipped."""
        out = []
        for text in self.path.read_text().splitlines() if self.path.exists() else []:
            try:
                d = json.loads(text)
                if any(d.get(k) != v for k, v in match.items()):
                    continue
                if days is not None and self.now() - parse_time(d["time"]) >= timedelta(days=days):
                    continue
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            out.append(d)
        return out
