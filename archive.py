#!/usr/bin/env python3
"""Generic, per-kind, deletion-tracking archive — plain YAML, one dep (PyYAML).

Each capture-kind lives in archive/<kind>.yaml as {records: {id: rec}, pulls: [...]}, keyed on a
stable per-record id. Nothing is ever lost: on each merge, anything previously seen but now absent
from a fresh parse is flagged deleted + dated (the "deletion sweep"). Parsing lives in parsers.py.

CLI:
  archive.py merge <kind> <db>         parse a captured DB + merge into archive/<kind>.yaml
  archive.py thread <handle> [--out F]  export a messages thread (incl. deleted), Markdown
  archive.py list [kind]                record/deleted/pull counts
"""
import argparse
import datetime as dt
import os

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ARCHIVE_DIR = os.environ.get("IMSG_ARCHIVE_DIR", os.path.join(HERE, "archive"))
META = ("first_seen", "last_seen", "deleted", "deleted_at", "versions", "edits")


def _str_rep(d, data):  # multiline strings as readable block scalars
    return d.represent_scalar("tag:yaml.org,2002:str", data, style="|" if "\n" in data else None)


yaml.add_representer(str, _str_rep, Dumper=yaml.SafeDumper)


def now_iso(o=None):
    return o or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _path(kind):
    return os.path.join(ARCHIVE_DIR, f"{kind}.yaml")


def load(kind):
    p = _path(kind)
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            return yaml.safe_load(f) or {"records": {}, "pulls": []}
    return {"records": {}, "pulls": []}


def save(kind, arc):
    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    tmp = _path(kind) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        yaml.safe_dump(arc, f, allow_unicode=True, sort_keys=True, default_flow_style=False)
    os.replace(tmp, _path(kind))


def merge(kind, records, id_key, text_key=None, now=None):
    now = now_iso(now)
    if not records:
        print(f"[{kind}] 0 records parsed — skipping (won't sweep on empty input)")
        return
    arc = load(kind)
    R = arc["records"]
    added = edited = resurrected = 0
    seen = set()
    for rec in records:
        rid = str(rec.get(id_key))
        if not rid or rid == "None":
            continue
        seen.add(rid)
        cur = R.get(rid)
        if cur is None:
            new = dict(rec)
            new.update(first_seen=now, last_seen=now, deleted=False, deleted_at=None)
            if text_key:
                new["versions"] = [rec.get(text_key)]
                new["edits"] = 0
            R[rid] = new
            added += 1
        else:
            if cur.get("deleted"):
                cur["deleted"] = False; cur["deleted_at"] = None; resurrected += 1
            if text_key and rec.get(text_key) and rec.get(text_key) != cur.get(text_key):
                cur.setdefault("versions", []).append(rec[text_key])
                cur["edits"] = cur.get("edits", 0) + 1
                edited += 1
            for k, v in rec.items():
                if k not in META:
                    cur[k] = v
            cur["last_seen"] = now
    deleted_now = 0
    for rid, rec in R.items():
        if not rec.get("deleted") and rid not in seen:
            rec["deleted"] = True
            rec["deleted_at"] = now
            deleted_now += 1
    arc["pulls"].append({"pulled_at": now, "in_src": len(records), "added": added,
                         "deleted_now": deleted_now, "edited": edited, "resurrected": resurrected})
    save(kind, arc)
    print(f"[{kind}] +{added} new · {edited} edited · {deleted_now} newly-deleted · {resurrected} back · {len(R)} total")


def merge_db(kind, db):
    import parsers
    fn = parsers.PARSERS.get(kind)
    if not fn:
        print(f"[{kind}] no parser yet — captured DB left under captured/ for later")
        return
    records, id_key, text_key = fn(db)
    merge(kind, records, id_key, text_key)


def export_thread(handle, out="-", kind="messages"):
    arc = load(kind)
    rows = [(i, r) for i, r in arc["records"].items()
            if handle in (r.get("handle") or "") or handle in (r.get("chat_id") or "")]
    rows.sort(key=lambda ir: ir[1].get("date_apple") or 0)
    lines = [f"# Thread with *{handle}*  ({len(rows)} messages, incl. deleted)\n"]
    for _i, r in rows:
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


def do_list(kind=None):
    if kind:
        kinds = [kind]
    elif os.path.isdir(ARCHIVE_DIR):
        kinds = [f[:-5] for f in sorted(os.listdir(ARCHIVE_DIR)) if f.endswith(".yaml")]
    else:
        kinds = []
    if not kinds:
        print("(archive empty)")
    for k in kinds:
        arc = load(k)
        R = arc["records"]
        dele = sum(1 for r in R.values() if r.get("deleted"))
        print(f"{k:16} {len(R):>6} records ({dele} deleted) · {len(arc['pulls'])} pulls")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    pm = sub.add_parser("merge"); pm.add_argument("kind"); pm.add_argument("db")
    pm.set_defaults(fn=lambda a: merge_db(a.kind, a.db))
    pt = sub.add_parser("thread"); pt.add_argument("handle"); pt.add_argument("--out", default="-")
    pt.set_defaults(fn=lambda a: export_thread(a.handle, a.out))
    pl = sub.add_parser("list"); pl.add_argument("kind", nargs="?")
    pl.set_defaults(fn=lambda a: do_list(a.kind))
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
