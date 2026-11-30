#!/bin/bash
# Exercise the generated bootstrap runner with shimmed device tools.
# usage: sh_test.sh <bundle.tar.gz> <probe|flash|tampered>
set -u
BUNDLE=$1
MODE=$2
W=$(mktemp -d /tmp/xrt-XXXXXX)
mkdir -p "$W/root" "$W/bin" "$W/dev"
tar -xzf "$BUNDLE" -C "$W/root" || { echo "extract failed"; exit 1; }

cat > "$W/bin/mtd" <<'EOF'
#!/bin/sh
echo "mtd $*" >> "$MTD_LOG"
if [ "$1" = "write" ]; then cp "$2" "$FAKE_DEVS/$(basename "$3").img"; fi
exit 0
EOF
cat > "$W/bin/fw_setenv" <<'EOF'
#!/bin/sh
echo "fw_setenv $*" >> "$MTD_LOG"
exit 0
EOF
cat > "$W/bin/reboot" <<'EOF'
#!/bin/sh
echo "reboot" >> "$MTD_LOG"
exit 0
EOF
cat > "$W/bin/nc" <<'EOF'
#!/bin/sh
cat > /dev/null
exit 0
EOF
chmod +x "$W/bin/"*

if [ "$MODE" = "tampered" ]; then
  img=$(find "$W/root/etc/xrflash/img" -type f | head -1)
  printf 'TAMPERED' >> "$img"
fi

export PATH="$W/bin:$PATH"
export XRFLASH_BASE="$W/root/etc/xrflash"
export XRFLASH_ROOT="$W/root"
export MTD_LOG="$W/mtd.log"
export FAKE_DEVS="$W/dev"
sh "$W/root/etc/xrflash/run.sh"
rc=$?

echo "--- rc=$rc ---"
echo "--- state ---"
ls "$W/root/etc/xrflash/state" 2>/dev/null
echo "--- device calls ---"
cat "$MTD_LOG" 2>/dev/null || echo "(none)"
echo "--- log ---"
sed -n '1,40p' "$W/root/etc/xrflash/log.txt" 2>/dev/null

fail=0
case "$MODE" in
  probe)
    [ -f "$W/root/etc/xrflash/state/probe.txt" ] || { echo "ASSERT FAIL: no probe.txt"; fail=1; }
    grep -q "xrflash probe ok" "$W/root/etc/xrflash/state/probe.txt" 2>/dev/null || { echo "ASSERT FAIL: probe content"; fail=1; }
    [ -f "$W/root/etc/xrflash/state/done" ] || { echo "ASSERT FAIL: done marker"; fail=1; }
    if [ -f "$MTD_LOG" ] && grep -q "^mtd write" "$MTD_LOG"; then echo "ASSERT FAIL: probe wrote flash"; fail=1; fi
    ;;
  flash)
    [ -f "$MTD_LOG" ] || { echo "ASSERT FAIL: no device calls"; fail=1; }
    grep -q "^mtd write .*bootloader" "$MTD_LOG" || { echo "ASSERT FAIL: bootloader not written"; fail=1; }
    [ -f "$W/dev/bootloader.img" ] || { echo "ASSERT FAIL: bootloader image missing"; fail=1; }
    grep -q "^fw_setenv bootdelay 1" "$MTD_LOG" || { echo "ASSERT FAIL: env not set"; fail=1; }
    [ -f "$W/root/etc/xrflash/state/done" ] || { echo "ASSERT FAIL: done marker"; fail=1; }
    ;;
  vendor)
    [ -f "$MTD_LOG" ] || { echo "ASSERT FAIL: no device calls"; fail=1; }
    grep -q "^fw_setenv version 0.1" "$MTD_LOG" || { echo "ASSERT FAIL: version env not set"; fail=1; }
    [ -f "$W/root/opt/econet/tcboot.bin" ] || { echo "ASSERT FAIL: tcboot.bin not placed"; fail=1; }
    if [ -f "$MTD_LOG" ] && grep -q "^mtd write" "$MTD_LOG"; then echo "ASSERT FAIL: vendor plan must not write mtd"; fail=1; fi
    [ -f "$W/root/etc/xrflash/state/done" ] || { echo "ASSERT FAIL: done marker"; fail=1; }
    ;;
  tampered)
    [ -f "$W/root/etc/xrflash/state/verify-failed" ] || { echo "ASSERT FAIL: verify-failed marker"; fail=1; }
    if [ -f "$MTD_LOG" ] && grep -q "^mtd write" "$MTD_LOG"; then echo "ASSERT FAIL: wrote despite bad hash"; fail=1; fi
    [ -f "$W/root/etc/xrflash/state/done" ] && { echo "ASSERT FAIL: marked done"; fail=1; }
    ;;
esac
echo "RESULT $MODE: $([ $fail -eq 0 ] && echo PASS || echo FAIL)"
exit $fail
