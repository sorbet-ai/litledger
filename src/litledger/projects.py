"""Projects: listing them, and moving works from one project to another together with what the project added to them
(why, read depth, citekey, project tags, notes, reading log, and the entities, links, curricula and maps that only
concern the moved works). The library's own records (works, text, library-wide tags and entities) are shared and stay."""
from __future__ import annotations

from . import tags as tagmod
from .db import Actor, Tx, now
from .ids import is_work_id
from .ledger import Ledger
from .works import _deeper_read, ensure_project, require_work

CHUNK = 500  # ids per statement, well under SQLite's variable limit


def _chunks(ids: list[str]):
    for i in range(0, len(ids), CHUNK):
        part = ids[i:i + CHUNK]
        yield part, ",".join("?" * len(part))


def _select(tx: Tx, src: str, refs: list[str], all_tags, any_tags, not_tags) -> list[str]:
    """Ids of the live works in `src` named by refs, or matching the tag expression."""
    if refs:
        ids = list(dict.fromkeys(require_work(tx.conn, ref, src)["id"] for ref in refs))
        live: set[str] = set()
        for part, marks in _chunks(ids):
            live |= {r[0] for r in tx.execute(f"SELECT work_id FROM project_works WHERE project=? AND removed_at IS NULL "
                                              f"AND work_id IN ({marks})", (src, *part))}
        missing = [ref for ref, wid in zip(refs, ids) if wid not in live]
        if missing:
            raise LookupError(f"not in project {src}: {', '.join(missing[:10])}")
        return ids
    cond, params = tagmod.filter_sql(src, all_tags, any_tags, not_tags, column="pw.work_id")
    return [r[0] for r in tx.execute(f"SELECT pw.work_id FROM project_works pw WHERE pw.project=? AND pw.removed_at IS NULL "
                                     f"AND {cond} ORDER BY pw.added_at", (src, *params))]


def _move_state(tx: Tx, src: str, dst: str, ids: list[str], stamp: str) -> int:
    """project_works rows: why, read depth and citekey follow the work. Returns how many were already in `dst`
    (those keep their own why and citekey, and the deeper read)."""
    merged = 0
    for part, marks in _chunks(ids):
        rows = tx.execute(f"SELECT * FROM project_works WHERE project=? AND work_id IN ({marks})", (src, *part)).fetchall()
        for row in rows:
            wid, key = row["work_id"], row["citekey_override"]
            if key and tx.execute("SELECT 1 FROM project_works WHERE project=? AND citekey_override=? AND work_id!=?",
                                  (dst, key, wid)).fetchone():
                key = None  # taken by another work there
            there = tx.execute("SELECT * FROM project_works WHERE project=? AND work_id=?", (dst, wid)).fetchone()
            if there and not there["removed_at"]:
                merged += 1
                tx.execute("UPDATE project_works SET why=?, read_depth=?, citekey_override=? WHERE project=? AND work_id=?",
                           (there["why"] or row["why"], _deeper_read(there["read_depth"], row["read_depth"]),
                            there["citekey_override"] or key, dst, wid))
            elif there:
                tx.execute("UPDATE project_works SET added_by=?, added_at=?, why=?, read_depth=?, citekey_override=?, removed_at=NULL "
                           "WHERE project=? AND work_id=?", (row["added_by"], row["added_at"], row["why"], row["read_depth"], key, dst, wid))
            else:
                tx.execute("INSERT INTO project_works(project,work_id,added_by,added_at,why,read_depth,citekey_override) "
                           "VALUES(?,?,?,?,?,?,?)", (dst, wid, row["added_by"], row["added_at"], row["why"], row["read_depth"], key))
        tx.execute(f"UPDATE project_works SET removed_at=? WHERE project=? AND work_id IN ({marks})", (stamp, src, *part))
    return merged


def _move_taggings(tx: Tx, src: str, dst: str, target_type: str, ids: list[str], stamp: str) -> int:
    """Project tags on the targets: the same-named tag in `dst` (made when missing, with its description and colour)
    gets them, with who tagged and when. Library-wide tags apply everywhere and need nothing."""
    moved, tag_ids = 0, {}
    for part, marks in _chunks(ids):
        rows = tx.execute(f"SELECT g.*, t.name, t.description, t.color FROM taggings g JOIN tags t ON t.id=g.tag_id "
                          f"WHERE g.project=? AND g.target_type=? AND g.removed_at IS NULL AND t.archived_at IS NULL "
                          f"AND g.target_id IN ({marks})", (src, target_type, *part)).fetchall()
        for r in rows:
            if r["name"] not in tag_ids:
                tag_id, created = tagmod.ensure_tag(tx, dst, r["name"], "project", r["description"])
                if created and r["color"]:
                    tx.execute("UPDATE tags SET color=? WHERE id=?", (r["color"], tag_id))
                tag_ids[r["name"]] = (tag_id, tx.execute("SELECT project FROM tags WHERE id=?", (tag_id,)).fetchone()["project"])
            tag_id, tag_project = tag_ids[r["name"]]
            tx.execute("INSERT INTO taggings(tag_id,target_type,target_id,project,principal_id,agent,at) VALUES(?,?,?,?,?,?,?) "
                       "ON CONFLICT(tag_id,target_type,target_id,project) DO UPDATE SET removed_at=NULL",
                       (tag_id, target_type, r["target_id"], tag_project, r["principal_id"], r["agent"], r["at"]))
            moved += 1
        tx.execute(f"UPDATE taggings SET removed_at=? WHERE project=? AND target_type=? AND removed_at IS NULL "
                   f"AND target_id IN ({marks})", (stamp, src, target_type, *part))
    return moved


def _move_knowledge(tx: Tx, src: str, dst: str, moved: set[str]) -> tuple[list[str], int, int]:
    """Entities and links of `src` that only concern moved works go with them. An entity moves when it is linked to a
    moved work and to no work staying behind; a link moves when it touches something moved and nothing that stays.
    Returns (entity ids moved, links moved, links left behind)."""
    staying = {r[0] for r in tx.execute("SELECT work_id FROM project_works WHERE project=? AND removed_at IS NULL", (src,))}
    entities = {r[0] for r in tx.execute("SELECT id FROM entities WHERE project=?", (src,))}
    links = tx.execute("SELECT id, source, target FROM links WHERE project=? AND retracted_at IS NULL", (src,)).fetchall()
    near: dict[str, set[str]] = {}
    for link in links:
        for a, b in ((link["source"], link["target"]), (link["target"], link["source"])):
            if a in entities:
                near.setdefault(a, set()).add(b)
    going = sorted(e for e, others in near.items() if others & moved and not others & staying)
    moved_all = moved | set(going)
    anchored = staying | (entities - set(going))
    take = [link["id"] for link in links if {link["source"], link["target"]} & moved_all
            and not {link["source"], link["target"]} & anchored]
    left = sum(1 for link in links if {link["source"], link["target"]} & moved_all and {link["source"], link["target"]} & anchored)
    for part, marks in _chunks(going):
        tx.execute(f"UPDATE entities SET project=? WHERE id IN ({marks})", (dst, *part))
    for part, marks in _chunks(take):
        tx.execute(f"UPDATE links SET project=? WHERE id IN ({marks})", (dst, *part))
    return going, len(take), left


def _move_notes(tx: Tx, src: str, dst: str, subjects: list[str]) -> list[str]:
    note_ids: list[str] = []
    for part, marks in _chunks(subjects):
        note_ids += [r[0] for r in tx.execute(f"SELECT id FROM notes WHERE project=? AND subject IN ({marks})", (src, *part))]
    for part, marks in _chunks(note_ids):
        tx.execute(f"UPDATE notes SET project=? WHERE id IN ({marks})", (dst, *part))
        tx.execute(f"UPDATE notes_fts SET project=? WHERE note_id IN ({marks})", (dst, *part))
    return note_ids


def _move_collections(tx: Tx, src: str, dst: str, moved: set[str]) -> tuple[list[str], list[str]]:
    """Curricula and maps whose works have all moved follow them (ones mixing moved and staying works stay)."""
    curricula, maps = [], []
    for c in tx.execute("SELECT id FROM curricula WHERE project=? AND deleted_at IS NULL", (src,)).fetchall():
        works = {r[0] for r in tx.execute("SELECT work_id FROM curriculum_parts WHERE curriculum_id=? AND work_id IS NOT NULL", (c["id"],))}
        if works and works <= moved:
            tx.execute("UPDATE curricula SET project=? WHERE id=?", (dst, c["id"]))
            curricula.append(c["id"])
    for m in tx.execute("SELECT id FROM maps WHERE project=? AND deleted_at IS NULL", (src,)).fetchall():
        works = {r[0] for r in tx.execute("SELECT ref FROM map_nodes WHERE map_id=? AND deleted_at IS NULL", (m["id"],)) if is_work_id(r[0])}
        if works and works <= moved:
            tx.execute("UPDATE maps SET project=? WHERE id=?", (dst, m["id"]))
            maps.append(m["id"])
    return curricula, maps


def move_works(lg: Ledger, actor: Actor, src: str, dst: str, refs: list[str] | None = None, all_tags=None, any_tags=None,
               not_tags=None, dry_run: bool = False) -> dict:
    """Move works from `src` to `dst` in one transaction, selected by refs or by a tag expression (one of the two).
    dry_run counts what would move and changes nothing."""
    if not dst:
        raise ValueError("`to` required: the project to move the works into")
    if dst == src:
        raise ValueError(f"the works are already in {src}; pass project=<where they are now> and to=<where they should go>")
    if not actor.may_use(dst):
        raise PermissionError(f"this sign-in may only use: {', '.join(actor.projects or ())}")
    refs = [str(r) for r in refs or []]
    if bool(refs) == bool(all_tags or any_tags or not_tags):
        raise ValueError("say which works to move: either works (citekeys or ids) or tags (a, a|b, -a, ns:*), not both")
    with lg.db.tx(actor) as tx:
        ids = _select(tx, src, refs, all_tags, any_tags, not_tags)
        out = {"from": src, "to": dst, "works": len(ids), "merged": 0, "notes": 0, "taggings": 0, "entities": 0, "links": 0,
               "links_left": 0, "curricula": [], "maps": []}
        if not ids or dry_run:
            if ids:
                for part, marks in _chunks(ids):
                    out["notes"] += tx.execute(f"SELECT count(*) FROM notes WHERE project=? AND subject IN ({marks})",
                                               (src, *part)).fetchone()[0]
            return out
        stamp = now()
        ensure_project(tx, dst)
        out["merged"] = _move_state(tx, src, dst, ids, stamp)
        moved = set(ids)
        entities, out["links"], out["links_left"] = _move_knowledge(tx, src, dst, moved)
        out["entities"] = len(entities)
        note_ids = _move_notes(tx, src, dst, ids + entities)
        out["notes"] = len(note_ids)
        out["taggings"] = (_move_taggings(tx, src, dst, "work", ids, stamp) + _move_taggings(tx, src, dst, "note", note_ids, stamp)
                           + _move_taggings(tx, src, dst, "entity", entities, stamp))
        for part, marks in _chunks(ids):
            tx.execute(f"UPDATE reading_log SET project=? WHERE project=? AND work_id IN ({marks})", (dst, src, *part))
        out["curricula"], out["maps"] = _move_collections(tx, src, dst, moved)
        counts = {k: v for k, v in out.items() if k not in ("from", "to") and v}
        tx.log("project.move", {"to": dst, **counts, "work_ids": ids}, project=src)
        tx.log("project.move", {"from": src, **counts, "work_ids": ids}, project=dst)
    return out
