"""Strict TOML schema. No shell, token values or arbitrary Git options in config."""
from dataclasses import dataclass
import os
import re
import tomllib
from urllib.parse import urlsplit


class Problem(Exception):
    """A diagnostic safe for publication; never populate from raw tool output."""


@dataclass(frozen=True)
class Endpoint:
    url: str
    token_env: str = ""
    user: str = ""


@dataclass(frozen=True)
class Mirror:
    name: str
    source: Endpoint
    target: Endpoint
    enabled: bool = True
    branches: bool = True
    tags: bool = True
    retries: int = 2
    timeout: int = 180


NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")
KEYS = {"name", "source", "target", "enabled", "branches", "tags", "retries", "timeout",
        "source_token_env", "source_user", "target_token_env", "target_user"}


def check_url(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"https://[A-Za-z0-9][A-Za-z0-9.-]*(?::[0-9]{1,5})?/[A-Za-z0-9._~-]+(?:/[A-Za-z0-9._~-]+)+", value
    ):
        raise Problem("expected clean HTTPS repository URL (no credentials or query)")
    try:
        url = urlsplit(value)
        if url.port == 0 or any(p in (".", "..") for p in url.path.split("/")):
            raise ValueError
    except ValueError:
        raise Problem("invalid repository URL") from None
    return url.hostname, url.port or 443, url.path.removesuffix(".git").lower()


def endpoint(row, side):
    url = row.get(side)
    host, port, _ = check_url(url)
    token = row.get(side + "_token_env", "CI_JOB_TOKEN" if side == "target" else "")
    user = row.get(side + "_user", "gitlab-ci-token" if token == "CI_JOB_TOKEN" else "oauth2")
    if not isinstance(user, str) or not re.fullmatch(r"[A-Za-z0-9._+-]{1,100}", user):
        raise Problem("invalid username")
    if token == "CI_JOB_TOKEN":
        # Never let a config change forward the built-in job token to a third party.
        server = os.environ.get("CI_SERVER_URL", "").rstrip("/")
        if not server or (host, port) != check_url(server + "/check/origin")[:2]:
            raise Problem("CI_JOB_TOKEN requires a matching HTTPS CI_SERVER_URL")
    elif token == "" and side == "source":
        pass
    elif not isinstance(token, str) or not re.fullmatch(r"GM_[A-Z0-9_]+", token):
        raise Problem("use a GM_* variable name for custom credentials")
    return Endpoint(url, token, user)


def parse(row):
    if set(row) - KEYS:
        raise Problem("unknown mirror setting")
    for key in ("enabled", "branches", "tags"):
        if type(row.get(key, True)) is not bool:
            raise Problem("expected boolean option")
    if not row.get("branches", True) and not row.get("tags", True):
        raise Problem("enable branches or tags")
    for key, low, high in (("retries", 0, 4), ("timeout", 5, 1800)):
        if key in row and (type(row[key]) is not int or not low <= row[key] <= high):
            raise Problem("invalid " + key)
    source, target = endpoint(row, "source"), endpoint(row, "target")
    if check_url(source.url) == check_url(target.url):
        raise Problem("source and target must differ")
    if source.token_env and source.token_env == target.token_env != "CI_JOB_TOKEN":
        raise Problem("use separate source and target credentials")
    return Mirror(row["name"], source, target, **{
        k: row[k] for k in ("enabled", "branches", "tags", "retries", "timeout") if k in row
    })


def load(path):
    try:
        with open(path, "rb") as stream:
            data = tomllib.load(stream)
    except (OSError, ValueError):
        raise Problem("cannot read or parse TOML") from None
    if set(data) != {"mirror"} or not isinstance(data["mirror"], list) or not data["mirror"]:
        raise Problem("expected one or more [[mirror]] tables")
    tasks, targets = {}, set()
    for row in data["mirror"]:
        if not isinstance(row, dict) or not isinstance(row.get("name"), str) or not NAME.fullmatch(row["name"]):
            raise Problem("invalid or missing mirror name")
        name = row["name"]
        if name in tasks:
            raise Problem("duplicate mirror name")
        try:
            item = parse(row)
        except Problem as exc:
            tasks[name] = exc  # an invalid sibling must not starve other mirrors
            continue
        key = check_url(item.target.url)
        if key in targets:
            raise Problem("duplicate target repository")
        targets.add(key)
        tasks[name] = item
    return tasks
