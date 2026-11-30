# Flash-mode wire protocol (XRF1 / observed device behaviour)

Everything here was reconstructed from the shipped client (`XR2010G.Core.dll`,
decompiled) and cross-checked against the firmware image. It is the contract a
bootloader (or a recovery initramfs) must satisfy so `xrflash` and any other
client can back up, flash and restore without a serial console.

Base URL: `http://<device>` (this device uses `192.168.255.1`, PC `192.168.255.2/24`).
No authentication, no TLS: the mode is only reachable on a directly attached link.
All bodies are JSON unless stated. Unknown/duplicate JSON members should be rejected.

## 1. Discovery

`GET /api/device`

```json
{"model":"Gemtek XG2010G","version":"U-Boot 2026.07-wiro-g...","ubi":true,
 "rebuild":false,"flash_bytes":536870912,"ram_bytes":536870912,
 "xr_restore":{"version":2,"enabled":true,"auth":"...","session":"...",
   "device_bytes":536870912,"erase_bytes":131072,"page_bytes":2048,
   "data_max_window":1048576,"boot_window":2097152,"boot_last":true,
   "precheck":"..."}}
```

`xr_restore` is optional; omit it and whole-chip restore is simply unavailable.
`flash_bytes` must equal `xr_restore.device_bytes` when both are present.

`GET /api/storage`

```json
{"targets":[{"kind":"mtd","name":"spi-nand0","size":536870912,"whole":true},
            {"kind":"mtd","name":"bl2","size":131072,"whole":false},
            {"kind":"ubi","name":"fit","size":209715200,"whole":false}]}
```

Rules a client relies on: exactly one `whole` MTD matching `flash_bytes`;
unique `kind:name`; `size` never negative; UBI names are logical volumes, not
flash offsets.

## 2. Task model

`GET /api/task`

```json
{"id":7,"upload_id":4,"state":"done","busy":false,"code":0,"output":"...",
 "phase":"done","download_id":0,"download_size":0,
 "progress_done":0,"progress_total":0}
```

* `state` ∈ `idle|queued|running|done|receiving|downloading|error|failed`
* `id` must advance by exactly 1 for each accepted `POST /api/task`.
* `code != 0` or `state in (error, failed)` is terminal.
* `busy == false` + `state == "idle"` must **not** be treated as success.
* A client is expected to tolerate up to 180 s of unreachable `/api/task`
  before declaring the state unknown (do not re-send in that window).

`POST /api/task` body starts with `{"operation": ..., "upload_id": N, ...}`.

| operation | extra fields | receipt required in `output` |
|---|---|---|
| `backup` | `kind,target,offset,size` | see §3 (lease) |
| `flash` | – | `Firmware written to UBI volume 'fit'; readback CRC <8 hex>` |
| `flash-bl2` | – | `BL2 written and verified` |
| `flash-uboot` | – | `FIP written and verified (<bytes> bytes)` |
| `flash-board-data` | `target` (volume) | `Wrote and verified <bytes> bytes in UBI volume '<v>'` |
| `ubi-rebuild` | – | `UBI rebuilt with empty base volumes` |
| `write` | `kind,target,offset,size` | `Wrote and verified <bytes> bytes at 0x<off>`; must **not** contain `Skipping bad block` |
| `reset` | – | connection may drop |

Write operations require `upload_id` to equal the current staged upload; a
`write` requires the whole-device target (`spi-nand0`) and 128 KiB aligned
offset/length.

## 3. Upload / download

`POST /api/upload` — `application/octet-stream`, exact `Content-Length`, ≤256 MiB.
Reply is a task snapshot with `upload_id` advanced, `state=idle`, `phase=ready`,
`busy=false`, `code=0`. A client must reject a reply whose `upload_id` did not
advance.

Backup is **lease based** — never a bare byte-range GET:

1. `POST /api/task {"operation":"backup","upload_id":0,"kind":"mtd"|"ubi","target":...,"offset":...,"size":...}`
2. Reply must show `state=done`, `busy=true`,
   `phase ∈ {backup-ready, download, downloading}`, `download_id == id`,
   `download_size == expected`.
3. Fetch `GET /api/download/<id>/<offset>/<length>` in ≤4 MiB segments.
   Each response must be `application/octet-stream`, `Content-Length` exactly
   `length`, and no `Content-Encoding`.
4. After the final segment the next poll must show `busy=false`,
   `download_id=0` — proving the lease was consumed.

Any drift (task id, code, phase, lease size) discards the capture; no retry, no
resume. A partial file is not a backup.

## 4. Whole-chip restore (`xr_restore` v2, optional)

Two upload paths exist for this mode: `/api/physical-upload?session=<u63>` for
1 MiB data windows and `/api/upload-boot?session=<u63>` for the single 2 MiB
boot window. Both answer with a task snapshot whose `upload_id` advanced by one.

Status snapshots then carry an extra object:

```json
"physical":{"version":2,"boot_done":0,"experimental":true,"deployable":false,
 "bootloader_supported":false,"session":123,"state":0,
 "offset":0,"length":0,"next_offset":2097152,
 "sha256":"000...0","readback_sha256":"000...0"}
```

`state`: 0 ready/preflight · 1 preflight · 2 rejected · 3 uncertain · 4 verified.

State machine (must be followed exactly; a violation is terminal):

1. `{"operation":"physical-open","upload_id":U,"session":S,"target":"spi-nand0","offset":2097152,"end":536870912}`
   → final receipt: `state=0, offset=0, length=0, next_offset=2097152,
   boot_done=0`, both hashes all-zero, `session=S`.
2. For each 1 MiB window from 2 MiB upward: upload to `/api/physical-upload?session=S`,
   then `{"operation":"physical-window","upload_id":U',"session":S,"target":...,"offset":O,"size":N,"sha256":"<hash of the window>"}`
   → final receipt: `state=4, offset=O, length=N, next_offset=O+N, boot_done=0`,
   `sha256 == readback_sha256 == <hash>`.
3. Upload the 2 MiB boot window to `/api/upload-boot?session=S` **only when
   coverage is complete**, then
   `{"operation":"physical-boot","upload_id":U',"session":S,"target":...,"sha256":"<boot hash>"}`
   → terminal receipt: `boot_done=1, state=4, offset=0, length=2097152,
   next_offset=device_bytes`, both hashes equal.

Geometry: `device % erase == 0`, `boot_window % erase == 0`,
`data_window % erase == 0`, `erase % page == 0`, `boot_last == true`.

## 5. Reference safety rules

These are not optional niceties; they are what keeps a half-written device
recoverable.

* Never retry a write task, ever — an unacknowledged write is "state unknown".
* Treat `Skipping bad block` as a hard abort: the writer packs data past bad
  blocks, so the offsets after it would shift.
* Compare the device's own readback hash/CRC; do not infer success from HTTP 200.
* Keep the boot window (first 2 MiB) out of the data sweep and write it last.
* Refuse to write a boot chain unless a full, hash-verified backup exists.
* Emulate the whole flow against a mock before pointing it at hardware.