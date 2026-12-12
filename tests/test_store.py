import io
import os
import sqlite3
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from triolib import store

from helpers import TrioTestCase
from triolib.paths import StateError
from triolib.store import Store, _number
from triolib.usage import Usage


class UsageTests(unittest.TestCase):
    def test_counted(self):
        self.assertEqual(Usage(10, 5, 3).counted(), 13)

    def test_add(self):
        self.assertEqual(Usage(10, 5, 3) + Usage(1, 1, 1, True), Usage(11, 6, 4, True))

    def test_minus_floors_at_zero(self):
        self.assertEqual(Usage(5, 5, 5).minus(Usage(9, 1, 2)), Usage(0, 4, 3))

    def test_round_trip(self):
        self.assertEqual(Usage.from_dict(Usage(1, 2, 3, True).to_dict()), Usage(1, 2, 3, True))
        self.assertEqual(Usage.from_dict(None), Usage())


class OpenStoreTests(TrioTestCase):
    def test_locked_then_ready(self):
        conn = mock.Mock()
        conn.execute.side_effect = [sqlite3.OperationalError("database is locked")] * 2 + [None]
        store._use_wal(conn, 2)
        self.assertEqual(conn.execute.call_args_list, [mock.call("PRAGMA journal_mode = WAL")] * 3)

    def test_other_error_not_retried(self):
        conn = mock.Mock()
        conn.execute.side_effect = sqlite3.OperationalError("disk full")
        with self.assertRaisesRegex(sqlite3.OperationalError, "disk full"):
            store._use_wal(conn, 2)
        conn.execute.assert_called_once()

    def test_lock_timeout(self):
        conn = mock.Mock()
        conn.execute.side_effect = sqlite3.OperationalError("database is locked")
        with mock.patch("triolib.store.time.monotonic", side_effect=[0, 1, 2]):
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                store._use_wal(conn, 2)
        self.assertEqual(conn.execute.call_count, 2)

    def test_concurrent_first_open(self):
        child = """
import sys, time
from triolib.store import Store
time.sleep(max(0, float(sys.argv[1]) - time.monotonic()))
Store().close()
"""
        def run_child(start):
            return subprocess.run([sys.executable, "-c", child, str(start)], env=env,
                                  capture_output=True, timeout=30)

        with ThreadPoolExecutor(max_workers=8) as pool:
            for i in range(3):
                env = dict(os.environ, TRIO_HOME=str(self.tmp / f"state{i}"))
                results = list(pool.map(run_child, [time.monotonic() + 0.4] * 8))
                for result in results:
                    self.assertEqual((result.returncode, result.stderr), (0, b""))


class StoreTests(TrioTestCase):
    def setUp(self):
        super().setUp()
        self.home.mkdir(parents=True, exist_ok=True)
        self.store = Store(self.home / "t.db")
        self.addCleanup(self.store.close)

    def run1(self, **kw):
        base = dict(mode="auto", flow="lead", cwd="/x", task="t", manager="claude",
                    workers=["codex", "antigravity"])
        base.update(kw)
        return self.store.create_run(**base)

    def test_unused_helpers_are_gone(self):
        self.assertFalse(hasattr(Store, "usage_by_tool"))

    def test_failed_rollback_reports_error(self):
        commit = sqlite3.OperationalError("commit failed")
        rollback = sqlite3.OperationalError("disk\nerror")
        with mock.patch.object(self.store, "conn") as conn, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            conn.execute.side_effect = [None, commit, rollback]
            with self.assertRaises(sqlite3.OperationalError) as caught:
                with self.store.transaction():
                    pass
        self.assertIs(caught.exception, commit)
        self.assertEqual(err.getvalue(), "trio: ROLLBACK failed: disk error\n")

    def test_failed_commit_rolls_back(self):
        conn = self.store.conn
        conn.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TEMP TABLE parent (id INTEGER PRIMARY KEY);
            CREATE TEMP TABLE child (id INTEGER REFERENCES parent(id)
                                     DEFERRABLE INITIALLY DEFERRED);
        """)
        with self.assertRaises(sqlite3.IntegrityError):
            with self.store.transaction():
                self.run1()
                conn.execute("INSERT INTO child VALUES (1)")
        self.assertFalse(conn.in_transaction)
        self.assertEqual(self.store.list_runs(), [])
        with self.store.transaction():
            self.run1()
        self.assertEqual(len(self.store.list_runs()), 1)

    def test_jobs_listed_in_order(self):
        self.run1()
        self.store.create_job(run_id="r1", tool="codex")
        self.store.create_job(run_id="r1", tool="codex")
        self.assertEqual([j["id"] for j in self.store.list_jobs("r1")], ["j1", "j2"])

    def test_ids_take_only_ascii_digits(self):
        self.run1()
        self.assertEqual(self.store.get_run("r1")["id"], "r1")
        for bad in ("r²", "r\u0661", "r1²", "r", "r-1", "r 1"):
            self.assertIsNone(self.store.get_run(bad), bad)
        self.assertIsNone(self.store.get_job("j²"))

    def test_only_the_canonical_spelling_is_an_id(self):
        self.run1()
        self.store.create_job(run_id="r1", tool="codex")
        for padded in ("01", "001", "0" * 17 + "1", "00"):
            self.assertEqual(_number("r", "r" + padded), -1, padded)
            self.assertIsNone(self.store.get_run("r" + padded), padded)
            self.assertIsNone(self.store.get_job("j" + padded), padded)
            self.store.update_job("j" + padded, status="done")   # names nothing: changes nothing
        self.assertEqual(self.store.get_job("j1")["status"], "queued")
        self.assertEqual(_number("r", "r0"), 0)   # canonical, though no row has it
        self.assertEqual(_number("j", "j10"), 10)

    def test_ids_with_more_than_18_digits_name_nothing(self):
        self.run1()
        self.store.create_job(run_id="r1", tool="codex")
        self.assertEqual(_number("r", "r" + "9" * 18), 10 ** 18 - 1)
        self.assertEqual(_number("r", "r" + "0" * 17 + "1"), -1)   # padded: not an id
        for digits in ("9" * 19, "0" * 18 + "1", "9" * 20, "1" * 400):
            self.assertEqual(_number("r", "r" + digits), -1, digits)
            self.assertIsNone(self.store.get_run("r" + digits))
            self.assertIsNone(self.store.get_job("j" + digits))
            self.store.update_job("j" + digits, status="done")   # names nothing: changes nothing
        self.assertEqual(self.store.get_job("j1")["status"], "queued")

    def test_jobs_created_since_reads_only_what_usage_needs(self):
        self.run1()
        self.store.create_job(run_id="r1", tool="codex", prompt="p" * 1000, usage=Usage(5, 1, 2))
        self.store.update_job("j1", result="r" * 1000, structured={"a": 1})
        [job] = self.store.jobs_created_since(0)
        self.assertEqual(set(job), {"id", "tool", "usage", "created"})
        self.assertEqual((job["id"], job["tool"], job["usage"]), ("j1", "codex", Usage(5, 1, 2)))
        self.assertEqual(self.store.jobs_created_since(job["created"] + 1), [])

    def test_rollback_open_transaction(self):
        self.store.rollback_open_transaction()   # nothing open: does nothing
        self.store.conn.execute("BEGIN IMMEDIATE")
        self.run1()
        self.store.rollback_open_transaction()
        self.assertFalse(self.store.conn.in_transaction)
        self.assertIsNone(self.store.get_run("r1"))
        with self.store.transaction():   # the connection is usable again
            self.run1()
        self.assertEqual(self.store.list_runs()[0]["id"], "r1")

    def test_runs(self):
        r = self.run1()
        self.assertEqual(r["id"], "r1")
        self.assertEqual(self.run1()["id"], "r2")
        got = self.store.get_run("r1")
        self.assertEqual(got["workers"], ["codex", "antigravity"])
        self.assertEqual(got["status"], "active")
        self.assertIsNone(self.store.get_run("r9"))
        self.assertEqual([x["id"] for x in self.store.list_runs()], ["r2", "r1"])
        self.store.update_run("r1", status="done")
        self.assertEqual(self.store.get_run("r1")["status"], "done")
        with self.assertRaisesRegex(ValueError, "bogus"):
            self.store.update_run("r1", bogus=1)

    def test_jobs(self):
        self.run1()
        j = self.store.create_job(run_id="r1", tool="codex", role="worker")
        self.assertEqual(j["id"], "j1")
        self.assertEqual(j["usage"], Usage())
        self.assertIs(j["read_only"], False)
        self.assertEqual(j["status"], "queued")
        self.store.update_job("j1", usage=Usage(5, 1, 2), structured={"a": 1},
                              status="done", read_only=True,
                              session_total=Usage(1, 1, 1))
        got = self.store.get_job("j1")
        self.assertEqual(got["usage"], Usage(5, 1, 2))
        self.assertEqual(got["structured"], {"a": 1})
        self.assertEqual(got["status"], "done")
        self.assertIs(got["read_only"], True)
        self.assertEqual(got["session_total"], Usage(1, 1, 1))
        self.assertIsNone(got["schema"])
        self.assertIsNone(self.store.get_job("j9"))
        with self.assertRaisesRegex(ValueError, "bogus"):
            self.store.update_job("j1", bogus=1)

    def test_messages(self):
        self.run1()
        self.assertEqual(self.store.post("r1", "claude", "a"), 1)
        self.assertEqual(self.store.post("r1", "codex", "b", recipient="claude"), 2)
        self.assertEqual([m["id"] for m in self.store.messages("r1", since=1)], [2])
        self.assertEqual([m["id"] for m in self.store.messages("r1", limit=1)], [2])
        self.assertEqual([m["id"] for m in self.store.messages("r1")], [1, 2])
        self.assertEqual(self.store.messages("r1")[1]["recipient"], "claude")

    def test_transaction_rolls_back(self):
        with self.assertRaises(RuntimeError):
            with self.store.transaction():
                self.run1()
                raise RuntimeError
        self.assertIsNone(self.store.get_run("r1"))

    def test_second_store_sees_rows(self):
        self.run1()
        other = Store(self.home / "t.db")
        self.addCleanup(other.close)
        self.assertEqual(other.get_run("r1")["task"], "t")


if __name__ == "__main__":
    unittest.main()


class StateFolderTests(TrioTestCase):
    def assert_unusable(self):
        with self.assertRaises(StateError) as cm:
            Store()
        message = str(cm.exception)
        self.assertTrue(message.startswith(f"cannot use the state folder {self.home}: "), message)
        self.assertEqual(len(message.splitlines()), 1)
        self.assertGreater(len(message), len(f"cannot use the state folder {self.home}: "))

    def test_state_folder_is_a_file(self):
        self.home.write_text("not a folder")
        self.assert_unusable()

    @unittest.skipIf(os.geteuid() == 0, "root can write anywhere")
    def test_state_folder_is_not_writable(self):
        self.home.mkdir()
        self.home.chmod(0o500)
        self.addCleanup(self.home.chmod, 0o700)
        self.assert_unusable()

    def test_damaged_database(self):
        self.home.mkdir()
        (self.home / "trio.db").write_bytes(b"this is not a database at all" * 100)
        self.assert_unusable()
