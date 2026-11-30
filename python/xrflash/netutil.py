"""Windows network helpers for the GUI (explicit, reversible, no silent changes)."""
from __future__ import annotations

import ipaddress
import json
import subprocess


def _run(args, run=subprocess.run):
    return run(args, capture_output=True, text=True, timeout=30,
               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def list_wired(run=subprocess.run):
    """Return [{name, ipv4:[...], up:bool}] for physical Ethernet adapters."""
    try:
        out = _run(["powershell", "-NoProfile", "-Command",
                    "Get-NetAdapter -Physical | Where-Object {$_.InterfaceDescription -notmatch "
                    "'Hyper-V|Virtual|WSL'} | Select-Object Name,Status,InterfaceDescription | "
                    "ConvertTo-Json -Compress"], run).stdout
        adapters = json.loads(out or "[]")
        if isinstance(adapters, dict):
            adapters = [adapters]
    except Exception:
        adapters = []
    res = []
    for a in adapters:
        name = a.get("Name", "")
        ips = []
        try:
            out = _run(["powershell", "-NoProfile", "-Command",
                        f"(Get-NetIPAddress -InterfaceAlias '{name}' -AddressFamily IPv4 "
                        f"-ErrorAction SilentlyContinue).IPAddress | ConvertTo-Json -Compress"], run).stdout
            v = json.loads(out or "[]")
            ips = [v] if isinstance(v, str) else list(v or [])
        except Exception:
            pass
        res.append({"name": name, "ipv4": ips,
                    "up": str(a.get("Status", "")).lower() == "up",
                    "desc": a.get("InterfaceDescription", "")})
    return res


def set_static(name: str, ip: str, prefix: int = 24, run=subprocess.run):
    ipaddress.IPv4Address(ip)
    args = ["netsh", "interface", "ip", "set", "address",
            f"name={name}", "static", ip, str(prefix)]
    r = _run(args, run)
    return {"ok": r.returncode == 0, "cmd": " ".join(args),
            "out": (r.stdout or "") + (r.stderr or "")}


def add_address(name: str, ip: str, prefix: int = 24, run=subprocess.run):
    ipaddress.IPv4Address(ip)
    args = ["netsh", "interface", "ip", "add", "address",
            f"name={name}", ip, f"255.255.255.{256 - (1 << (32 - prefix))}"]
    r = _run(args, run)
    return {"ok": r.returncode == 0, "cmd": " ".join(args),
            "out": (r.stdout or "") + (r.stderr or "")}


def reset_dhcp(name: str, run=subprocess.run):
    args = ["netsh", "interface", "ip", "set", "address", f"name={name}", "dhcp"]
    r = _run(args, run)
    return {"ok": r.returncode == 0, "cmd": " ".join(args),
            "out": (r.stdout or "") + (r.stderr or "")}


def has_ip(iface: dict, ip: str) -> bool:
    return any(str(x).split("/")[0] == ip for x in iface.get("ipv4", []))


def pick_for_subnet(ifaces, subnet: str):
    """Pick the first up adapter already carrying an address in `subnet` (e.g. 192.168.255.)."""
    for i in ifaces:
        if i.get("up") and any(str(x).startswith(subnet) for x in i.get("ipv4", [])):
            return i
    return None