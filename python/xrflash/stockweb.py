"""xrflash.stockweb -- talk to the *stock* web UI (local only, no cloud).

Only three requests are needed, and they are the OEM's own documented flows:

  POST /cgi/cgi_action                     username=admin&password=<label pwd>
                                           -> Set-Cookie: Session-Id=...
  POST /cgi/cgi_set?Object=Device.X_AXON_Upgrade.Upgrade.4.&Operation=Modify
       &State=UPG_REQ&FileType=VENDOR_CFG  multipart file field "File"
  POST /cgi/cgi_action                     Action=Reboot

The TLS certificate is self-signed on these boxes, so the peer certificate is
captured and (optionally) pinned by SHA-256 after the handshake.  No licence
server, no asset download, no external service is contacted.
"""
from __future__ import annotations

import hashlib
import http.client
import os
import socket
import ssl
import sys
import time
import urllib.parse

UPLOAD_PATH = ("/cgi/cgi_set?Object=Device.X_AXON_Upgrade.Upgrade.4."
               "&Operation=Modify&State=UPG_REQ&FileType=VENDOR_CFG")


class StockError(RuntimeError):
    pass


class StockClient:
    def __init__(self, host="192.168.0.1", port=443, tls=True, timeout=60.0,
                 source_ip=None, pin=None, log=print):
        self.host = host
        self.port = port
        self.tls = tls
        self.timeout = timeout
        self.source_ip = source_ip
        self.pin = (pin or "").lower() or None
        self.log = log
        self.session = None
        self.fingerprint = None

    # -- low level ---------------------------------------------------------
    def _connect(self):
        if self.source_ip:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(self.timeout)
            sock.bind((self.source_ip, 0))
            sock.connect((self.host, self.port))
            raw = sock
        else:
            raw = socket.create_connection((self.host, self.port), self.timeout)
        if not self.tls:
            return http.client.HTTPConnection(self.host, self.port, timeout=self.timeout), raw
        if self.pin:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        else:
            ctx = ssl._create_unverified_context()
        s = ctx.wrap_socket(raw, server_hostname=self.host)
        der = s.getpeercert(binary_form=True)
        self.fingerprint = hashlib.sha256(der).hexdigest() if der else None
        if self.pin and self.fingerprint != self.pin:
            raise StockError(f"certificate pin mismatch: {self.fingerprint} != {self.pin}")
        return http.client.HTTPSConnection(self.host, self.port, timeout=self.timeout, context=ctx), s

    def _request(self, method, path, body=None, headers=None):
        conn, sock = self._connect()
        try:
            if self.tls and getattr(conn, "sock", None) is None:
                conn.sock = sock
            h = {"User-Agent": "xrflash/1.0", "X-Requested-With": "XMLHttpRequest",
                 "Connection": "close"}
            h.update(headers or {})
            if self.session:
                h["Cookie"] = f"Session-Id={self.session}"
            conn.request(method, path, body=body, headers=h)
            resp = conn.getresponse()
            data = resp.read(1 << 20)
            return resp.status, dict(resp.getheaders()), data
        finally:
            try:
                conn.close()
            except Exception:
                pass

    # -- flows -------------------------------------------------------------
    def probe(self) -> dict:
        status, headers, body = self._request("GET", "/")
        return {"status": status, "fingerprint": self.fingerprint,
                "server": headers.get("Server"), "bytes": len(body),
                "looks_like_axon": b"login" in body.lower() or b"axon" in body.lower()}

    def login(self, password: str) -> str:
        body = f"username=admin&password={password}".encode()
        status, headers, data = self._request(
            "POST", "/cgi/cgi_action", body,
            {"Content-Type": "text/plain; charset=UTF-8"})
        if status == 444:
            raise StockError("wrong admin password (HTTP 444)")
        if status not in (200, 302, 303):
            raise StockError(f"login rejected: HTTP {status} {data[:120]!r}")
        cookie = headers.get("Set-Cookie", "")
        for part in cookie.split(","):
            part = part.strip()
            if part.startswith("Session-Id="):
                self.session = part.split(";", 1)[0].split("=", 1)[1].strip()
                break
        if not self.session:
            raise StockError(f"login returned no Session-Id (HTTP {status})")
        return self.session

    def upload_vendor_config(self, bundle_path: str, filename="backup.tar.gz") -> dict:
        if not self.session:
            raise StockError("login first")
        boundary = "----xrflash%08x" % int(time.time())
        with open(bundle_path, "rb") as f:
            payload = f.read()
        head = (f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="File"; filename="{filename}"\r\n'
                f"Content-Type: application/octet-stream\r\n\r\n").encode()
        tail = f"\r\n--{boundary}--\r\n".encode()
        body = head + payload + tail
        status, headers, data = self._request(
            "POST", UPLOAD_PATH, body,
            {"Content-Type": f"multipart/form-data; boundary={boundary}",
             "Content-Length": str(len(body))})
        text = data.decode("utf-8", "replace").strip()
        ok = status == 200 and "success" in text.lower()
        return {"status": status, "accepted": ok, "response": text[:200],
                "bytes": len(payload)}

    def reboot(self) -> str:
        status, headers, data = self._request(
            "POST", "/cgi/cgi_action", b"Action=Reboot",
            {"Content-Type": "text/plain; charset=UTF-8"})
        if status == 444:
            raise StockError("session expired; reboot not sent")
        return f"HTTP {status}"

    def wait_down(self, timeout=120.0) -> bool:
        """Wait until the web UI stops answering (the device rebooted)."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                s = socket.create_connection((self.host, self.port), 3.0)
                s.close()
            except OSError:
                return True
            time.sleep(1.0)
        return False