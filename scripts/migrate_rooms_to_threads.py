#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""One-off migration (2026-12-24): shared rooms and groups -> guests in agent threads (docs/groups.md).

Dry run by default (prints what it would do, changes nothing); --apply does it in one transaction. Idempotent: a
second run finds no groups left (or, dry, the same plan), and never copies a message twice (migrated_from).

1. Guests: every member of a live group becomes a guest (table `guests`): agents = the union of their groups'
   agents; full_history = the agents of groups listed in config groups.full_history (or --full-history); addresses
   and tokens from the snapshots (a token's agents = the union of the agents of the groups listing it); permissions
   = group default + the guest's row, folded into `default` when equal for every group, else per agent; token rows
   (the strictest when groups differ); group rules -> agent_rules. A guest that already exists is kept as it is.
   Token secrets are not here: the web app holds the token hashes, and keeps them; the token ids are unchanged.
2. Messages: group:<gid>/<p> -> project:<p>. Room (group:<gid>) messages -> the agent they were addressed to; an
   agent's own post -> its thread; else the agent the text names (key words / title); else the agent of the room
   message before it (a reply, within 30 min; a talk with the room's Aetheris is no agent's; Aetheris's answers follow the question); else the group's default (or only) agent;
   else kept in a per-guest archive file and listed. Notices follow the message before them. Original ts, actor,
   sender_tag and addresses are kept, plus migrated_from {thread, id}. Skipped as duplicates: copies of
   project-thread events (mirror_of) and messages whose text the project thread already has (within 3 days).
   Old room ids map to the new (or duplicated) ids in kv guest_room_id_map, so an old wake-up id still resolves.
3. Then the groups, their room threads, the restricted Aetheris's history and their queued turns / pending guest
   approvals go (group-archived:* events stay unless --purge-archived).

Usage: migrate_rooms_to_threads.py [--db PATH] [--apply] [--full-history gid,gid|all] [--archive-dir DIR]
       [--purge-archived] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

STRICT = {"allow": 0, "ask": 1, "deny": 2}
DUP_WINDOW = 3 * 86400
REPLY_WINDOW = 30 * 60      # a room message this soon after one tied to an agent counts as a reply to it
ID_MAP_KEY = "guest_room_id_map"
GUESTS_DDL = ("CREATE TABLE IF NOT EXISTS guests (id TEXT PRIMARY KEY, name TEXT NOT NULL, snapshot TEXT NOT NULL, "
              "created REAL, updated REAL, archived REAL)")


def norm(t: str) -> str:
    return " ".join((t or "").split())


def words(s: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", (s or "").lower())


def default_db() -> Path:
    return Path(os.environ.get("AETHERIS_DATA", "~/.local/share/aetheris")).expanduser() / "aetheris.db"


def config_full_history():
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from aetheris import config
        return config.get("groups.full_history") or []
    except Exception:
        return []


def load_groups(c) -> tuple[list[dict], list[dict]]:
    live, archived = [], []
    for r in c.execute("SELECT id, snapshot, archived FROM groups ORDER BY created, id"):
        g = json.loads(r["snapshot"])
        g["id"] = r["id"]
        (archived if r["archived"] else live).append(g)
    return live, archived


def fold_perms(rows: list[tuple[list[str], dict]]) -> dict:
    """[(agents, perms)] per group -> {default, agents}."""
    if not rows:
        return {"default": {}, "agents": {}}
    first = rows[0][1]
    if all(p == first for _, p in rows):
        return {"default": dict(first), "agents": {}}
    out = {}
    for agents, p in rows:
        for a in agents:
            cur = out.setdefault(a, {})
            for k, m in p.items():   # an agent in two groups (shouldn't happen): the stricter mode
                if k not in cur or STRICT[m] > STRICT[cur[k]]:
                    cur[k] = m
    return {"default": {}, "agents": out}


def build_guests(groups: list[dict], full_history) -> dict[str, dict]:
    members: dict[str, dict] = {}
    for g in groups:
        for m in g.get("members") or []:
            gid = str(m["id"])
            x = members.setdefault(gid, {"name": m.get("name") or gid, "agents": [], "full_history": [],
                                         "addresses": [], "tokens": {}, "perm_rows": [], "token_rows": {},
                                         "agent_rules": {}, "groups": []})
            x["groups"].append(g["id"])
            for a in g.get("agents") or []:
                if a not in x["agents"]:
                    x["agents"].append(a)
                if (full_history is True or g["id"] in (full_history or [])) and a not in x["full_history"]:
                    x["full_history"].append(a)
            for ad in g.get("addresses") or []:
                if str(ad.get("guest_id")) == gid and ad["id"] not in [y["id"] for y in x["addresses"]]:
                    x["addresses"].append({"id": ad["id"], "kind": ad["kind"], "name": ad.get("name") or ""})
            p = g.get("permissions") or {}
            x["perm_rows"].append((list(g.get("agents") or []),
                                   {**(p.get("default") or {}), **((p.get("guests") or {}).get(gid) or {})}))
            for t in g.get("tokens") or []:
                if str(t.get("guest_id")) != gid:
                    continue
                tok = x["tokens"].setdefault(str(t["id"]), {"id": str(t["id"]), "name": t.get("name") or "",
                                                           "agents": []})
                tok["agents"] += [a for a in g.get("agents") or [] if a not in tok["agents"]]
                row = (p.get("tokens") or {}).get(str(t["id"])) or {}
                cur = x["token_rows"].setdefault(str(t["id"]), {})
                for k, m in row.items():
                    if k not in cur or STRICT[m] > STRICT[cur[k]]:
                        cur[k] = m
            rules = (g.get("rules") or "").strip()
            if rules:
                for a in g.get("agents") or []:
                    prev = x["agent_rules"].get(a)
                    x["agent_rules"][a] = f"{prev}\n{rules}" if prev and rules not in prev else rules
    out = {}
    for gid, x in members.items():
        perms = fold_perms(x["perm_rows"])
        perms["tokens"] = {k: v for k, v in x["token_rows"].items() if v}
        tokens = []
        for t in x["tokens"].values():
            tok = {"id": t["id"], "name": t["name"]}
            if sorted(t["agents"]) != sorted(x["agents"]):
                tok["agents"] = t["agents"]
            tokens.append(tok)
        out[gid] = {"name": x["name"], "agents": x["agents"], "full_history": x["full_history"],
                    "addresses": x["addresses"], "tokens": tokens, "rules": "", "agent_rules": x["agent_rules"],
                    "permissions": perms, "migrated_from_groups": x["groups"]}
    return out


def agent_named(g: dict, text: str) -> str | None:
    """The one agent of the group the text names best (its key words, e.g. "lackner", "docker", "red wagon")."""
    w = set(words(text))
    best, score, tie = None, 0, False
    for a in g.get("agents") or []:
        parts = [p for p in words(a) if len(p) >= 3]
        s = sum(1 for p in parts if p in w)
        if s > score:
            best, score, tie = a, s, False
        elif s and s == score:
            tie = True
    return None if tie or not score else best


class Plan:
    def __init__(self):
        self.copies: list[tuple[str, dict, dict]] = []   # (target thread, source row as dict, new data)
        self.dups: dict[str, int] = {}
        self.dup_map: dict[int, int] = {}
        self.moved: dict[str, int] = {}
        self.archived: dict[str, list[dict]] = {}


def existing(c, thread: str) -> tuple[dict, set]:
    """Text -> [ts] of the project thread's messages/notices, and the (thread, id) pairs already migrated in."""
    texts: dict[str, list[tuple[float, int]]] = {}
    done = set()
    for r in c.execute("SELECT id, ts, data FROM app_events WHERE thread=? AND kind IN ('message','notice')",
                       (thread,)):
        try:
            d = json.loads(r["data"] or "{}")
        except ValueError:
            continue
        texts.setdefault(norm(d.get("text") or ""), []).append((r["ts"], r["id"]))
        mf = d.get("migrated_from")
        if isinstance(mf, dict):
            done.add((mf.get("thread"), mf.get("id")))
    return texts, done


def new_data(g: dict, d: dict, kind: str, src_thread: str, src_id: int, single: str | None) -> dict:
    out = dict(d)
    out.pop("mirror_of", None)
    out["migrated_from"] = {"thread": src_thread, "id": src_id}
    out.setdefault("source", "group")
    a = d.get("actor") if isinstance(d.get("actor"), dict) else {}
    guest = str(a.get("id")) if a.get("type") == "guest" else str(a.get("guest_id")) if a.get(
        "type") == "guest_agent" else None
    if kind == "message":
        if guest:
            out["guest_id"] = guest
            out["to"] = "people" if d.get("to") == "room" and d.get("addresses") else "agent"
        else:
            out.pop("to", None)
            if single:
                out["guest_turn"] = {"guest_id": single, "turn": None}
    elif single:
        out["guest_id"] = single
    return out


def plan_messages(c, groups: list[dict]) -> Plan:
    pl = Plan()
    cache: dict[str, tuple[dict, set]] = {}

    def target_ok(target: str, row, d) -> bool:
        if target not in cache:
            cache[target] = existing(c, target)
        texts, done = cache[target]
        if (row["thread"], row["id"]) in done:
            return False
        t = norm(d.get("text") or "")
        hit = [(ts, i) for ts, i in texts.get(t, []) if abs(ts - row["ts"]) <= DUP_WINDOW] if t else []
        if d.get("mirror_of") or hit:
            pl.dups[target] = pl.dups.get(target, 0) + 1
            if hit and hit[0][1] is not None:
                pl.dup_map[row["id"]] = hit[0][1]
            elif d.get("mirror_of"):
                pl.dup_map[row["id"]] = int(d["mirror_of"])
            return False
        texts.setdefault(t, []).append((row["ts"], None))   # a later identical row in the source is a dup
        return True

    for g in groups:
        members = [str(m["id"]) for m in g.get("members") or []]
        single = members[0] if len(members) == 1 else None
        room = "group:" + g["id"]
        # the guests' conversations with each agent
        for r in c.execute("SELECT thread FROM app_events WHERE thread LIKE ? GROUP BY thread", (room + "/%",)):
            p = r["thread"][len(room) + 1:]
            target = "project:" + p
            for row in c.execute("SELECT * FROM app_events WHERE thread=? AND kind IN ('message','notice') ORDER BY "
                                 "id", (r["thread"],)).fetchall():
                d = json.loads(row["data"] or "{}")
                if target_ok(target, row, d):
                    pl.copies.append((target, dict(row), new_data(g, d, row["kind"], row["thread"], row["id"],
                                                                  single)))
                    pl.moved[target] = pl.moved.get(target, 0) + 1
        # the room
        prev: str | None = None
        last_t = 0.0
        dflt = g.get("default_agent") or ((g.get("agents") or [None])[0] if len(g.get("agents") or []) == 1 else None)
        for row in c.execute("SELECT * FROM app_events WHERE thread=? AND kind IN ('message','notice') ORDER BY id",
                             (room,)).fetchall():
            d = json.loads(row["data"] or "{}")
            a = d.get("actor") if isinstance(d.get("actor"), dict) else {}
            to = d.get("to")
            recent = prev if prev and prev != "__archive__" and row["ts"] - last_t < REPLY_WINDOW else None
            if row["kind"] == "notice" or a.get("type") == "aetheris":
                agent = prev   # follows the message before it (Aetheris answers the question before)
            elif isinstance(to, str) and to and to not in ("room", "aetheris", "agents"):
                agent = to   # addressed to an agent (one that has since left the group too)
            elif to == "aetheris":   # a talk with the room's own Aetheris: no agent's unless it names one
                agent = agent_named(g, d.get("text") or "") or "__archive__"
            elif a.get("type") == "agent" and a.get("id"):
                agent = a["id"]
            else:
                agent = agent_named(g, d.get("text") or "") or recent or dflt
            prev, last_t = agent, row["ts"]
            if agent == "__archive__" or not agent:
                prev = "__archive__"
                for m in members or ["unknown"]:
                    pl.archived.setdefault(m, []).append({"id": row["id"], "ts": row["ts"], "kind": row["kind"],
                                                          "group": g["id"], "data": d})
                continue
            target = "project:" + agent
            if target_ok(target, row, d):
                pl.copies.append((target, dict(row), new_data(g, d, row["kind"], room, row["id"], single)))
                pl.moved[target] = pl.moved.get(target, 0) + 1
    return pl


def run(db: Path, apply: bool, full_history, archive_dir: Path, purge_archived: bool,
        include_archived: list[str] | None = None) -> dict:
    """include_archived: ids of archived groups to migrate like live ones (rooms the owner deleted in the app
    before this migration existed: their guests, tokens and history must not be stranded)."""
    c = sqlite3.connect(str(db))
    c.row_factory = sqlite3.Row
    c.execute(GUESTS_DDL)
    live, archived = load_groups(c)
    inc = set(include_archived or [])
    live = live + [g for g in archived if g["id"] in inc]
    archived = [g for g in archived if g["id"] not in inc]
    guests = build_guests(live, full_history)
    have = {r["id"] for r in c.execute("SELECT id FROM guests WHERE archived IS NULL")}
    pl = plan_messages(c, live)
    rep = {"db": str(db), "applied": apply, "groups": [g["id"] for g in live],
           "archived_groups": [g["id"] for g in archived],
           "guests": {gid: {"name": s["name"], "agents": s["agents"], "full_history": s["full_history"],
                            "addresses": [a["id"] for a in s["addresses"]],
                            "tokens": [f"{t['id']} ({t['name']})" for t in s["tokens"]],
                            "permissions": s["permissions"], "status": "exists, kept" if gid in have else "new"}
                      for gid, s in guests.items()},
           "tokens_kept": sorted({t["id"] for s in guests.values() for t in s["tokens"]}),
           "messages_moved": dict(sorted(pl.moved.items())), "skipped_duplicates": dict(sorted(pl.dups.items())),
           "archived_leftovers": {k: [{"id": x["id"], "group": x["group"],
                                       "preview": norm(x["data"].get("text") or "")[:80]} for x in v]
                                  for k, v in pl.archived.items()},
           "room_events_deleted": c.execute("SELECT COUNT(*) FROM app_events WHERE thread LIKE 'group:%'").fetchone()[0]}
    if not apply:
        c.close()
        return rep
    now = time.time()
    idmap = {}
    try:
        r = c.execute("SELECT v FROM kv WHERE k=?", (ID_MAP_KEY,)).fetchone()
        idmap = json.loads(r["v"]) if r else {}
    except sqlite3.OperationalError:
        pass
    with c:
        for gid, s in guests.items():
            if gid in have:
                continue
            c.execute("INSERT OR REPLACE INTO guests(id,name,snapshot,created,updated,archived) VALUES(?,?,?,?,?,NULL)",
                      (gid, s["name"], json.dumps(s, separators=(",", ":")), now, now))
        for target, row, data in pl.copies:
            cur = c.execute("INSERT INTO app_events(ts,thread,kind,turn,data) VALUES(?,?,?,?,?)",
                            (row["ts"], target, row["kind"], None, json.dumps(data, separators=(",", ":"))))
            idmap[str(row["id"])] = cur.lastrowid
        for old, new in pl.dup_map.items():
            idmap.setdefault(str(old), new)
        c.execute("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                  (ID_MAP_KEY, json.dumps(idmap)))
        for g in live + archived:
            c.execute("DELETE FROM app_events WHERE thread=? OR thread LIKE ?", ("group:" + g["id"],
                                                                                 "group:" + g["id"] + "/%"))
            c.execute("DELETE FROM history WHERE key=?", ("group:" + g["id"],))
            c.execute("UPDATE group_turns SET status='cancelled', updated=? WHERE group_id=? AND status IN "
                      "('queued','approval','running')", (now, g["id"]))
            c.execute("UPDATE questions SET status='cancelled', answered=? WHERE group_id=? AND status='pending'",
                      (now, g["id"]))
            c.execute("DELETE FROM groups WHERE id=?", (g["id"],))
        if purge_archived:
            c.execute("DELETE FROM app_events WHERE thread LIKE 'group-archived:%'")
        c.execute("INSERT INTO audit(ts,actor,action,detail) VALUES(?,?,?,?)",
                  (now, "migration", "group:rooms_migrated", json.dumps({"group_id": None, "actor": "migration",
                   "detail": json.dumps({k: rep[k] for k in ("groups", "messages_moved", "skipped_duplicates",
                                                             "tokens_kept")})[:2000]})))
    if pl.archived:
        archive_dir.mkdir(parents=True, exist_ok=True)
        files = []
        for gid, items in pl.archived.items():
            f = archive_dir / f"guest-{gid}-room-leftovers-{int(now)}.json"
            f.write_text(json.dumps({"guest": gid, "note": "room messages tied to no agent (rooms removed "
                                     "2026-12-24)", "messages": items}, indent=1))
            files.append(str(f))
        rep["archive_files"] = files
    c.close()
    return rep


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", type=Path, default=None)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--full-history", default=None, help="group ids (comma-separated) or 'all'; default: config")
    ap.add_argument("--archive-dir", type=Path, default=None)
    ap.add_argument("--purge-archived", action="store_true")
    ap.add_argument("--include-archived", default="", help="archived group ids (comma-separated) to migrate too")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    db = (a.db or default_db()).expanduser()
    if not db.exists():
        print(f"no database at {db}", file=sys.stderr)
        return 2
    fh = (True if a.full_history == "all" else [x for x in a.full_history.split(",") if x]) \
        if a.full_history is not None else config_full_history()
    rep = run(db, a.apply, fh, (a.archive_dir or db.parent / "archive" / "rooms").expanduser(), a.purge_archived,
              [x for x in a.include_archived.split(",") if x])
    if a.json:
        print(json.dumps(rep, indent=1))
        return 0
    print(("APPLIED" if a.apply else "DRY RUN (nothing changed; --apply to do it)") + f": {db}")
    print(f"groups: {', '.join(rep['groups']) or '(none)'}; archived groups: {', '.join(rep['archived_groups']) or '-'}")
    for gid, s in rep["guests"].items():
        print(f"guest {gid} {s['name']} [{s['status']}]: agents {', '.join(s['agents'])}; full history "
              f"{', '.join(s['full_history']) or '-'}; addresses {', '.join(s['addresses'])}; tokens "
              f"{', '.join(s['tokens']) or '-'}; permissions {json.dumps(s['permissions'])}")
    print(f"tokens kept (ids): {', '.join(rep['tokens_kept']) or '-'}")
    print("messages moved: " + (", ".join(f"{k} {v}" for k, v in rep["messages_moved"].items()) or "none"))
    print("skipped duplicates: " + (", ".join(f"{k} {v}" for k, v in rep["skipped_duplicates"].items()) or "none"))
    for gid, items in rep["archived_leftovers"].items():
        print(f"archived for guest {gid} ({len(items)}):")
        for x in items:
            print(f"  #{x['id']} ({x['group']}): {x['preview']}")
    print(f"room events deleted: {rep['room_events_deleted']}")
    for f in rep.get("archive_files", []):
        print(f"archive file: {f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
