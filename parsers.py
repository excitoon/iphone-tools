#!/usr/bin/env python3
"""Turn captured iOS DBs into record lists for the archive engine.

Each parser takes a DB path and returns (records, id_key, text_key):
  records  - list of dicts (one per item)
  id_key   - the field holding each record's STABLE id (for dedup + deletion tracking)
  text_key - field to version on edit (or None)

PARSERS maps capture-kind -> parser. Schemas vary across iOS versions, so parsers are defensive
(missing tables/columns degrade gracefully). messages is verified; contacts/calls are written to
the long-stable AddressBook/CallHistory schemas and get validated against the real DBs on capture.
"""
import datetime as dt
import sqlite3

APPLE_EPOCH = dt.datetime(2001, 1, 1, tzinfo=dt.timezone.utc)


def ro(path):
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def cols(con, table):
    try:
        return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def apple_to_iso(val, ns_ok=True):
    if not val:
        return ""
    secs = val / 1_000_000_000 if (ns_ok and val > 1_000_000_000_000) else val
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


# ───────────────────────── messages (verified) ─────────────────────────
def parse_messages(db):
    con = ro(db)
    c = cols(con, "message")
    has = lambda x: x if x in c else "NULL"
    rows = con.execute(f"""
        SELECT m.guid AS guid, m.is_from_me AS is_from_me, m.text AS text, m.attributedBody AS ab,
               m.service AS service, m.date AS date, m.date_read AS date_read,
               {has('date_retracted')} AS date_retracted,
               h.id AS handle, ch.chat_identifier AS chat_id
        FROM message m
        LEFT JOIN handle h ON m.handle_id = h.ROWID
        LEFT JOIN chat_message_join cmj ON cmj.message_id = m.ROWID
        LEFT JOIN chat ch ON ch.ROWID = cmj.chat_id
        WHERE m.guid IS NOT NULL""").fetchall()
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
    con.close()
    return out, "guid", "text"


# ───────────────────────── contacts (AddressBook.sqlitedb) ─────────────────────────
def parse_contacts(db):
    con = ro(db)
    # phones/emails live in ABMultiValue; property 3 = phone, 4 = email (long-stable AB constants)
    mv = {}
    try:
        for rid, prop, val in con.execute(
                "SELECT record_id, property, value FROM ABMultiValue WHERE value IS NOT NULL"):
            mv.setdefault(rid, {}).setdefault(prop, []).append(str(val))
    except sqlite3.Error:
        pass
    out = []
    pc = cols(con, "ABPerson")
    sel = ",".join(x for x in ("ROWID", "First", "Middle", "Last", "Organization", "Nickname", "Note") if x in pc or x == "ROWID")
    try:
        rows = con.execute(f"SELECT {sel} FROM ABPerson").fetchall()
    except sqlite3.Error:
        con.close(); return [], "id", None
    for r in rows:
        d = dict(r)
        rid = d.get("ROWID")
        phones = mv.get(rid, {}).get(3, [])
        emails = mv.get(rid, {}).get(4, [])
        name = " ".join(x for x in (d.get("First"), d.get("Middle"), d.get("Last")) if x) \
            or d.get("Organization") or d.get("Nickname") or ""
        # content-based id (ROWID isn't stable across DB rebuilds)
        ident = f"{name}|{','.join(sorted(phones))}|{','.join(sorted(emails))}"
        out.append({"id": ident, "name": name, "organization": d.get("Organization"),
                    "phones": phones, "emails": emails, "note": d.get("Note")})
    con.close()
    return out, "id", None


# ───────────────────────── calls (CallHistory.storedata, Core Data) ─────────────────────────
def parse_calls(db):
    con = ro(db)
    c = cols(con, "ZCALLRECORD")
    if not c:
        con.close(); return [], "id", None
    has = lambda x: x if x in c else "NULL"
    try:
        rows = con.execute(f"""SELECT {has('ZUNIQUE_ID')} AS uid, {has('ZADDRESS')} AS addr,
            {has('ZDATE')} AS zdate, {has('ZDURATION')} AS dur, {has('ZORIGINATED')} AS orig,
            {has('ZANSWERED')} AS ans, {has('ZCALLTYPE')} AS ctype FROM ZCALLRECORD""").fetchall()
    except sqlite3.Error:
        con.close(); return [], "id", None
    out = []
    for r in rows:
        addr = r["addr"]
        if isinstance(addr, bytes):
            addr = addr.decode("utf-8", "replace")
        # ZDATE is Core Data seconds since 2001 (not ns)
        out.append({
            "id": r["uid"] or f"{addr}-{r['zdate']}",
            "number": addr, "date": apple_to_iso(r["zdate"], ns_ok=False),
            "duration_s": r["dur"], "direction": "outgoing" if r["orig"] else "incoming",
            "answered": bool(r["ans"]),
        })
    con.close()
    return out, "id", None


PARSERS = {
    "messages": parse_messages,
    "contacts": parse_contacts,
    "calls": parse_calls,
    # notes / calendar / safari_history / cookies / photos_meta / alarms ... added against real DBs
}
