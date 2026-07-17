#!/usr/bin/env python3
"""Cloud smoke checks for the Zhiku dashboard."""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sys
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Iterator
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
SECRETS_FILE = ROOT / "handover" / "01-SECRETS-AND-ACCOUNTS.md"


class SmokeRequestError(RuntimeError):
    """Raised for transport failures while running read-only smoke checks."""


def read_secret(label: str) -> str:
    text = SECRETS_FILE.read_text(encoding="utf-8")
    match = re.search(rf"{re.escape(label)}\s*\|\s*`([^`]+)`", text)
    if not match:
        raise SystemExit(f"Missing secret label: {label}")
    return match.group(1)


def http_request(
    url: str,
    timeout: int,
    method: str = "GET",
    json_payload: dict | None = None,
    query: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, bytes]:
    if query:
        url = f"{url}?{urlencode(query)}"
    request_headers = dict(headers or {})
    data = None
    if json_payload is not None:
        data = json.dumps(json_payload, ensure_ascii=False).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    request = Request(url, data=data, headers=request_headers, method=method)
    try:
        with urlopen(request, timeout=timeout) as response:
            return int(response.status), response.read()
    except HTTPError as exc:
        return int(exc.code), exc.read()
    except URLError as exc:
        raise SmokeRequestError(str(exc.reason)) from exc


@contextmanager
def ssh_http_tunnel(host: str, user: str, password: str, remote_port: int, timeout: int) -> Iterator[str]:
    """Expose the remote HTTP port on loopback so credentials cross the network only inside SSH."""
    try:
        import pexpect
    except ImportError as exc:
        raise SystemExit("pexpect is required. Install with: python3 -m pip install pexpect") from exc
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}", user):
        raise SystemExit("Invalid SSH user in local secrets file")
    if not re.fullmatch(r"[A-Za-z0-9.-]+", host):
        raise SystemExit("Invalid SSH host in local secrets file")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        local_port = int(probe.getsockname()[1])
    child = pexpect.spawn(
        "ssh",
        [
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=30",
            "-L", f"127.0.0.1:{local_port}:127.0.0.1:{remote_port}",
            f"{user}@{host}",
            "printf __ZHIKU_TUNNEL_READY__; sleep 300",
        ],
        cwd=str(ROOT),
        encoding="utf-8",
        timeout=min(max(timeout, 5), 30),
    )
    prompt_count = 0
    try:
        while True:
            idx = child.expect(
                [
                    r"(?i)[A-Za-z0-9_.-]+@[A-Za-z0-9_.:-]+(?:'s)? password:",
                    r"__ZHIKU_TUNNEL_READY__",
                    r"Permission denied",
                    pexpect.EOF,
                    pexpect.TIMEOUT,
                ]
            )
            if idx == 0:
                prompt_count += 1
                if prompt_count > 2:
                    raise SystemExit("Too many SSH password prompts while creating smoke tunnel")
                child.sendline(password)
            elif idx == 1:
                break
            elif idx == 2:
                raise SystemExit("Permission denied while creating SSH smoke tunnel")
            elif idx == 3:
                raise SystemExit("SSH smoke tunnel closed before it was ready")
            else:
                raise SystemExit("SSH smoke tunnel timed out")
        yield f"http://127.0.0.1:{local_port}"
    finally:
        child.close(force=True)


def run_checks(base: str, admin_password: str, args: argparse.Namespace) -> int:
    frontend_status, frontend_body = http_request(base, args.timeout)
    html = frontend_body.decode("utf-8", errors="replace")
    print(f"frontend: status={frontend_status} bytes={len(frontend_body)}")
    if frontend_status != 200:
        return 1

    keywords = args.keyword or ["appVersion"]
    missing = [kw for kw in keywords if kw not in html]
    if missing:
        print(f"ERROR: missing frontend keyword(s): {', '.join(missing)}", file=sys.stderr)
        return 1
    print(f"frontend keywords OK: {', '.join(keywords)}")

    if args.release_id:
        marker_status, marker_body = http_request(
            f"{base}/.zhiku-release-id",
            args.timeout,
            query={"expected": args.release_id},
        )
        actual_release_id = marker_body.decode("utf-8", errors="replace").strip()
        if marker_status != 200 or actual_release_id != args.release_id:
            print("ERROR: online release id does not match this deployment", file=sys.stderr)
            return 1
        print(f"release id OK: {args.release_id}")

    login_status, login_body = http_request(
        f"{base}/api/login",
        args.timeout,
        method="POST",
        json_payload={"username": "admin", "password": admin_password},
    )
    print(f"login: {login_status}")
    if login_status != 200:
        return 1
    try:
        token = json.loads(login_body.decode("utf-8")).get("token")
    except (UnicodeDecodeError, json.JSONDecodeError):
        token = None
    if not token:
        print("ERROR: login response did not include a token", file=sys.stderr)
        return 1

    if args.sn:
        auth_headers = {"Authorization": f"Bearer {token}"}
        if args.full_device:
            device_status, device_body = http_request(
                f"{base}/api/search/{args.sn}",
                max(args.timeout, 60),
                headers=auth_headers,
            )
            print(f"full device {args.sn}: {device_status}")
            if device_status != 200:
                print("ERROR: full device smoke request failed", file=sys.stderr)
                return 1
            payload = json.loads(device_body.decode("utf-8"))
            print(
                "full device summary:",
                f"logs={payload.get('stats', {}).get('total_logs')}",
                f"recipes={payload.get('stats', {}).get('recipe_count')}",
                f"log_files={len(payload.get('device_logs') or [])}",
            )
            return 0
        lookup_status, lookup_body = http_request(
            f"{base}/api/devices/search",
            args.timeout,
            query={"keyword": args.sn, "limit": 1},
            headers=auth_headers,
        )
        print(f"device lookup {args.sn}: {lookup_status}")
        if lookup_status != 200:
            print("ERROR: device lookup smoke request failed", file=sys.stderr)
            return 1
        payload = json.loads(lookup_body.decode("utf-8"))
        total = payload.get("total")
        print(f"device lookup results: {total}")
        if type(total) is not int or total < 1:
            print(f"ERROR: known device {args.sn} was not found", file=sys.stderr)
            return 1
        devices = payload.get("devices") if isinstance(payload.get("devices"), list) else []
        if not any(isinstance(device, dict) and str(device.get("sn") or "") == args.sn for device in devices):
            print(f"ERROR: lookup did not return the exact known device {args.sn}", file=sys.stderr)
            return 1

    print("OK: cloud smoke passed")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Smoke test cloud deployment")
    parser.add_argument("--keyword", action="append", default=None, help="frontend keyword that must exist")
    parser.add_argument("--sn", default=None, help="optional device SN to verify lightweight /api/devices/search")
    parser.add_argument("--release-id", default="", help="exact online release marker expected after deployment")
    parser.add_argument("--full-device", action="store_true", help="verify full /api/search/{sn}; can be slow for large devices")
    parser.add_argument("--timeout", type=int, default=30)
    args = parser.parse_args()
    env_keyword = os.environ.get("SMOKE_KEYWORD", "").strip()
    args.keyword = [value.strip() for value in (args.keyword or ([env_keyword] if env_keyword else ["appVersion"]))]
    args.sn = (args.sn if args.sn is not None else os.environ.get("SMOKE_SN", "")).strip()
    if any(not keyword or len(keyword) > 200 or any(ord(character) < 32 for character in keyword) for keyword in args.keyword):
        raise SystemExit("Every smoke keyword must contain 1-200 printable characters")
    if args.sn and (len(args.sn) > 128 or any(ord(character) < 32 for character in args.sn)):
        raise SystemExit("Device SN must contain at most 128 printable characters")
    if args.release_id and not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", args.release_id):
        raise SystemExit("Invalid release id")

    web_address = read_secret("Web 地址").rstrip("/")
    admin_password = read_secret("Admin 密码 / Token")
    parsed = urlsplit(web_address)
    if parsed.scheme == "https":
        base_context = nullcontext(web_address)
    elif parsed.scheme == "http":
        host = read_secret("IP")
        user = read_secret("SSH 用户")
        base_context = ssh_http_tunnel(host, user, read_secret("SSH 密码"), parsed.port or 80, args.timeout)
    else:
        raise SystemExit("Web 地址 must use http or https")
    try:
        with base_context as base:
            return run_checks(base, admin_password, args)
    except (SmokeRequestError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(f"ERROR: cloud smoke request failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
