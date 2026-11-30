"""xrflash.bootstrap -- local, server-free bootstrap for the stock XR2010G.

Mechanism (all local, nothing downloaded):

  stock web UI  --(admin password)-->  POST /cgi/cgi_set?Object=Device.X_AXON_Upgrade...
                                        FileType=VENDOR_CFG  (multipart, file="backup.tar.gz")

  The AXON platform manager hands that archive to /sbin/sysupgrade -r, whose
  implementation is literally `tar -C / -xzf "$file"` as root.  So the archive
  is a root file write.  It carries

      etc/init.d/S99xrflash      -> runs once at the next boot
      etc/xrflash/run.sh         -> verify images, optional backup, write flash
      etc/xrflash/plan.sh        -> the generated plan (no JSON parser needed)
      etc/xrflash/img/*          -> the user's own U-Boot / firmware

  The runner never writes anything unless every image hash matches, and the
  first run is a harmless probe (writes one marker file) so a user can confirm
  the channel works before a bootloader write is attempted.
"""
from __future__ import annotations

import hashlib
import secrets
import io
import json
import os
import socket
import struct
import sys
import tarfile
import time

MARKER_DIR = "etc/xrflash"
INIT_PATH = "etc/init.d/S99xrflash"

INIT_SCRIPT = """#!/bin/sh /etc/rc.common
# xrflash bootstrap -- generated, safe to delete
START=99

start() {
	[ -x /etc/xrflash/run.sh ] && /etc/xrflash/run.sh &
}
"""

RUNNER = r"""#!/bin/sh
# xrflash bootstrap runner (generated). Runs once, as root, from /etc/init.d/S99xrflash.
BASE=${XRFLASH_BASE:-/etc/xrflash}
ROOT=${XRFLASH_ROOT:-}
IMG=$BASE/img
STATE=$BASE/state
LOG=$BASE/log.txt
PC_IP=${XRFLASH_PC_IP:-__PC_IP__}
PC_PORT=${XRFLASH_PC_PORT:-__PC_PORT__}
MODE="__MODE__"
RUN_ID="__RUN_ID__"
DO_BACKUP="__DO_BACKUP__"
DO_REBOOT="__DO_REBOOT__"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" >> $LOG; }

[ -d "$STATE" ] || mkdir -p "$STATE"
[ -f "$STATE/done" ] && [ "$(cat "$STATE/done" 2>/dev/null)" = "$RUN_ID" ] && exit 0
[ -f "$STATE/running" ] && exit 0
touch "$STATE/running"
log "=== xrflash bootstrap start (mode=$MODE), uname: $(uname -a 2>/dev/null) ==="

sha256() { sha256sum "$1" 2>/dev/null | cut -d' ' -f1; }

# ---- stage 1: optional backup of raw partitions, streamed to the PC --------
if [ "$DO_BACKUP" = "1" ]; then
	log "backup: streaming mtd partitions to $PC_IP:$PC_PORT"
	ok=1
	for mtd in /sys/class/mtd/mtd[0-9]*; do
		[ -r "$mtd/name" ] || continue
		name=$(cat "$mtd/name")
		size=$(cat "$mtd/size")
		dev=/dev/mtdblock$(basename "$mtd" | sed "s/mtd//"); [ -e "$dev" ] || dev=/dev/$(basename "$mtd")
		[ -b "$dev" ] || [ -c "$dev" ] || continue
		log "backup: $name ($size bytes) from $dev"
		sum=$(dd if="$dev" bs=65536 2>/dev/null | sha256sum | cut -d' ' -f1)
		if [ -z "$sum" ]; then log "backup: cannot hash $name"; ok=0; break; fi
		{ printf 'XB1 %s %s %s\n' "$name" "$size" "$sum"; \
		  dd if="$dev" bs=65536 2>/dev/null; } | nc -w 120 "$PC_IP" "$PC_PORT" || ok=0
		[ "$ok" = "1" ] || { log "backup: send failed for $name"; break; }
	done
	if [ "$ok" = "1" ]; then
		printf 'XB1 end 0 %s\n' "0000000000000000000000000000000000000000000000000000000000000000" | nc -w 10 "$PC_IP" "$PC_PORT" || true
		log "backup: complete"
	else
		log "backup FAILED; refusing to touch flash"
		rm -f "$STATE/running"
		touch "$STATE/backup-failed"
		exit 1
	fi
fi

# ---- stage 2: verify every image before the first write ---------------------
verify_one() {
	file=$1; want=$2
	[ -f "$file" ] || { log "missing image $file"; return 1; }
	got=$(sha256 "$file")
	[ "$got" = "$want" ] || { log "hash mismatch for $file: got $got want $want"; return 1; }
	log "verified $(basename "$file") ($(wc -c < "$file") bytes)"
	return 0
}

IMAGE_COUNT="__IMAGE_COUNT__"
if [ "$IMAGE_COUNT" -gt 0 ]; then
	. $BASE/plan.sh
	i=0
	while [ "$i" -lt "$IMAGE_COUNT" ]; do
		eval "f=\$IMG_FILE_$i; h=\$IMG_SHA_$i"
		verify_one "$IMG/$f" "$h" || { log "aborting before any write"; rm -f "$STATE/running"; touch "$STATE/verify-failed"; exit 1; }
		i=$((i + 1))
	done
fi

if [ "$MODE" = "probe" ]; then
	{
		echo "xrflash probe ok"
		echo "date: $(date)"
		echo "uname: $(uname -a)"
		echo "mtd:"
		cat /proc/mtd 2>/dev/null
		echo "ubi:"
		cat /proc/partitions 2>/dev/null
	} > "$STATE/probe.txt"
	log "probe written to $STATE/probe.txt; no flash was touched"
	if [ -n "$PC_IP" ]; then
		printf 'XB1 ping 0 %s\n' "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855" | nc -w 5 "$PC_IP" "$PC_PORT" 2>/dev/null || true
		log "probe ping sent to $PC_IP:$PC_PORT"
	fi
	if [ "$DO_REBOOT" = "1" ]; then
		sync; log "rebooting"; sleep 2; reboot
	fi
	echo "$RUN_ID" > "$STATE/done"; rm -f "$STATE/running"
	exit 0
fi

# ---- stage 3: writes --------------------------------------------------------
. $BASE/plan.sh
i=0
while [ "$i" -lt "$IMAGE_COUNT" ]; do
	eval "f=\$IMG_FILE_$i; h=\$IMG_SHA_$i; tgt=\$IMG_TARGET_$i; off=\$IMG_OFFSET_$i; mode=\$IMG_MODE_$i"
	file="$IMG/$f"
	log "write: $f -> $tgt mode=$mode offset=$off"
	if [ "$mode" = "file" ]; then
		mkdir -p "$ROOT$(dirname "$tgt")" 2>/dev/null
		cp "$file" "$ROOT$tgt" || { log "copy to $tgt FAILED"; rm -f "$STATE/running"; touch "$STATE/write-failed"; exit 1; }
		log "placed $(basename "$file") at $tgt"
	elif [ "$mode" = "partition" ]; then
		# refuse to write a partition that the kernel already reported bad blocks in:
		# "mtd write" skips bad blocks, which would shift every later block.
		blocks=$(dmesg 2>/dev/null | grep -i 'bad' | grep -ioE '0x[0-9a-f]+|[0-9]+' | sort -u)
		idx=""
		for m in /sys/class/mtd/mtd[0-9]*; do
			[ "$(cat "$m/name" 2>/dev/null)" = "$tgt" ] && idx=${m##*/mtd}
		done
		size=$(cat /sys/class/mtd/mtd${idx}/size 2>/dev/null)
		[ -n "$size" ] || size=$(grep " \"$tgt\"" /proc/mtd 2>/dev/null | cut -d: -f2)
		if [ -n "$blocks" ] && [ -n "$size" ]; then
			for b in $blocks; do
				case "$b" in 0x*) v=$((b));; *) v=$b;; esac
				[ "$v" -gt 1 ] 2>/dev/null || continue
				if [ "$v" -lt "$size" ]; then
					log "ABORT: bad block $b inside $tgt ($size bytes); refusing to shift data"
					rm -f "$STATE/running"; touch "$STATE/badblock"
					exit 1
				fi
			done
		fi
		mtd write "$file" "$tgt" || { log "mtd write $tgt FAILED"; rm -f "$STATE/running"; touch "$STATE/write-failed"; exit 1; }
		# read back what we just wrote; a skipped bad block shows up here
		rdev=/dev/mtdblock${idx}
		if [ -e "$rdev" ]; then
			want=$(sha256 "$file")
			n=$(wc -c < "$file")
			got=$(dd if="$rdev" bs=65536 2>/dev/null | head -c "$n" | sha256sum | cut -d' ' -f1)
			if [ "$got" != "$want" ]; then
				log "CRITICAL: readback mismatch on $tgt (want $want got $got); NOT rebooting"
				rm -f "$STATE/running"; touch "$STATE/readback-failed"
				exit 1
			fi
			log "readback ok for $tgt ($n bytes)"
		fi
	else
		# offset write inside one partition: erase the covering blocks, then nandwrite
		start=$((off / 131072))
		n=$(( ( $(wc -c < "$file") + 131071 ) / 131072 ))
		flash_erase "/dev/$tgt" "$start" "$n" || { log "flash_erase $tgt FAILED"; rm -f "$STATE/running"; touch "$STATE/write-failed"; exit 1; }
		nandwrite -p -s "$off" "/dev/$tgt" "$file" || { log "nandwrite $tgt FAILED"; rm -f "$STATE/running"; touch "$STATE/write-failed"; exit 1; }
	fi
	i=$((i + 1))
done

ENV_COUNT="__ENV_COUNT__"
if [ "$ENV_COUNT" -gt 0 ]; then
	j=0
	while [ "$j" -lt "$ENV_COUNT" ]; do
		eval "k=\$ENV_KEY_$j; v=\$ENV_VAL_$j"
		log "env: $k=$v"
		fw_setenv "$k" "$v" || log "fw_setenv $k FAILED"
		j=$((j + 1))
	done
fi

sync
log "all writes done"
echo "$RUN_ID" > "$STATE/done"
rm -f "$STATE/running"
if [ "$DO_REBOOT" = "1" ]; then
	log "rebooting into the new image"
	sleep 2
	reboot
fi
exit 0
"""


def _sha(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


class Plan:
    """What the device is allowed to write.

    mode: "probe" (nothing but a marker) or "flash".
    entries: target partition name, offset inside it (0 = whole partition),
             mode "partition" (mtd write the whole partition) or "offset".
    """

    def __init__(self, mode="probe", entries=(), env=(), backup=False,
                 reboot=True, pc_ip="192.168.0.2", pc_port=52010, note=""):
        if mode not in ("probe", "flash"):
            raise ValueError("mode must be probe or flash")
        self.mode = mode
        self.entries = list(entries)
        self.env = list(env)
        self.backup = backup
        self.reboot = reboot
        self.pc_ip = pc_ip
        self.pc_port = pc_port
        self.note = note

    def check(self):
        if self.mode == "flash" and not self.entries:
            raise ValueError("flash mode needs at least one entry")
        for e in self.entries:
            for k in ("image", "target", "mode", "sha256"):
                if k not in e:
                    raise ValueError(f"entry missing {k}: {e}")
            if e["mode"] not in ("partition", "offset", "file"):
                raise ValueError("entry mode must be partition, offset or file")
            if e["mode"] == "file" and not str(e["target"]).startswith("/"):
                raise ValueError(f"file entry needs an absolute target path: {e['target']!r}")
            if e["mode"] == "offset":
                off = int(e.get("offset", 0))
                if off % 131072:
                    raise ValueError(f"offset {off} is not 128 KiB aligned")


def _render(plan: Plan) -> tuple[str, str]:
    img_lines, env_lines = [], []
    for i, e in enumerate(plan.entries):
        img_lines.append(f'IMG_FILE_{i}="{e["image"]}"')
        img_lines.append(f'IMG_SHA_{i}="{e["sha256"]}"')
        img_lines.append(f'IMG_TARGET_{i}="{e["target"]}"')
        img_lines.append(f'IMG_MODE_{i}="{e["mode"]}"')
        img_lines.append(f'IMG_OFFSET_{i}="{int(e.get("offset", 0))}"')
    for j, (k, v) in enumerate(plan.env):
        env_lines.append(f'ENV_KEY_{j}="{k}"')
        env_lines.append(f'ENV_VAL_{j}="{v}"')
    script = (RUNNER
              .replace("__PC_IP__", plan.pc_ip)
              .replace("__PC_PORT__", str(plan.pc_port))
              .replace("__MODE__", plan.mode).replace("__RUN_ID__", secrets.token_hex(8))
              .replace("__DO_BACKUP__", "1" if plan.backup else "0")
              .replace("__DO_REBOOT__", "1" if plan.reboot else "0")
              .replace("__IMAGE_COUNT__", str(len(plan.entries)))
              .replace("__ENV_COUNT__", str(len(plan.env))))
    return script, "\n".join(img_lines + env_lines) + "\n"


def build(plan: Plan, images, out_path: str) -> dict:
    """images: list of local file paths referenced by plan entries (by basename)."""
    plan.check()
    script, plan_sh = _render(plan)
    by_name = {os.path.basename(p): p for p in images}
    missing = [e["image"] for e in plan.entries if e["image"] not in by_name]
    if missing:
        raise ValueError(f"images not supplied: {missing}")

    meta = {
        "kind": "xrflash-bootstrap", "format": 1,
        "createdUtc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "mode": plan.mode,
        "backup": plan.backup,
        "reboot": plan.reboot,
        "pc": f"{plan.pc_ip}:{plan.pc_port}",
        "note": plan.note,
        "entries": plan.entries,
        "env": [{"key": k, "value": v} for k, v in plan.env],
        "images": [{"name": n, "bytes": os.path.getsize(p), "sha256": _sha(p)}
                   for n, p in sorted(by_name.items())],
    }

    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
    with tarfile.open(out_path, "w:gz", format=tarfile.GNU_FORMAT) as tar:
        def add_bytes(name, data: bytes, mode=0o644):
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            ti.mode = mode
            ti.mtime = int(time.time())
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = "root"
            tar.addfile(ti, io.BytesIO(data))

        def add_file(name, path, mode):
            ti = tar.gettarinfo(path, arcname=name)
            ti.mode = mode
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = "root"
            with open(path, "rb") as f:
                tar.addfile(ti, f)

        add_bytes(f"{MARKER_DIR}/run.sh", script.encode(), 0o755)
        add_bytes(f"{MARKER_DIR}/plan.sh", plan_sh.encode(), 0o644)
        add_bytes(f"{MARKER_DIR}/manifest.json",
                  json.dumps(meta, indent=2).encode(), 0o644)
        add_bytes(INIT_PATH, INIT_SCRIPT.encode(), 0o755)
        for name, path in sorted(by_name.items()):
            add_file(f"{MARKER_DIR}/img/{name}", path, 0o644)

    return {"bundle": out_path, "bytes": os.path.getsize(out_path),
            "sha256": _sha(out_path), "mode": plan.mode,
            "images": meta["images"], "entries": plan.entries}


# --------------------------------------------------------------------------
# backup receiver (device -> PC), framing:  XB1 <name> <size> <sha256>\n + data
# --------------------------------------------------------------------------
def serve_backup(out_dir: str, host="0.0.0.0", port=52010, expect_ip=None,
                 timeout=1800.0, log=print) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((host, port))
    srv.listen(4)
    srv.settimeout(5.0)
    log(f"[backup] listening on {host}:{port} -> {out_dir}")
    parts, total = [], 0
    deadline = time.time() + timeout
    try:
        while time.time() < deadline:
            try:
                conn, peer = srv.accept()
            except socket.timeout:
                continue
            with conn:
                if not _peer_allowed(peer[0], expect_ip):
                    log(f"[backup] ignoring {peer[0]}")
                    continue
                conn.settimeout(120.0)
                f = conn.makefile("rb")
                line = f.readline(256)
                if not line:
                    continue
                fields = line.decode("ascii", "replace").strip().split(" ")
                if len(fields) != 4 or fields[0] != "XB1":
                    log(f"[backup] bad header {line!r}")
                    continue
                _, name, size_s, digest = fields
                size = int(size_s)
                if name == "end":
                    log(f"[backup] device signalled end")
                    return {"dir": out_dir, "parts": parts, "bytes": total}
                path = os.path.join(out_dir, f"{name}.bin")
                h = hashlib.sha256()
                got = 0
                with open(path, "wb") as g:
                    while got < size:
                        chunk = f.read(min(1 << 20, size - got))
                        if not chunk:
                            raise IOError("truncated stream")
                        g.write(chunk)
                        h.update(chunk)
                        got += len(chunk)
                if h.hexdigest() != digest:
                    raise IOError(f"{name}: sha mismatch device={digest} local={h.hexdigest()}")
                parts.append({"name": name, "bytes": size, "sha256": digest, "file": path})
                total += size
                log(f"[backup] {name}: {size} bytes ok ({digest[:12]}...)")
    finally:
        srv.close()
    raise TimeoutError("backup stream did not complete")


def _peer_allowed(ip: str, expect) -> bool:
    if not expect:
        return True
    expect = [expect] if isinstance(expect, str) else list(expect)
    return any(ip == e or ip.startswith(e.rstrip("*")) for e in expect)