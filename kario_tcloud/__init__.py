"""Tencent Cloud operations for a project's deployment tools, through Tencent's own CLI (tccli) and COS's XML API
(README.md). Every module takes the command runner it calls tccli with, so that a project's tests give it a fake
cloud."""

__version__ = "0.1.0"


class Fail(Exception):
    """The cloud, or one of kario-tcloud's guards, refused: the text says what and why."""


from .cli import run_cli, run_plain, tccli  # noqa: E402

__all__ = ["Fail", "run_cli", "run_plain", "tccli", "__version__"]
