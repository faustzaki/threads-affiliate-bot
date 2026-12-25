"""
Tes tanpa menyentuh Threads / Telegram / DB asli.
Semua modul dijalankan dari salinan di folder sementara.

    python -m unittest discover -s tests -v
"""

import http.server
import importlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
from datetime import datetime
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
MODULES = [p.stem for p in REPO.glob("*.py")]
LINK = "https://s.shopee.co.id/5fpkj5RGXk"
CAPTION = "nyetrika tuh kayak niat jam 8, mulai jam 10, yang kelar cuma 3 lembar doang"


class BotCase(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        for p in REPO.glob("*.py"):
            shutil.copy(p, self.dir)
        # config.py juga baca .env dari sini; arahkan ke folder kosong
        env = mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.dir)})
        env.start()
        self.addCleanup(env.stop)
        sys.path.insert(0, str(self.dir))
        self.addCleanup(sys.path.remove, str(self.dir))
        self.forget()
        self.addCleanup(self.forget)
        out = mock.patch("sys.stdout", io.StringIO())
        out.start()
        self.addCleanup(out.stop)

    def forget(self):
        for m in MODULES:
            sys.modules.pop(m, None)

    def mod(self, name):
        m = importlib.import_module(name)
        self.assertEqual(Path(m.__file__).parent.resolve(), self.dir.resolve())
        return m

    def sql(self, q, *a):
        c = sqlite3.connect(self.dir / "affiliate_content.db")
        try:
            rows = c.execute(q, a).fetchall()
            c.commit()
            return rows
        finally:
            c.close()

    def product(self, name="Kulot", link=LINK, caption="cap"):
        db = self.mod("db")
        db.init_db()
        pid = db.add_catalog_item(name, "Rp55.000", "linen", link)
        self.sql("UPDATE affiliate_catalog SET caption=? WHERE id=?", caption, pid)
        return pid

    def image(self, rel):
        p = self.dir / "STOK" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(rel.encode())
        return p


class CronTest(BotCase):
    def setUp(self):
        super().setUp()
        self.w = self.mod("cron_wrapper")
        self.w.sync_notion = lambda *a, **k: True
        self.reports = []
        self.w.lapor = lambda p: self.reports.append(p) or True
        self.mod("scheduler_v2").get_db().close()
        self.set_time(12)
        self.w.save_state({"2026-12-25": {"n": 1, "targets": [600], "done": []}})
        self.calls = []

    def set_time(self, hour):
        class Fake(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 12, 25, hour, 0, tzinfo=tz)
        self.w.datetime = Fake

    def tick(self, rc=0, status=None, exc=None):
        def run(cmd, **k):
            self.calls.append(cmd)
            if status:
                self.sql("INSERT INTO cron_proposals (slot,status) VALUES ('siang|text_only',?)", status)
            if exc:
                raise exc
            return subprocess.CompletedProcess(cmd, rc, "", "")
        with mock.patch.object(subprocess, "run", run), mock.patch.object(sys, "argv", ["x"]):
            self.assertEqual(self.w.main(), 0)
        return self.w.load_state()["2026-12-25"]

    def test_gagal_diulang_lalu_sukses(self):
        self.assertEqual(self.tick(1)["done"], [])
        self.assertEqual(len(self.tick(0, "posted")["done"]), 1)
        self.assertNotIn("--no-skip", self.calls[0])
        self.assertIn("--no-skip", self.calls[1])
        self.tick()
        self.assertEqual(len(self.calls), 2)

    def test_menyerah_setelah_3x_dan_lapor(self):
        for _ in range(5):
            st = self.tick(1, "failed")
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(st["done"][0]["hasil"], "gagal")
        self.assertEqual(len(self.reports), 1)

    def test_timeout_saat_publishing_tidak_diulang(self):
        for _ in range(2):
            self.tick(status="publishing", exc=subprocess.TimeoutExpired("x", 900))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.reports), 1)

    def test_timeout_sebelum_ada_draft_diulang(self):
        self.assertEqual(self.tick(exc=subprocess.TimeoutExpired("x", 900))["done"], [])

    def test_crash_setelah_posted_tidak_diulang(self):
        for _ in range(2):
            self.tick(1, "posted")
        self.assertEqual(len(self.calls), 1)

    def test_wrapper_mati_setelah_posted_tidak_diulang(self):
        with self.assertRaises(KeyboardInterrupt):
            self.tick(status="posted", exc=KeyboardInterrupt())
        self.tick()
        self.assertEqual(len(self.calls), 1)

    def test_cron_dobel_skip(self):
        with self.mod("file_lock").file_lock("cron"):
            self.tick()
        self.assertEqual(self.calls, [])

    def test_jadwal_kemarin_dilaporkan_sekali(self):
        self.w.save_state({"2026-12-24": {"n": 1, "targets": [600], "done": []},
                           "2026-12-25": {"n": 0, "targets": [], "done": []}})
        self.tick()
        self.tick()
        self.assertEqual(len(self.reports), 1)
        self.assertIn("10:00", self.reports[0])


class StokTest(BotCase):
    def test_db_baru_langsung_bisa_dicek(self):
        self.assertEqual(self.mod("cek_stok").allowed_modes(), ["text_only"])

    def test_db_lama_dapat_kolom_baru(self):
        self.sql("CREATE TABLE affiliate_catalog (id INTEGER PRIMARY KEY, product_name TEXT)")
        self.sql("INSERT INTO affiliate_catalog (product_name) VALUES ('lama')")
        self.mod("db").init_db()
        self.assertEqual(self.sql("SELECT product_name, caption FROM affiliate_catalog"),
                         [("lama", None)])

    def test_affiliate_tetap_siap_setelah_sync(self):
        pid = self.product()
        self.image(f"02-GAMBAR-AFFILIATE/{pid}-Kulot/a.jpg")
        self.image("01-GAMBAR-RANDOM/SIANG/x.jpg")
        cs = self.mod("cek_stok")
        before = cs.allowed_modes()
        self.assertEqual(cs.sync_to_pool(), 2)
        self.assertEqual(cs.allowed_modes(), before)
        self.assertEqual(before, ["text_only", "random_image", "affiliate"])

    def test_gambar_produk_tidak_ketuker_dan_ada_batas(self):
        for n in (1, 12):
            self.image(f"02-GAMBAR-AFFILIATE/{n}-P/a.jpg")
        self.mod("cek_stok").sync_to_pool()
        ip = self.mod("image_pool")
        self.assertIn("12_produk", ip.pick_next("12", "affiliate")["path"])
        got = ip.pick_next("01_produk", "affiliate")["path"]
        self.assertIn("01_produk", got)
        self.assertIsNone(ip.pick_next("2", "affiliate"))
        for _ in range(3):
            ip.mark_used(got)
        self.assertIsNone(ip.pick_next("1", "affiliate"))


class SchedulerTest(BotCase):
    def setUp(self):
        super().setUp()
        self.s = self.mod("scheduler_v2")
        self.P = self.s.PostResult
        self.sent = []
        self.s.notifier._send = lambda t, **k: self.sent.append(t) or True
        self.s.should_skip = lambda: False
        self.s._call_llm = lambda p: {"opt1": CAPTION, "opt2": CAPTION + " wkwk"}

    def cycle(self, mode):
        self.s.pick_mode = lambda **k: mode
        return self.s.run_cycle("Siang", auto_slot=True)

    def poster(self, *results):
        seq, calls = list(results), []

        def fake(**k):
            calls.append(k)
            return seq.pop(0)
        self.s.post_to_threads = fake
        return calls

    def test_history_topik_kebaca(self):
        self.s.save_proposal("siang", CAPTION, CAPTION)
        self.assertEqual(len(self.s.angle_picker.get_recent_texts("siang")), 2)
        self.assertEqual(self.s.angle_picker.get_recent_texts("malam"), [])
        self.assertTrue(self.s.already_ran_today("siang"))

    def test_affiliate_pakai_gambar_produk_yang_siap(self):
        self.product("Tanpa gambar", link="https://s.shopee.co.id/lain")
        pid = self.product("Kulot <A&B>")
        self.image(f"02-GAMBAR-AFFILIATE/{pid}-K/a.jpg")
        self.assertEqual(self.cycle("affiliate"), 0)
        self.assertIn("Kulot &lt;A&amp;B&gt;", self.sent[0])
        calls = self.poster(self.P("posted", url="u", reply_ok=True))
        self.assertEqual(self.s.post_selected(1), 0)
        self.assertIn(f"{pid:02d}_produk", calls[0]["image_path"])
        self.assertEqual(calls[0]["reply_text"], LINK)
        self.assertEqual(self.sql("SELECT post_count FROM affiliate_catalog ORDER BY id"), [(0,), (1,)])

    def test_random_image_tanpa_caption_sidecar(self):
        self.image("01-GAMBAR-RANDOM/SIANG/x.jpg")
        self.assertEqual(self.cycle("random_image"), 0)
        self.assertIn("RANDOM + GAMBAR", self.sent[0])

    def test_telegram_gagal_bukan_sukses(self):
        self.image("01-GAMBAR-RANDOM/SIANG/x.jpg")
        self.s.notifier._send = lambda t, **k: False
        self.assertEqual(self.cycle("random_image"), 1)
        self.assertEqual(self.sql("SELECT status FROM cron_proposals"), [("failed",)])

    def test_gagal_sebelum_klik_diulang(self):
        self.s.save_proposal("siang", CAPTION, CAPTION)
        calls = self.poster(self.P("failed"), self.P("posted"))
        self.assertEqual(self.s.post_selected(1), 0)
        self.assertEqual(len(calls), 2)

    def test_gagal_terus_draft_masih_bisa_dibalas(self):
        pid = self.s.save_proposal("siang", CAPTION, CAPTION)
        self.poster(self.P("failed"), self.P("failed"))
        self.assertEqual(self.s.post_selected(1), 1)
        self.assertEqual(self.s.get_pending()[0], pid)

    def test_unknown_tidak_diulang(self):
        self.s.save_proposal("siang", CAPTION, CAPTION)
        calls = self.poster(self.P("unknown"))
        self.assertEqual(self.s.post_selected(1), 3)
        self.assertEqual(len(calls), 1)
        self.assertIsNone(self.s.get_pending())

    def test_draft_yang_diklaim_proses_lain_tidak_direset(self):
        pid = self.s.save_proposal("siang", CAPTION, CAPTION)
        row = self.s.get_pending()
        self.assertTrue(self.s.pg.claim_post(pid))
        self.s.get_pending = lambda: row
        calls = self.poster()
        self.s.post_selected(1)
        self.assertEqual(calls, [])
        self.assertEqual(self.sql("SELECT status FROM cron_proposals"), [("publishing",)])

    def test_reply_gagal_dikabarin(self):
        self.s.save_proposal("siang", CAPTION, CAPTION, LINK, LINK)
        self.poster(self.P("posted", url="u", reply_ok=False))
        self.s.post_selected(1)
        self.assertTrue(any("BELUM TERKONFIRMASI" in t and LINK in t for t in self.sent))


class NotifierTest(BotCase):
    def test_html_ditolak_dikirim_polos(self):
        n = self.mod("notifier")
        n.TELEGRAM_BOT_TOKEN, n.TELEGRAM_CHAT_ID = "t", "1"
        bodies = []

        def urlopen(req, timeout):
            bodies.append(json.loads(req.data))
            if len(bodies) == 1:
                raise urllib.error.HTTPError("u", 400, "bad", {}, None)
            return io.BytesIO(b'{"ok": true}')
        with mock.patch("urllib.request.urlopen", urlopen):
            self.assertTrue(n._send("<b>a</b> &lt;3"))
        self.assertNotIn("parse_mode", bodies[1])
        self.assertEqual(bodies[1]["text"], "a <3")


class PosterArgsTest(BotCase):
    def test_flag_tidak_kepost(self):
        p = self.mod("poster")
        p.post_to_threads = mock.Mock()
        for argv in ([], ["--logn"], ["--login", "x"]):
            self.assertEqual(p.main(argv), 2)
        p.post_to_threads.assert_not_called()


# ── Threads tiruan ───────────────────────────────────────────

class FakeThreads(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        s = self.server
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if data["to"]:
            s.replies.append((data["to"], data["text"]))
        else:
            s.clicks += 1
            if s.publish:
                s.posts.insert(1, (f"new{s.clicks}", data["text"], data["file"]))
        self.send_response(204)
        self.end_headers()

    def do_GET(self):
        s = self.server
        composer = lambda to: f"""
          <div role="dialog"><div contenteditable="true" style="min-height:20px"></div>
          {'<input type="file">' if s.file_input else ''}
          <button onclick="const f=document.querySelector('input[type=file]');
            fetch('/x',{{method:'POST',body:JSON.stringify({{to:'{to}',
            text:document.querySelector('[contenteditable]').innerText,
            file:f&&f.files[0]?f.files[0].name:''}})}})">Post</button></div>"""
        if "/post/" in self.path:
            pid = self.path.split("/post/")[1]
            body = ('<svg aria-label="Reply" width="20" height="20"></svg>' + composer(pid)
                    + "".join(f"<p>{t}</p>" for to, t in s.replies if to == pid))
        elif self.path.startswith("/@"):
            body = "".join(f'<div><a href="/@bifrost333/post/{i}">1j</a><p>{t}</p></div>'
                           for i, t, _ in s.posts)
        else:
            body = '<svg aria-label="New thread" width="20" height="20"></svg>' + composer("")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(f"<!doctype html><body>{body}</body>".encode())


class PosterBrowserTest(BotCase):
    def setUp(self):
        super().setUp()
        self.p = self.mod("poster")
        self.p._launch = lambda pw, headless=True: pw.chromium.launch(
            executable_path=os.environ.get("CHROMIUM_PATH") or None)
        try:
            with self.p.sync_playwright() as pw:
                self.p._launch(pw).close()
        except Exception as e:
            self.skipTest(f"Chromium Playwright gak ada: {type(e).__name__}")
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeThreads)
        self.srv.posts = [("pinned", "post lama yang dipin di paling atas", "")]
        self.srv.replies, self.srv.clicks = [], 0
        self.srv.publish = self.srv.file_input = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.p.BASE_URL = f"http://127.0.0.1:{self.srv.server_port}"
        self.p.SESSION_FILE.write_text('{"cookies": [], "origins": []}')
        real = self.p.time.sleep
        fast = mock.patch.object(self.p.time, "sleep", lambda s: real(min(s, 0.3)))
        fast.start()
        self.addCleanup(fast.stop)
        self.img = self.dir / "a.jpg"
        self.img.write_bytes(b"x")

    def test_gambar_dan_reply_ke_post_yang_benar(self):
        r = self.p.post_to_threads(CAPTION + " 😭\nbaris dua", LINK, str(self.img))
        self.assertEqual((r.kind, r.reply_ok), ("posted", True), r)
        self.assertTrue(r.url.endswith("/post/new1"))
        self.assertEqual(self.srv.posts[1][2], "a.jpg")
        self.assertEqual(self.srv.replies, [("new1", LINK)])

    def test_upload_gagal_batal_posting(self):
        self.srv.file_input = False
        r = self.p.post_to_threads(CAPTION, None, str(self.img))
        self.assertEqual((r.kind, self.srv.clicks), ("failed", 0))

    def test_tidak_muncul_di_profil_jadi_unknown(self):
        self.srv.publish = False
        r = self.p.post_to_threads(CAPTION, LINK)
        self.assertEqual((r.kind, self.srv.clicks, self.srv.replies), ("unknown", 1, []))


if __name__ == "__main__":
    unittest.main()
