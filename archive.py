#!/usr/bin/env python3
"""Append-only iMessage/SMS archive with deletion + edit tracking — plain JSON, zero deps.

`sms.db` is mutable: deleting/unsending a message removes it from the next capture. This keeps a
durable, human-readable `archive.json` keyed on each message's stable GUID, so nothing is ever lost
and deletions are detected + dated. (Our own format — NOT a reuse of Apple's sms.db.)

archive.json:
  { "messages": { "<guid>": {handle, chat_id, is_from_me, service, date, date_read, retracted_at,
                             text, versions[], first_seen, last_seen, deleted, deleted_at, edits} },
    "pulls":    [ {pulled_at, in_db, added, deleted_now, edited, resurrected} ] }

Commands:
  archive.py import <sms.db> [--now ISO]   merge a capture's sms.db into the archive
  archive.py export <handle-substr> [--out FILE] [--no-deleted]   write a thread (incl. deleted)
  archive.py list      conversation index        archive.py stats   summary

Archive path: $IMSG_ARCHIVE or archive.json next to this script.
"""
import argparse
import datetime as dt
import os
import sqlite3
import sys

import yaml

ARCHIVE = os.environ.get("IMSG_ARCHIVE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "archive.yaml"))


def _str_representer(dumper, data):
    # render multiline message text as readable block scalars (|), not quoted-with-\n
    style = "|" if "\n" in data else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)


yaml.add_representer(str, _str_representer, Dumper=yaml.SafeDumper)
APPLE_EPOCH = dt.datetime(2001, 1, 1, tzinfo=dt.timezone.utc)


def now_iso(override=None):
    return override or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def apple_to_iso(val):
    if not val:
        return ""
    secs = val / 1_000_000_000 if val > 1_000_000_000_000 else val
    try:
        return (APPLE_EPOCH + dt.timedelta(seconds=secs)).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(val)


def decode_attributed_body(blob):
    if not blob or b"NSString" not in blob:
        return None
    try:
        s = blob.split(b"NSString", 1)[1][5:]
        if not s:
            return None
        if s[0] == 0x81:
            length = int.from_bytes(s[1:3], "little"); start = 3
        elif s[0] == 0x80:
            length = s[1]; start = 2
        else:
            length = s[0]; start = 1
        return s[start:start + length].decode("utf-8", errors="replace")
    except Exception:
        return None


def load():
    if os.path.exists(ARCHIVE):
        with open(ARCHIVE, encoding="utf-8") as f:
            return yaml.safe_load(f) or {"messages": {}, "pulls": []}
    return {"messages": {}, "pulls": []}


def save(arc):
    tmp = ARCHIVE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        yaml.safe_dump(arc, f, allow_unicode=True, sort_keys=True, default_flow_style=False)
    os.replace(tmp, ARCHIVE)


def read_sms_db(path):
    src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    cols = {r[1] for r in src.execute("PRAGMA table_info(message)")}
    has = lambda c: c if c in cols else "NULL"
    rows = src.execute(f"""
        SELECT m.guid AS guid, m.is_from_me AS is_from_me, m.text AS text,
               m.attributedBody AS ab, m.service AS service, m.date AS date,
               m.date_read AS date_read, {has('date_retracted')} AS date_retracted,
               h.id AS handle, c.chat_identifier AS chat_id
        FROM message m
        LEFT JOIN handle h ON m.handle_id = h.ROWID
        LEFT JOIN chat_message_join cmj ON cmj.message_id = m.ROWID
        LEFT JOIN chat c ON c.ROWID = cmj.chat_id
        WHERE m.guid IS NOT NULL
    """).fetchall()
    src.close()
    out = []
    for r in rows:
        out.append({
            "guid": r["guid"], "handle": r["handle"], "chat_id": r["chat_id"],
            "is_from_me": r["is_from_me"], "service": r["service"],
            "date": apple_to_iso(r["date"]), "date_apple": r["date"],
            "date_read": apple_to_iso(r["date_read"]),
            "retracted_at": apple_to_iso(r["date_retracted"]) if r["date_retracted"] else None,
            "text": r["text"] or decode_attributed_body(r["ab"]) or "",
        })
    return out


def do_import(smsdb, now=None):
    now = now_iso(now)
    msgs = read_sms_db(smsdb)
    if not msgs:
        print("sms.db had 0 messages — skipping (won't run deletion sweep on empty input).")
        return 1
    arc = load()
    M = arc["messages"]
    added = edited = resurrected = 0
    seen = set()
    for m in msgs:
        g = m["guid"]
        seen.add(g)
        cur = M.get(g)
        if cur is None:
            M[g] = {
                "handle": m["handle"], "chat_id": m["chat_id"], "is_from_me": m["is_from_me"],
                "service": m["service"], "date": m["date"], "date_apple": m["date_apple"],
                "date_read": m["date_read"], "retracted_at": m["retracted_at"], "text": m["text"],
                "versions": [m["text"]], "first_seen": now, "last_seen": now,
                "deleted": False, "deleted_at": None, "edits": 0,
            }
            added += 1
        else:
            if cur.get("deleted"):
                cur["deleted"] = False; cur["deleted_at"] = None; resurrected += 1
            if m["text"] and m["text"] != cur.get("text"):
                cur.setdefault("versions", []).append(m["text"])
                cur["text"] = m["text"]; cur["edits"] = cur.get("edits", 0) + 1; edited += 1
            cur["last_seen"] = now
            cur["date_read"] = m["date_read"]
            if m["retracted_at"]:
                cur["retracted_at"] = m["retracted_at"]

    deleted_now = 0
    for g, rec in M.items():
        if not rec.get("deleted") and g not in seen:
            rec["deleted"] = True; rec["deleted_at"] = now; deleted_now += 1

    arc["pulls"].append({"pulled_at": now, "in_db": len(msgs), "added": added,
                         "deleted_now": deleted_now, "edited": edited, "resurrected": resurrected})
    save(arc)
    print(f"imported {len(msgs)} | +{added} new | {edited} edited | {deleted_now} newly-deleted | "
          f"{resurrected} resurrected | archive holds {len(M)} messages")
    return 0


def do_export(handle, out="-", no_deleted=False):
    arc = load()
    rows = [(g, r) for g, r in arc["messages"].items() if handle in (r.get("handle") or "")]
    if no_deleted:
        rows = [(g, r) for g, r in rows if not r.get("deleted")]
    rows.sort(key=lambda gr: gr[1].get("date_apple") or 0)
    lines = [f"# Thread with *{handle}*  ({len(rows)} messages, incl. deleted)\n"]
    for _g, r in rows:
        who = "ME →" if r.get("is_from_me") else f"← {r.get('handle')}"
        tags = []
        if r.get("deleted"):
            tags.append(f"DELETED (noticed {r.get('deleted_at')})")
        if r.get("retracted_at"):
            tags.append(f"UNSENT {r['retracted_at']}")
        if r.get("edits"):
            tags.append(f"edited×{r['edits']}")
        tag = ("  ⟨" + "; ".join(tags) + "⟩") if tags else ""
        lines.append(f"[{r.get('date')}] {who:<16} {r.get('service') or '':<8} {r.get('text')}{tag}")
    text = "\n".join(lines) + "\n"
    if out and out != "-":
        with open(out, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"wrote {len(rows)} messages -> {out}")
    else:
        print(text)


def do_list(_args=None):
    arc = load()
    by = {}
    for r in arc["messages"].values():
        h = r.get("handle") or "(unknown)"
        d = by.setdefault(h, {"n": 0, "del": 0, "last": ""})
        d["n"] += 1
        d["del"] += 1 if r.get("deleted") else 0
        d["last"] = max(d["last"], r.get("date") or "")
    print("=== Conversations in archive ===")
    for h, d in sorted(by.items(), key=lambda kv: kv[1]["last"], reverse=True):
        print(f"  {h:<30} {d['n']:>6} msgs  ({d['del']} deleted)  last {d['last']}")


def do_stats(_args=None):
    arc = load()
    M = arc["messages"]
    dele = sum(1 for r in M.values() if r.get("deleted"))
    print(f"archive: {ARCHIVE}")
    print(f"messages: {len(M)} ({dele} flagged deleted)")
    print(f"pulls: {len(arc['pulls'])}")
    for p in arc["pulls"][-8:]:
        print(f"  {p['pulled_at']}  in_db={p['in_db']} +{p['added']} del={p['deleted_now']} edit={p['edited']}")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    pi = sub.add_parser("import"); pi.add_argument("smsdb"); pi.add_argument("--now")
    pi.set_defaults(fn=lambda a: do_import(a.smsdb, a.now))
    pe = sub.add_parser("export"); pe.add_argument("handle"); pe.add_argument("--out", default="-")
    pe.add_argument("--no-deleted", action="store_true")
    pe.set_defaults(fn=lambda a: do_export(a.handle, a.out, a.no_deleted))
    sub.add_parser("list").set_defaults(fn=do_list)
    sub.add_parser("stats").set_defaults(fn=do_stats)
    args = ap.parse_args()
    sys.exit(args.fn(args) or 0)


if __name__ == "__main__":
    main()
