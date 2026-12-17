from __future__ import annotations

import json
import subprocess
import sys
import time

from helpers import *  # noqa: F401,F403  (puts the guard scripts on sys.path)
import locking
from ledger import GENESIS, append, canonical, entry_hash, read, verify


class Ledger(unittest.TestCase):
    def path(self) -> Path:
        return make_project(self, {}) / "ledger.jsonl"

    def make(self, count: int = 3) -> Path:
        p = self.path()
        for i in range(count):
            append(p, "note", {"detail": i})
        return p

    def test_chain_links_each_entry_to_the_previous(self):
        p = self.make(3)
        e = read(p)
        self.assertEqual([x["seq"] for x in e], [1, 2, 3])
        self.assertEqual(e[0]["prev"], GENESIS)
        self.assertEqual(e[1]["prev"], e[0]["hash"])
        self.assertEqual((verify(p).ok, verify(p).entries), (True, 3))

    def test_hash_is_sha256_of_prev_and_canonical_entry_without_hash(self):
        p = self.make(1)
        entry = read(p)[0]
        body = {k: v for k, v in entry.items() if k != "hash"}
        self.assertEqual(entry["hash"], entry_hash(GENESIS, entry))
        self.assertEqual(entry["hash"], entry_hash(GENESIS, body))
        self.assertEqual(canonical({"b": 1, "a": "\u00e9"}), '{"a":"\u00e9","b":1}')

    def test_any_edit_breaks_the_chain_at_that_entry(self):
        # rewrite line 2's detail
        p = self.make(3)
        lines = p.read_bytes().split(b"\n")
        obj = json.loads(lines[1])
        obj["detail"] = 99
        lines[1] = json.dumps(obj, sort_keys=True).encode()
        p.write_bytes(b"\n".join(lines))
        r = verify(p)
        self.assertIs(r.ok, False)
        self.assertEqual(r.bad_seq, 2)
        # delete line 2
        p = self.make(3)
        lines = p.read_bytes().split(b"\n")
        del lines[1]
        p.write_bytes(b"\n".join(lines))
        r = verify(p)
        self.assertIs(r.ok, False)
        self.assertEqual(r.bad_seq, 3)
        # cut the last line in half
        p = self.make(3)
        lines = p.read_bytes().split(b"\n")
        lines[2] = lines[2][: len(lines[2]) // 2]
        p.write_bytes(b"\n".join(lines[:3]))
        r = verify(p)
        self.assertIs(r.ok, False)
        self.assertEqual(r.bad_seq, 3)

    def test_a_complete_last_line_without_its_newline_is_not_valid(self):
        p = self.make(2)
        p.write_bytes(p.read_bytes()[:-1])
        r = verify(p)
        self.assertIs(r.ok, False)
        self.assertEqual(r.bad_seq, 2)

    def test_missing_or_empty_file_verifies_with_no_entries(self):
        p = self.path()
        self.assertEqual((verify(p).ok, verify(p).entries), (True, 0))
        self.assertEqual(read(p), [])
        p.write_bytes(b"")
        self.assertEqual((verify(p).ok, verify(p).entries), (True, 0))

    def test_append_refuses_to_extend_a_broken_file(self):
        p = self.make(2)
        good = p.read_bytes()
        for broken in (good[:-1], good + b"{not json}\n", good + b"[]\n"):
            p.write_bytes(broken)
            with self.assertRaises(ValueError):
                append(p, "note", {})
            self.assertEqual(p.read_bytes(), broken)

    def test_parallel_writers_keep_one_valid_chain(self):  # Review Focus 3
        p = self.path()
        code = ("import ledger,sys; "
                "[ledger.append(__import__('pathlib').Path(sys.argv[1]), 'note', {'w': int(sys.argv[2])}) "
                "for _ in range(25)]")
        env = dict(os.environ, PYTHONPATH=str(GUARD))
        procs = [subprocess.Popen([sys.executable, "-B", "-c", code, str(p), str(n)], env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) for n in range(4)]
        for proc in procs:
            out, err = proc.communicate(timeout=120)
            self.assertEqual(proc.returncode, 0, err.decode())
        r = verify(p)
        self.assertEqual((r.ok, r.entries), (True, 100), r.message)
        self.assertEqual(sorted(x["seq"] for x in read(p)), list(range(1, 101)))

    def test_read_and_verify_wait_for_the_lock_an_append_holds(self):             # ledger 106/172, R84
        import threading
        p = self.make(2)
        for call in (read, verify):
            done = threading.Event()
            result = []

            def reader():
                result.append(call(p))
                done.set()
            with locking.locked(p):
                thread = threading.Thread(target=reader, daemon=True)
                thread.start()
                self.assertFalse(done.wait(0.4), call.__name__ + " did not wait for the lock")
            self.assertTrue(done.wait(10), call.__name__ + " never finished")
            thread.join(5)
        self.assertEqual(len(read(p)), 2)

    def test_a_reader_never_sees_a_partial_entry_while_writers_append(self):    # ledger 106/172, R84
        p = self.path()
        # load-tolerant (LEDGER:511): small pads, and the reader pauses between reads, so that on a shared runner it cannot hold the
        # ledger lock so often that a writer misses its 10 s wait while a full verify re-reads the file
        code = ("import ledger,sys,pathlib; pad = 'x' * 4096; "
                "[ledger.append(pathlib.Path(sys.argv[1]), 'note', {'w': int(sys.argv[2]), 'pad': pad}) "
                "for _ in range(200)]")
        env = dict(os.environ, PYTHONPATH=str(GUARD))
        procs = [subprocess.Popen([sys.executable, "-B", "-c", code, str(p), str(n)], env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) for n in range(2)]
        reads = 0
        deadline = time.monotonic() + 100
        while any(proc.poll() is None for proc in procs) and time.monotonic() < deadline:
            entries = read(p)                                    # every read parses: ValueError on a partial line
            result = verify(p)
            self.assertTrue(result.ok, result.message)
            self.assertEqual([e["seq"] for e in entries], list(range(1, len(entries) + 1)))
            reads += 1
            time.sleep(0.01)
        for proc in procs:
            out, err = proc.communicate(timeout=120)
            self.assertEqual(proc.returncode, 0, err.decode())
        self.assertGreater(reads, 0)
        final = verify(p)
        self.assertEqual((final.ok, final.entries), (True, 400), final.message)

    def test_timestamps_are_utc_iso_seconds(self):
        p = self.path()
        self.assertEqual(append(p, "note", {}, clock=lambda: 0)["ts"], "1970-01-01T00:00:00Z")

    def test_fields_cannot_override_chain_keys(self):
        p = self.path()
        for key in ["seq", "ts", "event", "prev", "hash"]:
            with self.assertRaises(ValueError):
                append(p, "note", {key: 1})
        self.assertFalse(p.exists())

    def test_text_that_looks_like_line_breaks_stays_on_one_line(self):
        p = self.path()
        append(p, "note", {"detail": "a\u2028b\nc"})
        append(p, "note", {"detail": "\u00e9"})
        self.assertEqual(len(read(p)), 2)
        self.assertEqual(read(p)[0]["detail"], "a\u2028b\nc")
        self.assertTrue(verify(p).ok)

    def test_read_names_the_line_it_cannot_parse(self):
        p = self.make(2)
        p.write_bytes(p.read_bytes() + b"oops\n")
        with self.assertRaises(ValueError) as cm:
            read(p)
        self.assertIn("3", str(cm.exception))

    def test_deeply_nested_lines_fail_closed_not_with_a_traceback(self):
        deep = b"[" * 30000
        p = self.make(3)
        lines = p.read_bytes().split(b"\n")
        lines[1] = deep
        p.write_bytes(b"\n".join(lines))
        r = verify(p)
        self.assertIs(r.ok, False)
        self.assertEqual(r.bad_seq, 2)
        with self.assertRaises(ValueError):
            read(p)
        p = self.make(2)
        p.write_bytes(p.read_bytes() + deep + b"\n")
        with self.assertRaises(ValueError):
            append(p, "note", {})
        with self.assertRaises(ValueError):
            read(p)
        self.assertIs(verify(p).ok, False)


class Locking(unittest.TestCase):
    def test_second_holder_times_out(self):
        p = make_project(self, {}) / "thing"
        with locking.locked(p):
            with self.assertRaises(locking.LockTimeout):
                with locking.locked(p, timeout_s=0.2):
                    pass
        with locking.locked(p, timeout_s=0.2):
            pass


if __name__ == "__main__":
    unittest.main()
