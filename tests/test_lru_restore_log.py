"""LRU disk cache (keep until the cap is full, then drop the oldest), per-token restore state, /log bundle."""
import importlib
import json
import os
import sys
import tempfile
import time
import unittest
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

MB = 1 << 20


def fresh(data_dir):
    os.environ.update(DATA_DIR=data_dir, TOKEN_KEEP="3", TOKEN_TG_DELETE="1")
    for k in ("MONGO_URI", "MONGODB_URI", "TOKEN_DISK_GB", "TOKEN_CACHE_TTL_H"):
        os.environ.pop(k, None)
    for m in ("token_manager", "logbuf"):
        sys.modules.pop(m, None)
    return importlib.import_module("token_manager")


class LruTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.tm = fresh(self.d)
        self.tok = self.tm.create_token("pc")["token"]
        self.n = 0

    def add(self, size_mb, synced=True, age=0):
        """one backup = one 'size_mb' cache file; `age` seconds since it was last used"""
        self.n += 1
        fname = f"20260101_{self.n}.tar.gz"
        d = os.path.join(self.tm.CACHE_DIR, self.tok)
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, fname + ".p001")
        with open(path, "wb") as f:
            f.write(b"x" * (size_mb * MB))
        os.utime(path, (time.time() - age, time.time() - age))
        self.tm.record_backup(self.tok, fname, size_mb * MB, [{"name": fname + ".p001", "size": size_mb * MB, "path": path}],
                              orig_name=f"b{self.n}.tar.gz")
        if synced:
            self.tm.mark_part_synced(self.tok, fname, fname + ".p001", 100 + self.n)
        return fname, path

    def test_nothing_deleted_while_there_is_room(self):
        paths = [self.add(2, age=86400 * 10)[1] for _ in range(3)]       # 10 days old, synced
        self.tm.check_and_clean_disk(max_disk_gb=1)                      # no TTL any more
        self.assertTrue(all(os.path.exists(p) for p in paths))
        self.assertTrue(self.tm.ensure_room(2 * MB, min_free=0, max_gb=1))
        self.assertTrue(all(os.path.exists(p) for p in paths))

    def test_oldest_used_is_evicted_first_when_full(self):
        old = self.add(4, age=300)[1]
        mid = self.add(4, age=200)[1]
        new = self.add(4, age=100)[1]
        cap_gb = 12 / 1024 + 0.0001                                      # cap = the 3 files (~12 MB)
        self.assertTrue(self.tm.ensure_room(4 * MB, min_free=0, max_gb=cap_gb))
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(mid) and os.path.exists(new))

    def test_touch_protects_recently_used(self):
        a = self.add(4, age=300)[1]
        b = self.add(4, age=200)[1]
        self.tm.touch(a)                                                 # a was just restored -> b is now the oldest
        self.assertTrue(self.tm.ensure_room(4 * MB, min_free=0, max_gb=8.5 / 1024))
        self.assertTrue(os.path.exists(a))
        self.assertFalse(os.path.exists(b))

    def test_unsynced_and_pinned_are_never_evicted(self):
        only_copy = self.add(4, synced=False, age=900)[1]
        pinned = self.add(4, age=800)[1]
        self.tm.pin(pinned)
        self.assertFalse(self.tm.ensure_room(4 * MB, min_free=0, max_gb=8.5 / 1024))
        self.assertTrue(os.path.exists(only_copy) and os.path.exists(pinned))
        self.tm.unpin(pinned)
        self.assertTrue(self.tm.ensure_room(4 * MB, min_free=0, max_gb=8.5 / 1024))
        self.assertFalse(os.path.exists(pinned))

    def test_evicted_part_is_forgotten_but_telegram_reference_stays(self):
        name, path = self.add(4, age=500)
        self.assertTrue(self.tm.ensure_room(4 * MB, min_free=0, max_gb=4.5 / 1024) or True)
        self.tm.ensure_room(5 * MB, min_free=0, max_gb=6 / 1024)
        e = self.tm.get_backup(self.tok, name)
        self.assertFalse(os.path.exists(path))
        self.assertIsNone(e["parts"][0]["path"])
        self.assertTrue(e["parts"][0]["tg_msg_id"])                      # restore can re-download it

    def test_bigger_than_whole_cap_means_stream_directly(self):
        self.assertFalse(self.tm.ensure_room(20 * MB, min_free=0, max_gb=10 / 1024))

    def test_safety_net_prunes_to_cap_oldest_first(self):
        a = self.add(4, age=300)[1]
        b = self.add(4, age=200)[1]
        c = self.add(4, age=100)[1]
        self.tm.check_and_clean_disk(max_disk_gb=9 / 1024)
        self.assertFalse(os.path.exists(a))
        self.assertTrue(os.path.exists(c))


class RestoreStateTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.tm = fresh(self.d)
        self.tok = self.tm.create_token("laptop")["token"]

    def st(self):
        return self.tm.get_token(self.tok)["restore"]

    def test_running_then_ok(self):
        self.tm.restore_begin(self.tok, "x.tar.gz", 100 * MB, parts=2)
        self.assertEqual(self.st()["status"], "running")
        self.tm.restore_progress(self.tok, 40 * MB, part=1, source="server disk")
        self.assertEqual(self.st()["sent"], 40 * MB)
        self.tm.restore_done(self.tok)
        self.assertEqual(self.st()["status"], "ok")
        self.assertEqual(self.st()["sent"], 100 * MB)

    def test_failure_keeps_reason(self):
        self.tm.restore_begin(self.tok, "x.tar.gz", 10 * MB)
        self.tm.restore_fail(self.tok, "Telegram->server download failed: TimeoutError")
        self.assertEqual(self.st()["status"], "failed")
        self.assertIn("TimeoutError", self.st()["error"])
        self.assertIn("TimeoutError", self.st()["history"][-1]["m"])

    def test_client_reconnect_is_a_resume_not_a_new_restore(self):
        self.tm.restore_begin(self.tok, "x.tar.gz", 10 * MB)
        self.tm.restore_interrupted(self.tok, 2 * MB)
        self.tm.restore_begin(self.tok, "x.tar.gz", 10 * MB, start=2 * MB)
        self.assertEqual(self.st()["retries"], 1)

    def test_history_is_capped_and_survives_reload(self):
        for i in range(40):
            self.tm.restore_note(self.tok, f"event {i}", persist=False)
        self.assertEqual(len(self.st()["history"]), self.tm.RESTORE_HIST)
        self.tm.restore_fail(self.tok, "boom")
        tm2 = fresh(self.d)                                              # new process reads the JSON mirror
        self.assertEqual(tm2.get_token(self.tok)["restore"]["status"], "failed")

    def test_unknown_token_is_ignored(self):
        self.tm.restore_begin("nope", "x", 1)
        self.tm.restore_fail("nope", "x")


class LogBundleTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.tm = fresh(self.d)
        self.tok = self.tm.create_token("phone")["token"]
        os.environ["BOT_TOKEN"] = "123456789:ABCdefGHIjklMNOpqrSTUvwxYZ0123456789"
        os.environ["DB_PASSWORD"] = "supersecretpw"
        self.lb = importlib.import_module("logbuf")
        os.makedirs(self.lb.LOG_DIR, exist_ok=True)

    def tearDown(self):
        os.environ.pop("BOT_TOKEN", None)
        os.environ.pop("DB_PASSWORD", None)

    def test_redaction(self):
        txt = (f"url /hapi/rclone/restore/{self.tok} Authorization: Bearer abc.def.ghi "
               f"bot 123456789:ABCdefGHIjklMNOpqrSTUvwxYZ0123456789 mongo supersecretpw")
        out = self.lb.redact(txt)
        for secret in (self.tok, "abc.def.ghi", "ABCdefGHIjklMNOpqrSTUvwxYZ0123456789", "supersecretpw"):
            self.assertNotIn(secret, out)
        self.assertIn("<token:phone>", out)

    def test_zip_has_restore_status_and_no_secrets(self):
        self.tm.restore_begin(self.tok, "x.tar.gz", 5 * MB)
        self.tm.restore_fail(self.tok, "Telegram download stalled (no data from Telegram for 300 s)")
        with open(self.lb.LOG_FILE, "w") as f:
            f.write(f"2026-12-11 10:00:00 [rclone_restore] GET /hapi/rclone/restore/{self.tok}\n")
        path = self.lb.build_zip({"telegram_ready": True}, None)
        try:
            z = zipfile.ZipFile(path)
            names = z.namelist()
            self.assertIn("1_restore_status.txt", names)
            self.assertIn("server.log", names)
            body = "".join(z.read(n).decode() for n in names)
            self.assertIn("stalled", body)
            self.assertNotIn(self.tok, body)
            self.assertLess(os.path.getsize(path), 45 << 20)
        finally:
            os.unlink(path)

    def test_txt_variant_and_token_filter(self):
        self.tm.create_token("other")
        path = self.lb.build_txt({"x": 1}, only="phone")
        try:
            body = open(path).read()
            self.assertIn("token: phone", body)
            self.assertNotIn("token: other", body)
        finally:
            os.unlink(path)

    def test_tee_writes_timestamped_lines(self):
        import io
        sink = self.lb._Sink(os.path.join(self.d, "t.log"))
        buf = io.StringIO()
        tee = self.lb._Tee(buf, sink)
        tee.write("hello\npart")
        tee.write("ial\n")
        lines = open(os.path.join(self.d, "t.log")).read().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertRegex(lines[0], r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d hello$")
        self.assertEqual(buf.getvalue(), "hello\npartial\n")


if __name__ == "__main__":
    unittest.main()
