"""Anonymous DoH and HTTPS probes for runner preflight."""
from __future__ import annotations

import argparse
import ipaddress
import json
import re
import subprocess
import time
from urllib.parse import urlsplit


DOH_URL = "https://223.5.5.5/resolve"
PROXY_KEYS = ("https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY")
CURL_ERRORS = {5: "proxy_resolution_failed", 6: "origin_resolution_failed", 7: "connect_failed",
               28: "timeout", 35: "tls_handshake_failed", 52: "empty_reply", 56: "transport_failed",
               60: "tls_untrusted", 63: "response_too_large", 97: "proxy_handshake_failed"}


def hostname(value: str) -> str:
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if len(value) > 253 or not re.fullmatch(fr"{label}(?:\.{label})*", value, re.ASCII | re.I):
        raise argparse.ArgumentTypeError("expected a hostname without credentials, port, path or query")
    return value.lower()


def _curl(args: list[str], timeout: float, env: dict) -> tuple[dict, str]:
    started = time.monotonic()
    try:
        child = subprocess.run(["curl", "-q", "--silent", "--proto", "=https",
                                "--connect-timeout", str(timeout), "--max-time", str(timeout), *args],
                               env={"PATH": env["PATH"]} if "PATH" in env else {}, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout + 1)
    except subprocess.TimeoutExpired:
        status, output = "timeout", ""
    except OSError:
        status, output = "curl_unavailable", ""
    else:
        status = CURL_ERRORS.get(child.returncode, "curl_failed") if child.returncode else "success"
        output = child.stdout.decode("utf-8", errors="replace")
    return {"status": status, "seconds": time.monotonic() - started}, output


def _resolve(host: str, timeout: float, env: dict) -> tuple[dict, str | None]:
    try:
        return {"status": "literal"}, str(ipaddress.ip_address(host))
    except ValueError:
        pass
    last = {"status": "no_address"}
    for kind, version in (("A", 4), ("AAAA", 6)):
        record, output = _curl(["--noproxy", "*", "--max-filesize", "65536", "--get", "--data-urlencode",
                                f"name={host}", "--data-urlencode", f"type={kind}", DOH_URL], timeout, env)
        if record["status"] != "success":
            return record, None
        try:
            payload = json.loads(output)
            status = payload["Status"]
            if status != 0:
                return {**record, "status": "nxdomain" if status == 3 else "resolver_error"}, None
            for answer in payload.get("Answer", []):
                if answer.get("type") != (1 if version == 4 else 28):
                    continue
                address = ipaddress.ip_address(answer["data"])
                if address.version == version:
                    return {**record, "status": "resolved", "family": version}, str(address)
        except (AttributeError, KeyError, TypeError, ValueError):
            return {**record, "status": "invalid_doh_reply"}, None
        last = {**record, "status": "no_address"}
    return last, None


def _resolve_arg(host: str, port: int, address: str) -> str:
    return f"{host}:{port}:[{address}]" if ":" in address else f"{host}:{port}:{address}"


def _proxy(value: str, timeout: float, env: dict) -> tuple[dict, list[str]]:
    if not value:
        return {"status": "not_configured"}, []
    try:
        parsed = urlsplit(value)
        if parsed.username is not None or parsed.password is not None:
            return {"status": "credentials_omitted"}, []
        if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.path not in ("", "/")
                or parsed.query or parsed.fragment or any(char.isspace() for char in value)):
            return {"status": "unsupported_proxy"}, []
        port = parsed.port
        if port == 0:
            return {"status": "unsupported_proxy"}, []
        if port is None:
            port = 443 if parsed.scheme == "https" else 80
        host = parsed.hostname
        try:
            address = ipaddress.ip_address(host)
            display = f"[{address}]" if address.version == 6 else str(address)
            return {"status": "configured"}, ["--proxy", f"{parsed.scheme}://{display}:{port}"]
        except ValueError:
            host = hostname(host)
    except (ValueError, argparse.ArgumentTypeError):
        return {"status": "unsupported_proxy"}, []
    if host == "localhost":
        dns, address = {"status": "literal"}, "127.0.0.1"
    else:
        dns, address = _resolve(host, timeout, env)
    if address is None:
        return {"status": "proxy_doh_failed", "doh": dns}, []
    return {"status": "configured", "doh": dns}, ["--proxy", f"{parsed.scheme}://{host}:{port}",
                                                    "--resolve", _resolve_arg(host, port, address)]


def _head(host: str, options: list[str], timeout: float, env: dict) -> dict:
    record, output = _curl([*options, "--head", "--output", "/dev/null", "--write-out",
                            "%{http_code} %{http_connect}", f"https://{host}/"], timeout, env)
    codes = re.fullmatch(r"(\d{3}) (\d{3})", output)
    if codes:
        origin, connect = map(int, codes.groups())
        if connect >= 300:
            return {**record, "status": "proxy_auth_required" if connect == 407 else "proxy_rejected",
                    "connect_status": connect}
        if record["status"] == "success" and 100 <= origin <= 599:
            return {**record, "status": "reachable", "http_status": origin}
    if record["status"] == "success":
        record["status"] = "invalid_http_result"
    return record


def probe(hosts: dict[str, str | None], timeout: float, env: dict) -> dict:
    inherited = next((env[key] for key in PROXY_KEYS if env.get(key)), "")
    github_proxy = env.get("QATLIB_CI_GITHUB_HTTPS_PROXY") or inherited
    proxies = {}
    results = {}
    for service, host in hosts.items():
        if host is None:
            results[service] = {"status": "not_configured"}
            continue
        dns, address = _resolve(host, timeout, env)
        direct = (_head(host, ["--noproxy", "*", "--resolve", _resolve_arg(host, 443, address)], timeout, env)
                  if address else {"status": "doh_failed"})
        value = github_proxy if service == "github" else inherited
        if value not in proxies:
            proxies[value] = _proxy(value, timeout, env)
        proxy, options = proxies[value]
        proxied = _head(host, ["--noproxy", "", *options], timeout, env) if options else proxy
        results[service] = {"doh": dns, "direct": direct, "proxy": proxied,
                            "status": "reachable" if "reachable" in (direct["status"], proxied["status"])
                            else "unreachable"}
    return results
