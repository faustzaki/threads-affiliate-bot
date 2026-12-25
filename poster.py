"""
poster.py — Posting ke Threads via Playwright.

FIX KRITIS dari versi lama:
1. Return 3 status jelas (POSTED / FAILED / UNKNOWN) — bukan bool
   -> mencegah double post kalau timeout setelah klik Post
2. image_path sekarang BENAR-BENAR dikirim (dulu cuma parameter nganggur)
3. Verifikasi post beneran muncul setelah klik

Status:
- POSTED : terverifikasi muncul di profil
- FAILED : gagal SEBELUM klik post -> aman retry
- UNKNOWN: gagal SETELAH klik post -> JANGAN retry (bisa dobel)
"""

import re
import sys
import time
from pathlib import Path
from urllib.parse import unquote

from playwright.sync_api import sync_playwright

from config import THREADS_USERNAME
from file_lock import file_lock, LockBusy

BASE_DIR = Path(__file__).resolve().parent
SESSION_FILE = BASE_DIR / "threads_session.json"
BASE_URL = "https://www.threads.com"
VALID_BTNS = ["Post", "Posting", "Kirim"]
LOCK_WAIT = 120   # detik nunggu proses posting lain selesai


class PostResult:
    POSTED = "posted"
    FAILED = "failed"
    UNKNOWN = "unknown"

    def __init__(self, kind, message="", url=None, reply_ok=None):
        self.kind = kind
        self.message = message
        self.url = url
        # None = gak ada reply, True = link kelihatan, False = belum terkonfirmasi
        self.reply_ok = reply_ok

    @property
    def ok(self):
        return self.kind == self.POSTED

    def __repr__(self):
        icon = {"posted": "✅", "failed": "❌", "unknown": "⚠️"}[self.kind]
        return f"{icon} {self.kind.upper()}: {self.message}"


def get_browser_args():
    return [
        "--disable-blink-features=AutomationControlled",
        "--no-sandbox",
        "--disable-infobars",
        "--disable-dev-shm-usage",
    ]


def _snippet(text):
    """
    Potongan caption buat dicocokin di halaman. Emoji & baris baru dibuang
    karena Threads bisa nampilin emoji sebagai gambar.
    """
    parts = re.split(r"[\n\u2190-\u2bff\ufe0f\U00010000-\U0010ffff]+", text[:150])
    best = max((" ".join(p.split()) for p in parts), key=len)
    return best[:60].strip().lower()


# Cari permalink post yang isinya memuat snippet. Naik dari link /post/ID,
# berhenti begitu elemennya mulai memuat post lain.
_FIND_POST_JS = """([user, snippet]) => {
    const norm = s => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
    const idOf = a => (a.getAttribute('href').match(/\\/post\\/([^/?#]+)/) || [])[1];
    const mine = ('/@' + user + '/post/').toLowerCase();
    for (const a of document.querySelectorAll('a[href*="/post/"]')) {
        if (!a.getAttribute('href').toLowerCase().includes(mine)) continue;
        const id = idOf(a);
        for (let el = a; el && el !== document.body; el = el.parentElement) {
            const ids = [...el.querySelectorAll('a[href*="/post/"]')].map(idOf);
            if (ids.some(x => x !== id)) break;
            if (norm(el.innerText).includes(snippet)) return id;
        }
    }
    return null;
}"""


def _find_post(page, text, tries=3):
    """
    Cek post beneran tayang di profil.
    Return: (tayang: bool, url atau None)
    """
    snippet = _snippet(text)
    if not snippet:
        return False, None
    for _ in range(tries):
        page.goto(f"{BASE_URL}/@{THREADS_USERNAME}", wait_until="domcontentloaded")
        time.sleep(4)
        post_id = page.evaluate(_FIND_POST_JS, [THREADS_USERNAME, snippet])
        if post_id:
            return True, f"{BASE_URL}/@{THREADS_USERNAME}/post/{post_id}"
        body = " ".join(page.inner_text("body").split()).lower()
        if snippet in body:
            return True, None      # tayang, tapi link-nya gak kebaca
    return False, None


def _post_buttons(scope):
    return [b for b in scope.locator('div[role="button"], button').all()
            if b.inner_text().strip() in VALID_BTNS]


def _reply_visible(page, reply_text):
    m = re.search(r"https?://(\S+)", reply_text)
    needle = unquote(unquote(m.group(1) if m else reply_text))[:60]
    content = unquote(unquote(page.content().replace("&amp;", "&")))
    return needle in content


def _send_reply(page, post_url, reply_text):
    """
    Balas post tertentu dengan link. Return True cuma kalau reply-nya kelihatan.
    Diulang hanya kalau gagal SEBELUM tombol kirim diklik (biar gak dobel).
    """
    for attempt in range(2):
        clicked = False
        try:
            page.goto(post_url, wait_until="domcontentloaded")
            time.sleep(3)
            page.locator('svg[aria-label="Reply"], svg[aria-label="Balas"]'
                         ).first.click(force=True, timeout=10000)
            time.sleep(2)
            page.locator('div[contenteditable="true"]').last.click(timeout=10000)
            page.keyboard.type(reply_text, delay=10)
            time.sleep(1)
            btns = _post_buttons(page)
            if not btns:
                raise RuntimeError("tombol kirim reply tidak ditemukan")
            clicked = True
            btns[-1].click()
            time.sleep(4)
            for _ in range(3):
                page.goto(post_url, wait_until="domcontentloaded")
                time.sleep(3)
                if _reply_visible(page, reply_text):
                    print("[✓] Reply terkirim & terverifikasi")
                    return True
            return False
        except Exception as e:
            print(f"[!] Reply gagal (percobaan {attempt + 1}): {e}")
            if clicked:
                return False
    return False


def _launch(p, headless=True):
    return p.chromium.launch(channel="chrome", headless=headless,
                             args=get_browser_args())


def post_to_threads(main_text, reply_text=None, image_path=None):
    """
    Post ke Threads. Cuma satu proses yang boleh posting di satu waktu.

    Return: PostResult (bukan bool lagi!)
    """
    try:
        with file_lock("post", timeout=LOCK_WAIT):
            return _post_to_threads(main_text, reply_text, image_path)
    except LockBusy:
        return PostResult(PostResult.FAILED, "Proses posting lain masih jalan")


def _post_to_threads(main_text, reply_text=None, image_path=None):
    if not SESSION_FILE.exists():
        return PostResult(PostResult.FAILED,
                          f"Session file tidak ada: {SESSION_FILE}")

    # validasi gambar SEBELUM buka browser
    if image_path:
        if not Path(image_path).exists():
            return PostResult(PostResult.FAILED,
                              f"Gambar tidak ditemukan: {image_path}")
        size_mb = Path(image_path).stat().st_size / (1024 * 1024)
        if size_mb > 8:
            return PostResult(PostResult.FAILED,
                              f"Gambar terlalu besar: {size_mb:.1f}MB (maks 8MB)")

    print(f"[*] Posting ke Threads... (gambar: {'ya' if image_path else 'tidak'})")

    with sync_playwright() as p:
        browser = _launch(p)
        context = browser.new_context(
            storage_state=str(SESSION_FILE),
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/128.0.0.0 Safari/537.36"),
            viewport={"width": 1280, "height": 800},
            locale="id-ID",
        )
        page = context.new_page()
        page.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )

        clicked_post = False   # <- penanda paling penting

        try:
            page.goto(f"{BASE_URL}/", wait_until="domcontentloaded")
            time.sleep(3)

            # ── 1. Buka composer ──
            create_svg = page.locator(
                'svg[aria-label="Utas baru"], svg[aria-label="New thread"]').first
            inline = page.locator(
                '[aria-label="Empty text field. Type to compose a new post."], '
                '[aria-label*="Apa yang baru"]').first
            text_trigger = page.get_by_text("Apa yang baru", exact=False).first
            new_thread_text = page.get_by_text("New thread", exact=False).first

            opened = False
            for loc in [create_svg, inline, text_trigger, new_thread_text]:
                try:
                    if loc.is_visible():
                        loc.click(force=True)
                        time.sleep(1.5)
                        opened = True
                        break
                except Exception:
                    continue

            if not opened:
                browser.close()
                return PostResult(PostResult.FAILED,
                                  "Composer tidak bisa dibuka")

            # ── 2. Ketik caption ──
            editor = page.locator(
                'div[role="dialog"] div[contenteditable="true"], '
                'div[contenteditable="true"]').first
            editor.click()
            page.keyboard.type(main_text, delay=10)
            time.sleep(2)

            # ── 3. Upload gambar ──
            # Gagal upload = batal posting (masih aman retry), bukan post tanpa gambar.
            if image_path:
                file_input = page.locator('input[type="file"]').first
                file_input.wait_for(state="attached", timeout=10000)
                file_input.set_input_files(str(image_path))
                print(f"[*] Gambar diupload: {Path(image_path).name}")
                time.sleep(6)   # gambar gede butuh waktu

            # ── 4. Klik Post ──
            dialog = page.locator('div[role="dialog"]').first
            container = dialog if dialog.is_visible() else page
            post_btns = _post_buttons(container) or _post_buttons(page)

            if not post_btns:
                browser.close()
                return PostResult(PostResult.FAILED,
                                  "Tombol Post tidak ditemukan")

            target_btn = post_btns[-1]
            clicked_post = True          # <- mulai dari sini, status jadi UNKNOWN kalau gagal
            target_btn.click()
            print("[*] Tombol Post diklik, menunggu konfirmasi...")
            time.sleep(8)

            # ── 5. Pastiin beneran tayang ──
            context.storage_state(path=str(SESSION_FILE))
            found, url = _find_post(page, main_text)
            if not found:
                browser.close()
                return PostResult(PostResult.UNKNOWN,
                                  "Tombol Post udah diklik, tapi post gak kelihatan di profil")

            # ── 6. Reply link affiliate, ke post yang tadi (bukan post teratas) ──
            reply_ok = None
            if reply_text:
                print("[*] Kirim reply link...")
                reply_ok = _send_reply(page, url, reply_text) if url else False

            browser.close()
            return PostResult(PostResult.POSTED, "Post tayang di profil",
                              url=url, reply_ok=reply_ok)

        except Exception as e:
            # Kalau error SETELAH klik Post -> status tidak pasti
            if clicked_post:
                try:
                    page.screenshot(path="post_error.png")
                except Exception:
                    pass
                try:
                    browser.close()
                except Exception:
                    pass
                return PostResult(
                    PostResult.UNKNOWN,
                    f"Error setelah klik Post: {e} — verifikasi manual!"
                )
            else:
                try:
                    page.screenshot(path="post_error.png")
                except Exception:
                    pass
                try:
                    browser.close()
                except Exception:
                    pass
                return PostResult(PostResult.FAILED, f"Error sebelum posting: {e}")


def verify_latest_post(expected_snippet, timeout=30):
    """
    Verifikasi post beneran muncul di profil.
    Dipakai kalau status UNKNOWN — buat mastiin udah kepost atau belum.
    """
    if not SESSION_FILE.exists():
        return None

    with sync_playwright() as p:
        browser = _launch(p)
        context = browser.new_context(
            storage_state=str(SESSION_FILE),
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/128.0.0.0 Safari/537.36"),
            viewport={"width": 1280, "height": 900},
            locale="id-ID",
        )
        page = context.new_page()
        try:
            found, _ = _find_post(page, expected_snippet)
            browser.close()
            return found
        except Exception:
            try:
                browser.close()
            except Exception:
                pass
            return None


def login():
    """Buka browser, lo login manual, session disimpan."""
    with sync_playwright() as p:
        browser = _launch(p, headless=False)
        context = browser.new_context(locale="id-ID")
        page = context.new_page()
        page.goto(f"{BASE_URL}/login")
        input("Login di browser sampai beranda muncul, lalu tekan Enter di sini... ")
        context.storage_state(path=str(SESSION_FILE))
        browser.close()
    print(f"[✓] Session disimpan: {SESSION_FILE.name}")
    return 0


def main(argv):
    if argv == ["--login"]:
        return login()
    # argumen "--xxx" jangan sampai kepost sebagai caption
    if not argv or len(argv) > 2 or argv[0].startswith("-"):
        print("Cara pakai:\n  python poster.py --login\n"
              "  python poster.py \"caption\" [gambar.jpg]   # LANGSUNG posting")
        return 2
    r = post_to_threads(main_text=argv[0],
                        image_path=argv[1] if len(argv) > 1 else None)
    print("RESULT:", r)
    return 0 if r.ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
