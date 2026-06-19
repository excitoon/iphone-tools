#!/usr/bin/env python3
"""Capture an iPhone's sms.db over USB/Wi-Fi — ZERO third-party dependencies (Python stdlib only).

Speaks Apple's usbmux + lockdown(TLS) + mobilebackup2/DeviceLink protocols directly with
socket/ssl/plistlib/struct. No pymobiledevice3, no libimobiledevice. Ported from the public
protocol (pymobiledevice3 was the reference).

Our iOS-26.5 fix lives in _handle_get_free_disk_space (report a fake 2 TB). We only keep sms.db
(everything else is received-and-discarded), and stop the moment sms.db lands (~3 min in).

Usage:  python3 imsg.py [--wifi] [number]   → writes sms.db -> sms.db.captured, archives + exports
"""
import datetime
import hashlib
import os
import plistlib
import socket
import ssl
import struct
import sys
import tempfile
import time
import uuid

USBMUXD_PIPE = "/var/run/usbmuxd"
LOCKDOWN_PORT = 32498  # network-order of 62078 handled via htons below
SUPPORTED_VERSIONS = [2.0, 2.1]

HERE = os.path.dirname(os.path.abspath(__file__))
CAPDIR = os.path.join(HERE, "captured")          # where captured DBs land
QUIET_STOP = 90                                  # stop this many s after the last new capture


def fileid(domain, rel):
    return hashlib.sha1(f"{domain}-{rel}".encode()).hexdigest()


# kind -> (domain, relativePath, output filename). One backup pass grabs all of these that exist;
# each is a single file fetched by hash (unencrypted backups). Attachments / audio / iWork docs are
# a *secondary* fetch (their paths are discovered by parsing one of these DBs) — added later.
TARGETS = {
    "messages":       ("HomeDomain", "Library/SMS/sms.db", "sms.db"),
    "contacts":       ("HomeDomain", "Library/AddressBook/AddressBook.sqlitedb", "contacts.sqlitedb"),
    "contact_photos": ("HomeDomain", "Library/AddressBook/AddressBookImages.sqlitedb", "contact_photos.sqlitedb"),
    "calls":          ("HomeDomain", "Library/CallHistoryDB/CallHistory.storedata", "calls.storedata"),
    "notes":          ("AppDomainGroup-group.com.apple.notes", "NoteStore.sqlite", "notes.sqlite"),
    "calendar":       ("HomeDomain", "Library/Calendar/Calendar.sqlitedb", "calendar.sqlitedb"),
    "reminders":      ("AppDomainGroup-group.com.apple.reminders", "Container_v1/Stores/Data-local.sqlite", "reminders.sqlite"),
    "safari_history": ("HomeDomain", "Library/Safari/History.db", "safari_history.db"),
    "safari_tabs":    ("HomeDomain", "Library/Safari/BrowserState.db", "safari_tabs.db"),
    "cookies":        ("HomeDomain", "Library/Cookies/Cookies.binarycookies", "cookies.binarycookies"),
    "photos_meta":    ("CameraRollDomain", "Media/PhotoData/Photos.sqlite", "photos.sqlite"),
    "voicememos_db":  ("AppDomainGroup-group.com.apple.VoiceMemos", "Recordings/CloudRecordings.db", "voicememos.db"),
    "keyboard_dict":  ("HomeDomain", "Library/Keyboard/dynamic-text.dat", "keyboard_dict.dat"),
    "accounts":       ("HomeDomain", "Library/Accounts/Accounts3.sqlite", "accounts.sqlite"),
    "alarms":         ("HomeDomain", "Library/Preferences/com.apple.mobiletimerd.plist", "alarms.plist"),
}
HASHES = {fileid(d, r): (kind, out) for kind, (d, r, out) in TARGETS.items()}
SMS_HASH = fileid("HomeDomain", "Library/SMS/sms.db")
SAVE = os.path.join(CAPDIR, "sms.db")            # messages DB (kept for the archive/export step)

# DeviceLink file-transfer framing
SIZE_FMT = ">I"
CODE_FMT = ">B"
CODE_FILE_DATA = 0xC
CODE_SUCCESS = 0
CODE_ERROR_LOCAL = 0x6
FILE_TERMINATOR = b"\x00\x00\x00\x00"
ERRNO_DEV = {2: -6, 17: -7, 20: -8, 21: -9, 62: -10, 5: -11, 28: -15}


# ───────────────────────── usbmux ─────────────────────────
class Usbmux:
    """Plist-protocol client for Apple's usbmuxd unix socket."""

    def __init__(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(USBMUXD_PIPE)
        self.tag = 1

    def _send(self, payload: dict):
        data = plistlib.dumps(payload)
        header = struct.pack("<III", 1, 8, self.tag)  # version=1(PLIST), message=8(PLIST), tag
        self.sock.sendall(struct.pack("<I", 4 + len(header) + len(data)) + header + data)
        self.tag += 1

    def _recv(self) -> dict:
        (length,) = struct.unpack("<I", self._recvn(4))
        body = self._recvn(length - 4)
        # body = version(4) message(4) tag(4) + plist
        return plistlib.loads(body[12:])

    def _recvn(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("usbmuxd closed")
            buf += chunk
        return buf

    def list_devices(self):
        self._send({"MessageType": "ListDevices"})
        return self._recv().get("DeviceList", [])

    def read_pair_record(self, udid: str) -> dict:
        self._send({"MessageType": "ReadPairRecord", "PairRecordID": udid})
        data = self._recv().get("PairRecordData")
        if not data:
            raise RuntimeError("no pair record from usbmuxd — is the device paired/trusted?")
        return plistlib.loads(data)

    def connect(self, device_id: int, port: int) -> socket.socket:
        """Connect this usbmux socket through to a device TCP port; returns the raw tunnel."""
        self._send({"MessageType": "Connect", "DeviceID": device_id,
                    "PortNumber": socket.htons(port)})
        res = self._recv()
        if res.get("Number") != 0:
            raise ConnectionError(f"usbmux Connect failed: {res}")
        s = self.sock
        self.sock = None  # ownership transfers to caller
        return s


def find_device(order):
    """order = preferred ConnectionTypes, e.g. ['Network','USB']. Returns (device_id, udid, type)."""
    devs = Usbmux().list_devices()
    for ct in order:
        for d in devs:
            if d.get("Properties", {}).get("ConnectionType") == ct:
                return d["DeviceID"], d["Properties"]["SerialNumber"], ct
    raise RuntimeError(
        f"no device found (tried {order}). Wi-Fi: enable 'Show this iPhone when on Wi-Fi' in "
        f"Finder + same LAN + phone awake. USB: plug in and unlock.")


# ───────────────────────── plist message framing (lockdown + DeviceLink) ─────────────────────────
class Conn:
    """A device-port connection: length-prefixed XML plists + raw byte transfer, with optional TLS."""

    def __init__(self, sock: socket.socket):
        self.sock = sock

    def send_plist(self, obj):
        data = plistlib.dumps(obj)
        self.sock.sendall(struct.pack(">I", len(data)) + data)

    def recv_plist(self):
        (length,) = struct.unpack(">I", self.recvn(4))
        return plistlib.loads(self.recvn(length))

    def sendall(self, data: bytes):
        self.sock.sendall(data)

    def recvn(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("connection closed")
            buf += chunk
        return buf

    def start_tls(self, pair_record: dict):
        # The host cert+key from the pair record authenticate us to the device. The pairing
        # certs are old/weak (SHA1, small RSA) → SECLEVEL=0 is required; device cert unverified.
        with tempfile.NamedTemporaryFile("wb", delete=False, suffix=".pem") as cf:
            cf.write(pair_record["HostCertificate"])
            cf.write(b"\n")
            cf.write(pair_record["HostPrivateKey"])
            certfile = cf.name
        try:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            try:
                ctx.set_ciphers("ALL:!aNULL:!eNULL:@SECLEVEL=0")
            except ssl.SSLError:
                ctx.set_ciphers("ALL:!aNULL:!eNULL")
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            ctx.load_cert_chain(certfile)
            self.sock = ctx.wrap_socket(self.sock, server_hostname=None)
        finally:
            os.unlink(certfile)


# ───────────────────────── lockdown ─────────────────────────
class Lockdown:
    def __init__(self, conn: Conn, pair_record: dict):
        self.conn = conn
        self.pair = pair_record
        self.label = "imsg"

    def _request(self, req: str, extra=None) -> dict:
        msg = {"Label": self.label, "Request": req}
        if extra:
            msg.update(extra)
        self.conn.send_plist(msg)
        return self.conn.recv_plist()

    def query_type(self) -> str:
        return self._request("QueryType").get("Type")

    def get_all_values(self) -> dict:
        return self._request("GetValue").get("Value", {})

    def start_session(self):
        r = self._request("StartSession", {"HostID": self.pair["HostID"],
                                           "SystemBUID": self.pair["SystemBUID"]})
        if r.get("Error"):
            raise RuntimeError(f"StartSession error: {r['Error']}")
        if r.get("EnableSessionSSL"):
            self.conn.start_tls(self.pair)

    def start_service(self, name: str):
        r = self._request("StartService", {"Service": name})
        if r.get("Error"):
            raise RuntimeError(f"StartService({name}) error: {r['Error']}")
        return r["Port"], r.get("EnableServiceSSL", False)


# ───────────────────────── mobilebackup2 capture ─────────────────────────
class BackupCapture:
    def __init__(self, conn: Conn, udid: str, backup_dir: str):
        self.c = conn
        self.udid = udid
        self.root = backup_dir            # files arrive relative to here
        self.captured = {}                # kind -> captured path
        self.last_cap = time.time()

    # -- DeviceLink + mobilebackup2 handshake --
    def version_exchange(self):
        msg = self.c.recv_plist()         # ["DLMessageVersionExchange", major, minor]
        self.c.send_plist(["DLMessageVersionExchange", "DLVersionsOk", msg[1]])
        ready = self.c.recv_plist()
        if ready[0] != "DLMessageDeviceReady":
            raise RuntimeError(f"device not ready: {ready}")
        # mobilebackup2 Hello
        self.c.send_plist(["DLMessageProcessMessage",
                           {"MessageName": "Hello", "SupportedProtocolVersions": SUPPORTED_VERSIONS}])
        reply = self.c.recv_plist()
        assert reply[0] == "DLMessageProcessMessage" and reply[1].get("ErrorCode") == 0, reply

    def request_backup(self):
        self.c.send_plist(["DLMessageProcessMessage",
                           {"MessageName": "Backup", "TargetIdentifier": self.udid}])

    # -- main loop --
    def run(self):
        self.version_exchange()
        self.request_backup()
        print(">>> ENTER YOUR PASSCODE on the iPhone when the screen appears", flush=True)
        while True:
            msg = self.c.recv_plist()
            cmd = msg[0]
            if cmd == "DLMessageProcessMessage":
                info = msg[1]
                if info.get("ErrorCode"):
                    raise RuntimeError(f"device error: {info}")
                return  # backup finished cleanly
            handler = getattr(self, "_h_" + cmd, None)
            if handler is None:
                # unknown control message — ack empty so the device proceeds
                self.c.send_plist(["DLMessageStatusResponse", 0, "__Empty__", {}])
                continue
            handler(msg)
            # stop once we've gone quiet for a while after the last new target (all that exist
            # are likely in). The first real run also tells us the domain ordering to tune this.
            if self.captured and (time.time() - self.last_cap) > QUIET_STOP:
                print(f"stopping: {len(self.captured)} targets captured, {QUIET_STOP}s with no new one",
                      flush=True)
                return

    def _status(self, errcode=0, status=None):
        self.c.send_plist(["DLMessageStatusResponse", errcode,
                           "___EmptyParameterString___", status if status is not None else {}])

    # device asks how much free space the host has → OUR iOS-26 FIX: report a fake 2 TB
    def _h_DLMessageGetFreeDiskSpace(self, _msg):
        self.c.send_plist(["DLMessageStatusResponse", 0, "___EmptyParameterString___",
                           2_000_000_000_000])

    def _h_DLMessageCreateDirectory(self, msg):
        path = os.path.join(self.root, msg[1])
        os.makedirs(path, exist_ok=True)
        self._status(0)

    def _h_DLContentsOfDirectory(self, msg):
        path = os.path.join(self.root, msg[1])
        out = {}
        try:
            for name in os.listdir(path):
                st = os.stat(os.path.join(path, name))
                ftype = "DLFileTypeDirectory" if os.path.isdir(os.path.join(path, name)) else "DLFileTypeRegular"
                out[name] = {"DLFileType": ftype, "DLFileSize": st.st_size,
                             "DLFileModificationDate": st.st_mtime}
        except OSError:
            pass
        self._status(0, out)

    def _h_DLMessageMoveItems(self, msg):
        for src, dst in msg[1].items():
            s = os.path.join(self.root, src)
            d = os.path.join(self.root, dst)
            os.makedirs(os.path.dirname(d), exist_ok=True)
            if os.path.exists(s):
                os.replace(s, d)
        self._status(0)

    def _h_DLMessageMoveFiles(self, msg):
        self._h_DLMessageMoveItems(msg)

    def _h_DLMessageRemoveItems(self, msg):
        for p in msg[1]:
            try:
                fp = os.path.join(self.root, p)
                if os.path.isdir(fp):
                    import shutil
                    shutil.rmtree(fp, ignore_errors=True)
                elif os.path.exists(fp):
                    os.unlink(fp)
            except OSError:
                pass
        self._status(0)

    def _h_DLMessageRemoveFiles(self, msg):
        self._h_DLMessageRemoveItems(msg)

    # device requests files FROM the host (e.g. the prior manifest) — we have almost none
    def _h_DLMessageDownloadFiles(self, msg):
        status = {}
        for fname in msg[1]:
            fb = fname.encode()
            self.c.sendall(struct.pack(SIZE_FMT, len(fb)) + fb)
            path = os.path.join(self.root, fname)
            try:
                with open(path, "rb") as fh:
                    data = fh.read()
                self.c.sendall(struct.pack(SIZE_FMT, len(data) + 1) + struct.pack(CODE_FMT, CODE_FILE_DATA) + data)
                self.c.sendall(struct.pack(SIZE_FMT, 1) + struct.pack(CODE_FMT, CODE_SUCCESS))
            except OSError as e:
                err = (e.strerror or "error").encode()
                status[fname] = {"DLFileErrorString": e.strerror,
                                 "DLFileErrorCode": ERRNO_DEV.get(e.errno, -1) & 0xFFFFFFFFFFFFFFFF}
                self.c.sendall(struct.pack(SIZE_FMT, len(err) + 1) + struct.pack(CODE_FMT, CODE_ERROR_LOCAL) + err)
        self.c.sendall(FILE_TERMINATOR)
        if status:
            self._status(-13, status)
        else:
            self._status(0)

    # device sends backup file DATA to the host — keep ONLY our registry targets, discard the rest
    def _h_DLMessageUploadFiles(self, msg):
        import shutil
        while True:
            dev_name = self._recv_prefixed()
            if not dev_name:
                break
            file_name = self._recv_prefixed().decode()
            hit = HASHES.get(os.path.basename(file_name))   # fileID -> (kind, out) or None
            tmp = None
            if hit:
                p = os.path.join(self.root, file_name)
                os.makedirs(os.path.dirname(p), exist_ok=True)
                tmp = open(p, "wb")
            self._consume_transfer(tmp)
            if hit and tmp:
                tmp.close()
                src = os.path.join(self.root, file_name)
                kind, out = hit
                if os.path.getsize(src) > 0 and kind not in self.captured:
                    os.makedirs(CAPDIR, exist_ok=True)
                    dst = os.path.join(CAPDIR, out)
                    shutil.copy2(src, dst)
                    self.captured[kind] = dst
                    self.last_cap = time.time()
                    print(f"CAPTURED {kind:14} -> captured/{out} ({os.path.getsize(dst)} bytes)", flush=True)
        self._status(0)

    def _recv_prefixed(self) -> bytes:
        (n,) = struct.unpack(SIZE_FMT, self.c.recvn(4))
        return self.c.recvn(n) if n else b""

    def _consume_transfer(self, dest):
        """Read one file's chunked transfer; write to dest or discard."""
        (size,) = struct.unpack(SIZE_FMT, self.c.recvn(4))
        (code,) = struct.unpack(CODE_FMT, self.c.recvn(1))
        size -= 1
        while size and code == CODE_FILE_DATA:
            chunk = self.c.recvn(size)
            if dest:
                dest.write(chunk)
            (size,) = struct.unpack(SIZE_FMT, self.c.recvn(4))
            (code,) = struct.unpack(CODE_FMT, self.c.recvn(1))
            size -= 1
        if size:                       # error payload (e.g. CODE_ERROR_REMOTE) — drain it
            self.c.recvn(size)


def write_setup_plists(backup_dir, udid, values):
    dev_dir = os.path.join(backup_dir, udid)
    os.makedirs(dev_dir, exist_ok=True)
    info = {
        "Target Identifier": udid, "Target Type": "Device", "Unique Identifier": udid.upper(),
        "Device Name": values.get("DeviceName", "iPhone"),
        "Display Name": values.get("DeviceName", "iPhone"),
        "Product Type": values.get("ProductType", ""),
        "Product Version": values.get("ProductVersion", ""),
        "Build Version": values.get("BuildVersion", ""),
        "Serial Number": values.get("SerialNumber", ""),
        "Unique Device ID": udid, "GUID": str(uuid.uuid4()).upper(),
        "iTunes Version": "12.0", "Installed Applications": [],
    }
    with open(os.path.join(dev_dir, "Info.plist"), "wb") as f:
        plistlib.dump(info, f)
    with open(os.path.join(dev_dir, "Status.plist"), "wb") as f:
        plistlib.dump({"BackupState": "new", "Date": datetime.datetime.now(),
                       "IsFullBackup": True, "Version": "3.3",
                       "SnapshotState": "finished", "UUID": str(uuid.uuid4()).upper()},
                      f, fmt=plistlib.FMT_BINARY)
    open(os.path.join(dev_dir, "Manifest.plist"), "wb").close()


def main():
    # Default: prefer Wi-Fi, fall back to USB. --usb / --wifi force one.
    if "--usb" in sys.argv:
        order = ["USB"]
    elif "--wifi" in sys.argv:
        order = ["Network"]
    else:
        order = ["Network", "USB"]
    nums = [a for a in sys.argv[1:] if not a.startswith("-")]
    number = nums[0] if nums else None      # optional phone/handle to export after capture
    backup_dir = os.path.expanduser("~/life/iphone-backup-stdlib")
    import shutil
    shutil.rmtree(backup_dir, ignore_errors=True)
    os.makedirs(backup_dir, exist_ok=True)
    # NB: don't delete a prior SAVE here — a failed run would lose it; it's overwritten on capture.

    print(f"finding device (prefer {order[0]}) via usbmuxd...", flush=True)
    device_id, udid, used = find_device(order)
    print(f"device: {udid} via {used}", flush=True)
    pair = Usbmux().read_pair_record(udid)

    # lockdown handshake (over a usbmux tunnel to port 62078)
    ld_sock = Usbmux().connect(device_id, 62078)
    ld = Lockdown(Conn(ld_sock), pair)
    assert ld.query_type() == "com.apple.mobile.lockdown"
    values = ld.get_all_values()
    ld.start_session()
    write_setup_plists(backup_dir, udid, values)

    # start mobilebackup2, connect to its port, TLS, run the capture
    port, svc_ssl = ld.start_service("com.apple.mobilebackup2")
    svc_sock = Usbmux().connect(device_id, port)
    svc = Conn(svc_sock)
    if svc_ssl:
        svc.start_tls(pair)
    cap = BackupCapture(svc, udid, backup_dir)
    try:
        cap.run()
    finally:
        try:
            svc.send_plist(["DLMessageDisconnect", "___EmptyParameterString___"])
        except Exception:
            pass
        shutil.rmtree(backup_dir, ignore_errors=True)

    if not cap.captured:
        print("FAILED: nothing captured")
        return 2
    print(f"\ncaptured {len(cap.captured)} target(s) into captured/: {', '.join(sorted(cap.captured))}")

    # parse + merge each captured kind into the durable archive (parsers.PARSERS decides which are
    # supported; unsupported kinds stay under captured/ until a parser is added).
    sys.path.insert(0, HERE)
    import archive
    for kind in sorted(cap.captured):
        archive.merge_db(kind, cap.captured[kind])
    if "messages" in cap.captured:
        if number:
            archive.export_thread(number, os.path.expanduser("~/life/natalya-secret/THREAD.md"))
        else:
            archive.do_list()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
