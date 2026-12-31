"""
Unit tests for mega_import.py (mega.py edition).

Run with:
    python -m unittest test_mega_import -v

No MEGAcmd, no Stash, no network required — mega.py calls are mocked.
"""

import base64
import hashlib
import io
import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _run_main(input_dict, *, as_stash=True):
    """Feed a payload to main() and return the decoded output dict."""
    import mega_import
    payload = {"args": input_dict} if as_stash else input_dict
    stdin_data = json.dumps(payload)
    captured = io.StringIO()
    with (
        patch("sys.stdin", io.StringIO(stdin_data)),
        patch("sys.stdout", captured),
        patch("sys.exit"),
    ):
        mega_import.main()
    return json.loads(captured.getvalue())


def _fake_files():
    """Minimal flat files dict: root + one folder + two files."""
    return {
        "root1": {"h": "root1", "t": 2, "p": None,    "a": None},
        "fold1": {"h": "fold1", "t": 1, "p": "root1", "a": {"n": "Movies"}, "s": None},
        "file1": {"h": "file1", "t": 0, "p": "fold1", "a": {"n": "video.mp4"}, "s": 1048576},
        "file2": {"h": "file2", "t": 0, "p": "root1", "a": {"n": "readme.txt"}, "s": 512},
    }


# ---------------------------------------------------------------------------
# Session token encoding / decoding
# ---------------------------------------------------------------------------

class SessionTokenTests(unittest.TestCase):
    def test_roundtrip_bytes(self):
        """bytes master_key (all values 0-255) round-trips back as bytes."""
        import mega_import
        sid = "abc123session"
        mk = bytes(range(16))
        token = mega_import._session_to_token(sid, mk)
        sid2, mk2 = mega_import._token_to_session(token)
        self.assertEqual(sid, sid2)
        self.assertEqual(mk, mk2)

    def test_roundtrip_uint32_list(self):
        """mega.py's uint32-list master_key round-trips back as a list."""
        import mega_import
        sid = "test_sid"
        mk = [839131258, 831372324, 2413830786, 1183591628]  # real mega.py format
        token = mega_import._session_to_token(sid, mk)
        sid2, mk2 = mega_import._token_to_session(token)
        self.assertEqual(sid, sid2)
        self.assertEqual(mk, mk2)

    def test_null_master_key(self):
        import mega_import
        token = mega_import._session_to_token("sid", None)
        sid, mk = mega_import._token_to_session(token)
        self.assertEqual("sid", sid)
        self.assertIsNone(mk)

    def test_invalid_token_raises(self):
        import mega_import
        from mega_import import MegaError
        with self.assertRaises(MegaError):
            mega_import._token_to_session("not-valid-base64!!!")

    def test_empty_sid_raises(self):
        import mega_import
        from mega_import import MegaError
        bad = base64.b64encode(json.dumps({"sid": "", "mk": []}).encode()).decode()
        with self.assertRaises(MegaError):
            mega_import._token_to_session(bad)


# ---------------------------------------------------------------------------
# File-tree helpers
# ---------------------------------------------------------------------------

class NodePathTests(unittest.TestCase):
    def setUp(self):
        import mega_import
        self.files = _fake_files()
        self.np = mega_import._node_path

    def test_root_is_slash(self):
        self.assertEqual("/", self.np("root1", self.files, {}))

    def test_first_level_folder(self):
        self.assertEqual("/Movies", self.np("fold1", self.files, {}))

    def test_nested_file(self):
        self.assertEqual("/Movies/video.mp4", self.np("file1", self.files, {}))

    def test_root_level_file(self):
        self.assertEqual("/readme.txt", self.np("file2", self.files, {}))

    def test_unknown_node_returns_slash(self):
        self.assertEqual("/", self.np("nope", self.files, {}))

    def test_cache_populated(self):
        cache = {}
        import mega_import
        mega_import._node_path("file1", self.files, cache)
        self.assertIn("file1", cache)
        self.assertIn("fold1", cache)
        self.assertIn("root1", cache)


class FindByPathTests(unittest.TestCase):
    def setUp(self):
        import mega_import
        self.files = _fake_files()
        self.fbp = mega_import._find_by_path

    def test_root(self):
        nid, node = self.fbp(self.files, "/")
        self.assertEqual("root1", nid)

    def test_folder(self):
        nid, node = self.fbp(self.files, "/Movies")
        self.assertEqual("fold1", nid)

    def test_nested_file(self):
        nid, node = self.fbp(self.files, "/Movies/video.mp4")
        self.assertEqual("file1", nid)

    def test_missing_path_raises(self):
        from mega_import import MegaError
        with self.assertRaises(MegaError) as cm:
            self.fbp(self.files, "/DoesNotExist")
        self.assertEqual("not_found", cm.exception.code)

    def test_trailing_slash_stripped(self):
        nid, _ = self.fbp(self.files, "/Movies/")
        self.assertEqual("fold1", nid)


class ListChildrenTests(unittest.TestCase):
    def setUp(self):
        import mega_import
        self.files = _fake_files()
        self.lc = mega_import._list_children

    def test_root_children_sorted_folders_first(self):
        items = self.lc(self.files, "root1", "/")
        self.assertEqual("folder", items[0]["type"])
        self.assertEqual("Movies", items[0]["name"])
        self.assertEqual("file", items[1]["type"])
        self.assertEqual("readme.txt", items[1]["name"])

    def test_folder_children(self):
        items = self.lc(self.files, "fold1", "/Movies")
        self.assertEqual(1, len(items))
        self.assertEqual("file", items[0]["type"])
        self.assertEqual("/Movies/video.mp4", items[0]["path"])

    def test_size_included(self):
        items = self.lc(self.files, "fold1", "/Movies")
        self.assertEqual(1048576, items[0]["size"])

    def test_alphabetical_within_type(self):
        files = _fake_files()
        files["fold2"] = {"h": "fold2", "t": 1, "p": "root1", "a": {"n": "AAA"}, "s": None}
        items = self.lc(files, "root1", "/")
        folder_names = [i["name"] for i in items if i["type"] == "folder"]
        self.assertEqual(["AAA", "Movies"], folder_names)


# ---------------------------------------------------------------------------
# Action: check
# ---------------------------------------------------------------------------

class ActionCheckTests(unittest.TestCase):
    def test_returns_version_and_backend(self):
        import mega_import
        result = mega_import.action_check({})
        self.assertIn("mega.py", result["version"])
        self.assertEqual("mega.py", result["backend"])


# ---------------------------------------------------------------------------
# Action: whoami
# ---------------------------------------------------------------------------

class ActionWhoamiTests(unittest.TestCase):
    def test_null_when_not_logged_in(self):
        import mega_import
        with patch.object(mega_import, "_load_saved_token", return_value=None):
            result = mega_import.action_whoami({})
        self.assertIsNone(result["email"])

    def test_returns_email_when_logged_in(self):
        import mega_import
        mock_mega = MagicMock()
        mock_mega.get_user.return_value = {"email": "test@example.com"}
        token = mega_import._session_to_token("sid123", bytes(16))
        with (
            patch.object(mega_import, "_load_saved_token", return_value=token),
            patch.object(mega_import, "_make_mega", return_value=mock_mega),
        ):
            result = mega_import.action_whoami({})
        self.assertEqual("test@example.com", result["email"])

    def test_null_on_api_error(self):
        import mega_import
        mock_mega = MagicMock()
        mock_mega.get_user.side_effect = Exception("network error")
        token = mega_import._session_to_token("sid123", bytes(16))
        with (
            patch.object(mega_import, "_load_saved_token", return_value=token),
            patch.object(mega_import, "_make_mega", return_value=mock_mega),
        ):
            result = mega_import.action_whoami({})
        self.assertIsNone(result["email"])


# ---------------------------------------------------------------------------
# Action: login
# ---------------------------------------------------------------------------

class ActionLoginTests(unittest.TestCase):
    def test_missing_args_raises(self):
        import mega_import
        from mega_import import MegaError
        with self.assertRaises(MegaError) as cm:
            mega_import.action_login({})
        self.assertEqual("bad_args", cm.exception.code)

    def test_email_password_login_returns_token(self):
        import mega_import
        mock_instance = MagicMock()
        mock_instance.sid = "test_sid"
        mock_instance.master_key = bytes(16)
        mock_instance.get_user.return_value = {"email": "user@mega.nz"}
        mock_mega_cls = MagicMock()
        mock_mega_cls.return_value = mock_instance

        with (
            patch.dict("sys.modules", {"mega": MagicMock(Mega=mock_mega_cls)}),
            patch.object(mega_import, "_save_session", return_value="TOKEN123"),
        ):
            result = mega_import.action_login({"email": "user@mega.nz", "password": "pw"})
        self.assertEqual("user@mega.nz", result["email"])
        self.assertEqual("TOKEN123", result["session_token"])
        # Mega.login() would download the whole account tree.
        mock_instance.login.assert_not_called()
        mock_instance.get_files.assert_not_called()

    def _failed_login(self, exc, **args):
        import mega_import
        sent = []

        class FakeMega:
            def _api_request(self, data):
                sent.append(data)
                raise exc

            def _login_user(self, email, password):
                self._api_request({"a": "us", "user": email})
        with patch.dict("sys.modules", {"mega": MagicMock(Mega=FakeMega)}):
            with self.assertRaises(mega_import.MegaError) as cm:
                mega_import.action_login({"email": "u", "password": "p", **args})
        return cm.exception, sent

    def test_two_factor_code_is_requested_then_sent(self):
        err, sent = self._failed_login(KeyError(-26))
        self.assertEqual("mfa_required", err.code)
        self.assertNotIn("mfa", sent[0])
        exc = Exception("EFAILED"); exc.code = -5
        err, sent = self._failed_login(exc, mfa="123 456")
        self.assertEqual("mfa_required", err.code)
        self.assertEqual("123456", sent[0]["mfa"])

    def test_wrong_password_message(self):
        exc = Exception("ENOENT, Object (typically, node or user) not found"); exc.code = -9
        self.assertEqual("Wrong email or password.", str(self._failed_login(exc)[0]))

    def test_session_token_login(self):
        import mega_import
        token = mega_import._session_to_token("sid_abc", bytes(16))
        mock_mega = MagicMock()
        mock_mega.get_user.return_value = {"email": "restored@mega.nz"}
        with (
            patch.object(mega_import, "_make_mega", return_value=mock_mega),
            patch.object(mega_import, "_save_session", return_value=token),
        ):
            result = mega_import.action_login({"session_token": token})
        self.assertEqual("restored@mega.nz", result["email"])

    def test_bad_session_token_raises(self):
        import mega_import
        from mega_import import MegaError
        bad_token = base64.b64encode(b"garbage").decode()
        with self.assertRaises(MegaError):
            mega_import.action_login({"session_token": bad_token})


# ---------------------------------------------------------------------------
# Action: logout
# ---------------------------------------------------------------------------

class ActionLogoutTests(unittest.TestCase):
    def test_deletes_session_file(self):
        import mega_import
        with tempfile.NamedTemporaryFile(delete=False) as f:
            tmp = Path(f.name)
        tmp.write_text("session")
        with patch.object(mega_import, "SESSION_FILE", tmp):
            mega_import.action_logout({})
        self.assertFalse(tmp.exists())

    def test_no_error_if_file_missing(self):
        import mega_import
        with patch.object(mega_import, "SESSION_FILE", Path("/nonexistent/nowhere")):
            result = mega_import.action_logout({})
        self.assertEqual({}, result)


# ---------------------------------------------------------------------------
# Action: find
# ---------------------------------------------------------------------------

class ActionFindTests(unittest.TestCase):
    def setUp(self):
        import os
        fd, self._dbpath = tempfile.mkstemp(suffix=".sqlite")
        os.close(fd); os.unlink(self._dbpath)  # _get_tree ingests on first use
        os.environ["MEGA_TREE_DB"] = self._dbpath
        import mega_import
        p = patch.object(mega_import, "_tree_fetch", lambda m, cached: (m.get_files(), {"sn": ""}))
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        import os
        os.environ.pop("MEGA_TREE_DB", None)
        for suffix in ("", ".building"):
            try: os.unlink(self._dbpath + suffix)
            except OSError: pass

    def _patched_mega(self):
        import mega_import
        mock_mega = MagicMock()
        mock_mega.sid = "testsid"
        mock_mega.get_files.return_value = _fake_files()
        token = mega_import._session_to_token("s", bytes(16))
        return mock_mega, token

    def test_requires_query(self):
        import mega_import
        from mega_import import MegaError
        mock_mega, token = self._patched_mega()
        with (
            patch.object(mega_import, "_load_saved_token", return_value=token),
            patch.object(mega_import, "_make_mega", return_value=mock_mega),
        ):
            with self.assertRaises(MegaError) as cm:
                mega_import.action_find({})
        self.assertEqual("bad_args", cm.exception.code)

    def test_finds_file_by_name_substring(self):
        import mega_import
        mock_mega, token = self._patched_mega()
        with (
            patch.object(mega_import, "_load_saved_token", return_value=token),
            patch.object(mega_import, "_make_mega", return_value=mock_mega),
        ):
            result = mega_import.action_find({"query": "video"})
        paths = [r["path"] for r in result]
        self.assertIn("/Movies/video.mp4", paths)

    def test_no_match_returns_empty(self):
        import mega_import
        mock_mega, token = self._patched_mega()
        with (
            patch.object(mega_import, "_load_saved_token", return_value=token),
            patch.object(mega_import, "_make_mega", return_value=mock_mega),
        ):
            result = mega_import.action_find({"query": "XXXXXXXX"})
        self.assertEqual([], result)

    def test_path_filter(self):
        import mega_import
        mock_mega, token = self._patched_mega()
        with (
            patch.object(mega_import, "_load_saved_token", return_value=token),
            patch.object(mega_import, "_make_mega", return_value=mock_mega),
        ):
            # readme.txt is at root, search inside /Movies
            result = mega_import.action_find({"query": "readme", "path": "/Movies"})
        self.assertEqual([], result)


# ---------------------------------------------------------------------------
# Hashcash helpers
# ---------------------------------------------------------------------------

class MegaBase64Tests(unittest.TestCase):
    def test_encode_decode_roundtrip(self):
        import mega_import
        for b in [b"", b"\x00", b"\xff" * 4, bytes(range(48))]:
            encoded = mega_import._mega_b64_encode(b)
            decoded = mega_import._mega_b64_decode(encoded)
            self.assertEqual(b, decoded)

    def test_no_padding_in_output(self):
        import mega_import
        enc = mega_import._mega_b64_encode(b"\x00\x00\x00")  # 4 chars, no =
        self.assertNotIn("=", enc)

    def test_uses_mega_alphabet(self):
        import mega_import
        # all output chars must be in A-Za-z0-9-_
        enc = mega_import._mega_b64_encode(bytes(range(256)))
        allowed = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
        self.assertTrue(all(c in allowed for c in enc))

    def test_accepts_standard_base64_chars(self):
        """Decode must treat + as - and / as _ (lenient)."""
        import mega_import
        # encode with standard base64 then swap chars and decode with mega
        b = bytes(range(48))
        std = base64.b64encode(b).decode().rstrip("=").replace("+", "-").replace("/", "_")
        # decode the MEGA-alphabet version and also the standard chars
        out_mega = mega_import._mega_b64_decode(std)
        out_std  = mega_import._mega_b64_decode(
            std.replace("-", "+").replace("_", "/")
        )
        self.assertEqual(out_mega, out_std)


class HashcashThresholdTests(unittest.TestCase):
    def test_known_values(self):
        import mega_import
        # From SDK: threshold(e) = (((e&63)<<1)+1) << ((e>>6)*7+3)
        for e, expected in [(0, 8), (1, 24), (63, 1016), (100, 74752), (200, 285212672)]:
            self.assertEqual(expected, mega_import._hc_threshold(e),
                             msg=f"threshold({e})")


class HashcashParseHeaderTests(unittest.TestCase):
    def test_valid_header(self):
        import mega_import
        token = "A" * 64
        val = f"1:100:1731410499:{token}"
        result = mega_import._parse_hashcash_header(val)
        self.assertIsNotNone(result)
        tok, ease = result
        self.assertEqual(token, tok)
        self.assertEqual(100, ease)

    def test_wrong_version_rejected(self):
        import mega_import
        self.assertIsNone(mega_import._parse_hashcash_header(f"2:100:123:{'A'*64}"))

    def test_wrong_token_length_rejected(self):
        import mega_import
        self.assertIsNone(mega_import._parse_hashcash_header(f"1:100:123:{'A'*63}"))

    def test_bad_easiness_rejected(self):
        import mega_import
        self.assertIsNone(mega_import._parse_hashcash_header(f"1:256:123:{'A'*64}"))


class GencashTests(unittest.TestCase):
    """Test the proof-of-work solver with a high easiness (trivial difficulty)."""

    @staticmethod
    def _make_token_b64() -> str:
        """Return a valid 48-byte MEGA-base64 token."""
        import mega_import
        return mega_import._mega_b64_encode(bytes(range(48)))

    def test_returns_valid_prefix(self):
        """gencash with easiness=255 (easiest) must return a valid 4-byte prefix."""
        import mega_import
        token_b64 = self._make_token_b64()
        prefix_b64 = mega_import._gencash(token_b64, easiness=255)
        # Must decode to exactly 4 bytes
        prefix_bytes = mega_import._mega_b64_decode(prefix_b64)
        self.assertEqual(4, len(prefix_bytes))

    def test_prefix_satisfies_threshold(self):
        """The returned prefix must genuinely satisfy SHA-256 ≤ threshold(easiness)."""
        import mega_import
        token_b64 = self._make_token_b64()
        token_bin = mega_import._mega_b64_decode(token_b64)
        easiness = 255

        prefix_b64 = mega_import._gencash(token_b64, easiness=easiness)
        prefix_bytes = mega_import._mega_b64_decode(prefix_b64)

        # Rebuild the buffer exactly as the SDK does
        BUF_SIZE = 4 + 262144 * 48
        buf = bytearray(BUF_SIZE)
        buf[0:4] = prefix_bytes
        buf[4:4 + 48] = token_bin
        filled = 48
        while filled < 262144 * 48:
            chunk = min(filled, 262144 * 48 - filled)
            buf[4 + filled : 4 + filled + chunk] = buf[4 : 4 + filled]
            filled += chunk

        digest = hashlib.sha256(bytes(buf)).digest()
        first_word, = struct.unpack(">I", digest[:4])
        threshold = mega_import._hc_threshold(easiness)
        self.assertLessEqual(first_word, threshold,
            msg=f"first_word={first_word:#010x} > threshold={threshold:#010x}")

    def test_bad_token_raises(self):
        import mega_import
        from mega_import import MegaError
        # token that decodes to wrong number of bytes
        short_token = mega_import._mega_b64_encode(b"\x00" * 10)  # 10 bytes, not 48
        with self.assertRaises(MegaError) as cm:
            mega_import._gencash(short_token, easiness=255)
        self.assertEqual("bad_hashcash", cm.exception.code)


# ---------------------------------------------------------------------------
# Main dispatch
# ---------------------------------------------------------------------------

class MainDispatchTests(unittest.TestCase):
    def test_empty_stdin(self):
        import mega_import
        captured = io.StringIO()
        with (
            patch("sys.stdin", io.StringIO("")),
            patch("sys.stdout", captured),
            patch("sys.exit"),
        ):
            mega_import.main()
        out = json.loads(captured.getvalue())
        self.assertIsNone(out["output"])
        self.assertIsNotNone(out["error"])

    def test_unknown_action(self):
        out = _run_main({"action": "bogus"})
        self.assertIsNone(out["output"])
        self.assertIn("bogus", out["error"])

    def test_missing_action(self):
        out = _run_main({})
        self.assertIsNone(out["output"])
        self.assertIn("action", out["error"])

    def test_stash_mode_unwraps_args(self):
        """Stash wraps args in {"args": {...}}; main() must unwrap them."""
        import mega_import
        payload = json.dumps({"args": {"action": "check"}})
        captured = io.StringIO()
        with (
            patch("sys.stdin", io.StringIO(payload)),
            patch("sys.stdout", captured),
            patch("sys.exit"),
        ):
            mega_import.main()
        out = json.loads(captured.getvalue())
        self.assertIsNone(out["error"])
        self.assertIn("mega.py", out["output"]["version"])

    def test_not_logged_in_returns_error(self):
        import mega_import
        # Hermetic: ignore any real on-disk session so we exercise the
        # logged-out path regardless of the dev's environment.
        with patch.object(mega_import, "_load_saved_token", return_value=None):
            out = _run_main({"action": "list", "path": "/"})
        self.assertIsNone(out["output"])
        self.assertIn("log in", out["error"].lower())

    def test_check_succeeds_without_auth(self):
        out = _run_main({"action": "check"})
        self.assertIsNone(out["error"])
        self.assertIsNotNone(out["output"])

    def test_expired_session_gives_a_clear_message(self):
        import mega_import
        esid = Exception("ESID, Invalid or expired user session, please relogin")
        with patch.dict(mega_import.ACTIONS, {"list": MagicMock(side_effect=esid)}):
            out = _run_main({"action": "list", "path": "/"})
        self.assertIn("session expired", out["error"])
        self.assertNotIn("unhandled", out["error"])

    def test_output_null_on_error(self):
        out = _run_main({"action": "login"})   # missing email+password
        self.assertIsNone(out["output"])
        self.assertIsNotNone(out["error"])

    def test_error_null_on_success(self):
        out = _run_main({"action": "check"})
        self.assertIsNone(out["error"])
        self.assertIsNotNone(out["output"])


# ---------------------------------------------------------------------------
# Anti-NFS-saturation: staging decision + serialized paced publish
# ---------------------------------------------------------------------------

class StagingDecisionTests(unittest.TestCase):
    def setUp(self):
        import mega_import
        self.mod = mega_import

    def test_should_stage_env_off(self):
        with patch.dict("os.environ", {"MEGA_STAGING": "off"}):
            self.assertFalse(self.mod._should_stage(Path(tempfile.gettempdir())))

    def test_should_stage_env_force(self):
        with patch.dict("os.environ", {"MEGA_STAGING": "force"}):
            self.assertTrue(self.mod._should_stage(Path(tempfile.gettempdir())))

    def test_should_stage_auto_local_is_false(self):
        # A local temp dir is never a network fs → no staging by default.
        with patch.dict("os.environ", {}, clear=False):
            import os
            os.environ.pop("MEGA_STAGING", None)
            self.assertFalse(self.mod._should_stage(Path(tempfile.gettempdir())))

    def test_is_network_fs_non_linux_false(self):
        with patch.object(self.mod.sys, "platform", "win32"):
            self.assertFalse(self.mod._is_network_fs("/anything"))

    def test_is_network_fs_detects_nfs_from_mounts(self):
        mounts = (
            "proc /proc proc rw 0 0\n"
            "/dev/sda1 / ext4 rw 0 0\n"
            "172.16.10.10:/dl /mnt/dl nfs4 rw 0 0\n"
        )
        with (
            patch.object(self.mod.sys, "platform", "linux"),
            patch("builtins.open", return_value=io.StringIO(mounts)),
            patch("os.path.realpath", side_effect=lambda p: p),
        ):
            self.assertTrue(self.mod._is_network_fs("/mnt/dl/adult-media"))
            self.assertFalse(self.mod._is_network_fs("/home/user/x"))


class PublishTests(unittest.TestCase):
    def setUp(self):
        import mega_import
        self.mod = mega_import

    def test_publish_copies_bytes_and_removes_source(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            stage = d / "stage"
            stage.mkdir()
            dest = d / "dest"
            dest.mkdir()
            src = stage / "video.mp4"
            payload = b"x" * (40 * 1024 * 1024 + 1234)  # > one 16MB chunk
            src.write_bytes(payload)
            dst = dest / "video.mp4"

            # Tiny fsync cadence to exercise the periodic-flush branch.
            with patch.dict("os.environ", {"MEGA_PUBLISH_FSYNC_EVERY": str(1 << 20)}):
                self.mod._publish(src, dst, stage)

            self.assertTrue(dst.exists())
            self.assertEqual(dst.read_bytes(), payload)
            self.assertFalse(src.exists(), "source should be removed after publish")
            self.assertFalse((Path(str(dst) + ".part")).exists(), "no .part leftover")

    def test_publish_lock_is_reentrant_across_calls(self):
        # Two sequential publishes through the same lock dir must both succeed
        # (lock acquired and released cleanly each time).
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            stage = d / "stage"; stage.mkdir()
            dest = d / "dest"; dest.mkdir()
            for name in ("a.bin", "b.bin"):
                src = stage / name
                src.write_bytes(b"data-" + name.encode())
                self.mod._publish(src, dest / name, stage)
            self.assertEqual((dest / "a.bin").read_bytes(), b"data-a.bin")
            self.assertEqual((dest / "b.bin").read_bytes(), b"data-b.bin")


# ---------------------------------------------------------------------------
# SQLite tree index (ingest + indexed queries)
# ---------------------------------------------------------------------------

class TreeIndexTests(unittest.TestCase):
    def setUp(self):
        import os, mega_import
        self.mod = mega_import
        fd, self._dbpath = tempfile.mkstemp(suffix=".sqlite")
        os.close(fd); os.unlink(self._dbpath)
        os.environ["MEGA_TREE_DB"] = self._dbpath
        self.mod._tree_ingest(_fake_files(), "sid1")
        self.conn = self.mod._tree_conn()

    def tearDown(self):
        import os
        try: self.conn.close()
        except Exception: pass
        os.environ.pop("MEGA_TREE_DB", None)
        for suffix in ("", ".building"):
            try: os.unlink(self._dbpath + suffix)
            except OSError: pass

    def test_tree_fetch_waits_longer_than_mega_py(self):
        seen = []
        m = MagicMock(sid="other-sid", timeout=160)
        m.get_files.side_effect = lambda: seen.append(m.timeout) or _fake_files()
        with patch.object(self.mod, "_tree_fetch", lambda m, cached: (m.get_files(), {"sn": ""})):
            self.mod._get_tree(m).close()
        self.assertEqual((seen, m.timeout), ([600], 160))

    def test_fresh_after_ingest(self):
        self.assertTrue(self.mod._tree_meta(MagicMock(sid="sid1")))
        self.assertFalse(self.mod._tree_meta(MagicMock(sid="other-sid")))

    def test_resolve_root_and_path(self):
        h, p = self.mod._db_resolve(self.conn, "/")
        self.assertEqual(p, "/")
        h2, _ = self.mod._db_resolve(self.conn, "/Movies")
        self.assertEqual(h2, "fold1")

    def test_resolve_missing_raises(self):
        from mega_import import MegaError
        with self.assertRaises(MegaError) as cm:
            self.mod._db_resolve(self.conn, "/nope")
        self.assertEqual("not_found", cm.exception.code)

    def test_children_folders_first_with_aggregates(self):
        root, _ = self.mod._db_resolve(self.conn, "/")
        items = self.mod._db_children(self.conn, root)
        self.assertEqual(items[0]["type"], "folder")
        self.assertEqual(items[0]["name"], "Movies")
        self.assertEqual(items[0]["child_count"], 1)        # video.mp4
        self.assertEqual(items[0]["total_size"], 1048576)
        self.assertEqual(items[1]["type"], "file")

    def test_collect_files_recursive(self):
        fold, _ = self.mod._db_resolve(self.conn, "/Movies")
        rows = self.mod._db_collect_files(self.conn, fold)
        self.assertEqual([r["path"] for r in rows], ["/Movies/video.mp4"])
        self.assertEqual(rows[0]["size"], 1048576)


try:
    from mega import crypto as _mc
except ImportError:
    _mc = None


class FakeAccount:
    """A MEGA account with real node encryption: answers a full read and lists
    the changes made since then, like the server."""

    def __init__(self):
        self.key = (11, 22, 33, 44)
        self.nodes, self.log, self.count = {}, [], 0
        for h, t in (("ROOT", 2), ("INBOX", 3), ("TRASH", 4)):
            self.nodes[h] = {"h": h, "t": t, "p": "", "a": "", "k": "", "u": "me"}
        self.keys = {}

    def _attr(self, name, k):
        # Real UTF-8, as MEGA's apps write it (mega.py would escape it).
        raw = ("MEGA" + json.dumps({"n": name}, ensure_ascii=False)).encode()
        return _mc.base64_url_encode(_mc.aes_cbc_encrypt(raw + b"\0" * (-len(raw) % 16), _mc.a32_to_str(k)))

    def add(self, parent, name, size=None):
        self.count += 1
        h = f"H{self.count}"
        key = tuple(self.count * 1000 + i for i in range(4 if size is None else 8))
        k = key if size is None else tuple(key[i] ^ key[i + 4] for i in range(4))
        self.keys[h] = k
        self.nodes[h] = {"h": h, "t": 1 if size is None else 0, "p": parent, "u": "me",
                         "a": self._attr(name, k), "s": size or 0,
                         "k": "me:" + _mc.a32_to_base64(_mc.encrypt_key(key, self.key))}
        self.log.append({"a": "t", "t": {"f": [dict(self.nodes[h])]}})
        return h

    def below(self, h):
        out = [h]
        for x in out:
            out += [n["h"] for n in self.nodes.values() if n["p"] == x]
        return out

    def rename(self, h, name):
        self.nodes[h]["a"] = self._attr(name, self.keys[h])
        self.log.append({"a": "u", "n": h, "u": "me", "at": self.nodes[h]["a"], "ts": 1})

    def move(self, h, parent, whole=False):
        self.nodes[h]["p"] = parent
        sent = [dict(self.nodes[x]) for x in (self.below(h) if whole else [h])]
        self.log += [{"a": "d", "n": h, "m": 1}, {"a": "t", "t": {"f": sent}}]

    def delete(self, h):
        for x in self.below(h):
            del self.nodes[x]
        self.log.append({"a": "d", "n": h})

    def client(self):
        from mega import Mega
        m = Mega()
        m.sid, m.master_key = "sid", self.key
        self.full_reads = getattr(self, "full_reads", 0)

        def api(req):
            assert req["a"] == "f"
            self.full_reads += 1
            return {"f": [dict(n) for n in self.nodes.values()], "sn": str(len(self.log))}
        m._api_request = api
        return m

    def post(self, url, params=None, **_):
        """The /sc endpoint, three changes at a time."""
        start = int(params["sn"])
        some = self.log[start:start + 3]
        body = {"a": some, "sn": str(start + len(some))} if some else {"w": "https://wait", "sn": params["sn"]}
        return MagicMock(json=lambda: json.loads(json.dumps(body)))


@unittest.skipUnless(_mc, "needs mega.py")
class TreeChangesTests(unittest.TestCase):
    def setUp(self):
        import mega_import
        self.mi, self.acc = mega_import, FakeAccount()
        self.dir = tempfile.mkdtemp()
        env = {"MEGA_TREE_DB": self.dir + "/tree.sqlite", "MEGA_TREE_SYNC": "-1"}
        for p in (patch.dict("os.environ", env), patch("requests.post", self.acc.post),
                  patch.object(mega_import, "_int_env", lambda k, d: -1 if k == "MEGA_TREE_SYNC" else d)):
            p.start()
            self.addCleanup(p.stop)
        self.m = self.acc.client()

    def _dump(self):
        conn = self.mi._get_tree(self.m)
        rows = {}
        for r in conn.execute("SELECT * FROM nodes"):
            r = dict(r)
            r["node_json"] = {k: v for k, v in json.loads(r["node_json"] or "{}").items()
                              if k in ("k", "iv", "meta_mac", "a", "h", "s")}
            rows[r["handle"]] = r
        conn.close()
        return rows

    def _check(self):
        """The updated index must equal one built from a full read."""
        before = self.acc.full_reads
        got = self._dump()
        self.assertEqual(self.acc.full_reads, before, "a full read was needed")
        files, extra = self.mi._tree_fetch(self.m, False)
        self.mi._tree_ingest(files, "sid", extra)
        self.assertEqual(got, self._dump())

    def test_random_changes_match_a_full_read(self):
        import random
        for seed in range(12):
            rnd, acc = random.Random(seed), self.acc
            self._dump()
            for _ in range(6):
                for _ in range(rnd.randint(1, 9)):
                    own = [n for n in acc.nodes.values() if n["t"] in (0, 1)]
                    folders = ["ROOT", "TRASH"] + [n["h"] for n in own if n["t"] == 1]
                    op = rnd.choice("aaaafffrrmmmd") if own else "f"
                    name = rnd.choice(["x", "\u00e9t\u00e9", "\U0001f51e a", "100%_", "b.jpg"]) + str(rnd.randint(1, 3))
                    if op in "af":
                        acc.add(rnd.choice(folders), name, rnd.randint(1, 999) if op == "a" else None)
                        continue
                    h = rnd.choice(own)["h"]
                    if op == "r":
                        acc.rename(h, name)
                    elif op == "d":
                        acc.delete(h)
                    else:
                        inside = set(acc.below(h))
                        acc.move(h, rnd.choice([f for f in folders if f not in inside]), rnd.random() < .5)
                self._check()

    def test_index_with_garbled_names_is_repaired_in_place(self):
        a = self.acc
        f = a.add("ROOT", "\U0001d5e7\U0001d5f2\U0001d5f9 \U0001f499")
        a.add(a.add(f, "\u00e9t\u00e9"), "\u65e5\u672c \u00a0.jpg", 5)
        a.add("ROOT", "plain.jpg", 5)
        with patch.object(self.mi, "_read_attr", _mc.decrypt_attr):  # as before 1.8.1
            files, extra = self.mi._tree_fetch(self.m, False)
            self.mi._tree_ingest(files, "sid", {**extra, "names": ""})
        self.assertNotIn("\U0001f499", str([n["a"] for n in files.values()]))
        got, reads = self._dump(), a.full_reads
        self.mi._tree_ingest(*self.mi._tree_fetch(self.m, False)[:1], "sid", extra)
        want = self._dump()
        for rows in (got, want):
            for r in rows.values():
                r.pop("node_json")
        self.assertEqual((got, a.full_reads), (want, reads + 1))
        self.assertIn("\U0001d5e7\U0001d5f2\U0001d5f9 \U0001f499", [r["name"] for r in got.values()])
        with patch.object(self.mi, "_get_mega", return_value=self.m):
            self.assertEqual(len(self.mi.action_find({"query": "tel"})), 1)

    def test_new_login_keeps_the_index(self):
        self.acc.add("ROOT", "a.jpg", 5)
        self._dump()
        self.m.sid = "another session"
        self.assertEqual(len(self._dump()), 2)
        self.assertEqual(self.acc.full_reads, 1)
        self.m.master_key = (1, 2, 3, 4)  # another account
        self.assertFalse(self.mi._tree_meta(self.m))

    def test_too_old_reads_everything_again(self):
        self._dump()
        self.acc.add("ROOT", "a.jpg", 5)
        too_old = [MagicMock(json=lambda: -6)]
        with patch("requests.post", lambda *a, **k: too_old.pop() if too_old else self.acc.post(*a, **k)):
            self.assertEqual(len(self._dump()), 2)
        self.assertEqual(self.acc.full_reads, 2)

    def test_offline_keeps_the_last_index_and_expired_session_says_so(self):
        self.acc.add("ROOT", "a.jpg", 5)
        self._dump()
        with patch("requests.post", side_effect=ConnectionError("down")):
            self.assertEqual(len(self._dump()), 2)
        with patch("requests.post", return_value=MagicMock(json=lambda: -15)):
            with self.assertRaises(self.mi.MegaError) as cm:
                self._dump()
        self.assertEqual("session_expired", cm.exception.code)


class TestQueueStateMachine(unittest.TestCase):
    """v1.6.0 background-queue robustness fixes (cancel/clear/prune/heartbeat)."""

    def setUp(self):
        import os
        import mega_import
        self.mi = mega_import
        self.tmpdir = tempfile.mkdtemp()
        self.qfile = str(Path(self.tmpdir) / "q.json")
        self._old = os.environ.get("MEGA_QUEUE_FILE")
        os.environ["MEGA_QUEUE_FILE"] = self.qfile

    def tearDown(self):
        import os, shutil
        if self._old is None:
            os.environ.pop("MEGA_QUEUE_FILE", None)
        else:
            os.environ["MEGA_QUEUE_FILE"] = self._old
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write(self, items, worker_pid=None, next_id=0):
        self.mi._save_queue({"items": items, "worker_pid": worker_pid,
                             "active": bool(worker_pid), "next_id": next_id})

    def _read(self):
        return self.mi._load_queue()

    # --- _prune_terminal ---------------------------------------------------
    def test_prune_terminal_keeps_recent_errors_and_active(self):
        items = [{"id": f"a-{i}", "status": "ok", "path": f"/f{i}", "finished_at": 1000 + i}
                 for i in range(40)]
        items += [{"id": "err", "status": "error", "path": "/e", "finished_at": 1},
                  {"id": "dl", "status": "downloading", "path": "/d"},
                  {"id": "pend", "status": "pending", "path": "/p"}]
        q = {"items": list(items)}
        removed = self.mi._prune_terminal(q, keep_recent=10, max_age=0)
        statuses = [it["status"] for it in q["items"]]
        self.assertIn("error", statuses)      # failures always kept
        self.assertIn("downloading", statuses)
        self.assertIn("pending", statuses)
        oks = [it for it in q["items"] if it["status"] == "ok"]
        self.assertEqual(len(oks), 10)        # only the newest 10 ok kept
        kept = {it["id"] for it in oks}
        self.assertIn("a-39", kept)
        self.assertNotIn("a-0", kept)
        self.assertEqual(removed, 30)

    # --- cancel forces terminal when the worker can't honor the flag -------
    def test_cancel_downloading_dead_worker_forces_cancelled(self):
        self._write([{"id": "x", "status": "downloading", "handle": "h1", "path": "/a"}],
                    worker_pid=999999)  # not a live pid
        out = self.mi.action_queue_control({"id": "x", "op": "cancel"})
        self.assertTrue(out["ok"])
        it = self._read()["items"][0]
        self.assertEqual(it["status"], "cancelled")
        self.assertNotIn("control", it)

    def test_cancel_downloading_live_worker_sets_flag(self):
        import os
        self._write([{"id": "x", "status": "downloading", "handle": "h1", "path": "/a"}],
                    worker_pid=os.getpid())  # this test process is alive → responsive
        self.mi.action_queue_control({"id": "x", "op": "cancel"})
        it = self._read()["items"][0]
        self.assertEqual(it["status"], "downloading")
        self.assertEqual(it.get("control"), "cancel")

    # --- queue_clear semantics --------------------------------------------
    def test_queue_clear_default_purges_dead_downloading(self):
        self._write([
            {"id": "d", "status": "downloading", "handle": "h", "path": "/d"},
            {"id": "p", "status": "pending", "path": "/p"},
            {"id": "o", "status": "ok", "path": "/o"},
        ], worker_pid=999999)
        self.mi.action_queue_clear({})
        self.assertEqual(self._read()["items"], [])

    def test_queue_clear_only_done_keeps_active(self):
        self._write([
            {"id": "d", "status": "downloading", "path": "/d"},
            {"id": "p", "status": "pending", "path": "/p"},
            {"id": "pa", "status": "paused", "path": "/pa"},
            {"id": "o", "status": "ok", "path": "/o"},
            {"id": "e", "status": "error", "path": "/e"},
        ])
        self.mi.action_queue_clear({"only_done": True})
        statuses = sorted(it["status"] for it in self._read()["items"])
        self.assertEqual(statuses, ["downloading", "paused", "pending"])

    # --- status self-heal honors an outstanding cancel on a dead worker ---
    def test_status_selfheal_honors_pending_cancel(self):
        self._write([{"id": "d", "status": "downloading", "handle": "h",
                      "path": "/d", "control": "cancel"}], worker_pid=999999)
        with patch.object(self.mi, "_ensure_worker", return_value=12345):
            self.mi.action_queue_status({})
        it = self._read()["items"][0]
        self.assertEqual(it["status"], "cancelled")  # NOT requeued to pending

    # --- monotonic ids survive a clear (no cross-batch collision) ----------
    def test_next_id_survives_clear(self):
        self._write([{"id": "100-0", "status": "ok"},
                     {"id": "100-1", "status": "ok"},
                     {"id": "100-2", "status": "ok"}], next_id=3)
        self.mi.action_queue_clear({})               # drops the finished items
        self.assertEqual(self._read().get("next_id"), 3)  # counter preserved → next batch starts at 3


    # --- filenames: a flattened import must not overwrite its own files ----
    def _enqueue(self, files, **args):
        """Run action_enqueue on a fake account: files = {path: (handle, size)}."""
        import os
        tree = {"root": {"h": "root", "t": 2, "a": {"n": "Cloud Drive"}}}
        for path, (handle, size) in files.items():
            *folders, name = path.strip("/").split("/")
            parent = "root"
            for i, folder in enumerate(folders):
                h = "/".join(folders[:i + 1])
                tree[h] = {"h": h, "t": 1, "p": parent, "a": {"n": folder}}
                parent = h
            tree[handle] = {"h": handle, "t": 0, "p": parent, "a": {"n": name}, "s": size}
        db = str(Path(self.tmpdir) / "tree.sqlite")
        with patch.dict(os.environ, {"MEGA_TREE_DB": db}):
            self.mi._tree_ingest(tree, "sid")
            with patch.object(self.mi, "_get_mega", return_value=MagicMock(sid="sid")), \
                 patch.object(self.mi, "_ensure_worker", return_value=1):
                self.mi.action_enqueue({"paths": sorted({"/" + p.split("/")[1] for p in files}),
                                        "dest": self.tmpdir, **args})
        return {it["handle"]: it for it in self._read()["items"]}

    def test_enqueue_same_name_in_two_folders(self):
        files = {"/a/01.jpg": ("h1", 4), "/b/01.jpg": ("h2", 4)}
        got = self._enqueue(files)
        self.assertEqual(got["h1"]["fname"], "01.jpg")
        self.assertEqual(got["h2"]["fname"], "01_h2.jpg")
        # Importing them again reuses the same names, so nothing is refetched.
        for it in self._enqueue(files).values():
            self.assertIn(it["fname"], ("01.jpg", "01_h2.jpg"))

    # --- disk space ---------------------------------------------------------
    def test_import_that_does_not_fit_is_refused(self):
        self._write([])
        files = {"/a/1.jpg": ("h1", 3 << 30), "/a/2.jpg": ("h2", 3 << 30)}
        with patch.object(self.mi, "_free_bytes", return_value=6 << 30):
            with self.assertRaises(self.mi.MegaError) as cm:
                self._enqueue(files)
        self.assertEqual(("no_space", []), (cm.exception.code, self._read()["items"]))
        with patch.object(self.mi, "_free_bytes", return_value=7 << 30):
            self.assertEqual(len(self._enqueue(files)), 2)
            # What is already waiting counts too.
            with self.assertRaises(self.mi.MegaError):
                self._enqueue({"/b/3.jpg": ("h3", 1 << 30)})

    # --- recovery of files overwritten before 1.6.2 -------------------------
    def test_recovery_only_takes_lost_files_under_new_names(self):
        sys.path.insert(0, str(Path(__file__).parent / "tools"))
        self.addCleanup(sys.path.pop, 0)
        import recover_overwritten as rec
        print_ = {"h1": "A" * 21 + "x", "h2": "B" * 27, "h3": "B" * 21 + "zz", "h5": "C" * 27, "h6": "D" * 27}
        old = [{"handle": h, "saved_as": n, "size": s, "finished_at": t, "status": st, "dest": self.tmpdir}
               for h, n, s, t, st in (("h1", "01.jpg", 5, 1, "ok"), ("h3", "01.JPG", 6, 2, "ok"),
                                      ("h2", "01.jpg", 6, 3, "ok"), ("h5", "b.jpg", 1, 1, "ok"),
                                      ("h6", "gone.jpg", 1, 1, "ok"), ("h2", "gone.jpg", 6, 2, "ok"),
                                      ("h9", "b.jpg", 1, 9, "error"))]
        tree = {"root": {"h": "root", "t": 2, "a": {"n": ""}}}
        for h, size in (("h1", 5), ("h2", 6), ("h3", 6), ("h5", 1)):
            tree[h] = {"h": h, "t": 0, "p": "root", "s": size, "a": {"n": "x.jpg", "c": print_[h]}}
        with patch.dict("os.environ", {"MEGA_TREE_DB": self.tmpdir + "/t.sqlite"}):
            self.mi._tree_ingest(tree, "sid")
            conn = self.mi._tree_conn()
            self.addCleanup(conn.close)
            todo, skipped = rec.plan(old, conn)
            self.assertEqual([(i["handle"], i["fname"]) for i in todo], [("h1", "01_h1.jpg")])
            self.assertEqual(skipped, {"same content as the file that was kept": 1, "no longer on MEGA": 1})
            self._write([])
            self.assertEqual((rec.queue(todo), rec.queue(todo)), (1, 0))
            (Path(self.tmpdir) / "01_h1.jpg").write_bytes(b"other")
            self.assertEqual(rec.plan(old, conn)[0], [])

    # --- MEGA's transfer limit ----------------------------------------------
    def test_transfer_limit_waits_then_resumes(self):
        seen = []

        def download(m, conn, item, stop_check=None):
            seen.append(self.mi.action_queue_status({})["quota_until"])
            if len(seen) == 1:
                e = self.mi._QuotaReached(60)
                e.wait = 0.3
                raise e
            return {"status": "ok", "saved_as": "x"}
        self._write([{"id": str(i), "status": "pending", "dest": "/d", "handle": "h"} for i in range(2)])
        with patch.object(self.mi, "_get_mega"), patch.object(self.mi, "_get_tree"), \
             patch.object(self.mi, "_ensure_worker"), patch.object(self.mi, "_worker_download", download):
            self.mi._worker_loop(None)
        q = self._read()
        self.assertEqual([i["status"] for i in q["items"]], ["ok", "ok"])
        self.assertEqual((len(seen), "quota_until" in q), (3, False))

    # --- several files at the same time --------------------------------------
    def _run_worker(self, download):
        with patch.object(self.mi, "_get_mega"), patch.object(self.mi, "_get_tree"), \
             patch.object(self.mi, "_worker_download", download):
            self.mi._worker_loop(None)
        return self._read()["items"]

    def test_worker_downloads_in_parallel(self):
        import threading, time
        lock, now, peak, twice = threading.Lock(), [], [], []

        def download(m, row, item, stop_check=None):
            with lock:
                twice.extend(h for h in now if h == item["handle"])
                now.append(item["handle"])
                peak.append(len(now))
            time.sleep(0.02)
            with lock:
                now.remove(item["handle"])
            if item["id"] == "7":
                raise ValueError("boom")
            return {"status": "ok", "saved_as": item["id"]}
        for limit in (1, 3):
            peak.clear()
            # Every MEGA file is queued twice, next to each other.
            self._write([{"id": str(i), "status": "pending", "dest": "/d", "handle": f"h{i // 2}"} for i in range(20)])
            self.mi.action_queue_control({"op": "parallel", "value": limit})
            items = self._run_worker(download)
            self.assertEqual((max(peak), twice), (limit, []))
            self.assertEqual([i["id"] for i in items if i["status"] != "ok"], ["7"])
            self.assertTrue(all(i["saved_as"] == i["id"] for i in items if i["status"] == "ok"))
        self.assertIsNone(self.mi._QUEUE_CACHE)

    def test_files_that_do_not_fit_together_go_one_by_one(self):
        q = {"parallel": 4, "items": [{"id": str(i), "status": "pending", "handle": str(i), "size": 6} for i in range(3)]}
        with patch.object(self.mi, "_free_bytes", return_value=10), patch.dict("os.environ", {"MEGA_MIN_FREE_BYTES": "1"}):
            started, _ = self.mi._claim_items(q, [])
            self.assertEqual([i["id"] for i in started], ["0"])
            self.assertEqual(self.mi._claim_items(q, started), ([], False))

    def test_worker_sees_changes_made_by_others(self):
        self.addCleanup(setattr, self.mi, "_QUEUE_CACHE", None)
        self._write([{"id": "1", "status": "downloading"}])
        self.mi._QUEUE_CACHE = {}
        self.assertIsNone(self.mi._item_control("1"))
        self.assertIs(self.mi._load_queue(), self.mi._load_queue())
        import subprocess
        code = ("import mega_import as m; q = m._load_queue(); q['items'][0]['control'] = 'pause'; m._save_queue(q)")
        subprocess.run([sys.executable, "-c", code], check=True, cwd=str(Path(__file__).parent))
        self.assertEqual(self.mi._item_control("1"), "pause")

    def test_staged_under_the_mega_handle(self):
        seen = []

        def fetch(m, nid, node, out, name, size, stop):
            out.mkdir(exist_ok=True)
            seen.append(name)
            (out / name).write_text(nid)
        base = Path(self.tmpdir)
        with patch.object(self.mi, "_resumable_download", fetch):
            for h in ("h1", "h2"):
                self.mi._download_one(None, h, {}, base / h, "01.jpg", base / h / "01.jpg", 2, "/x", base / "stage")
        self.assertEqual((seen, (base / "h1" / "01.jpg").read_text()), (["h1", "h2"], "h1"))

    def test_refused_file_is_asked_for_once(self):
        calls = []

        class Refused(Exception):
            code = -16

        def fetch(*a):
            calls.append(a)
            raise Refused("EBLOCKED, User blocked")
        with patch.object(self.mi, "_resumable_download", fetch):
            r = self.mi._download_one(None, "h", {}, Path(self.tmpdir), "x", Path(self.tmpdir) / "x", 2, "/x")
        self.assertEqual((r["status"], len(calls)), ("error", 1))

    def test_transfer_limit_try_now(self):
        self._write([{"id": "1", "status": "pending"}])
        q = self._read(); q["quota_until"] = self.mi._now() + 999
        self.mi._save_queue(q)
        self.assertTrue(self.mi.action_queue_control({"op": "retry_quota"})["ok"])
        self.mi._wait_for_quota()  # returns at once
        self.assertEqual([self.mi._QuotaReached(w).wait for w in ("100", None, "x")], [105, 1800, 1800])

    # --- imported MEGA folders are recreated under the destination ----------
    def _places(self, files, **args):
        got = self._enqueue(files, **args)
        return {h: str(Path(it["dest"]).relative_to(Path(self.tmpdir).resolve())) for h, it in got.items()}

    def test_each_folder_keeps_its_tree(self):
        files = {"/a/Trip/01.jpg": ("h1", 4), "/a/Trip/Day 1/01.jpg": ("h2", 4),
                 "/\u00c9t\u00e9/x.jpg": ("h3", 4), "/a/loose.jpg": ("h4", 4)}
        got = self._enqueue(files, folder_roots=["/a/Trip", "/\u00c9t\u00e9"])
        base = Path(self.tmpdir).resolve()
        self.assertEqual({h: it["dest"] for h, it in got.items()}, {
            "h1": str(base / "Trip"), "h2": str(base / "Trip" / "Day 1"),
            "h3": str(base / "\u00c9t\u00e9"), "h4": str(base)})
        self.assertEqual((got["h1"]["fname"], got["h2"]["fname"]), ("01.jpg", "01.jpg"))
        self.assertEqual(got["h2"]["scan_path"], str(base / "Trip"))
        self.assertEqual(got["h2"]["dest_root"], str(base))

    def test_same_named_folders_stay_apart_and_reimport_goes_back(self):
        a, b = {"/a/Trip/1.jpg": ("h1", 4)}, {"/b/trip/1.jpg": ("h2", 4)}
        self.assertEqual(self._places({**a, **b}, folder_roots=["/a/Trip", "/b/trip"]),
                         {"h1": "Trip", "h2": "trip (2)"})
        self._write([])  # a later import, on its own
        self.assertEqual(self._places(b, folder_roots=["/b/trip"]), {"h2": "trip (2)"})

    def test_pictures_and_videos_in_their_own_folders(self):
        files = {"/a/Ann/1.JPG": ("h1", 4), "/a/Ann/Day 1/1.jpg": ("h2", 4), "/a/Ann/Day 1/v.mp4": ("h3", 4),
                 "/a/Ann/x/notes.txt": ("h4", 4), "/a/Bea/v.mov": ("h5", 4), "/loose.mp4": ("h6", 4)}
        got = self._enqueue(files, folder_roots=["/a/Ann", "/a/Bea"], media_folders=True)
        self.assertEqual({h: str(Path(it["dest"]).relative_to(Path(self.tmpdir).resolve())) for h, it in got.items()},
                         {"h1": "Ann/pic", "h2": "Ann/pic", "h3": "Ann/video", "h4": "Ann", "h5": "Bea/video", "h6": "."})
        self.assertEqual({got["h1"]["fname"], got["h2"]["fname"]}, {"1.JPG", "1_h2.jpg"})

    def test_names_with_a_slash_are_kept_whole(self):
        real = self.mi._tree_ingest

        def renamed(tree, sid, *a):
            for n in tree.values():
                n["a"]["n"] = n["a"]["n"].replace("#", "/")
            return real(tree, sid, *a)
        with patch.object(self.mi, "_tree_ingest", side_effect=renamed):
            got = self._enqueue({"/a/Ann#Bea/d#1/p#q.jpg": ("h1", 4)}, paths=["/a/Ann/Bea"], folder_roots=["/a/Ann/Bea"])
        self.assertEqual((got["h1"]["dest"], got["h1"]["fname"]),
                         (str(Path(self.tmpdir).resolve() / "Ann_Bea" / "d_1"), "p_q.jpg"))
        # Already imported by an older version, under the end of its name.
        old = Path(got["h1"]["dest"]) / "q.jpg"
        old.parent.mkdir(parents=True)
        for content, name in (("1234", "q.jpg"), ("other", "p_q.jpg"), ("with id", "q_h1.jpg")):
            old.write_text(content)
            if name == "q_h1.jpg":
                old.with_name(name).write_text("1234")
            self._write([])
            with patch.object(self.mi, "_tree_ingest", side_effect=renamed):
                got = self._enqueue({"/a/Ann#Bea/d#1/p#q.jpg": ("h1", 4)}, paths=["/a/Ann/Bea"], folder_roots=["/a/Ann/Bea"])
            self.assertEqual(got["h1"]["fname"], name)

    def test_folder_names_cannot_leave_the_destination(self):
        for bad in ("..", ".", "...", "", "/", "a/../..", "\x00", " . "):
            name = self.mi._safe_dirname(bad)
            self.assertTrue(name and "/" not in name and name not in (".", ".."), (bad, name))
        self.assertEqual(self.mi._safe_dirname("\U0001f51e S01: part?"), "\U0001f51e S01_ part_")
        self.assertLessEqual(len(self.mi._safe_dirname("\U0001f51e" * 200).encode()), 200)

    def test_repair_leaves_right_names_alone(self):
        for ok in ("abc", "\u00e9t\u00e9", "caf\u00e9 \U0001f499", "\u65e5\u672c", "\u00c3"):
            self.assertEqual(self.mi._repair_name(ok), ok)
            self.assertEqual(self.mi._repair_path("/x/" + ok.encode().decode("latin-1") + "/" + ok), f"/x/{ok}/{ok}")
        self.assertEqual(self.mi._safe_dirname("\U0001d5e7\U0001d5f2\U0001d5f9 \U0001f499"), "Tel \U0001f499")

    def test_rename_of_garbled_imports(self):
        sys.path.insert(0, str(Path(__file__).parent / "tools"))
        self.addCleanup(sys.path.pop, 0)
        import fix_names
        good = "\U0001d5e7\U0001d5f2\U0001d5f9 \U0001f499"
        # What 1.8.0 really created on disk.
        bad = "\u00f0\x9d\x97\u00a7\u00f0\x9d\x97\u00b2\u00f0\x9d\x97\u00b9 \u00f0\x9f\x92\x99"
        root = Path(self.tmpdir).resolve() / "imports"
        (root / bad / "pic").mkdir(parents=True)
        (root / "Tel \U0001f499").mkdir()       # someone else's folder
        (root / "Fine").mkdir()
        for n in ("a.jpg", "22.jpg", "mine.jpg"):
            (root / bad / "pic" / n).write_text(n)
        (root / self.mi._FOLDER_MAP).write_text(json.dumps({bad: "F1", "Fine": "F2"}), encoding="utf-8")
        tree = {"root": {"h": "root", "t": 2, "a": {"n": ""}}, "F1": {"h": "F1", "t": 1, "p": "root", "a": {"n": good}},
                "F2": {"h": "F2", "t": 1, "p": "root", "a": {"n": "Fine"}},
                "h1": {"h": "h1", "t": 0, "p": "F1", "s": 6, "a": {"n": "\U0001d5e7\U0001d5f2.jpg"}},
                "h2": {"h": "h2", "t": 0, "p": "F1", "s": 5, "a": {"n": "a.jpg"}}}
        item = lambda h, n: {"id": h, "handle": h, "status": "ok", "size": len(n), "fname": n, "saved_as": n,
                             "dest_root": str(root), "scan_path": str(root / bad), "dest": str(root / bad / "pic")}
        self._write([item("h1", "22.jpg"), item("h2", "a.jpg")])
        with patch.dict("os.environ", {"MEGA_TREE_DB": self.tmpdir + "/t.sqlite"}):
            self.mi._tree_ingest(tree, "sid")
            conn = self.mi._tree_conn()
            self.addCleanup(conn.close)
            before = sorted(root.rglob("*"))
            self.assertEqual(fix_names.fix(root, conn, go=False), {"folders": 1, "files": 1, "skipped": 0})
            self.assertEqual(sorted(root.rglob("*")), before)
            fix_names.fix(root, conn, go=True)
            new = root / "Tel \U0001f499 (2)"
            self.assertEqual({p.name: p.read_text() for p in (new / "pic").iterdir()},
                             {"Te.jpg": "22.jpg", "a.jpg": "a.jpg", "mine.jpg": "mine.jpg"})
            self.assertEqual(json.loads((root / self.mi._FOLDER_MAP).read_text(encoding="utf-8")),
                             {"Tel \U0001f499 (2)": "F1", "Fine": "F2"})
            q = self._read()["items"]
            self.assertEqual([(i["dest"], i["saved_as"]) for i in q], [(str(new / "pic"), "Te.jpg"), (str(new / "pic"), "a.jpg")])
            self.assertEqual(fix_names.fix(root, conn, go=True), {"folders": 0, "files": 0, "skipped": 0})

    def test_duplicate_names_in_one_folder_are_all_imported(self):
        tree_files = {"/a/x.jpg": ("h1", 1), "/a/y.jpg": ("h2", 1)}
        real = self.mi._tree_ingest

        def same_name(tree, sid):
            tree["h2"]["a"]["n"] = "x.jpg"
            return real(tree, sid)
        with patch.object(self.mi, "_tree_ingest", side_effect=same_name):
            got = self._enqueue(tree_files, paths=["/a/x.jpg", "/a/x.jpg"])
        self.assertEqual({h: it["fname"] for h, it in got.items()}, {"h1": "x.jpg", "h2": "x_h2.jpg"})

    def test_enqueue_non_ascii_names_stay_distinct(self):
        got = self._enqueue({"/a/\u65e5.mp4": ("h1", 1), "/a/\u672c.mp4": ("h2", 1)})
        self.assertEqual(len({it["fname"] for it in got.values()}), 2)

    def test_enqueue_does_not_overwrite_other_file_on_disk(self):
        (Path(self.tmpdir) / "01.jpg").write_bytes(b"something else")
        got = self._enqueue({"/a/01.jpg": ("h1", 4)})
        self.assertEqual(got["h1"]["fname"], "01_h1.jpg")

    def test_enqueue_applies_every_rename(self):
        got = self._enqueue({"/a/x.jpg": ("h1", 1), "/a/y.jpg": ("h2", 1)},
                            dest_filenames={"/a/x.jpg": "a_001.jpg", "/a/y.jpg": "a_002.jpg"})
        self.assertEqual([got["h1"]["fname"], got["h2"]["fname"]], ["a_001.jpg", "a_002.jpg"])

    # --- a paused file keeps its partial however long it stays paused ------
    def test_old_partial_kept_only_while_queued(self):
        import os
        with patch.dict(os.environ, {"MEGA_PARTIALS_DIR": self.tmpdir, "MEGA_STAGING_DIR": self.tmpdir + "/s"}):
            for h in ("paused", "orphan"):
                p = self.mi._partial_path(h); p.write_bytes(b"x"); os.utime(p, (1, 1))
            self._write([{"id": "1", "status": "paused", "handle": "paused"}])
            self.mi.action_temp_progress({})
            self.mi._prune_orphans()
            self.assertTrue(self.mi._partial_path("paused").exists())
            self.assertFalse(self.mi._partial_path("orphan").exists())

    @unittest.skipUnless(sys.platform.startswith("linux"), "needs /proc")
    def test_pid_of_another_program_or_zombie_is_not_a_worker(self):
        import subprocess, time
        proc = subprocess.Popen(["sleep", "30"])
        try:
            self.assertFalse(self.mi._pid_alive(proc.pid))
        finally:
            proc.kill(); proc.wait()
        zombie = subprocess.Popen([sys.executable, "-c", "pass", "mega_import"])
        time.sleep(0.5)  # exited, not reaped yet
        self.assertFalse(self.mi._pid_alive(zombie.pid))
        zombie.wait()


class PostImportTests(unittest.TestCase):
    """_post_import rewrites Stash's list of library paths: be careful with it."""

    def _run(self, stashes, dests, add=None, fail=False):
        import mega_import
        calls = []

        def gql(_sc, query, variables=None):
            calls.append((query, variables))
            if fail:
                raise RuntimeError("Stash GraphQL error")
            return {"data": {"configuration": {"general": {"stashes": stashes}}}}
        with patch.object(mega_import, "_gql", gql):
            mega_import._post_import({"Port": 9999}, dests, add)
        return calls

    def test_unreadable_config_never_writes(self):
        self.assertEqual(len(self._run([], {"/data/mega"}, fail=True)), 1)

    def test_scans_only_the_destination(self):
        query, variables = self._run([{"path": "/data"}], {"/data/mega"})[-1]
        self.assertIn("metadataScan", query)
        self.assertEqual(variables, {"i": {"paths": ["/data/mega"]}})

    def test_covered_or_opted_out_dest_is_not_added(self):
        self.assertEqual(len(self._run([{"path": "/data"}], {"/data/mega"})), 2)
        self.assertEqual(len(self._run([{"path": "/data"}], {"/other"}, add=set())), 2)

    def test_adding_keeps_existing_paths_and_flags(self):
        calls = self._run([{"path": "/data", "excludeImage": True, "excludeVideo": False}], {"/database"})
        self.assertEqual(calls[1][1]["i"]["stashes"], [
            {"path": "/data", "excludeImage": True, "excludeVideo": False},
            {"path": "/database", "excludeImage": False, "excludeVideo": False}])


if __name__ == "__main__":
    unittest.main()
