"""CLI smoke test: drives cli.main() against the in-process mock."""
from __future__ import annotations

import contextlib
import io
import os
import tempfile

from . import cli, mock

FAIL = []


def check(cond, what):
    print(("  ok   " if cond else "  FAIL ") + what)
    if not cond:
        FAIL.append(what)


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(argv)
    except SystemExit as e:
        code = e.code
        return (code if isinstance(code, int) else 1), out.getvalue(), err.getvalue()
    return rc, out.getvalue(), err.getvalue()


def main():
    tmp = tempfile.mkdtemp(prefix="xrflash-cli-")
    flash = os.path.join(tmp, "flash.bin")
    httpd, store, url = mock.serve(flash)
    print("mock:", url)
    try:
        base = ["--host", url, "--poll", "0.01"]
        rc, out, err = run(base + ["probe"])
        check(rc == 0 and "Gemtek" in out, "probe exits 0 and names the model")

        rc, out, err = run(base + ["storage"])
        check(rc == 0 and "spi-nand0" in out, "storage lists the whole MTD")

        pre = os.path.join(tmp, "pre.bin")
        open(pre, "wb").write(os.urandom(128 * 1024))

        rc, out, err = run(base + ["flash-bl2", "--file", pre])
        check(rc != 0, "flash-bl2 without --yes is refused")

        rc, out, err = run(base + ["flash-bl2", "--file", pre, "--yes"])
        check(rc != 0, "flash-bl2 without --allow-bootloader is refused")

        rc, out, err = run(base + ["flash-bl2", "--file", pre, "--yes", "--allow-bootloader"])
        check(rc == 0, "flash-bl2 with both flags succeeds")

        rc, out, err = run(base + ["flash-bl2", "--file", pre, "--yes", "--allow-bootloader",
                                   "--dry-run"])
        check(rc == 0 and "dry_run" in out, "--dry-run performs no writes")

        outfile = os.path.join(tmp, "head.bin")
        rc, out, err = run(base + ["backup", "--kind", "mtd", "--name", "spi-nand0",
                                   "--size", str(1024 * 1024), "--out", outfile])
        check(rc == 0 and os.path.getsize(outfile) == 1024 * 1024, "backup writes the range")

        ident = os.path.join(tmp, "identity.bin")
        store.write(store.volumes["factory"][0], b"\xa5" * (256 * 1024))
        rc, out, err = run(base + ["identity", "--out", ident])
        check(rc == 0 and open(ident, "rb").read()[:4] == b"\xa5\xa5\xa5\xa5",
              "identity reads the factory volume")

        outdir = os.path.join(tmp, "backup-all")
        rc, out, err = run(base + ["backup-all",
                                   "--layout", os.path.join("layouts", "xr2010g-stock.json"),
                                   "--out", outdir])
        img = os.path.join(outdir, "restore-fullflash.bin")
        ok = rc == 0 and os.path.getsize(img) == 512 * 1024 * 1024
        check(ok, "backup-all produces a 512 MiB image")
        check(os.path.exists(os.path.join(outdir, "SHA256.txt"))
              and os.path.exists(os.path.join(outdir, "backup-info.json")),
              "backup-all writes SHA256.txt and backup-info.json")
    finally:
        httpd.shutdown()

    print("\n%d failure(s)" % len(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())