#!/usr/bin/env python3
"""Render a local Xray HTTP proxy from a VLESS Reality URI.

The URI is deliberately read from stdin.  It must never be committed to the
repository, printed to the terminal, or placed in a command-line argument.
"""

from __future__ import annotations

import argparse
import json
import secrets
import string
import sys
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import UUID


def _single(query: dict[str, list[str]], name: str, *, required: bool = False) -> str:
    value = unquote((query.get(name) or [""])[0]).strip()
    if required and not value:
        raise ValueError(f"VLESS URI parameter is required: {name}")
    return value


def parse_vless(uri: str) -> dict[str, object]:
    """Validate and normalize the VLESS parameters used by this client."""

    parsed = urlsplit(uri.strip())
    if parsed.scheme.lower() != "vless":
        raise ValueError("only vless:// URIs are supported")
    if not parsed.hostname or not parsed.port:
        raise ValueError("VLESS URI must contain a server hostname and port")
    if not parsed.username:
        raise ValueError("VLESS URI must contain a UUID")
    try:
        user_id = str(UUID(unquote(parsed.username)))
    except ValueError as exc:
        raise ValueError("VLESS user must be a valid UUID") from exc

    query = parse_qs(parsed.query, keep_blank_values=True)
    security = _single(query, "security", required=True).lower()
    if security != "reality":
        raise ValueError("the installer accepts only VLESS Reality links")
    network = _single(query, "type") or "tcp"
    if network != "tcp":
        raise ValueError("only VLESS TCP links are supported")

    flow = _single(query, "flow")
    if flow and flow != "xtls-rprx-vision":
        raise ValueError("unsupported VLESS flow; expected xtls-rprx-vision")

    return {
        "address": parsed.hostname,
        "port": parsed.port,
        "id": user_id,
        "flow": flow,
        "server_name": _single(query, "sni", required=True),
        "fingerprint": _single(query, "fp") or "chrome",
        "public_key": _single(query, "pbk", required=True),
        "short_id": _single(query, "sid", required=True),
        "spider_x": _single(query, "spx") or "/",
    }


def _token(length: int = 24) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def build_config(
    vless: dict[str, object], *, proxy_user: str, proxy_password: str
) -> dict[str, object]:
    user: dict[str, object] = {
        "id": vless["id"],
        "encryption": "none",
    }
    if vless["flow"]:
        user["flow"] = vless["flow"]
    return {
        "log": {"loglevel": "warning"},
        "inbounds": [
            {
                "tag": "openai_http_proxy",
                "listen": "0.0.0.0",
                "port": 10809,
                "protocol": "http",
                "settings": {
                    "accounts": [{"user": proxy_user, "pass": proxy_password}],
                    "allowTransparent": False,
                },
            }
        ],
        "outbounds": [
            {
                "tag": "vless_reality",
                "protocol": "vless",
                "settings": {
                    "vnext": [
                        {
                            "address": vless["address"],
                            "port": vless["port"],
                            "users": [user],
                        }
                    ]
                },
                "streamSettings": {
                    "network": "tcp",
                    "security": "reality",
                    "realitySettings": {
                        "serverName": vless["server_name"],
                        "fingerprint": vless["fingerprint"],
                        "publicKey": vless["public_key"],
                        "shortId": vless["short_id"],
                        "spiderX": vless["spider_x"],
                    },
                },
            },
            {"tag": "block", "protocol": "blackhole"},
        ],
        "routing": {
            "domainStrategy": "AsIs",
            "rules": [
                {
                    "type": "field",
                    "network": ["tcp", "udp"],
                    "outboundTag": "vless_reality",
                }
            ],
        },
    }


def write_files(config_path: Path, env_path: Path, uri: str) -> None:
    vless = parse_vless(uri)
    proxy_user = _token(20)
    proxy_password = _token(32)
    config = build_config(vless, proxy_user=proxy_user, proxy_password=proxy_password)
    config_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n")
    env_path.write_text(
        "OPENAI_PROXY_URL="
        f"http://{proxy_user}:{proxy_password}@host.docker.internal:10809\n"
        "TUNNEL_PROXY_URL="
        f"http://{proxy_user}:{proxy_password}@127.0.0.1:10809\n"
    )
    config_path.chmod(0o640)
    env_path.chmod(0o600)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--env", type=Path, required=True)
    args = parser.parse_args()
    try:
        write_files(args.config, args.env, sys.stdin.read())
    except (OSError, ValueError) as exc:
        print(f"ОШИБКА: не удалось подготовить Xray: {exc}", file=sys.stderr)
        return 2
    print("Xray configuration rendered")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
