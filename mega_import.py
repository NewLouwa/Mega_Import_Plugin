#!/usr/bin/env python3
"""
MEGA Import Plugin — backend (mega.py edition).

Replaces MEGAcmd with the mega.py library (pip install mega.py), which works
on Alpine Linux containers and needs no native binaries.

Hashcash PoW
------------
MEGA's API returns HTTP 402 when it wants the client to prove it is not a bot.
The response carries an "X-Hashcash: 1:<easiness>:<ts>:<b64token>" header.
The client must find a 4-byte nonce such that

    SHA-256([nonce_be] + [token_bytes × 262144])[0:4] ≤ threshold(easiness)

and retry the request with "X-Hashcash: 1:<token>:<solved_prefix_b64>".
This module implements the solver in pure Python + hashlib (multithreaded,
since hashlib releases the GIL for large updates).

Protocol
--------
Reads one JSON document from stdin.

  Standalone (testing):
    {"action": "list", "path": "/"}

  From Stash (plugin task wraps args):
    {"args": {"action": "list", "path": "/"}, "server_connection": {...}}

Always writes {"output": <result|null>, "error": <null|"message">} to stdout.
This format works with Stash's runPluginOperation (v0.25+): Stash returns
output.output directly to the JS caller and turns output.error into a
GraphQL error.

Session persistence
-------------------
The Python process is spawned fresh for every plugin call.  We persist the
MEGA session (SID + master-key) in a temp file so repeated calls don't need
to re-authenticate.  The session_token returned by `login` is a base64 JSON
blob of those same fields — the JS can store it in sessionStorage and pass it
back to authenticate without a password.

Actions
-------
  check                              -> {"version": "mega.py X.Y.Z"}
  whoami                             -> {"email": "…"} | {"email": null}
  login  {email, password, mfa?}     -> {"email": "…", "session_token": "…"}
  login  {session_token}             -> {"email": "…", "session_token": "…"}
  logout                             -> {}
  list   {path}                      -> [{type, name, size, path}, …]
  find   {query, path?}              -> [{type, name, path}, …]
  download {paths, dest?}            -> {dest, items: [{path, status, error?}]}
"""

import base64
import json
import os
import random
import sys
import threading
import concurrent.futures as _futures
from pathlib import Path

# Vendored dependencies.  Where mega.py / pycryptodome / requests can't be
# pip-installed system-wide (e.g. the Alpine Stash container), they're bundled
# in a `_vendor/` dir next to this file.  Put it on sys.path BEFORE any
# third-party import below, so the same code runs whether deps are vendored or
# system-installed.  No-op when `_vendor/` is absent (system deps).
try:
    _VENDOR = Path(__file__).resolve().parent / "_vendor"
    if _VENDOR.is_dir() and str(_VENDOR) not in sys.path:
        sys.path.insert(0, str(_VENDOR))
except Exception:
    pass

# Stash captures the plugin subprocess's stderr through a pipe, which makes
# Python block-buffer it — so progress lines (e.g. the multi-minute "Solving
# hashcash…") only surface when the process exits, making a slow login look
# frozen.  Force line buffering so every [mega-import] line appears live.
try:
    sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass

# The args JSON arrives on stdin as UTF-8, but on Windows Python defaults stdin
# to the locale codec (cp1252) for a pipe — which mangles non-ASCII names
# (e.g. an emoji folder "🔞 …" → "Ã°ÂŸÂ”Âž …") so path lookups miss.  Force UTF-8.
try:
    sys.stdin.reconfigure(encoding="utf-8")
except Exception:
    pass

# ---------------------------------------------------------------------------
# Compatibility: asyncio.coroutine was removed in Python 3.11.
# tenacity ≤ 5.x (and some older mega.py deps) still use it at import time.
# Patch it back in as a no-op decorator so the import doesn't crash.
# ---------------------------------------------------------------------------
import asyncio as _asyncio
if not hasattr(_asyncio, "coroutine"):
    _asyncio.coroutine = lambda f: f

# ---------------------------------------------------------------------------
# Force IPv4 for all requests/urllib3 calls.
# Many Docker/container setups have no IPv6 routing: DNS resolves MEGA's API
# to IPv6 first, the TCP connect hangs (no RST, just silence), and the login
# blocks for 120 s before timing out.  Forcing AF_INET bypasses that.
# ---------------------------------------------------------------------------
import socket as _socket
try:
    import urllib3.util.connection as _u3conn
    _u3conn.allowed_gai_family = lambda: _socket.AF_INET
except Exception:
    pass  # urllib3 not yet installed — noop, mega.py import will fail later anyway

# ---------------------------------------------------------------------------
# MEGA base64 helpers.
# MEGA uses a modified base64 alphabet: A-Za-z0-9 then '-' then '_'
# (URL-safe variant, no padding characters).
# ---------------------------------------------------------------------------
_M64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
_M64_MAP = {c: i for i, c in enumerate(_M64)}
_M64_MAP['+'] = 62   # accept standard base64 '+' as alias for '-'
_M64_MAP['/'] = 63   # accept standard base64 '/' as alias for '_'


def _mega_b64_decode(s: str) -> bytes:
    """Decode MEGA base64 (A-Za-z0-9-_) to bytes.  No '=' padding required."""
    s = s.rstrip("=")
    result = bytearray()
    acc, bits = 0, 0
    for c in s:
        v = _M64_MAP.get(c, -1)
        if v < 0:
            continue
        acc = (acc << 6) | v
        bits += 6
        if bits >= 8:
            bits -= 8
            result.append((acc >> bits) & 0xFF)
    return bytes(result)


def _mega_b64_encode(b: bytes) -> str:
    """Encode bytes to MEGA base64 (no '=' padding)."""
    out, acc, bits = [], 0, 0
    for byte in b:
        acc = (acc << 8) | byte
        bits += 8
        while bits >= 6:
            bits -= 6
            out.append(_M64[(acc >> bits) & 63])
    if bits:
        out.append(_M64[(acc << (6 - bits)) & 63])
    return "".join(out)


# ---------------------------------------------------------------------------
# MEGA Hashcash proof-of-work solver.
#
# When MEGA's API returns HTTP 402 it includes a response header:
#   X-Hashcash: 1:<easiness>:<timestamp>:<b64token>
#
# The client must solve a SHA-256 PoW and retry with:
#   X-Hashcash: 1:<b64token>:<solved_prefix_b64>
#
# Algorithm (from MEGA SDK src/hashcash.cpp):
#   buffer = [4-byte nonce (big-endian)] + [token_bytes repeated 262144 times]
#   Find nonce such that: struct.unpack('>I', sha256(buffer)[:4])[0] <= threshold
#   threshold = (((easiness & 63) << 1) + 1) << ((easiness >> 6) * 7 + 3)
# ---------------------------------------------------------------------------
_HC_TOKEN_BYTES = 48
_HC_REPEAT = 262144                              # 12 MB / 48 B
_HC_BUF_SIZE = 4 + _HC_REPEAT * _HC_TOKEN_BYTES  # 12,582,916 bytes


def _hc_threshold(easiness: int) -> int:
    """Max allowed first 32-bit word (big-endian) of SHA-256 for the given easiness."""
    return (((easiness & 63) << 1) + 1) << ((easiness >> 6) * 7 + 3)


def _gencash(token_b64: str, easiness: int) -> str:
    """
    Solve MEGA's hashcash PoW.
    Returns the 4-byte nonce encoded in MEGA base64.
    Uses one thread per logical CPU core; hashlib releases the GIL so threads
    run truly in parallel.
    """
    import hashlib
    import struct
    import threading

    token_bin = _mega_b64_decode(token_b64)
    if len(token_bin) != _HC_TOKEN_BYTES:
        raise MegaError(
            f"Hashcash token must be {_HC_TOKEN_BYTES} bytes, got {len(token_bin)}",
            code="bad_hashcash",
        )

    # Build the 12 MB token area (index 0..3 is the nonce slot; 4.. is the
    # token repeated 262144 times).  We only pre-build indices 4..end once.
    token_area = bytearray(_HC_BUF_SIZE)
    token_area[4 : 4 + _HC_TOKEN_BYTES] = token_bin
    filled = _HC_TOKEN_BYTES
    while filled < _HC_REPEAT * _HC_TOKEN_BYTES:
        chunk = min(filled, _HC_REPEAT * _HC_TOKEN_BYTES - filled)
        token_area[4 + filled : 4 + filled + chunk] = token_area[4 : 4 + filled]
        filled += chunk

    # Pre-slice the two fixed parts of every SHA-256 call:
    #   block0 = [4B nonce] + block0_suffix  (exactly 64 bytes — one SHA-256 block)
    #   tail   = everything from byte 64 onwards (constant for all nonces)
    block0_suffix = bytes(token_area[4:64])  # 60 bytes
    tail = bytes(token_area[64:])            # 12,582,852 bytes

    threshold = _hc_threshold(easiness)
    # PoW is the login bottleneck: every nonce attempt SHA-256-hashes the full
    # ~12 MB buffer, and login challenges routinely need tens/hundreds of
    # thousands of attempts.  hashlib releases the GIL for large updates, so
    # threads scale ~linearly with cores — use ALL of them (was capped at 8,
    # which throttled bigger hosts).  Override with MEGA_HASHCASH_THREADS.
    try:
        num_workers = int(os.environ.get("MEGA_HASHCASH_THREADS") or 0)
    except ValueError:
        num_workers = 0
    if num_workers <= 0:
        num_workers = os.cpu_count() or 4
    import time as _hc_time
    _hc_t0 = _hc_time.time()
    stop = threading.Event()
    result_holder: list = [None]
    lock = threading.Lock()

    def _worker(start: int) -> None:
        n = start
        while not stop.is_set():
            nonce_bytes = struct.pack(">I", n & 0xFFFFFFFF)
            h = hashlib.sha256()
            h.update(nonce_bytes + block0_suffix)
            h.update(tail)
            first_word, = struct.unpack(">I", h.digest()[:4])
            if first_word <= threshold:
                with lock:
                    if result_holder[0] is None:
                        result_holder[0] = _mega_b64_encode(nonce_bytes)
                stop.set()
                return
            n += num_workers
            if n > 0xFFFFFFFF * num_workers:
                stop.set()
                return

    threads = [
        threading.Thread(target=_worker, args=(i,), daemon=True)
        for i in range(num_workers)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    if result_holder[0] is None:
        raise MegaError("Hashcash PoW: nonce space exhausted", code="hashcash_failed")
    print(
        f"[mega-import] Hashcash solved in {_hc_time.time() - _hc_t0:.1f}s "
        f"using {num_workers} threads",
        file=sys.stderr,
    )
    return result_holder[0]


def _parse_hashcash_header(value: str):
    """
    Parse MEGA's X-Hashcash response header.
    Expected format: 1:<easiness>:<timestamp>:<b64token>
    Returns (token_b64, easiness) or None on failure.
    """
    parts = value.strip().split(":")
    if len(parts) != 4 or parts[0] != "1":
        return None
    try:
        easiness = int(parts[1])
        if not 0 <= easiness <= 255:
            return None
    except ValueError:
        return None
    token = parts[3]
    if len(token) != 64:
        return None
    return token, easiness


# ---------------------------------------------------------------------------
# Patch requests.Session.request to handle MEGA's HTTP 402 / Hashcash PoW.
# When MEGA returns 402 it expects the client to solve a proof-of-work and
# retry the *exact same* request with the solution in an X-Hashcash header.
# The patch is skipped gracefully if requests is not installed (e.g. during
# local unit tests that mock all network calls).
# ---------------------------------------------------------------------------
try:
    import requests as _requests
    _orig_session_request = _requests.Session.request
except ImportError:
    _requests = None  # type: ignore[assignment]
    _orig_session_request = None


def _session_request_with_hashcash(self, method, url, **kwargs):
    """Transparently handle MEGA's HTTP 402 Hashcash challenge-response."""
    resp = _orig_session_request(self, method, url, **kwargs)

    if resp.status_code == 402 and (
        "mega.co.nz" in str(url) or "mega.nz" in str(url)
    ):
        hc_val = resp.headers.get("X-Hashcash") or resp.headers.get("x-hashcash") or ""
        parsed = _parse_hashcash_header(hc_val)
        if parsed:
            token_b64, easiness = parsed
            threshold = _hc_threshold(easiness)
            avg_attempts = (2**32) // max(threshold, 1)
            print(
                f"[mega-import] Hashcash challenge: easiness={easiness} "
                f"threshold=0x{threshold:08x} ~{avg_attempts:,} attempts expected. Solving…",
                file=sys.stderr,
            )
            try:
                prefix_b64 = _gencash(token_b64, easiness)
                retry_headers = dict(kwargs.get("headers") or {})
                retry_headers["X-Hashcash"] = f"1:{token_b64}:{prefix_b64}"
                retry_kwargs = {**kwargs, "headers": retry_headers}
                resp = _orig_session_request(self, method, url, **retry_kwargs)
                print(
                    f"[mega-import] Hashcash retry → HTTP {resp.status_code}",
                    file=sys.stderr,
                )
            except Exception as e:
                print(f"[mega-import] Hashcash PoW error: {e}", file=sys.stderr)

    return resp


if _requests is not None:
    _requests.Session.request = _session_request_with_hashcash

# Use the platform temp dir (gettempdir() == /tmp on Linux, so media-vm is
# unchanged; on Windows/macOS a hardcoded "/tmp" resolves to a non-existent
# C:\tmp and the session/cache silently fail to persist).
import tempfile as _tempfile
SESSION_FILE = Path(
    os.environ.get("MEGA_SESSION_FILE")
    or (Path(_tempfile.gettempdir()) / ".mega_session.json")
)

# Default download location.  We want a path that:
#   1. Always exists / is creatable on any Stash install (Linux/macOS/Windows)
#   2. Is writable by the Stash process (the user running stash)
#   3. Survives container restarts (i.e. lives in something that's typically
#      bind-mounted in dockerized installs)
#
# Stash's config dir (`~/.stash` or wherever the YAML lives) ticks all three:
# every install has it, every install can write to it, and dockerized installs
# universally mount it as a volume so files inside persist.  The plugin folder
# itself is inside that config dir, so taking `<plugin_dir>/../mega_imports`
# lands us in `~/.stash/mega_imports/`.
#
# Override priority:
#   1. Explicit `dest` arg from the JS Settings panel
#   2. MEGA_IMPORT_DEST environment variable
#   3. <stash-config-dir>/mega_imports/  ← this default
def _default_dest():
    env = os.environ.get("MEGA_IMPORT_DEST")
    if env:
        return env
    # Plugin file lives at <stash-config>/plugins/mega_import/mega_import.py
    here = Path(__file__).resolve().parent
    # Walk up until we find the "plugins" directory; its parent is the config dir.
    p = here
    for _ in range(4):
        if p.name == "plugins":
            return str(p.parent / "mega_imports")
        p = p.parent
    # Fallback: alongside the plugin folder.
    return str(here.parent / "mega_imports")

DEFAULT_DEST = _default_dest()


class MegaError(Exception):
    def __init__(self, message, code="mega_error"):
        super().__init__(message)
        self.code = code


def _error_text(e):
    """User-facing text for an exception raised by a MEGA call."""
    text = str(e)
    if "ESID" in text:  # mega.py: "ESID, Invalid or expired user session, ..."
        return "MEGA session expired. Click Disconnect, then log in again."
    return text


# ---------------------------------------------------------------------------
# Session management — persist SID + master-key across subprocess calls.
# ---------------------------------------------------------------------------

def _session_to_token(sid, master_key):
    """Encode session credentials as a portable base64 token string.

    mega.py stores master_key as a list of 4 × uint32 (its internal AES
    key format), NOT as raw bytes.  We store exactly that list so the
    restored value can be handed back to mega.py without conversion.
    """
    if master_key is None:
        mk_serialised = []
    elif isinstance(master_key, (bytes, bytearray)):
        # Rare: caller passed raw bytes → store as plain byte list (all 0-255).
        mk_serialised = list(master_key)
    else:
        # Normal path: mega.py's list-of-uint32.
        mk_serialised = list(master_key)
    data = {"sid": sid, "mk": mk_serialised}
    return base64.b64encode(json.dumps(data, separators=(",", ":")).encode()).decode()


def _token_to_session(token):
    """Decode a session token back to (sid, master_key).

    master_key is returned in whatever format was stored — typically a
    list of uint32 as produced by mega.py's login(), which can be
    assigned directly back to Mega().master_key.
    """
    try:
        data = json.loads(base64.b64decode(token.encode()).decode())
        sid = data.get("sid") or ""
        mk_raw = data.get("mk") or []
        if not sid:
            raise ValueError("empty sid")
        # Detect format: if all values fit in a byte we stored raw bytes,
        # otherwise we stored mega.py's uint32 list — return it as-is.
        if mk_raw and max(mk_raw) <= 255:
            master_key = bytes(mk_raw)
        else:
            master_key = mk_raw or None
        return sid, master_key
    except Exception as e:
        raise MegaError(f"Invalid session token: {e}", code="bad_token")


def _save_session(sid, master_key):
    """Persist session to temp file. Returns the session token string."""
    token = _session_to_token(sid, master_key)
    try:
        SESSION_FILE.write_text(json.dumps({"token": token}))
        SESSION_FILE.chmod(0o600)
    except Exception:
        pass
    return token


def _load_saved_token():
    """Load persisted session token from temp file, or None."""
    try:
        if SESSION_FILE.exists():
            data = json.loads(SESSION_FILE.read_text())
            return data.get("token")
    except Exception:
        pass
    return None


def _make_mega(sid, master_key):
    """Create a Mega() instance from existing session credentials (no login)."""
    from mega import Mega
    m = Mega()
    m.sid = sid
    m.master_key = master_key
    m.sequence_num = random.randint(0, 0xFFFFFF)
    return m


def _get_mega():
    """Return an authenticated Mega instance from the saved session."""
    token = _load_saved_token()
    if not token:
        raise MegaError("Not logged in — please log in first", code="not_logged_in")
    try:
        sid, master_key = _token_to_session(token)
    except MegaError:
        # Corrupted or unreadable session file → treat as logged out.
        raise MegaError("Not logged in — please log in first", code="not_logged_in")
    return _make_mega(sid, master_key)


# ---------------------------------------------------------------------------
# Local SQLite tree index.
#
# mega.py.get_files() pulls the ENTIRE account node tree in one request (the
# MEGA API cannot list a single folder server-side), and on a large account
# that's hundreds of thousands of nodes — slow to fetch (minutes) AND, with the
# old flat-JSON cache, slow on *every* navigation: each plugin subprocess
# re-parsed the whole multi-hundred-MB blob and re-walked all nodes just to
# show one folder (measured ~6.7s per click on a 724k-node account).
#
# Instead we ingest the tree ONCE into a local SQLite file, then only ask MEGA
# for what changed (see _get_tree), and answer each list/find/download from indexed queries that touch only
# the rows they need — turning multi-second navigations into milliseconds.
# Structure and sizes are plaintext in the API response; names are decrypted
# once at ingest and stored, so search is a simple indexed LIKE.
# ---------------------------------------------------------------------------
_TREE_SCHEMA = """
CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE nodes (
    handle     TEXT PRIMARY KEY,
    parent     TEXT,
    type       INTEGER,
    name       TEXT,
    name_lower TEXT,
    size       INTEGER,
    path       TEXT,
    rcount     INTEGER,
    rsize      INTEGER,
    node_json  TEXT
);
CREATE INDEX idx_parent ON nodes(parent);
CREATE INDEX idx_name_lower ON nodes(name_lower);
CREATE INDEX idx_path ON nodes(path);
"""


def _read_attr(attr, key):
    """mega.py's decrypt_attr, but reading names as the UTF-8 they are.

    mega.py reads them as latin-1, so every emoji or accent came out as several
    wrong characters ("\u00f0\u0178\u02dc..." style)."""
    from mega.crypto import a32_to_str, aes_cbc_decrypt
    raw = aes_cbc_decrypt(attr, a32_to_str(key)).rstrip(b"\0")
    if raw[:6] != b'MEGA{"':
        return False
    try:
        return json.loads(raw[4:].decode("utf-8"))
    except UnicodeDecodeError:
        return json.loads(raw[4:].decode("latin-1"))


def _fix_mega_names():
    """Make mega.py itself use _read_attr."""
    import mega.mega
    mega.mega.decrypt_attr = _read_attr


def _repair_name(name):
    """Undo mega.py's latin-1 reading of a name.  A name that was right does not
    survive the round trip and is returned as it is."""
    if name.isascii():
        return name
    try:
        return name.encode("latin-1").decode("utf-8")
    except UnicodeError:
        return name


def _repair_path(path):
    return "/".join(map(_repair_name, path.split("/")))


def _fold(name):
    """Form used by the search: "telegram" also finds it in styled letters."""
    import unicodedata
    return name.lower() if name.isascii() else unicodedata.normalize("NFKC", name).lower()


def _tree_repair_names():
    """Correct an index made before 1.8.1 in place, instead of a full read, and
    the paths shown for what is in the queue."""
    conn = _tree_conn()
    try:
        fixes = []
        for h, name, lower, path in conn.execute("SELECT handle, name, name_lower, path FROM nodes"):
            if path.isascii() and name.isascii():
                continue
            new = (_repair_name(name), _fold(_repair_name(name)), _repair_path(path))
            if new != (name, lower, path):
                fixes.append((*new, h))
        with conn:
            conn.executemany("UPDATE nodes SET name=?, name_lower=?, path=? WHERE handle=?", fixes)
            conn.execute("INSERT OR REPLACE INTO meta VALUES ('names', 'utf-8')")
    finally:
        conn.close()
    with _publish_lock(_queue_lock_dir()):
        q = _load_queue()
        for it in q["items"]:
            it["path"] = _repair_path(it.get("path") or "")
        if q["items"]:
            _save_queue(q)
    print(f"[mega-import] names corrected in the index: {len(fixes)}", file=sys.stderr)


def _tree_db_path():
    return Path(os.environ.get("MEGA_TREE_DB") or (Path(_tempfile.gettempdir()) / ".mega_tree.sqlite"))


def _tree_conn():
    import sqlite3
    conn = sqlite3.connect(str(_tree_db_path()), timeout=60)
    conn.row_factory = sqlite3.Row
    return conn


def _tree_ingest(files, sid, extra=None):
    """Build the SQLite index from a mega.py files dict (one-time per refresh).

    Reuses the in-memory helpers (_node_path, _folder_aggregates) to compute
    each node's full path and recursive folder size/count, then bulk-inserts.
    Writes to a .building sidecar and atomically renames so concurrent readers
    always see a complete index.
    """
    import sqlite3, time as _time
    cache = {}
    children_idx = _build_children_index(files)
    agg_memo = {}
    try:
        root_id = _get_root_id(files)
    except MegaError:
        root_id = ""

    rows = []
    for h, n in files.items():
        t = n.get("t")
        if t == 2:  # cloud-drive root
            rows.append((h, None, 2, "", "", None, "/", None, None, None))
            continue
        if t not in (0, 1):  # skip inbox/trash/unknown for browsing
            continue
        a = n.get("a") or {}
        name = a.get("n") if isinstance(a, dict) else None
        if not name:  # undecryptable / malformed → can't display or path it
            continue
        path = _node_path(h, files, cache)
        parent = n.get("p")
        if t == 0:
            rows.append((h, parent, 0, name, _fold(name), n.get("s"), path,
                         None, None, _node_json(n)))
        else:
            cc, ts = _folder_aggregates(h, files, children_idx, agg_memo)
            rows.append((h, parent, 1, name, _fold(name), ts, path, cc, ts, _node_json(n)))

    db = _tree_db_path()
    tmp = str(db) + ".building"
    try:
        os.unlink(tmp)
    except OSError:
        pass
    conn = sqlite3.connect(tmp)
    try:
        conn.executescript(_TREE_SCHEMA)
        conn.executemany("INSERT OR REPLACE INTO nodes VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('sid', ?)", (sid or "",))
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('ts', ?)", (str(_time.time()),))
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('root', ?)", (root_id or "",))
        conn.executemany("INSERT OR REPLACE INTO meta VALUES (?, ?)", {"names": "utf-8", **(extra or {})}.items())
        conn.commit()
    finally:
        conn.close()
    os.replace(tmp, db)  # atomic swap — readers see old or new, never partial
    print(f"[mega-import] tree indexed: {len(rows)} nodes -> {db}", file=sys.stderr)


class _TreeReload(Exception):
    """The changes cannot be applied to the index: read the full tree again."""


def _tree_owner(m):
    """Account marker that survives a new login.  (A hash of the master key,
    which stays the same for the life of the account; the key is not stored.)"""
    import hashlib
    key = getattr(m, "master_key", None)
    if not isinstance(key, (tuple, list, bytes)):
        return ""
    return hashlib.sha256(repr(list(key)).encode()).hexdigest()[:32]


def _tree_meta(m):
    """Meta of the index on disk, or {} when there is none for this account."""
    import sqlite3
    if not _tree_db_path().exists():
        return {}
    try:
        conn = _tree_conn()
        try:
            meta = {r["k"]: r["v"] for r in conn.execute("SELECT k, v FROM meta")}
        finally:
            conn.close()
        float(meta["ts"])
    except (sqlite3.Error, KeyError, ValueError):
        return {}
    if meta.get("owner"):
        return meta if meta["owner"] == _tree_owner(m) else {}
    return meta if meta.get("sid") == (getattr(m, "sid", None) or "") else {}


def _tree_fetch(m, cached):
    """The full account tree: ({handle: node}, meta).

    Same as mega.py's get_files(), which throws away what is needed to ask for
    changes later: `sn`, the server's sequence number.  `cached` lets MEGA send
    the copy it already has, as its own apps do; the changes bring it up to date.
    """
    _fix_mega_names()
    raw = m._api_request({"a": "f", "c": 1, "r": 1, **({"ca": 1} if cached else {})})
    raw.setdefault("ok", [])
    raw.setdefault("s", [])
    shared = {}
    m._init_shared_keys(raw, shared)
    files, system, me = {}, {}, ""
    for node in raw["f"]:
        node = m._process_file(node, shared)
        if node["t"] == 2:
            me = node.get("u") or ""
        if node["t"] in (2, 3, 4):
            system[node["h"]] = "/" if node["t"] == 2 else f"/_system_{node['t']}"
        if node["a"]:
            files[node["h"]] = node
    return files, {
        "sn": raw.get("sn") or "", "me": me, "owner": _tree_owner(m),
        "system": json.dumps(system), "shared": json.dumps(shared),
    }


def _tree_changes(m, sn):
    """([change packets], new sn) since `sn`.  Raises _TreeReload when MEGA no
    longer has them, MegaError when the session is over."""
    import requests, time as _time
    url = f"{getattr(m, 'schema', 'https')}://g.api.{getattr(m, 'domain', 'mega.co.nz')}/sc"
    packets, tries = [], 0
    while True:
        resp = requests.post(url, params={"sn": sn, "sid": m.sid}, timeout=60)
        resp.raise_for_status()
        body = resp.json()
        if isinstance(body, list) and len(body) == 1:
            body = body[0]
        if isinstance(body, int):
            if body in (-3, -4) and tries < 4:  # busy
                tries += 1
                _time.sleep(2 ** tries)
                continue
            if body in (-3, -4):
                raise OSError(f"MEGA is busy ({body})")
            if body == -15:
                raise MegaError("ESID, session expired", code="session_expired")
            raise _TreeReload(f"MEGA answered {body}")
        packets += body.get("a") or []
        if "w" in body or not body.get("sn") or body["sn"] == sn:
            return packets, body.get("sn") or sn  # nothing more for now
        sn = body["sn"]


_SUBTREE = ("WITH RECURSIVE sub(h) AS (SELECT ? UNION "
            "SELECT n.handle FROM nodes n JOIN sub ON n.parent = sub.h) ")


def _tree_apply(m, conn, meta, packets):
    """Apply MEGA change packets to the index (the caller owns the transaction).

    Keeps paths and recursive folder sizes exact without touching other rows.
    """
    from mega.crypto import base64_url_decode
    _fix_mega_names()
    system = json.loads(meta["system"])
    shared = {u: {h: tuple(k) for h, k in keys.items()}
              for u, keys in json.loads(meta["shared"]).items()}
    moving, changed = set(), 0

    def row(h):
        return conn.execute("SELECT * FROM nodes WHERE handle=?", (h,)).fetchone()

    def totals(r):
        return (1, r["size"] or 0) if r["type"] == 0 else (r["rcount"] or 0, r["rsize"] or 0)

    def add_up(parent, count, size):
        """Add to the totals of every folder above."""
        for _ in range(1000):
            r = row(parent) if parent and parent not in system else None
            if r is None:
                return
            conn.execute("UPDATE nodes SET rcount=rcount+?, rsize=rsize+?, size=size+? WHERE handle=?",
                         (count, size, size, parent))
            parent = r["parent"]

    def child_path(parent, name):
        # An unknown parent counts as the root, like in a full read.
        r = None if parent in system else row(parent)
        base = system.get(parent) or (r["path"] if r else "/")
        return base.rstrip("/") + "/" + name

    def delete(h):
        r = row(h)
        if r is None or h in system:
            return
        count, size = totals(r)
        add_up(r["parent"], -count, -size)
        conn.execute(_SUBTREE + "DELETE FROM nodes WHERE handle IN (SELECT h FROM sub)", (h,))

    def place(r, parent, name):
        """Move and/or rename an existing node, with everything below it."""
        h = r["handle"]
        if parent != r["parent"]:
            count, size = totals(r)
            add_up(r["parent"], -count, -size)
            conn.execute("UPDATE nodes SET parent=? WHERE handle=?", (parent, h))
            add_up(parent, count, size)
        path = child_path(parent, name)
        conn.execute("UPDATE nodes SET name=?, name_lower=? WHERE handle=?", (name, _fold(name), h))
        if path != r["path"]:
            conn.execute(_SUBTREE + "UPDATE nodes SET path = ? || substr(path, ?) "
                         "WHERE handle IN (SELECT h FROM sub)", (h, path, len(r["path"]) + 1))

    def upsert(raw):
        h, parent = raw["h"], raw.get("p")
        moving.discard(h)
        if raw.get("t") not in (0, 1):
            return
        above = row(parent) if parent not in system else None
        if above is not None and above["type"] == 0:
            delete(h)  # an old version, kept by MEGA below the new file
            return
        old = row(h)
        try:
            node = m._process_file(dict(raw), shared)
            attrs = node["a"]
        except (KeyError, ValueError, TypeError, IndexError):
            attrs = None
        name = attrs.get("n") if isinstance(attrs, dict) else None
        if old is not None:
            place(old, parent, name or old["name"])
            if name:
                conn.execute("UPDATE nodes SET node_json=? WHERE handle=?", (_node_json(node), h))
            return
        if not name:
            return  # undecryptable: left out, like in a full read
        file = raw["t"] == 0
        conn.execute("INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?,?,?)", (
            h, parent, raw["t"], name, _fold(name), raw.get("s") if file else 0,
            child_path(parent, name), None if file else 0, None if file else 0, _node_json(node)))
        if file:
            add_up(parent, 1, raw.get("s") or 0)

    for p in packets:
        kind = p.get("a")
        if kind == "t":
            changed += 1
            # Folders can only be placed once the folder above them is known.
            todo = list((p.get("t") or {}).get("f") or [])
            while todo:
                waiting = {n["h"] for n in todo}
                ready = [n for n in todo if n.get("p") not in waiting] or todo
                for n in ready:
                    upsert(n)
                done = {n["h"] for n in ready}
                todo = [n for n in todo if n["h"] not in done]
        elif kind == "d":
            changed += 1
            if p.get("m"):
                moving.add(p["n"])  # half of a move: a "t" gives the new place
            else:
                delete(p["n"])
        elif kind == "u":
            r = row(p.get("n"))
            if r is None or not p.get("at"):
                continue
            changed += 1
            node = json.loads(r["node_json"] or "{}")
            if not node.get("k"):
                raise _TreeReload("no key for a renamed folder")
            attrs = _read_attr(base64_url_decode(p["at"]), node["k"])
            if not attrs or not attrs.get("n"):
                raise _TreeReload("unreadable new name")
            node["a"] = attrs
            conn.execute("UPDATE nodes SET node_json=? WHERE handle=?", (_node_json(node), r["handle"]))
            if attrs["n"] != r["name"]:
                place(r, r["parent"], attrs["n"])
        elif kind in ("s", "s2") and p.get("u") != "EXP" and p.get("o") != meta.get("me"):
            raise _TreeReload("a folder shared by someone else changed")
    for h in moving:
        delete(h)  # moved out of reach
    return changed


def _node_json(node):
    """What is kept of a node: everything for a file (the download needs it),
    the key alone for a folder (to read its new name if it is renamed)."""
    if node.get("t") == 1:
        return json.dumps({"t": 1, "k": node["k"]}) if isinstance(node.get("k"), (tuple, list)) else None
    return json.dumps(node)


def _tree_sync(m, meta):
    """Bring the index up to date with only what changed.  Raises _TreeReload."""
    import sqlite3, time as _time
    if not meta.get("sn"):
        raise _TreeReload("index made by an older version")
    packets, sn = _tree_changes(m, meta["sn"])
    conn = _tree_conn()
    try:
        with conn:  # one transaction: readers see all of it or nothing
            changed = _tree_apply(m, conn, meta, packets) if packets else 0
            conn.executemany("INSERT OR REPLACE INTO meta VALUES (?, ?)",
                             [("sn", sn), ("ts", str(_time.time())), ("sid", m.sid or "")])
    except (sqlite3.Error, KeyError, ValueError, TypeError) as e:
        raise _TreeReload(f"{type(e).__name__}: {e}")
    finally:
        conn.close()
    if changed:
        print(f"[mega-import] tree updated: {changed} change(s)", file=sys.stderr)


def _get_tree(m):
    """Connection to an up-to-date SQLite tree index.

    The full tree is only read once: afterwards MEGA is asked, at most every
    MEGA_TREE_SYNC seconds, for what changed.  Serialized across processes
    (flock) so concurrent tasks don't each do it."""
    import time as _time

    def _age(meta):
        return _time.time() - float(meta["ts"]) if meta else float("inf")

    interval = _int_env("MEGA_TREE_SYNC", 300)
    meta = _tree_meta(m)
    if _age(meta) < interval and meta.get("names"):
        return _tree_conn()
    lock_dir = Path(_tempfile.gettempdir()) / "mega_tree_lock"
    with _publish_lock(lock_dir):
        meta = _tree_meta(m)  # another process may have done it while we waited
        if meta and not meta.get("names"):
            _tree_repair_names()
        if _age(meta) < interval:
            return _tree_conn()
        ttl = _int_env("MEGA_TREE_TTL", 86400)
        if meta and not meta.get("sn") and _age(meta) < ttl:
            return _tree_conn()  # index of an older version, still recent
        if meta:
            try:
                _tree_sync(m, meta)
                return _tree_conn()
            except _TreeReload as e:
                print(f"[mega-import] full tree needed: {e}", file=sys.stderr)
            except OSError as e:  # includes every requests error
                if _age(meta) >= ttl:
                    raise MegaError(f"Could not reach MEGA: {e}", code="network")
                print(f"[mega-import] tree not updated, using the last one: {e}", file=sys.stderr)
                return _tree_conn()
        for cached in (True, False):
            print("[mega-import] fetching full MEGA tree...", file=sys.stderr)
            t0 = _time.time()
            # MEGA can stay silent for minutes while it builds the list of a large
            # account; mega.py gives up after 160 s, which made this fail for good.
            normal_timeout = getattr(m, "timeout", None)
            m.timeout = _int_env("MEGA_TREE_TIMEOUT", 600)
            try:
                files, extra = _tree_fetch(m, cached)
            finally:
                m.timeout = normal_timeout
            print(f"[mega-import] tree fetched: {len(files)} nodes in {_time.time()-t0:.1f}s", file=sys.stderr)
            _tree_ingest(files, m.sid, extra)
            del files
            if not extra["sn"]:
                break
            try:
                _tree_sync(m, _tree_meta(m))
                break
            except _TreeReload as e:  # MEGA's copy was too old to be updated
                print(f"[mega-import] cannot update that tree: {e}", file=sys.stderr)
            except OSError as e:
                print(f"[mega-import] tree not updated: {e}", file=sys.stderr)
                break
    return _tree_conn()


# --- indexed query helpers -------------------------------------------------

def _db_resolve(conn, path):
    """(handle, normalized_path) for a path, or raise MegaError.  Prefers a
    folder when a file and folder collide on the same path (duplicate names)."""
    path = path.rstrip("/") or "/"
    if path == "/":
        row = conn.execute("SELECT v FROM meta WHERE k='root'").fetchone()
        return (row[0] if row else ""), "/"
    row = conn.execute(
        "SELECT handle FROM nodes WHERE path=? ORDER BY type DESC LIMIT 1", (path,)
    ).fetchone()
    if not row:
        raise MegaError(f"Path not found: {path!r}", code="not_found")
    return row[0], path


def _db_children(conn, parent_handle):
    """Sorted child items (folders first, then alphabetical) for a folder."""
    out = []
    cur = conn.execute(
        "SELECT type, name, size, path, rcount, rsize FROM nodes WHERE parent=? "
        "ORDER BY type DESC, name COLLATE NOCASE", (parent_handle,))
    for r in cur:
        if r["type"] == 1:
            out.append({"type": "folder", "name": r["name"], "size": r["rsize"] or 0,
                        "child_count": r["rcount"] or 0, "total_size": r["rsize"] or 0,
                        "path": r["path"]})
        else:
            out.append({"type": "file", "name": r["name"], "size": r["size"], "path": r["path"]})
    return out


def _db_collect_files(conn, folder_handle):
    """All file rows (handle, path, size, node_json) recursively under a folder."""
    return conn.execute(
        """
        WITH RECURSIVE sub(h) AS (
            SELECT handle FROM nodes WHERE parent = ?
            UNION ALL
            SELECT n.handle FROM nodes n JOIN sub ON n.parent = sub.h
        )
        SELECT handle, path, size, node_json FROM nodes
        WHERE handle IN (SELECT h FROM sub) AND type = 0
        """, (folder_handle,)).fetchall()


# ---------------------------------------------------------------------------
# File-tree helpers.
# mega.py returns a flat {node_id: node} dict; we resolve paths by walking
# the parent chain.
# ---------------------------------------------------------------------------

def _node_path(node_id, files, cache):
    """Return the full '/' path for a node, walking the parent chain."""
    if node_id in cache:
        return cache[node_id]
    node = files.get(node_id)
    if node is None:
        cache[node_id] = "/"
        return "/"
    t = node.get("t", 0)
    if t == 2:                    # cloud drive root
        cache[node_id] = "/"
        return "/"
    if t in (3, 4):               # inbox / trash
        p = f"/_system_{t}"
        cache[node_id] = p
        return p
    name = (node.get("a") or {}).get("n", "?")
    parent_id = node.get("p")
    parent_path = _node_path(parent_id, files, cache) if parent_id else "/"
    full = ("/" + name) if parent_path == "/" else (parent_path + "/" + name)
    cache[node_id] = full
    return full


def _get_root_id(files):
    for nid, n in files.items():
        if n.get("t") == 2:
            return nid
    raise MegaError("Could not locate MEGA cloud-drive root", code="no_root")


def _find_by_path(files, path):
    """Return (node_id, node) for the given path, or raise MegaError."""
    path = path.rstrip("/") or "/"
    if path == "/":
        root_id = _get_root_id(files)
        return root_id, files[root_id]
    parts = [p for p in path.split("/") if p]
    current_id = _get_root_id(files)
    for part in parts:
        found = None
        for nid, n in files.items():
            if n.get("p") == current_id and (n.get("a") or {}).get("n") == part:
                found = nid
                break
        if found is None:
            raise MegaError(f"Path not found: {path!r}", code="not_found")
        current_id = found
    return current_id, files[current_id]


def _build_children_index(files):
    """{parent_id: [child_node_id, ...]} — built once, memoized for the call."""
    idx = {}
    for nid, n in files.items():
        p = n.get("p")
        if p:
            idx.setdefault(p, []).append(nid)
    return idx


def _folder_aggregates(folder_id, files, children_idx, memo):
    """Recursive (file_count, total_size) for everything under folder_id."""
    if folder_id in memo:
        return memo[folder_id]
    total_files = 0
    total_size = 0
    stack = [folder_id]
    seen = set()
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        for cid in children_idx.get(cur, ()):
            child = files.get(cid)
            if not child:
                continue
            t = child.get("t", 0)
            if t == 0:  # file
                total_files += 1
                total_size += child.get("s") or 0
            elif t == 1:  # folder
                stack.append(cid)
    memo[folder_id] = (total_files, total_size)
    return total_files, total_size


def _list_children(files, parent_id, parent_path):
    """Return sorted [{type, name, size, path, child_count?, total_size?}] for direct children.

    Folders include `child_count` (recursive file count) and `total_size`
    (recursive byte count) so the UI can sort by smallest-first.  Files include
    only their own size.
    """
    children_idx = _build_children_index(files)
    agg_memo = {}
    items = []
    for cid in children_idx.get(parent_id, ()):
        n = files.get(cid)
        if not n:
            continue
        t = n.get("t", 0)
        if t not in (0, 1):
            continue
        name = (n.get("a") or {}).get("n", "?")
        child_path = ("/" + name) if parent_path == "/" else (parent_path + "/" + name)
        if t == 1:
            cc, ts = _folder_aggregates(cid, files, children_idx, agg_memo)
            items.append({
                "type": "folder",
                "name": name,
                "size": ts,           # recursive size for folders
                "child_count": cc,    # recursive file count
                "total_size": ts,
                "path": child_path,
            })
        else:
            items.append({
                "type": "file",
                "name": name,
                "size": n.get("s"),
                "path": child_path,
            })
    items.sort(key=lambda i: (i["type"] != "folder", i["name"].lower()))
    return items


def _collect_files_under(files, folder_id, cache, seen=None):
    """Recursively collect (path, nid, node) tuples for every file under folder_id."""
    if seen is None:
        seen = set()
    result = []
    for nid, n in files.items():
        if n.get("p") != folder_id or nid in seen:
            continue
        t = n.get("t", 0)
        if t == 0:
            result.append((_node_path(nid, files, cache), nid, n))
        elif t == 1:
            seen.add(nid)
            result.extend(_collect_files_under(files, nid, cache, seen))
    return result


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------

def action_check(_args):
    try:
        import importlib.metadata
        version = importlib.metadata.version("mega.py")
    except Exception:
        version = "installed"
    return {"version": f"mega.py {version}", "backend": "mega.py"}


def action_whoami(_args):
    token = _load_saved_token()
    if not token:
        return {"email": None}
    try:
        sid, master_key = _token_to_session(token)
        m = _make_mega(sid, master_key)
        user = m.get_user()
        return {"email": (user or {}).get("email")}
    except Exception as e:
        return {"email": None, "error": _error_text(e)}


def _login_error(e, had_code):
    """MegaError with a readable reason for a failed email/password login."""
    code = getattr(e, "code", None)
    if code is None and isinstance(e, KeyError) and e.args:
        code = e.args[0]  # mega.py has no text for newer codes such as -26
    if code == -26:
        return MegaError("This account needs its two-factor code.", code="mfa_required")
    if code == -5 and had_code:
        return MegaError("Wrong two-factor code. Try again with a new one.", code="mfa_required")
    if code == -9:
        return MegaError("Wrong email or password.", code="login_failed")
    if code == -16:
        return MegaError("MEGA has blocked this account. Check it on mega.nz.", code="login_failed")
    if code == -4:
        return MegaError("Too many attempts. Wait a few minutes, then try again.", code="login_failed")
    return MegaError(str(e), code="login_failed")


def _password_login(email, password, mfa=""):
    """Mega() instance logged in with a password.

    Mega.login() also downloads the ENTIRE account tree, only to look up the
    trash folder, which nothing here uses.  On a large account that took
    minutes, and the first folder listing then fetched it all over again.
    """
    from mega import Mega
    m = Mega()
    if mfa:
        send = m._api_request

        def _with_code(data):
            return send({**data, "mfa": mfa} if isinstance(data, dict) and data.get("a") == "us" else data)
        m._api_request = _with_code
    m._login_user(email, password)
    return m


def action_login(args):
    session_token = (args.get("session_token") or "").strip()
    email = (args.get("email") or "").strip()
    password = args.get("password") or ""

    if session_token:
        sid, master_key = _token_to_session(session_token)
        try:
            m = _make_mega(sid, master_key)
            user = m.get_user()
        except Exception as e:
            if "ESID" in str(e):
                raise MegaError(_error_text(e), code="session_expired")
            # Network trouble says nothing about the token: the UI keeps it.
            raise MegaError(f"Could not check the session with MEGA: {e}", code="login_failed")
        user_email = (user or {}).get("email", "?")
        token = _save_session(sid, master_key)
        return {"email": user_email, "session_token": token}

    if not email or not password:
        raise MegaError("Provide email+password or session_token", code="bad_args")

    mfa = "".join(str(args.get("mfa") or "").split())
    try:
        m = _password_login(email, password, mfa)
    except Exception as e:
        raise _login_error(e, bool(mfa))

    try:
        user = m.get_user()
        user_email = (user or {}).get("email", email)
    except Exception:
        user_email = email

    token = _save_session(m.sid, m.master_key)
    return {"email": user_email, "session_token": token}


def action_logout(_args):
    try:
        SESSION_FILE.unlink(missing_ok=True)
    except Exception:
        pass
    return {}


def action_list(args):
    path = (args.get("path") or "/").rstrip("/") or "/"
    m = _get_mega()
    conn = _get_tree(m)
    try:
        handle, _ = _db_resolve(conn, path)
        return _db_children(conn, handle)
    finally:
        conn.close()


def action_find(args):
    query = (args.get("query") or "").strip()
    if not query:
        raise MegaError("find requires 'query'", code="bad_args")
    search_path = (args.get("path") or "/").rstrip("/") or "/"

    # Translate the query to a SQL LIKE pattern: escape LIKE specials in the
    # literal text, then map glob wildcards (* ?) → (% _).  No wildcard ⇒
    # substring match (the old fnmatch *query* behaviour).
    esc = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    if "*" in query or "?" in query:
        like = esc.replace("*", "%").replace("?", "_")
    else:
        like = f"%{esc}%"

    m = _get_mega()
    conn = _get_tree(m)
    try:
        rows = conn.execute(
            "SELECT type, name, path FROM nodes WHERE type IN (0, 1) "
            "AND name_lower LIKE ? ESCAPE '\\'", (_fold(like),)).fetchall()
    finally:
        conn.close()

    items = []
    for r in rows:
        p = r["path"]
        if search_path != "/" and not p.startswith(search_path + "/"):
            continue
        items.append({"type": "folder" if r["type"] == 1 else "file", "name": r["name"], "path": p})
    items.sort(key=lambda i: i["path"].lower())
    return items


_SAFE_NAME_RE = None  # lazy compile


def _parse_filename_meta(name, full_path=None):
    """Best-effort metadata extraction from a filename.

    Returns a dict possibly containing:
      quality   - "1080p", "720p", "4K", "2160p", etc.
      year      - 4-digit year if found in (parens) or [brackets]
      performers - list of [Name] / {Name} bracketed performer names
      studio    - first (Studio) parenthesized phrase that isn't a year
      title     - cleaned-up title with bracket/paren content stripped
      tags      - list of common scene tags detected (POV, Anal, etc.)

    All fields are tentative; UI presents them as suggestions, not facts.
    Designed to be safe: unknown patterns just give an empty dict.
    """
    import re
    if not name:
        return {}
    base = name.rsplit(".", 1)[0]
    meta = {}

    # --- Quality ---
    q = re.search(r"\b(2160p|4k|1080p|720p|480p|360p|UHD|HD|SD)\b", base, re.IGNORECASE)
    if q:
        meta["quality"] = q.group(1).upper().replace("4K", "4K").replace("2160P", "2160p").replace("1080P", "1080p").replace("720P", "720p").replace("480P", "480p").replace("360P", "360p")

    # --- Year ---
    y = re.search(r"[\(\[](19\d{2}|20\d{2})[\)\]]", base)
    if y:
        meta["year"] = int(y.group(1))

    # --- Bracketed performers: [Name1] [Name2] or {Name1} {Name2} ---
    performers = []
    for match in re.finditer(r"[\[\{]([^\]\}]{2,40})[\]\}]", base):
        candidate = match.group(1).strip()
        # Skip if it's a year, quality, or pure number.
        if re.fullmatch(r"\d{3,4}p?|19\d{2}|20\d{2}|UHD|HD|SD|4K", candidate, re.IGNORECASE):
            continue
        performers.append(candidate)
    if performers:
        meta["performers"] = performers

    # --- Studio: first (Word) that isn't a year/quality/source tag ---
    for match in re.finditer(r"\(([^)]{2,40})\)", base):
        candidate = match.group(1).strip()
        if re.fullmatch(r"\d{4}|\d{3,4}p|UHD|HD|SD|4K|x264|x265|h264|h265|HEVC|WEB[-_ ]?DL|BluRay|BDRip|DVDRip|XXX|MP4", candidate, re.IGNORECASE):
            continue
        meta["studio"] = candidate
        break

    # --- Tags: common scene descriptors ---
    tag_patterns = ["POV", "Anal", "Lesbian", "MILF", "Teen", "Solo", "Threesome", "BBC", "Interracial", "Gangbang", "Creampie", "BDSM"]
    found_tags = []
    for t in tag_patterns:
        if re.search(rf"\b{re.escape(t)}\b", base, re.IGNORECASE):
            found_tags.append(t)
    if found_tags:
        meta["tags"] = found_tags

    # --- Source ---
    s = re.search(r"\b(WEB[-_ ]?DL|WEBRip|BluRay|BDRip|DVDRip|HDRip|HDTV|XXX)\b", base, re.IGNORECASE)
    if s:
        meta["source"] = s.group(1).upper().replace("_", "-").replace(" ", "-")

    # --- Cleaned title ---
    title = re.sub(r"[\[\{][^\]\}]*[\]\}]", " ", base)  # strip brackets
    title = re.sub(r"\([^)]*\)", " ", title)             # strip parens
    title = re.sub(r"\b(2160p|1080p|720p|480p|360p|4K|UHD|HD|SD|XXX|WEB[-_ ]?DL|WEBRip|BluRay|x264|x265|HEVC)\b", " ", title, flags=re.IGNORECASE)
    title = re.sub(r"[._\-]+", " ", title)               # collapse separators
    title = re.sub(r"\s+", " ", title).strip()
    if title and title.lower() not in {"download", base.lower()}:
        meta["title"] = title

    return meta

def _slugify_filename(name):
    """Filesystem-safe filename: keep ASCII letters/digits/._- and collapse spaces.

    Preserves the extension.  Empty/garbage names become 'download'.
    Avoids leading dots (hidden files) and reserved bare names.
    """
    import re, unicodedata
    global _SAFE_NAME_RE
    if _SAFE_NAME_RE is None:
        _SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")

    if not name:
        return "download"
    # Strip path separators just in case (defensive — name should already be a leaf).
    name = name.replace("/", "_").replace("\\", "_")
    # Best-effort transliteration: 'café' → 'cafe'.
    name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    # Split off extension (last dot only); slugify each part separately so
    # extensions like ".jpg" survive cleanly.
    if "." in name:
        stem, ext = name.rsplit(".", 1)
    else:
        stem, ext = name, ""
    stem = _SAFE_NAME_RE.sub("_", stem).strip("._-")
    ext = _SAFE_NAME_RE.sub("", ext).strip(".")
    if not stem:
        stem = "download"
    out = f"{stem}.{ext}" if ext else stem
    # Cap at 200 chars to leave headroom for the dest path on most filesystems.
    if len(out) > 200:
        if ext:
            keep = 200 - len(ext) - 1
            out = stem[:keep] + "." + ext
        else:
            out = out[:200]
    return out


def _safe_dirname(name, form="NFKC"):
    """One folder name from MEGA, usable on Linux and through a Windows share.

    Accents and emoji are kept, letters from styled alphabets become ordinary
    ones (NFKC), so that the folder can be typed.  "..", separators and hidden names cannot get
    through, so the result always stays below the import destination.
    """
    import re, unicodedata
    name = unicodedata.normalize(form, str(name or ""))
    name = re.sub(r'[\x00-\x1f\x7f<>:"/\\|?*]+', "_", name).strip().lstrip(".")
    # Most filesystems allow 255 bytes per name; cut without splitting a character.
    name = name.encode("utf-8", "ignore")[:200].decode("utf-8", "ignore").rstrip(". ")
    return name or "folder"


def _split_root(file_path, roots):
    """(imported MEGA folder the file belongs to, its subfolders as safe names).
    ("", []) when it is in none.  With a folder and its own subfolder both
    selected, the outer one wins so that the tree stays in one piece."""
    root = min((r for r in roots if file_path.startswith(r + "/")), key=len, default="")
    inside = file_path[len(root) + 1:].split("/")[:-1] if root else []
    return root, [_safe_dirname(p) for p in inside if p]


# Same lists as FILTER_EXTS in mega_import.js.
_MEDIA_FOLDERS = {
    "video": {"mp4", "mkv", "avi", "mov", "wmv", "flv", "webm", "m4v", "mpg", "mpeg", "ts"},
    "pic": {"jpg", "jpeg", "png", "gif", "webp", "bmp", "tiff", "heic"},
}


def _media_folder(name):
    """["pic"] or ["video"] for a file name, [] for anything else."""
    ext = name.rsplit(".", 1)[-1].lower()
    return [folder for folder, exts in _MEDIA_FOLDERS.items() if ext in exts]


def _names_below(conn, handle, root_handle):
    """MEGA names of the folders between `root_handle` and the file `handle`.
    None if the file is elsewhere.  Unlike a path, this is safe with names that
    contain a "/"."""
    get = lambda h: conn.execute("SELECT name, parent FROM nodes WHERE handle=?", (h,)).fetchone()
    names, row = [], get(handle)
    while row and row["parent"] != root_handle:
        row = get(row["parent"]) if row["parent"] and len(names) < 1000 else None
        if row:
            names.append(row["name"])
    return names[::-1] if row else None


# In the destination itself, so it survives restarts and plugin updates.
_FOLDER_MAP = ".mega_import_folders.json"


def _reserve_folders(dest, wanted, names=None):
    """Local folder name for each imported MEGA folder: {path: name}.

    `wanted` is {MEGA path: folder handle}, `names` {folder handle: MEGA name}.  Two different folders with the same
    name must not be mixed, so the second becomes "Name (2)", while importing
    the same folder again has to land in the same place.  That needs a record:
    {local name: handle}, kept in the destination.
    """
    path = Path(dest) / _FOLDER_MAP
    try:
        known = json.loads(path.read_text(encoding="utf-8"))
        known = known if isinstance(known, dict) else {}
    except (OSError, ValueError):
        known = {}
    by_handle = {h: n for n, h in known.items()}
    taken = {n.casefold() for n in known}
    out, changed = {}, False
    for remote, handle in sorted(wanted.items()):
        name = by_handle.get(handle)
        if name is None:
            base = name = _safe_dirname((names or {}).get(handle) or remote.rsplit("/", 1)[-1])
            n = 2
            while name.casefold() in taken:
                name = f"{base} ({n})"
                n += 1
            known[name] = handle
            by_handle[handle] = name
            taken.add(name.casefold())
            changed = True
        out[remote] = name
    if changed:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(known, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as e:
            print(f"[mega-import] cannot save {path}: {e}", file=sys.stderr)
    return out


def _unique_filename(raw_name, handle, size, dest_path, claims):
    """Slugified filename that can't clobber a DIFFERENT file in dest_path.

    Imports can share one folder and slugs drop non-ASCII characters,
    so distinct MEGA files often want the same name ("01.jpg" in two folders,
    any all-emoji name -> "download.mp4").  The second one gets its MEGA handle
    appended, which stays stable when the same import is re-run.

    `claims` maps lowercased name -> handle for names already taken by this
    import or by the queue; the chosen name is added to it.  A file on disk
    with the expected size is taken to be this file already downloaded.
    """
    fname = _slugify_filename(raw_name)

    def _free(name):
        owner = claims.get(name.lower())
        if owner is not None:
            return owner == handle
        try:
            return size is None or (dest_path / name).stat().st_size == size
        except OSError:
            return True  # not on disk

    if not _free(fname):
        stem, dot, ext = fname.rpartition(".")
        if not dot:
            stem, ext = fname, ""
        tail = f"_{handle}" + (f".{ext}" if ext else "")
        fname = stem[:max(1, 200 - len(tail))] + tail
    claims[fname.lower()] = handle
    return fname


def _rescue_mac_tempfile(target_file, expected_size):
    """Rescue a download that failed mega.py's buggy MAC check.

    mega.py raises ValueError('Mismatched mac') AFTER fully writing the
    decrypted bytes to a /tmp/megapy_* temp file (it uses delete=False and
    raises before shutil.move).  Move the matching temp file into place.
    Returns True if a file of the expected size was rescued.
    """
    if expected_size is None:
        return False
    import tempfile, glob, shutil as _shutil
    tmp_dir = tempfile.gettempdir()
    candidates = [
        Path(p) for p in glob.glob(str(Path(tmp_dir) / "megapy_*"))
        if Path(p).is_file()
    ]
    # Most-recent first, take the first exact size match.
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    for cand in candidates:
        try:
            if cand.stat().st_size == expected_size:
                _shutil.move(str(cand), str(target_file))
                return True
        except Exception:
            continue
    return False


# ---------------------------------------------------------------------------
# Anti-NFS-saturation: local staging + serialized, paced publish.
#
# A full import once froze the whole host.  mega.py downloads each file to a
# local /tmp temp, then shutil.move()s it to the dest.  When the dest is on NFS
# (a *different* filesystem) that move becomes a full copy to NFS, and several
# concurrent downloads stack multi-GB writes onto the mount → unbounded dirty
# pages → writeback burst → iowait storm → the VM hangs (recoverable only by
# power-cycle).  See mega-import-batch-redesign.md.
#
# Fix: when the dest is a network filesystem, download to a LOCAL staging dir
# (parallel, never touches NFS) then PUBLISH each file to the dest one-at-a-time
# across all concurrent plugin processes (cross-process lock), copying in chunks
# with periodic fdatasync so dirty pages stay bounded.  On a local-disk dest the
# staging is skipped entirely — no penalty, the current fast path is preserved.
# ---------------------------------------------------------------------------
import contextlib

# POSIX-only primitives — guard so the module still imports on Windows/macOS.
try:
    import fcntl as _fcntl
except ImportError:
    _fcntl = None
try:
    import msvcrt as _msvcrt
except ImportError:
    _msvcrt = None

# fdatasync flushes data without the metadata round-trip; Linux-only.
_fdatasync = getattr(os, "fdatasync", os.fsync)

_NETWORK_FSTYPES = {
    "nfs", "nfs4", "cifs", "smbfs", "smb3", "fuse.nfs", "fuse.glusterfs", "ceph",
}


def _staging_dir():
    import tempfile
    return Path(os.environ.get("MEGA_STAGING_DIR") or (Path(tempfile.gettempdir()) / "mega_stage"))


def _is_network_fs(path):
    """True if `path` lives on a network filesystem (NFS/CIFS/…).

    Linux-only via /proc/mounts; returns False everywhere else and on any
    error, so non-Linux hosts always take the direct/local fast path.
    """
    if not sys.platform.startswith("linux"):
        return False
    try:
        target = os.path.realpath(str(path))
        best_mp, best_fstype = "", ""
        with open("/proc/mounts", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 3:
                    continue
                mp, fstype = parts[1], parts[2]
                if (target == mp or target.startswith(mp.rstrip("/") + "/")) and len(mp) >= len(best_mp):
                    best_mp, best_fstype = mp, fstype
        return best_fstype in _NETWORK_FSTYPES
    except Exception:
        return False


def _should_stage(dest_path):
    """Whether to use local staging + serialized publish for this dest.

    MEGA_STAGING=1/on/force → always; =0/off → never; otherwise auto-detect
    (stage only when the dest is a network filesystem).
    """
    flag = (os.environ.get("MEGA_STAGING") or "").strip().lower()
    if flag in ("0", "off", "false", "no"):
        return False
    if flag in ("1", "on", "true", "yes", "force"):
        return True
    return _is_network_fs(dest_path)


def _int_env(name, default):
    try:
        v = int(os.environ.get(name) or 0)
        return v if v > 0 else default
    except ValueError:
        return default


@contextlib.contextmanager
def _publish_lock(lock_dir):
    """Cross-process exclusive lock: only ONE file is written to the dest at a
    time, no matter how many concurrent download processes run.

    Each download is a separate `python mega_import.py` process, so an
    in-process lock would not help — this uses fcntl.flock on POSIX, msvcrt on
    Windows, and degrades to a best-effort no-op if neither is available.
    """
    lock_dir.mkdir(parents=True, exist_ok=True)
    fh = open(lock_dir / ".publish.lock", "a+")
    try:
        if _fcntl is not None:
            _fcntl.flock(fh.fileno(), _fcntl.LOCK_EX)
        elif _msvcrt is not None:
            fh.seek(0)
            _msvcrt.locking(fh.fileno(), _msvcrt.LK_LOCK, 1)
        yield
    finally:
        try:
            if _fcntl is not None:
                _fcntl.flock(fh.fileno(), _fcntl.LOCK_UN)
            elif _msvcrt is not None:
                fh.seek(0)
                _msvcrt.locking(fh.fileno(), _msvcrt.LK_UNLCK, 1)
        except Exception:
            pass
        fh.close()


_PUBLISH_THREAD_LOCK = threading.Lock()  # msvcrt gives up waiting after 10 s


def _publish(src, dst, lock_dir):
    """Move staged file `src` → final `dst` without flooding the dest FS.

    Serialized across processes (one writer), copied in chunks with periodic
    fdatasync so kernel dirty pages stay bounded (no writeback burst → no
    iowait storm), and published atomically via a `.part` sidecar + os.replace
    so Stash never scans a half-written file.  Optional MB/s cap via
    MEGA_PUBLISH_BWLIMIT.
    """
    import time as _time

    chunk = _int_env("MEGA_PUBLISH_CHUNK", 16 << 20)              # 16 MB reads
    fsync_every = _int_env("MEGA_PUBLISH_FSYNC_EVERY", 128 << 20)  # fdatasync cadence
    try:
        bwlimit = float(os.environ.get("MEGA_PUBLISH_BWLIMIT") or 0)  # MB/s, 0=off
    except ValueError:
        bwlimit = 0.0

    src, dst = Path(src), Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(dst) + ".part"

    with _PUBLISH_THREAD_LOCK, _publish_lock(lock_dir):
        written = since = 0
        t0 = _time.monotonic()
        with open(src, "rb") as fi, open(tmp, "wb") as fo:
            while True:
                buf = fi.read(chunk)
                if not buf:
                    break
                fo.write(buf)
                written += len(buf)
                since += len(buf)
                if since >= fsync_every:
                    fo.flush()
                    _fdatasync(fo.fileno())
                    since = 0
                if bwlimit > 0:
                    expected = written / (bwlimit * 1_000_000)
                    dt = expected - (_time.monotonic() - t0)
                    if dt > 0:
                        _time.sleep(dt)
            fo.flush()
            _fdatasync(fo.fileno())
        os.replace(tmp, dst)  # atomic publish
    try:
        src.unlink()
    except OSError:
        pass


def _await_staging_capacity(staging_dir):
    """Backpressure: block until staged-but-unpublished bytes are under the cap
    so parallel downloads can't outrun the serialized publisher and fill the
    local disk.  Best-effort, bounded by a safety deadline."""
    import time as _time
    cap = _int_env("MEGA_MAX_STAGED_BYTES", 8 << 30)  # 8 GB
    if cap <= 0:
        return
    deadline = _time.monotonic() + 1800  # 30 min safety cap — never wait forever
    warned = False
    while _time.monotonic() < deadline:
        staged = 0
        try:
            for p in staging_dir.glob("*"):
                if p.is_file() and p.name != ".publish.lock":
                    try:
                        staged += p.stat().st_size
                    except OSError:
                        pass
        except OSError:
            return
        if staged < cap:
            return
        if not warned:
            print(f"[mega-import] backpressure: {staged}B staged ≥ cap {cap}B — waiting for publisher", file=sys.stderr)
            warned = True
        _time.sleep(2)


class _DownloadPaused(Exception):
    """Raised to stop an in-flight download but KEEP the partial (resumable)."""


class _QuotaReached(MegaError):
    """MEGA's transfer limit: nothing more can be downloaded for `wait` seconds."""

    def __init__(self, wait=None):
        super().__init__("MEGA transfer limit reached", code="quota")
        try:
            wait = int(float(wait))
        except (TypeError, ValueError):
            wait = 0
        # MEGA does not always say how long: then try again every half hour.
        self.wait = min(max(wait + 5, 30), 7 * 86400) if wait > 0 else 1800


class _DownloadCancelled(Exception):
    """Raised to stop an in-flight download and DISCARD the partial."""


def _partials_dir():
    return Path(os.environ.get("MEGA_PARTIALS_DIR") or (Path(_tempfile.gettempdir()) / "mega_partials"))


def _partial_path(handle):
    return _partials_dir() / (str(handle).replace("/", "_") + ".part")


def _delete_partial(handle):
    if not handle:
        return
    try:
        _partial_path(handle).unlink()
    except OSError:
        pass


def _resumable_download(m, handle, node, out_dir, fname, expected_size, stop_check=None):
    """Download a MEGA file with BYTE-LEVEL resume.

    mega.py can't resume an interrupted file (it restarts from zero and discards
    the bytes).  We decrypt the AES-CTR stream ourselves — CTR is position-
    independent, so we can continue at any 16-byte boundary — and keep a
    deterministic partial blob keyed by the file handle in `_partials_dir()`.
    If the same file is downloaded again before that blob is pruned (the orphan
    deletion period), we resume from it via an HTTP Range request instead of
    restarting, so no downloaded data is lost.  On interruption the partial is
    kept (the caller's retry resumes it); only a complete file is moved into
    place.  MAC is skipped — mega.py's MAC is unreliable and CTR decryption is
    correct by construction (verified against full mega.py output).
    """
    import requests as _rq
    from mega.crypto import a32_to_str
    from Crypto.Cipher import AES
    from Crypto.Util import Counter

    k, iv = node["k"], node["iv"]
    k_str = a32_to_str(k)
    base_ctr = ((iv[0] << 32) + iv[1]) << 64

    _partials_dir().mkdir(parents=True, exist_ok=True)
    partial = _partial_path(handle)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    final = out_dir / fname

    # Resume offset = existing partial size aligned down to a 16-byte block.
    offset = 0
    if partial.exists():
        try:
            offset = (partial.stat().st_size // 16) * 16
        except OSError:
            offset = 0

    try:
        fd = m._api_request({"a": "g", "g": 1, "n": handle})  # fresh URL each attempt
    except Exception as e:
        if getattr(e, "code", None) == -17:
            raise _QuotaReached()
        raise
    if fd.get("e") == -17:
        raise _QuotaReached(fd.get("tl"))
    if "g" not in fd:
        raise MegaError("File not accessible anymore", code="gone")
    url = fd["g"]
    size = fd.get("s", expected_size) or expected_size

    # (connect, read) timeout. The READ budget bounds a *mid-stream* stall: with
    # a single scalar timeout a half-open CDN socket could block one iter_content
    # read for the whole 120s with no bytes, no stop_check, no progress — the
    # "stuck at a %" / "can't cancel" reports. A ~60s read budget makes a stall
    # raise Timeout fast; _download_one then retries and byte-resume continues
    # from the kept partial, so nothing is lost.
    _to = (_int_env("MEGA_CONNECT_TIMEOUT", 15), _int_env("MEGA_READ_TIMEOUT", 60))
    headers = {"Range": f"bytes={offset}-"} if offset > 0 else {}
    resp = _rq.get(url, headers=headers, stream=True, timeout=_to)
    if resp.status_code == 509:
        raise _QuotaReached(resp.headers.get("X-MEGA-Time-Left"))
    if offset > 0 and resp.status_code != 206:
        print(f"[mega-import] resume not honored (HTTP {resp.status_code}); restarting {fname}", file=sys.stderr)
        offset = 0
        resp = _rq.get(url, stream=True, timeout=_to)
    resp.raise_for_status()
    if offset > 0:
        print(f"[mega-import] resuming {fname} from byte {offset}/{size}", file=sys.stderr)

    ctr = Counter.new(128, initial_value=base_ctr + (offset // 16))
    aes = AES.new(k_str, AES.MODE_CTR, counter=ctr)

    import time as _t
    last_check = _t.time()
    # Smaller chunks → iter_content returns more often → stop_check (pause/cancel)
    # is honored sooner and the on-disk partial mtime advances smoothly, so the
    # UI's "active" detection (age_s < 30) doesn't falsely read a slow download
    # as frozen.
    chunk_size = _int_env("MEGA_CHUNK_BYTES", 256 * 1024)
    with open(partial, "r+b" if (offset > 0 and partial.exists()) else "wb") as fo:
        fo.seek(offset)
        fo.truncate(offset)
        since = 0
        for chunk in resp.iter_content(chunk_size=chunk_size):
            if not chunk:
                continue
            fo.write(aes.decrypt(chunk))
            # Periodically flush to the OS so the on-disk partial tracks
            # progress — if the process is hard-killed (power loss, SIGKILL),
            # we keep (nearly) the latest bytes to resume from, not just what
            # was in Python's buffer. Resume aligns down to a 16-byte block,
            # so any torn tail is simply re-fetched.
            since += len(chunk)
            if since >= (16 << 20):
                fo.flush()
                since = 0
            # Cooperative per-file stop (pause/cancel) — checked ~every 1.5s so
            # it doesn't read the queue on every chunk. The partial is flushed
            # first, so a pause keeps every byte already received.
            if stop_check is not None and (_t.time() - last_check) >= 1.5:
                last_check = _t.time()
                sig = stop_check()
                if sig in ("pause", "cancel"):
                    fo.flush()
                    raise (_DownloadCancelled() if sig == "cancel" else _DownloadPaused())

    got = partial.stat().st_size
    if size and got != size:
        # Interrupted / short read — keep the partial so the retry resumes it.
        raise MegaError(f"incomplete download: {got}/{size} bytes (partial kept)", code="short_read")
    os.replace(partial, final)  # atomic; only a complete file lands
    return final


# MEGA refuses this file: no such file, access denied, blocked by MEGA.
_FINAL_CODES = (-9, -11, -16, "gone")


def _download_one(m, file_nid, file_node, dest_path, fname, target_file, expected_size, file_path, staging_dir=None, stop_check=None):
    """Download a single MEGA file with file-level resume, retry/backoff, and
    (when staging_dir is given) local-staging + serialized publish to the dest.

    Returns a result dict for the items list.  Retries transient failures
    (network blips, mega.py request errors, publish errors) up to
    MEGA_DOWNLOAD_RETRIES times; skips files already present at full size so
    re-running an interrupted import is cheap and idempotent.
    """
    import time as _time

    # Resume: a complete copy already at the destination → skip the transfer.
    # mega.py writes to a temp file and only moves on success, so a file at
    # `target_file` of the right size is genuinely complete, not partial.
    if expected_size is not None and target_file.exists():
        try:
            if target_file.stat().st_size == expected_size:
                print(f"[mega-import] skip (already complete): {target_file}", file=sys.stderr)
                return {"path": file_path, "status": "ok", "saved_as": fname, "skipped": True}
        except OSError:
            pass

    # Where mega.py writes: a local staging dir (then we publish to the dest),
    # or straight to the dest (local-disk dest — no NFS hazard, fast path).
    fetch_dir = staging_dir if staging_dir is not None else dest_path
    # Staged under its MEGA handle: files of different folders are staged together
    # and often have the same name.
    fetch_name = str(file_nid).replace("/", "_") if staging_dir is not None else fname
    fetch_target = fetch_dir / fetch_name

    retries = max(1, _int_env("MEGA_DOWNLOAD_RETRIES", 3))

    def _attempt():
        """One fetch (+ publish if staging). Raises on failure (a partial blob
        is kept so the next attempt resumes from where it stopped)."""
        # Custom resumable download (mega.py can't resume); writes the complete
        # decrypted file to fetch_dir/fetch_name, continuing from any kept partial.
        _resumable_download(m, file_nid, file_node, fetch_dir, fetch_name, expected_size, stop_check)
        if staging_dir is not None:
            _publish(fetch_target, target_file, staging_dir)
        return None

    last_err = None
    for attempt in range(1, retries + 1):
        try:
            warning = _attempt()
            result = {"path": file_path, "status": "ok", "saved_as": fname}
            if warning:
                result["warning"] = warning
            return result
        except (_DownloadPaused, _DownloadCancelled, _QuotaReached):
            raise  # not a failure — let the worker record paused/cancelled
        except ValueError as e:
            last_err = f"ValueError: {str(e)[:400]}"
        except Exception as e:
            last_err = f"{type(e).__name__}: {str(e)[:400]}"
            if getattr(e, "code", None) in _FINAL_CODES:
                break  # MEGA's answer will not change

        if attempt < retries:
            backoff = min(2 ** (attempt - 1), 15)
            print(
                f"[mega-import] download attempt {attempt}/{retries} failed for "
                f"{file_path!r}: {last_err} — retrying in {backoff}s",
                file=sys.stderr,
            )
            _time.sleep(backoff)

    print(f"[mega-import] download failed path={file_path!r} after {attempt} attempt(s): {last_err}", file=sys.stderr)
    return {"path": file_path, "status": "error", "error": last_err}


def action_download(args):
    paths = args.get("paths") or []
    dest = args.get("dest") or DEFAULT_DEST
    # Optional override: caller-supplied filename to save the file as.
    # If present, applies ONLY when `paths` has exactly one entry (the JS bridge
    # always sends one path per download call).  Slugified before use.
    forced_name = args.get("dest_filename")
    dest_path = Path(dest).expanduser().resolve()
    dest_path.mkdir(parents=True, exist_ok=True)

    # Anti-NFS-saturation: when the dest is a network filesystem, download to a
    # local staging dir and publish serialized + fsync-paced (see _publish).
    # Local dest → no staging, direct download (unchanged fast path).
    staging_dir = None
    if _should_stage(dest_path):
        staging_dir = _staging_dir()
        staging_dir.mkdir(parents=True, exist_ok=True)
        print(f"[mega-import] NFS-safe mode: staging in {staging_dir} → serialized publish to {dest_path}", file=sys.stderr)

    m = _get_mega()
    conn = _get_tree(m)
    items = []
    claims = {}
    try:
        for remote in paths:
            if not remote.startswith("/"):
                remote = "/" + remote
            try:
                handle, _ = _db_resolve(conn, remote)
            except MegaError:
                items.append({"path": remote, "status": "error", "error": "Path not found in MEGA"})
                continue
            trow = conn.execute("SELECT type FROM nodes WHERE handle=?", (handle,)).fetchone()
            is_folder = trow is not None and trow["type"] == 1
            if is_folder:
                file_rows = _db_collect_files(conn, handle)
            else:
                fr = conn.execute(
                    "SELECT handle, path, size, node_json FROM nodes WHERE handle=?", (handle,)
                ).fetchone()
                file_rows = [fr] if fr else []
            for fr in file_rows:
                file_path = fr["path"]
                file_nid = fr["handle"]
                file_node = json.loads(fr["node_json"]) if fr["node_json"] else {}
                raw_fname = (file_node.get("a") or {}).get("n", "download")
                # Caller-supplied name wins (the "rename from folder" toggle in
                # the preview modal). Single-file calls only — for recursive
                # folder downloads the override doesn't make sense.
                wanted = forced_name if (forced_name and len(paths) == 1 and not is_folder) else raw_fname
                expected_size = fr["size"]
                fname = _unique_filename(wanted, file_nid, expected_size, dest_path, claims)
                target_file = dest_path / fname
                # Backpressure: don't let parallel downloads outrun the publisher.
                if staging_dir is not None:
                    _await_staging_capacity(staging_dir)
                print(f"[mega-import] downloading {file_path!r} → {target_file} (raw={raw_fname!r}, size={expected_size})", file=sys.stderr)
                items.append(_download_one(
                    m, file_nid, file_node, dest_path, fname, target_file, expected_size, file_path, staging_dir
                ))
    finally:
        conn.close()

    return {"dest": str(dest_path), "items": items}


# ---------------------------------------------------------------------------
# Background download queue (survives the UI / browser).
#
# Stash kills a plugin subprocess the moment the client (browser) disconnects,
# so a synchronous download dies when the tab closes.  Both Stash and the
# downloads run on the same (often remote) host — the browser is just a remote
# control and shouldn't need to stay open.  So we enqueue files to a JSON queue
# and process them in a DETACHED worker process (NOT a child of the
# runPluginOperation call, so Stash can't kill it).  The UI only enqueues and
# polls status; closing the tab leaves the worker downloading.
# ---------------------------------------------------------------------------
_SERVER_CONNECTION = {}
MAX_PARALLEL = 5  # same as MAX_CONCURRENCY in mega_import.js


def _now():
    import time as _t
    return _t.time()


def _queue_file():
    return Path(os.environ.get("MEGA_QUEUE_FILE") or (Path(_tempfile.gettempdir()) / "mega_queue.json"))


def _queue_lock_dir():
    return Path(_tempfile.gettempdir()) / "mega_queue_lock"


# The worker reads the queue all the time and a large one takes a while to parse,
# so it keeps the last version in memory: {"sig": file signature, "q": queue}.
# None (every other process) = always read the file.
_QUEUE_CACHE = None


def _queue_sig():
    st = os.stat(_queue_file())
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def _load_queue():
    try:
        if _QUEUE_CACHE is None:
            return json.loads(_queue_file().read_text(encoding="utf-8"))
        # Signature first: if the file changes in between, the next call rereads it.
        sig = _queue_sig()
        cached = _QUEUE_CACHE.get("v")
        if cached and cached[0] == sig:
            return cached[1]
        q = json.loads(_queue_file().read_text(encoding="utf-8"))
        _QUEUE_CACHE["v"] = (sig, q)
        return q
    except Exception:
        return {"items": [], "worker_pid": None, "active": False, "updated_at": 0}


def _save_queue(q):
    """Only call this while holding the queue lock."""
    if _QUEUE_CACHE is not None:
        _QUEUE_CACHE.pop("v", None)
    q["updated_at"] = _now()
    p = _queue_file()
    tmp = str(p) + ".tmp"
    Path(tmp).write_text(json.dumps(q), encoding="utf-8")
    os.replace(tmp, p)
    if _QUEUE_CACHE is not None:
        _QUEUE_CACHE["v"] = (_queue_sig(), q)


def _parallel(value, default=3):
    """Number of files downloaded at the same time, from 1 to MAX_PARALLEL."""
    try:
        return min(max(int(value), 1), MAX_PARALLEL)
    except (TypeError, ValueError):
        return default


# --- worker liveness -------------------------------------------------------
def _worker_responsive(q):
    """True if the queue has a LIVE worker that can honor a cooperative control
    flag.

    Deliberately just a liveness check — NOT a "has it made progress lately?"
    heuristic.  A healthy worker can legitimately go minutes without touching
    the queue (NFS publish, staging backpressure up to MEGA_STAGE_MAX_WAIT, a
    fresh-URL request + hashcash PoW), so killing/replacing it on a staleness
    timer would race a second worker onto the same unlocked partial blob →
    silent data corruption.  A stalled *download* already self-recovers via the
    read timeout in _resumable_download, after which the worker polls the flag.
    """
    pid = q.get("worker_pid")
    return bool(pid and _pid_alive(pid))


def _prune_terminal(q, keep_recent=30, max_age=86400):
    """Bound the queue file: drop completed items (ok/cancelled) older than
    max_age, always keeping the newest `keep_recent` of them and ALL errors (so
    failures stay visible).  Never touches pending/downloading/paused.  Mutates
    q['items'] in place; returns how many were removed."""
    items = q.get("items", [])
    terminal = [it for it in items if it.get("status") in ("ok", "cancelled")]
    if len(terminal) <= keep_recent:
        return 0

    def _ts(it):
        return it.get("finished_at") or it.get("added_at") or 0

    keep = {id(it) for it in sorted(terminal, key=_ts, reverse=True)[:keep_recent]}
    cutoff = _now() - max_age
    before = len(items)
    q["items"] = [
        it for it in items
        if it.get("status") not in ("ok", "cancelled")
        or id(it) in keep
        or _ts(it) >= cutoff
    ]
    return before - len(q["items"])


def _resumable_handles(error_max_age=86400):
    """Handles whose partial blob a queued item may still resume from: anything
    unfinished (paused included), plus failures from the last day."""
    keep = set()
    for it in _load_queue().get("items", []):
        st = it.get("status")
        if st in ("pending", "downloading", "paused") or (
                st == "error" and _now() - (it.get("finished_at") or 0) < error_max_age):
            keep.add(_partial_path(it.get("handle")).stem)
    return keep


def _prune_orphans(max_age=3600):
    """Delete megapy_* temp files and staging-dir leftovers older than max_age
    (orphans from downloads that died).  An ACTIVE download keeps rewriting its
    temp file, so its mtime stays fresh and it is never touched.  Called by the
    worker (server-side, no UI needed) and by temp_progress."""
    import tempfile, glob, time as _t
    cutoff = _t.time() - max_age
    pruned = 0
    paths = list(glob.glob(str(Path(tempfile.gettempdir()) / "megapy_*")))
    stg = _staging_dir()
    if stg.exists():
        paths += [str(p) for p in stg.glob("*") if p.name != ".publish.lock"]
    pdir = _partials_dir()  # resumable-download partial blobs
    if pdir.exists():
        keep = _resumable_handles()
        paths += [str(p) for p in pdir.glob("*.part") if p.stem not in keep]
    for p in paths:
        try:
            pp = Path(p)
            if pp.is_file() and pp.stat().st_mtime < cutoff:
                pp.unlink()
                pruned += 1
        except OSError:
            continue
    return pruned


def _pid_alive(pid):
    if not pid:
        return False
    try:
        pid = int(pid)
        if sys.platform.startswith("win"):
            import ctypes
            k = ctypes.windll.kernel32
            h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return False
            code = ctypes.c_ulong()
            k.GetExitCodeProcess(h, ctypes.byref(code))
            k.CloseHandle(h)
            return code.value == 259  # STILL_ACTIVE
        os.kill(pid, 0)
        if sys.platform.startswith("linux"):
            # A bare signal-0 check is fooled by zombies (nothing reaps the
            # worker in a container without an init) and by PID reuse after a
            # container restart, either of which would block the queue forever.
            proc = Path("/proc") / str(pid)
            try:
                if (proc / "stat").read_text().rpartition(")")[2].split()[0] == "Z":
                    return False
                return b"mega_import" in (proc / "cmdline").read_bytes()
            except FileNotFoundError:
                return False
            except (OSError, IndexError):
                pass  # /proc unavailable: trust signal 0
        return True
    except Exception:
        return False


def _spawn_worker(server_connection):
    import subprocess
    payload = json.dumps({"action": "__worker", "server_connection": server_connection or {}}).encode("utf-8")
    logf = open(str(_queue_file()) + ".worker.log", "ab")
    kwargs = {"stdin": subprocess.PIPE, "stdout": logf, "stderr": logf, "close_fds": True}
    if sys.platform.startswith("win"):
        # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP → not tied to Stash's job
        kwargs["creationflags"] = 0x00000008 | 0x00000200
    else:
        kwargs["start_new_session"] = True  # new session → survives parent death
    proc = subprocess.Popen([sys.executable, os.path.abspath(__file__)], **kwargs)
    try:
        proc.stdin.write(payload)
        proc.stdin.close()
    except Exception:
        pass
    return proc.pid


def _ensure_worker(server_connection):
    with _publish_lock(_queue_lock_dir()):
        q = _load_queue()
        if q.get("worker_pid") and _pid_alive(q["worker_pid"]):
            return q["worker_pid"]
        pid = _spawn_worker(server_connection)
        q["worker_pid"] = pid
        q["active"] = True
        _save_queue(q)
        return pid


def _free_bytes(path):
    """Free space where `path` is, or will be, created.  None if unknown."""
    import shutil
    path = Path(path)
    for p in (path, *path.parents):
        if p.exists():
            try:
                return shutil.disk_usage(p).free
            except OSError:
                return None
    return None


def _space_short(path, need, where="on the server"):
    """Message when `need` more bytes don't fit at `path`, else None."""
    keep = _int_env("MEGA_MIN_FREE_BYTES", 1 << 30)
    free = _free_bytes(path)
    if free is None or need + keep <= free:
        return None
    gb = lambda n: f"{n / (1 << 30):.1f} GB"
    return (f"Not enough space {where}: {gb(need)} needed, {gb(free)} free "
            f"({gb(keep)} is always kept free)")


def _transfer_left(m):
    """Bytes left in the account's MEGA transfer allowance.  None when unknown:
    free accounts have a limit per IP address that MEGA does not announce."""
    try:
        m.timeout = 20  # only a hint in the preview: not worth a long wait
        r = m._api_request({"a": "uq", "xfer": 1, "v": 1})
        top = r.get("mxfer")
        used = [r.get(k) or 0 for k in ("caxfer", "csxfer", "tuo", "tua")]
        return max(0, int(top - sum(used))) if top else None
    except Exception as e:
        print(f"[mega-import] transfer allowance unknown: {e}", file=sys.stderr)
        return None


def action_enqueue(args):
    """Expand the requested paths to individual files and append them to the
    background queue, then ensure the detached worker is running.  Returns
    immediately — the worker downloads independently of the UI."""
    paths = args.get("paths") or []
    dest = args.get("dest") or DEFAULT_DEST
    forced_name = args.get("dest_filename")
    # {remote path: filename} - the preview modal's "rename from folder" option.
    renames = args.get("dest_filenames") or {}
    # Mirrors the UI's "auto-add to library" setting for the detached worker.
    add_library = args.get("add_library") is not False
    dest_abs = str(Path(dest).expanduser().resolve())
    # MEGA folders to recreate under the destination; none = everything flat.
    roots = ["/" + str(r).strip("/") for r in args.get("folder_roots") or [] if str(r).strip("/")]

    # In those folders: "pic" and "video" instead of the MEGA subfolders.
    media_folders = bool(args.get("media_folders"))

    m = _get_mega()
    conn = _get_tree(m)
    new_items, errors, seen, root_handles, real_names = [], [], set(), {}, {}
    try:
        for remote in paths:
            if not remote.startswith("/"):
                remote = "/" + remote
            try:
                handle, _ = _db_resolve(conn, remote)
            except MegaError:
                errors.append({"path": remote, "error": "Path not found in MEGA"})
                continue
            trow = conn.execute("SELECT type FROM nodes WHERE handle=?", (handle,)).fetchone()
            is_folder = trow is not None and trow["type"] == 1
            if is_folder:
                files = [(r["handle"], r["path"], r["size"]) for r in _db_collect_files(conn, handle)]
            else:
                # MEGA allows several files with the same name in one folder:
                # they share this path, and all of them are wanted.
                files = [(r["handle"], r["path"], r["size"]) for r in conn.execute(
                    "SELECT handle, path, size FROM nodes WHERE path=? AND type=0", (remote.rstrip("/"),))]
            single = (len(paths) == 1 and not is_folder)
            for fh, fp, sz in files:
                if fh in seen:
                    continue
                seen.add(fh)
                root, sub = _split_root(fp, roots)
                if root and root not in root_handles:
                    root_handles[root] = _db_resolve(conn, root)[0]
                    real_names.update(conn.execute(
                        "SELECT handle, name FROM nodes WHERE handle=?", (root_handles[root],)).fetchall())
                below = _names_below(conn, fh, root_handles[root]) if root else None
                if below is not None:
                    sub = [_safe_dirname(n) for n in below]
                if root and media_folders:
                    sub = _media_folder(fp)
                real_names.update(conn.execute("SELECT handle, name FROM nodes WHERE handle=?", (fh,)).fetchall())
                new_items.append({
                    "handle": fh, "path": fp, "size": sz,
                    "dest": dest_abs, "folder": (root, sub),
                    # What to scan afterwards, and what may become a library path.
                    "scan_path": dest_abs, "dest_root": dest_abs,
                    "dest_filename": (forced_name if single else None) or renames.get(fp),
                    "add_library": add_library,
                    "status": "pending", "error": None, "saved_as": None, "added_at": _now(),
                })
    finally:
        conn.close()

    ids = []
    with _publish_lock(_queue_lock_dir()):
        q = _load_queue()
        # Monotonic, persisted counter — NOT len(items). A queue_clear shrinks
        # the list, so len-based ids could collide with a still-referenced row
        # from an earlier same-second batch and the UI (which merges rows by id)
        # would update the wrong file.
        # Reserve a distinct filename per file, against this batch and whatever
        # is already queued for the same destination.  Sorted so that re-running
        # the same import hands out the same names.
        names = _reserve_folders(dest_abs, root_handles, real_names) if root_handles else {}
        for it in new_items:
            root, sub = it.pop("folder")
            if root:
                it["scan_path"] = os.path.join(dest_abs, names[root])
                it["dest"] = os.path.join(it["scan_path"], *sub)
        claims = {}
        for it in q["items"]:
            if it.get("fname") and it.get("status") != "cancelled":
                claims.setdefault(it.get("dest"), {})[it["fname"].lower()] = it.get("handle")
        for it in sorted(new_items, key=lambda i: (i["path"], i["handle"])):
            name = real_names.get(it["handle"]) or it["path"]
            if "/" in name:
                # Before 1.9.1 only the part after the "/" was kept: don't fetch
                # a file again that is already there under that name.
                short = _slugify_filename(name.rsplit("/", 1)[-1])
                stem, ext = os.path.splitext(short)
                for old in (f"{stem}_{it['handle']}{ext}", short):
                    try:
                        if os.path.getsize(os.path.join(it["dest"], old)) == it["size"]:
                            name = old
                            break
                    except OSError:
                        pass
            it["fname"] = _unique_filename(
                it["dest_filename"] or name,
                it["handle"], it["size"], Path(it["dest"]), claims.setdefault(it["dest"], {}))
        # Refuse now rather than fill the disk hours later.  Files already there
        # cost nothing; those still waiting in the queue do.
        need = 0
        for it in new_items + [i for i in q["items"] if i.get("dest_root") == dest_abs
                               and i.get("status") in ("pending", "downloading", "paused")]:
            try:
                there = os.path.getsize(os.path.join(it["dest"], it["fname"])) == it["size"]
            except OSError:
                there = False
            need += 0 if there else (it.get("size") or 0)
        short = _space_short(dest_abs, need) if need else None
        if short:
            raise MegaError(f"{short}. Nothing was queued: select less, or free some space.", code="no_space")
        nxt = int(q.get("next_id") or 0)
        stamp = int(_now())
        for it in new_items:
            it["id"] = f"{stamp}-{nxt}"
            nxt += 1
            ids.append(it["id"])
        q["next_id"] = nxt
        if args.get("parallel") is not None:
            q["parallel"] = _parallel(args["parallel"])
        q["items"].extend(new_items)
        _save_queue(q)

    pid = _ensure_worker(_SERVER_CONNECTION)
    return {"queued": len(new_items), "ids": ids, "errors": errors, "worker_pid": pid}


def action_queue_status(_args):
    q = _load_queue()
    items = q.get("items", [])
    pid = q.get("worker_pid")
    worker_alive = bool(pid and _pid_alive(pid))
    unfinished = any(it["status"] in ("pending", "downloading") for it in items)

    # Self-heal: if there's work left but the worker is DEAD (killed by a
    # restart/reboot/crash), requeue and respawn.  We never kill an *alive*
    # worker on a staleness guess — a healthy worker can be mid-publish for
    # minutes and a second worker racing the same partial would corrupt it; a
    # stalled download self-recovers via the read timeout instead.  When
    # requeuing a stale "downloading" item we HONOR any outstanding cancel/pause
    # flag instead of blindly restarting it, so a cancel issued against a dead
    # worker doesn't silently re-download.  The worker's auth-failure path marks
    # items "error", so this can't loop.
    if unfinished and not worker_alive:
        print("[mega-import] queue_status: work pending, no live worker — respawning", file=sys.stderr)
        with _publish_lock(_queue_lock_dir()):
            q = _load_queue()
            for it in q["items"]:
                if it["status"] != "downloading":
                    continue
                ctl = it.get("control")
                if ctl == "cancel":
                    it["status"] = "cancelled"
                    it.pop("control", None)
                    _delete_partial(it.get("handle"))
                elif ctl == "pause":
                    it["status"] = "paused"
                    it.pop("control", None)
                else:
                    it["status"] = "pending"
            q["worker_pid"] = None
            _save_queue(q)
        _ensure_worker(_SERVER_CONNECTION)
        q = _load_queue()
        items = q.get("items", [])
        worker_alive = bool(q.get("worker_pid") and _pid_alive(q["worker_pid"]))

    # Opportunistically bound the queue file so reopening doesn't resurface a
    # pile of finished rows (and the JSON doesn't grow without limit).
    with _publish_lock(_queue_lock_dir()):
        q2 = _load_queue()
        if _prune_terminal(q2):
            _save_queue(q2)
            q = q2
            items = q.get("items", [])

    counts = {}
    for it in items:
        counts[it["status"]] = counts.get(it["status"], 0) + 1
    return {
        "items": items,
        "counts": counts,
        "worker_alive": worker_alive,
        # Set while the worker waits for the end of MEGA's transfer limit.
        "quota_until": q.get("quota_until") if (q.get("quota_until") or 0) > _now() else None,
        "updated_at": q.get("updated_at", 0),
    }


def action_queue_clear(args):
    """Drop / cancel queue items.

    - only_done=True  : keep the active set (pending+downloading+paused), drop
                        finished rows.  Used by "clear history".
    - default (False) : CANCEL EVERYTHING — signal each downloading item to stop
                        (and force it terminal if the worker isn't responsive),
                        then drop the rest.  Used by the import abort path so a
                        wedged "downloading" row can never survive a cancel-all.
    """
    only_done = bool(args.get("only_done"))
    with _publish_lock(_queue_lock_dir()):
        q = _load_queue()
        if only_done:
            q["items"] = [it for it in q["items"]
                          if it.get("status") in ("pending", "downloading", "paused")]
        else:
            responsive = _worker_responsive(q)
            kept = []
            for it in q["items"]:
                if it.get("status") != "downloading":
                    continue  # pending / paused / terminal → dropped
                if responsive:
                    it["control"] = "cancel"   # worker stops + discards partial
                    kept.append(it)
                else:
                    _delete_partial(it.get("handle"))  # no worker to honor it → drop now
            q["items"] = kept
        _save_queue(q)
    return {"remaining": len(_load_queue().get("items", []))}


def _item_control(item_id):
    """Current control flag ('pause'/'cancel'/None) for a queue item — read by
    the worker between download chunks to stop cooperatively."""
    for it in _load_queue().get("items", []):
        if it.get("id") == item_id:
            return it.get("control")
    return None


def action_queue_control(args):
    """Per-file control: pause | resume | cancel a single queued item.

    - pause:  stop downloading but KEEP the partial → resumes later from it.
    - resume: re-queue a paused/errored/cancelled item (downloads from its partial).
    - cancel: stop and DISCARD the partial.
    - retry_quota (no id): don't wait for the end of MEGA's transfer limit.
    - parallel (no id): download `value` files at a time, from now on.
    A file mid-download is signalled via a `control` flag the worker polls; a
    pending/paused one is updated directly.
    """
    item_id = args.get("id")
    op = (args.get("op") or "").lower()
    if op == "retry_quota":
        with _publish_lock(_queue_lock_dir()):
            q = _load_queue()
            if q.pop("quota_until", None):
                _save_queue(q)
        return {"ok": True, "op": op}
    if op == "parallel":
        with _publish_lock(_queue_lock_dir()):
            q = _load_queue()
            q["parallel"] = _parallel(args.get("value"))
            _save_queue(q)
        return {"ok": True, "op": op, "parallel": q["parallel"]}
    if not item_id or op not in ("pause", "resume", "cancel"):
        raise MegaError("queue_control needs id + op in pause|resume|cancel", code="bad_args")
    with _publish_lock(_queue_lock_dir()):
        q = _load_queue()
        it = next((x for x in q["items"] if x.get("id") == item_id), None)
        if not it:
            return {"ok": False, "error": "id not found"}
        st = it.get("status")
        # For a downloading item we normally set a cooperative `control` flag the
        # worker polls between chunks.  But if the worker is dead or wedged (not
        # responsive), it will NEVER poll the flag — so apply the terminal state
        # directly, otherwise the row stays "downloading" forever and the UI's
        # Import button stays disabled (the reported "stuck, can't add new" bug).
        responsive = _worker_responsive(q)
        if op == "pause":
            if st == "downloading":
                if responsive:
                    it["control"] = "pause"
                else:
                    it["status"] = "paused"
                    it.pop("control", None)
            elif st == "pending":
                it["status"] = "paused"
                it.pop("control", None)
        elif op == "resume":
            if st in ("paused", "error", "cancelled"):
                it["status"] = "pending"
                it["error"] = None
                it.pop("control", None)
        elif op == "cancel":
            if st == "downloading" and responsive:
                it["control"] = "cancel"          # worker stops + discards partial
            else:
                it["status"] = "cancelled"
                it.pop("control", None)
                _delete_partial(it.get("handle"))
        _save_queue(q)
    if op == "resume":
        _ensure_worker(_SERVER_CONNECTION)
    return {"ok": True, "op": op, "id": item_id}


def _wait_for_quota():
    """Sleep until MEGA's transfer limit is over.  Returns early when nothing is
    left to download or when the user asks to try now (quota_until removed)."""
    import time as _time
    while True:
        q = _load_queue()
        until = q.get("quota_until")
        if not until:
            return
        if _now() >= until or not any(it.get("status") == "pending" for it in q["items"]):
            with _publish_lock(_queue_lock_dir()):
                q = _load_queue()
                if q.get("quota_until") == until:
                    q.pop("quota_until")
                    _save_queue(q)
            return
        _time.sleep(min(5, max(0.05, until - _now())))


def _item_row(conn, item):
    """Line of a queued file in the tree index, or None."""
    # Resolve by the stable MEGA handle captured at enqueue, NOT the path: paths
    # can collide (duplicate names) and the tree index is rebuilt on a TTL, so a
    # path lookup can pick the wrong node or spuriously 404 a still-valid file.
    # Fall back to path only for legacy items that predate stored handles.
    import sqlite3
    cols = "SELECT handle, size, node_json FROM nodes WHERE "
    try:
        row = None
        if item.get("handle"):
            row = conn.execute(cols + "handle=? LIMIT 1", (item["handle"],)).fetchone()
        return row or conn.execute(cols + "path=? AND type=0 LIMIT 1", (item["path"],)).fetchone()
    except sqlite3.Error as e:
        print(f"[mega-import] tree index: {e}", file=sys.stderr)
        return None


def _worker_download(m, row, item, stop_check=None):
    """Download one queued file, `row` being its line in the tree index."""
    dest_path = Path(item["dest"]).expanduser().resolve()
    dest_path.mkdir(parents=True, exist_ok=True)
    staging_dir = None
    if _should_stage(dest_path):
        staging_dir = _staging_dir()
        staging_dir.mkdir(parents=True, exist_ok=True)
    if not row or not row["node_json"]:
        return {"status": "error", "error": "file no longer in tree index"}
    file_node = json.loads(row["node_json"])
    raw = (file_node.get("a") or {}).get("n", "download")
    # "fname" is reserved at enqueue; older queue entries don't have it.
    fname = item.get("fname") or _slugify_filename(item.get("dest_filename") or raw)
    target = dest_path / fname
    size = row["size"] or 0
    try:
        there = target.stat().st_size == size
    except OSError:
        there = False
    if not there:
        short = _space_short(dest_path, size) or _space_short(
            staging_dir or _partials_dir(), size, "in the server's temporary folder")
        if short:
            return {"status": "error", "error": short}
    if staging_dir is not None:
        _await_staging_capacity(staging_dir)
    return _download_one(m, row["handle"], file_node, dest_path, fname, target,
                         row["size"], item["path"], staging_dir, stop_check=stop_check)


def _gql(server_connection, query, variables=None):
    import requests
    sc = server_connection or {}
    scheme = (sc.get("Scheme") or "http").lower()
    port = sc.get("Port") or 9999
    url = f"{scheme}://localhost:{port}/graphql"
    cookies = {}
    sk = sc.get("SessionCookie") or {}
    if sk.get("Name"):
        cookies[sk["Name"]] = sk.get("Value", "")
    r = requests.post(url, json={"query": query, "variables": variables or {}}, cookies=cookies, timeout=120)
    r.raise_for_status()
    body = r.json()
    if body.get("errors"):
        raise RuntimeError(f"Stash GraphQL error: {str(body['errors'])[:300]}")
    return body


def _path_covered(path, roots):
    """True if `path` is one of `roots` or sits below one of them."""
    p = os.path.normcase(os.path.normpath(path))
    for root in roots:
        base = os.path.normcase(os.path.normpath(root))
        if p == base or p.startswith(base.rstrip(os.sep) + os.sep):
            return True
    return False


def _post_import(server_connection, dests, add_dests=None):
    """After the queue drains: register each dest as a library path and trigger
    a scan — via Stash's GraphQL using the session from server_connection — so
    imports appear without the UI doing anything.

    Only `add_dests` (default: all of `dests`) may be added as library paths,
    and only `dests` are scanned, not the whole library."""
    if not server_connection or not dests:
        return
    try:
        cfg = _gql(server_connection, "{configuration{general{stashes{path excludeImage excludeVideo}}}}")
        # configureGeneral REPLACES the list of library paths, so a config we
        # failed to read must stop here rather than count as "no paths yet".
        stashes = cfg["data"]["configuration"]["general"]["stashes"] or []
    except Exception as e:
        print(f"[mega-import] post-import: cannot read config: {e}", file=sys.stderr)
        return
    have = {s["path"] for s in stashes}
    to_add = [d for d in sorted(dests if add_dests is None else add_dests)
              if not _path_covered(d, have)]
    if to_add:
        newst = [{"path": s["path"], "excludeImage": s.get("excludeImage", False),
                  "excludeVideo": s.get("excludeVideo", False)} for s in stashes]
        newst += [{"path": d, "excludeImage": False, "excludeVideo": False} for d in to_add]
        _gql(server_connection,
             "mutation($i:ConfigGeneralInput!){configureGeneral(input:$i){stashes{path}}}",
             {"i": {"stashes": newst}})
        print(f"[mega-import] post-import: added to library: {to_add}", file=sys.stderr)
    _gql(server_connection, "mutation($i:ScanMetadataInput!){metadataScan(input:$i)}",
         {"i": {"paths": sorted(dests)}})
    print("[mega-import] post-import: scan triggered", file=sys.stderr)


def _mega_copy(m):
    """The same session for one more thread, with its own request numbers."""
    import copy
    c = copy.copy(m)
    c.sequence_num = random.randint(0, 0xFFFFFF)
    return c


def _run_item(m, row, item):
    """Download one item in a thread.  Returns the changes to its queue entry,
    plus "quota_until" when MEGA's transfer limit was reached.  Never raises."""
    try:
        # The item's control flag is read between chunks (see action_queue_control).
        return _worker_download(m, row, item, stop_check=lambda: _item_control(item["id"]))
    except _DownloadPaused:
        return {"status": "paused"}  # its partial is kept
    except _QuotaReached as e:
        print(f"[mega-import] MEGA transfer limit reached, next try in {e.wait}s", file=sys.stderr)
        return {"status": "pending", "quota_until": _now() + e.wait}
    except _DownloadCancelled:
        _delete_partial(item.get("handle"))
        return {"status": "cancelled"}
    except Exception as e:
        return {"status": "error", "error": f"{type(e).__name__}: {str(e)[:400]}"}


def _record_result(q, item, res):
    """Write what _run_item returned into the queue.  Returns the new status."""
    res = dict(res)
    until = res.pop("quota_until", None)
    if until:
        q["quota_until"] = max(until, q.get("quota_until") or 0)
    for it in q["items"]:
        if it.get("id") == item["id"]:
            it.update(res)
            if res["status"] != "pending":  # else a pause/cancel sent meanwhile stays set
                it.pop("control", None)
                if res["status"] != "paused":
                    it["finished_at"] = _now()
    return res["status"]


def _claim_items(q, running):
    """Pick the next files to download and mark them, given those `running`.
    Returns (entries to start, whether a pause or cancel was applied)."""
    limit = _parallel(q.get("parallel"))
    if len(running) >= limit:
        return [], False
    started, stopped = [], False
    # One download per MEGA file at a time: it has a single partial file.
    busy = {it.get("handle") for it in running}
    temp = _staging_dir()
    temp = temp if temp.exists() else _partials_dir()
    for it in q["items"]:
        if it["status"] != "pending":
            continue
        # Honor a cancel/pause issued while the item was pending/requeued
        # instead of clearing it and downloading anyway.
        ctl = it.pop("control", None)
        if ctl in ("cancel", "pause"):
            it["status"] = "cancelled" if ctl == "cancel" else "paused"
            if ctl == "cancel":
                it["finished_at"] = _now()
                if it.get("handle") not in busy:
                    _delete_partial(it.get("handle"))
            stopped = True
            continue
        if len(running) + len(started) >= limit:
            break
        if it.get("handle") and it["handle"] in busy:
            continue
        # Files that fit one by one may not fit together: wait for the others.
        others = running + started
        if others and _space_short(temp, sum(i.get("size") or 0 for i in others + [it])):
            break
        it["status"] = "downloading"
        it["started_at"] = _now()
        busy.add(it.get("handle"))
        started.append(it)
    return started, stopped


def _worker_loop(server_connection):
    global _QUEUE_CACHE
    _QUEUE_CACHE = {}
    try:
        _worker_run(server_connection)
    finally:
        _QUEUE_CACHE = None


def _worker_run(server_connection):
    print(f"[mega-import] worker started pid={os.getpid()}", file=sys.stderr)
    with _publish_lock(_queue_lock_dir()):
        q = _load_queue()
        q["worker_pid"] = os.getpid()
        q["active"] = True
        # We are the only worker (singleton). Any item still "downloading" is
        # from a previous worker that died mid-file (kill / restart / reboot) —
        # requeue it so this run retries it; byte-level resume means it picks up
        # from its kept partial blob, not from zero. HONOR an outstanding
        # cancel/pause flag rather than restarting a download the user stopped.
        requeued = 0
        for it in q["items"]:
            if it["status"] != "downloading":
                continue
            ctl = it.get("control")
            if ctl == "cancel":
                it["status"] = "cancelled"
                it.pop("control", None)
                _delete_partial(it.get("handle"))
            elif ctl == "pause":
                it["status"] = "paused"
                it.pop("control", None)
            else:
                it["status"] = "pending"
                requeued += 1
        _save_queue(q)
    if requeued:
        print(f"[mega-import] worker requeued {requeued} interrupted item(s)", file=sys.stderr)
    pruned = _prune_orphans()  # clear dead temp/staging blobs from prior runs
    if pruned:
        print(f"[mega-import] worker pruned {pruned} orphan temp file(s)", file=sys.stderr)
    try:
        m = _get_mega()
        conn = _get_tree(m)
    except Exception as e:
        print(f"[mega-import] worker auth/tree failed: {e}", file=sys.stderr)
        with _publish_lock(_queue_lock_dir()):
            q = _load_queue()
            q["active"] = False
            q["worker_pid"] = None
            for it in q["items"]:
                if it["status"] in ("pending", "downloading"):
                    it["status"] = "error"
                    it["error"] = f"worker: {_error_text(e)}"
            _save_queue(q)
        return

    dests, add_dests = set(), set()
    running = {}  # future -> item
    pool = _futures.ThreadPoolExecutor(MAX_PARALLEL, thread_name_prefix="mega-dl")
    try:
        while True:
            if not running:
                _wait_for_quota()
            done = [f for f in running if f.done()]
            with _publish_lock(_queue_lock_dir()):
                q = _load_queue()
                changed = bool(done)
                for f in done:
                    item = running.pop(f)
                    if _record_result(q, item, f.result()) == "ok":
                        # Entries queued before 1.7.0 only have "dest".
                        dests.add(item.get("scan_path") or item["dest"])
                        if item.get("add_library") is not False:
                            add_dests.add(item.get("dest_root") or item["dest"])
                started = []
                if not q.get("quota_until"):
                    started, stopped = _claim_items(q, list(running.values()))
                    changed = changed or bool(started or stopped)
                finished = not running and not started and not any(
                    it["status"] == "pending" for it in q["items"])
                if finished:
                    _prune_terminal(q)   # bound the queue once it's drained
                    q.pop("quota_until", None)
                    q["active"] = False
                    q["worker_pid"] = None
                if changed or finished:
                    _save_queue(q)
                # Copies: the queue's own entries belong to whoever holds the lock.
                started = [dict(it) for it in started]
            if finished:
                break
            for item in started:
                running[pool.submit(_run_item, _mega_copy(m), _item_row(conn, item), item)] = item
            # The timeout lets files queued meanwhile, or a new setting, in.
            _futures.wait(running, timeout=2, return_when=_futures.FIRST_COMPLETED)
    finally:
        pool.shutdown(wait=True)
        try:
            conn.close()
        except Exception:
            pass

    try:
        _post_import(server_connection, dests, add_dests)
    except Exception as e:
        print(f"[mega-import] post-import failed: {e}", file=sys.stderr)
    print("[mega-import] worker finished", file=sys.stderr)


def action_temp_progress(args):
    """Snapshot of in-flight download blobs for the real-byte progress UI.

    Returns [{name, size, mtime, age_s, handle?}] for legacy `megapy_*` temps
    and for resumable-download partials (`mega_partials/<handle>.part`, which
    carry a `handle` so the UI can match a row to its exact partial). Also
    opportunistically prunes anything older than 1 hour (orphans from dead
    downloads); actively-written blobs keep a fresh mtime so they're kept.
    """
    import tempfile, glob, time as _time
    tmp_dir = tempfile.gettempdir()
    out = []
    cutoff_orphan = _time.time() - 3600  # 1h
    pruned = 0
    candidates = [(p, None) for p in glob.glob(str(Path(tmp_dir) / "megapy_*"))]
    pdir = _partials_dir()
    keep = _resumable_handles()
    if pdir.exists():
        candidates += [(str(p), p.stem) for p in pdir.glob("*.part")]  # stem = handle
    for path, handle in candidates:
        try:
            st = Path(path).stat()
        except OSError:
            continue
        if st.st_mtime < cutoff_orphan and handle not in keep:
            try:
                Path(path).unlink()
                pruned += 1
                continue
            except OSError:
                pass
        entry = {
            "name": Path(path).name,
            "size": st.st_size,
            "mtime": st.st_mtime,
            "age_s": int(_time.time() - st.st_mtime),
        }
        if handle:
            entry["handle"] = handle
        out.append(entry)
    out.sort(key=lambda x: x["mtime"])
    return {"files": out, "pruned_orphans": pruned, "now": _time.time()}


def action_cleanup_temp(args):
    """Delete every /tmp/megapy_* temp and staged-but-unpublished file
    regardless of age.  Use sparingly — will trash an in-flight download or a
    file mid-publish if you hit it during one.  Frontend surfaces this as a
    Settings button."""
    import tempfile, glob
    tmp_dir = tempfile.gettempdir()
    deleted = 0
    bytes_freed = 0
    # mega.py download temps + staging-dir orphans (staged files + .part sidecars).
    targets = glob.glob(str(Path(tmp_dir) / "megapy_*"))
    staging = _staging_dir()
    if staging.exists():
        for p in staging.glob("*"):
            if p.is_file() and p.name != ".publish.lock":
                targets.append(str(p))
    for path in targets:
        try:
            sz = Path(path).stat().st_size
            Path(path).unlink()
            deleted += 1
            bytes_freed += sz
        except OSError:
            continue
    return {"deleted": deleted, "bytes_freed": bytes_freed}


def action_preview(args):
    """Recursively expand the selected paths and return a preview manifest:
      { total_files, total_size, by_ext: {ext: {count, bytes}}, files: [{path, size, ext}] }
    No download happens.  Used by the UI to show a confirm dialog before
    committing to a multi-GB folder import.
    """
    paths = args.get("paths") or []
    m = _get_mega()
    conn = _get_tree(m)

    out_files = []
    try:
        for remote in paths:
            if not remote.startswith("/"):
                remote = "/" + remote
            try:
                handle, _ = _db_resolve(conn, remote)
            except MegaError:
                continue
            trow = conn.execute("SELECT type, path, size FROM nodes WHERE handle=?", (handle,)).fetchone()
            if trow is None:
                continue
            if trow["type"] == 1:
                leafs = [(r["path"], r["size"]) for r in _db_collect_files(conn, handle)]
            else:
                leafs = [(trow["path"], trow["size"])]
            for fp, sz in leafs:
                sz = sz or 0
                ext = fp.rsplit(".", 1)[-1].lower() if "." in fp else ""
                out_files.append({"path": fp, "size": sz, "ext": ext})
    finally:
        conn.close()
    dest = Path(args.get("dest") or DEFAULT_DEST).expanduser().resolve()

    by_ext = {}
    for f in out_files:
        bucket = by_ext.setdefault(f["ext"], {"count": 0, "bytes": 0})
        bucket["count"] += 1
        bucket["bytes"] += f["size"]

    return {
        "total_files": len(out_files),
        "total_size": sum(f["size"] for f in out_files),
        "by_ext": by_ext,
        "files": out_files,
        "free": _free_bytes(dest),
        "keep_free": _int_env("MEGA_MIN_FREE_BYTES", 1 << 30),
        "transfer_left": _transfer_left(m),
    }


ACTIONS = {
    "check": action_check,
    "whoami": action_whoami,
    "login": action_login,
    "logout": action_logout,
    "list": action_list,
    "find": action_find,
    "preview": action_preview,
    "temp_progress": action_temp_progress,
    "cleanup_temp": action_cleanup_temp,
    "download": action_download,
    "enqueue": action_enqueue,
    "queue_status": action_queue_status,
    "queue_clear": action_queue_clear,
    "queue_control": action_queue_control,
}


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _write(result, error):
    """Write {"output": result, "error": error} and exit."""
    sys.stdout.write(json.dumps({"output": result, "error": error}))
    sys.stdout.flush()
    # Always exit 0: errors are encoded in the JSON payload so Stash routes them
    # through runPluginOperation's GraphQL error rather than crashing the job.
    sys.exit(0)


def main():
    # Read the args JSON as UTF-8 explicitly — reading via the text wrapper can
    # use the platform codec (cp1252 on Windows) and corrupt non-ASCII paths.
    try:
        raw = sys.stdin.buffer.read().decode("utf-8")
    except Exception:
        raw = sys.stdin.read()
    if not raw.strip():
        _write(None, "empty stdin")
        return

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as e:
        _write(None, f"invalid JSON: {e}")
        return

    # Stash wraps task args: {"args": {...}, "server_connection": {...}}
    args = payload.get("args") if isinstance(payload, dict) and "args" in payload else payload
    if not isinstance(args, dict):
        _write(None, "args must be an object")
        return

    # Capture the server connection (scheme/port/session cookie) so the detached
    # worker can call back into Stash (library-add + scan) after downloading.
    global _SERVER_CONNECTION
    if isinstance(payload, dict) and isinstance(payload.get("server_connection"), dict):
        _SERVER_CONNECTION = payload["server_connection"]

    action = args.get("action")
    if not action:
        _write(None, "missing 'action'")
        return

    # The detached background worker is not a normal request/response action —
    # it loops until the queue drains and writes status to the queue file.
    if action == "__worker":
        _worker_loop(_SERVER_CONNECTION)
        sys.exit(0)

    handler = ACTIONS.get(action)
    if not handler:
        _write(None, f"unknown action '{action}'. valid: {sorted(ACTIONS)}")
        return

    try:
        result = handler(args)
        _write(result, None)
    except MegaError as e:
        _write(None, str(e))
    except Exception as e:
        text = _error_text(e)
        _write(None, text if text != str(e) else f"unhandled error: {e}")


if __name__ == "__main__":
    main()
