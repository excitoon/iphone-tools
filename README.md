# iphone-tools

Capture an iPhone's Messages database (`sms.db`) over USB (or Wi-Fi), extract any iMessage/SMS
conversation to Markdown, and keep a durable, **human-readable** deletion-tracking archive.

**Almost no dependencies.** The capture (`imsg.py`) is **pure Python stdlib** — `socket`, `ssl`,
`plistlib`, `struct` — speaking Apple's protocols directly; no libimobiledevice, no pymobiledevice3,
no compiled binaries. The only third-party package is **PyYAML**, used by `archive.py` to write the
human-readable `archive.yaml`.

---

## Quick start

```bash
cd ~/life/iphone-tools
python3 imsg.py 79775310648          # capture sms.db → archive.yaml → export that number's thread
python3 imsg.py                      # capture → archive → print the conversation index
python3 imsg.py --usb 79775310648    # force USB (default prefers Wi-Fi, falls back to USB)
```

1. Connect the iPhone by USB and unlock it.
2. Run `pull.sh`. **When a passcode screen appears on the phone, enter it** (iOS requires this to
   authorize a backup).
3. ~3 minutes later you get the thread (saved to `../natalya-secret/THREAD.md`), and `archive.yaml`
   is updated.

Requirements: `python3`, `sqlite3` (standard), and `PyYAML` (`pip install pyyaml`) for the archive.

---

## How it works

`python3 imsg.py [--wifi] [<number>]` runs three stages (it calls `archive.py` as a module — no
shell glue):

1. **Capture** — `imsg.py` runs a `mobilebackup2` device backup but keeps **only `sms.db`**: every
   other file the device sends is received and discarded, so the disk stays flat. It grabs `sms.db`
   the moment it lands (~3 min in) and stops. → `sms.db.captured`.
2. **Archive** — merges `sms.db.captured` into `archive.yaml` (see [Durable archive](#durable-archive)).
3. **Export** — with a `<number>`, writes a Markdown transcript (including deleted messages, flagged)
   to `../natalya-secret/THREAD.md`; without one, prints the conversation index.

`archive.py` is also usable standalone (`python3 archive.py import|export|list|stats`).

`imsg.py` implements the protocol stack itself, all stdlib:
`usbmux` (unix socket + plist framing) → `lockdown` (4-byte-prefixed XML plists, **TLS** using the
device pairing record's host cert/key, `@SECLEVEL=0` since the pairing certs are old) →
`mobilebackup2` / `DeviceLink` (version exchange, `Hello`, backup request, the file-transfer loop).

---

## The iOS 26.5 bug and our fix

`mobilebackup2` is all-or-nothing — the device streams full file *contents*; there's no
"messages only" request. So `sms.db` must come *inside* a backup. We make that cheap by keeping
only `sms.db` and stopping ~3 min in.

On **iOS 26.x** a backup fails with a misleading error:

```
ErrorCode 105: Insufficient free disk space on drive to back up (MBErrorDomain/105)
```

**Root cause:** iOS 26 asks the host for its free disk space and requires it scaled to the device's
**capacity** (~1 TB), not actual usage; an honest report of the Mac's real free space is rejected.

**Our fix** — in `imsg.py`, the handler that answers the device's free-space query reports a fake
2 TB:

```python
def _h_DLMessageGetFreeDiskSpace(self, _msg):
    self.c.send_plist(["DLMessageStatusResponse", 0, "___EmptyParameterString___", 2_000_000_000_000])
```

Real disk use stays tiny because we only ever write `sms.db`.

> The phone holds ~340 GB (iOS reports purgeable space as "available"; the honest figure is
> `AmountDataAvailable`, not `TotalDataAvailable`) — irrelevant to us since we only fetch `sms.db`.

---

## Connection: Wi-Fi (default) vs USB

**Default is Wi-Fi with automatic USB fallback** — if a network device is visible it's used,
otherwise the cable. Force one with `--wifi` or `--usb`.

| | Wi-Fi (default) | USB (`--usb`) |
|---|---|---|
| Setup | one-time: **Finder → [iPhone] → General → "Show this iPhone when on Wi-Fi"** (over USB once) | plug in + unlock |
| Requirement | iPhone awake + on the **same LAN** | cable |
| Speed | slower, but we only need `sms.db` | USB 2.0 on this phone (~40 MB/s) |
| Passcode | on the phone | on the phone |

Both go through Apple's `usbmuxd`; the selector just matches `ConnectionType` (`Network` vs `USB`).
Wi-Fi sync can be intermittent (phone must stay awake) — the USB fallback covers that.

---

## Durable archive

`sms.db` is **mutable and lossy**: deleting, unsending, or auto-expiring a message removes it from
the next capture. So we never treat it as the record. `archive.py` keeps an append-only, **plain
YAML** `archive.yaml` (via PyYAML), keyed on each message's permanent **`guid`** — it only ever
grows, reads cleanly in any editor, and renders multiline message text as block scalars.

```yaml
messages:
  <guid>:
    handle: '+79775310648'
    is_from_me: 1
    service: SMS
    date: '2026-06-18 12:21:20'
    text: |-
      Наталья Олеговна, добрый день! ...
    versions: [ ... ]            # every wording seen (edits)
    first_seen: '...'; last_seen: '...'
    deleted: false; deleted_at: null; retracted_at: null; edits: 0
pulls:
  - {pulled_at: '...', in_db: 3128, added: 3128, deleted_now: 0, edited: 0}
```

On each import:
- **New** messages are added (`first_seen`/`last_seen` stamped).
- **Deletion sweep** — anything in the archive now *absent* from `sms.db` is flagged
  `deleted=true, deleted_at=<now>`; it stays forever, marked + dated. (Skipped if `sms.db` reads
  empty, so a bad capture can't false-wipe.)
- **Edits/unsends** — a changed `text` is appended to `versions` and `edits` incremented; unsends
  recorded via `retracted_at`.

**Multi-kind:** one capture grabs ~15 single-file DBs (messages, contacts, calls, notes, calendar,
reminders, Safari history/tabs, cookies, photos-metadata, voice-memo index, keyboard dictionary,
accounts, alarms). `parsers.py` turns each into records; the archive stores one `archive/<kind>.yaml`
per kind with the same deletion tracking. Parsers verified so far: **messages** (contacts/calls
written, pending validation on a real device DB). Kinds with no parser yet stay under `captured/`.

```bash
python3 archive.py merge <kind> <db>             # parse a captured DB → archive/<kind>.yaml
python3 archive.py thread <number> --out FILE    # messages thread incl. deleted (flagged ⟨DELETED …⟩)
python3 archive.py list [kind]                   # record / deleted / pull counts
```

**Honest limit:** we only catch the deletion of a message captured at least once — one created and
deleted entirely between two pulls is never seen. Pull regularly. (iOS keeps deleted messages in
"Recently Deleted" ~30 days, still in `sms.db`, so the sweep catches *permanent* deletions.)

---

## Gotchas

- **Passcode prompt** appears on the phone for every backup (iOS 16.1+). Enter it.
- **Encrypted backups**: if "Encrypt local backup" is enabled on the device, `sms.db` is
  AES-encrypted and unreadable without the password. Keep local-backup encryption **off**.
- Pairing is required (the device must have been trusted once); `imsg.py` reads the pair record from
  `usbmuxd` (no sudo).

---

## File layout

| File | Purpose |
|------|---------|
| `imsg.py` | **Entry point + capture** — zero-dependency stdlib (usbmux + lockdown/TLS + mobilebackup2), our free-space fix, grabs the registry of single-file DBs; then drives parse + archive |
| `parsers.py` | Per-kind parsers: a captured DB → record list (id_key, text_key). `PARSERS` registry |
| `archive.py` | Generic deletion-tracking engine → `archive/<kind>.yaml` (uses PyYAML); also a standalone CLI |
| `README.md` | This file |
| `captured/`, `archive/` | Outputs (gitignored) |

`sms.db` fileID inside a backup: `3d0d7e5fb2ce288813306e4d4636395e047a3d28`
(`HomeDomain/Library/SMS/sms.db`). During a backup it stages under `<UDID>/Snapshot/<xx>/<fileID>`.

> History (now deleted): a pymobiledevice3 version (`backup.py`) and a patched-`libimobiledevice`
> C path (`build-patched-tool.sh` + `~/.local/limd`) — both worked but were superseded by `imsg.py`.
