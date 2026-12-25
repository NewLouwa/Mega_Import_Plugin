"""Download again the files that versions before 1.6.2 overwrote.

Those versions saved every file in one folder, so two different MEGA files with
the same name replaced each other.  This reads the queue file of that import and
queues the lost ones again, under "<name>_<MEGA handle>.<ext>".  It never
replaces a file.  Run it where the plugin runs (inside the Stash container):

    python tools/recover_overwritten.py OLD_mega_queue.json          # report only
    python tools/recover_overwritten.py OLD_mega_queue.json --go     # download
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import mega_import as mi  # noqa: E402


def lost_files(items):
    """[(lost item, item whose content is on disk)], one entry per lost file."""
    groups = {}
    for it in items:
        if it.get("status") == "ok" and it.get("saved_as") and it.get("handle"):
            groups.setdefault((it["dest"], it["saved_as"].lower()), []).append(it)
    pairs, kept = {}, set()
    for group in groups.values():
        group.sort(key=lambda i: i.get("finished_at") or 0)
        winner = group[-1]
        kept.add(winner["handle"])
        for it in group[:-1]:
            if it["handle"] != winner["handle"]:
                pairs[it["handle"]] = (it, winner)
    return [p for h, p in pairs.items() if h not in kept]


def own_name(item):
    stem, dot, ext = item["saved_as"].rpartition(".")
    if not dot:
        stem, ext = item["saved_as"], ""
    tail = f"_{item['handle']}" + (f".{ext}" if ext else "")
    return stem[:200 - len(tail)] + tail


def plan(items, conn):
    """(queue items to download, {reason: count} for the others)"""
    def node(handle):
        r = conn.execute("SELECT * FROM nodes WHERE handle=? AND type=0", (handle,)).fetchone()
        return r, (json.loads(r["node_json"]).get("a") or {}).get("c") if r else None

    todo, skipped = [], {}
    for it, winner in lost_files(items):
        row, print_ = node(it["handle"])
        target = Path(it["dest"]) / own_name(it)
        why = None
        if row is None:
            why = "no longer on MEGA"
        elif print_ and row["size"] == winner["size"] and print_[:21] == (node(winner["handle"])[1] or "")[:21]:
            why = "same content as the file that was kept"  # MEGA's own checksum
        elif target.exists():
            why = "already recovered" if target.stat().st_size == row["size"] else "name taken by another file"
        if why:
            skipped[why] = skipped.get(why, 0) + 1
            continue
        todo.append({
            "handle": it["handle"], "path": row["path"], "size": row["size"],
            "dest": it["dest"], "dest_root": it["dest"], "scan_path": it["dest"],
            "dest_filename": None, "fname": target.name, "add_library": False,
            "status": "pending", "error": None, "saved_as": None, "added_at": mi._now(),
        })
    return todo, skipped


def queue(todo):
    with mi._publish_lock(mi._queue_lock_dir()):
        q = mi._load_queue()
        waiting = {(i.get("handle"), i.get("fname")) for i in q["items"] if i.get("status") in ("pending", "downloading", "paused")}
        todo = [i for i in todo if (i["handle"], i["fname"]) not in waiting]
        n = int(q.get("next_id") or 0)
        for k, it in enumerate(todo):
            it["id"] = f"{int(mi._now())}-{n + k}"
        q["next_id"] = n + len(todo)
        q["items"].extend(todo)
        mi._save_queue(q)
    return len(todo)


def main(argv):
    if not argv or argv[0].startswith("-"):
        sys.exit(__doc__)
    items = json.loads(Path(argv[0]).read_text(encoding="utf-8"))["items"]
    conn = mi._get_tree(mi._get_mega())
    try:
        todo, skipped = plan(items, conn)
    finally:
        conn.close()
    total = sum(i["size"] or 0 for i in todo)
    print(f"To download: {len(todo)} file(s), {total} bytes")
    for why, n in sorted(skipped.items()):
        print(f"Left out: {n} ({why})")
    if not todo:
        return
    short = next(filter(None, (mi._space_short(d, total) for d in {i["dest"] for i in todo})), None)
    if short:
        sys.exit(short)
    if "--go" in argv:
        print(f"Queued: {queue(todo)}. Worker: {mi._ensure_worker({})}")
        print("When it is done, start a scan in Stash to see the files.")


if __name__ == "__main__":
    main(sys.argv[1:])
