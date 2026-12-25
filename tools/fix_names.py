"""Rename the folders and files that 1.7.0 and 1.8.0 saved under garbled names
(emoji, accents and styled letters read with the wrong encoding).

Only touches the imported folders recorded in the destination and the files the
plugin's queue knows about.  Nothing is overwritten or deleted.  Run it where the
plugin runs, when no import is active, and before Stash scans the folders:

    python tools/fix_names.py DESTINATION          # report only
    python tools/fix_names.py DESTINATION --go     # rename
"""

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import mega_import as mi  # noqa: E402


def _name(conn, handle):
    r = conn.execute("SELECT name FROM nodes WHERE handle=?", (handle,)).fetchone()
    return r["name"] if r else None


def _save(path, data):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _fix_folders(root, conn, q, go):
    path = root / mi._FOLDER_MAP
    known = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    taken = {n.casefold() for n in known} | {p.name.casefold() for p in root.iterdir()}
    count = 0
    for old, handle in list(known.items()):
        real = _name(conn, handle)
        base = mi._safe_dirname(real) if real else old
        # Only names that come from the wrong reading, "(2)" included.
        # Those versions used NFC: with NFKC, "\u00b2" would become "2" and not match.
        garbled = mi._safe_dirname((real or "").encode("utf-8", "replace").decode("latin-1"), "NFC")
        if base == garbled or not (old == garbled or old.startswith(garbled + " (")) or not (root / old).is_dir():
            continue
        new, n = base, 2
        while new.casefold() in taken:
            new, n = f"{base} ({n})", n + 1
        taken.add(new.casefold())
        count += 1
        if not go:
            continue
        os.rename(root / old, root / new)
        known = {(new if k == old else k): v for k, v in known.items()}
        _save(path, known)
        for it in q["items"]:
            if it.get("scan_path") == str(root / old):
                it["dest"] = str(root / new / Path(it["dest"]).relative_to(root / old))
                it["scan_path"] = str(root / new)
        mi._save_queue(q)
    return count


def _fix_files(root, conn, q, go):
    count = skipped = 0
    for it in q["items"]:
        real = _name(conn, it.get("handle"))
        if it.get("status") != "ok" or it.get("dest_root") != str(root) or not it.get("saved_as") or not real:
            continue
        want = mi._slugify_filename(real)
        garbled = mi._slugify_filename(real.encode("utf-8", "replace").decode("latin-1"))
        if want == garbled or it.get("dest_filename") or it["saved_as"] == want:
            continue
        stem, dot, ext = want.rpartition(".")
        with_id = f"{stem}_{it['handle']}.{ext}" if dot else f"{want}_{it['handle']}"
        if it["saved_as"] == with_id:
            continue
        src = Path(it["dest"]) / it["saved_as"]
        dst = next((d for d in (src.with_name(want), src.with_name(with_id)) if not d.exists()), None)
        if not src.exists() or dst is None:
            skipped += 1
            continue
        count += 1
        if go:
            os.rename(src, dst)
            it["fname"] = it["saved_as"] = dst.name
    if go:
        mi._save_queue(q)
    return count, skipped


def fix(root, conn, go):
    root = Path(root).resolve()
    with mi._publish_lock(mi._queue_lock_dir()):
        q = mi._load_queue()
        if any(i.get("status") in ("pending", "downloading", "paused") for i in q["items"]):
            sys.exit("An import is still active: nothing was changed.")
        folders = _fix_folders(root, conn, q, go)
        files, skipped = _fix_files(root, conn, q, go)
    return {"folders": folders, "files": files, "skipped": skipped}


def main(argv):
    if not argv or argv[0].startswith("-"):
        sys.exit(__doc__)
    go = "--go" in argv
    conn = mi._get_tree(mi._get_mega())
    try:
        done = fix(argv[0], conn, go)
    finally:
        conn.close()
    print(("Renamed" if go else "To rename") + ": {folders} folder(s), {files} file(s). "
          "Left as they are: {skipped} (missing, or the name is taken)".format(**done))


if __name__ == "__main__":
    main(sys.argv[1:])
