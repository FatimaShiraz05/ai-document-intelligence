"""Record the demo video from a real run of the local app (fictional users and invoices only).

Usage: start a fresh app first, e.g.
    DOCINTEL_DB=/tmp/demo/docintel.db DOCINTEL_OBJECTS=/tmp/demo/objects python run_local.py 8831
then:  python tools/record_demo.py [http://127.0.0.1:8831] [docs/demo.mp4]

Drives Chrome with Playwright (pip install playwright; uses the installed Chrome, no browser download), captures the
screen with the DevTools screencast, adds a caption bar inside the page, and joins the frames with ffmpeg.
Nothing is staged: every screen is the app answering real requests.
"""
import asyncio
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from playwright.async_api import Error as BrowserError
from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parents[1]
URL = next((a for a in sys.argv[1:] if a.startswith("http")), "http://127.0.0.1:8831").rstrip("/")
OUT = Path(next((a for a in sys.argv[1:] if a.endswith(".mp4")), ROOT / "docs" / "demo.mp4"))
SAMPLES = ROOT / "samples" / "invoices"
W, H = 1280, 720

CAPTION_JS = """([text, who]) => {
  let d = document.getElementById('demo-cap');
  if (!d) { d = document.createElement('div'); d.id = 'demo-cap'; document.body.appendChild(d); }
  const s = d.style;
  s.setProperty('position', 'fixed'); s.setProperty('left', '0'); s.setProperty('right', '0'); s.setProperty('bottom', '0');
  s.setProperty('z-index', '99999'); s.setProperty('background', 'rgba(12,16,28,0.92)'); s.setProperty('color', '#fff');
  s.setProperty('font', '500 19px/1.4 Segoe UI, Arial, sans-serif'); s.setProperty('padding', '12px 28px 14px');
  s.setProperty('border-top', '3px solid #f2b950'); s.setProperty('pointer-events', 'none');
  d.textContent = '';
  if (who) { const b = document.createElement('div'); b.textContent = who;
    b.style.setProperty('font', '600 13px Segoe UI, Arial'); b.style.setProperty('color', '#f2b950');
    b.style.setProperty('letter-spacing', '0.06em'); b.style.setProperty('text-transform', 'uppercase'); d.appendChild(b); }
  const t = document.createElement('div'); t.textContent = text; d.appendChild(t);
}"""

CARD = """<html><body style="margin:0;background:#0f1422;color:#fff;font-family:Segoe UI,Arial,sans-serif;
display:flex;align-items:center;justify-content:center;height:100vh"><div style="max-width:960px;padding:40px">
<div style="color:#f2b950;font:600 15px Segoe UI;letter-spacing:.08em;text-transform:uppercase">{kicker}</div>
<h1 style="font-size:46px;margin:12px 0 18px">{title}</h1><div style="font-size:21px;line-height:1.6;color:#cdd3e1">{body}</div>
</div></body></html>"""


class Recorder:
    def __init__(self, page, folder):
        self.page, self.folder, self.frames, self.cdp = page, folder, [], None

    async def start(self):
        self.cdp = await self.page.context.new_cdp_session(self.page)
        self.cdp.on("Page.screencastFrame", lambda e: asyncio.ensure_future(self._frame(e)))
        await self.cdp.send("Page.startScreencast", {"format": "jpeg", "quality": 88, "maxWidth": W, "maxHeight": H, "everyNthFrame": 1})

    async def _frame(self, e):
        import base64
        n = len(self.frames)
        p = self.folder / f"f{n:06d}.jpg"
        p.write_bytes(base64.b64decode(e["data"]))
        self.frames.append((p, e["metadata"]["timestamp"]))
        try:
            await self.cdp.send("Page.screencastFrameAck", {"sessionId": e["sessionId"]})
        except BrowserError:      # a frame that arrives after the screencast stopped needs no ack
            return

    async def stop(self, end_ts):
        await self.cdp.send("Page.stopScreencast")
        lst = self.folder / "frames.txt"
        with lst.open("w") as f:
            for i, (p, ts) in enumerate(self.frames):
                nxt = self.frames[i + 1][1] if i + 1 < len(self.frames) else end_ts
                f.write(f"file '{p.as_posix()}'\nduration {max(nxt - ts, 0.04):.3f}\n")
            f.write(f"file '{self.frames[-1][0].as_posix()}'\n")
        return lst


class Demo:
    def __init__(self, page):
        self.p, self.cap = page, ("", "")

    async def say(self, text, who="", hold=0):
        self.cap = (text, who)
        await self.p.evaluate(CAPTION_JS, [text, who])
        if hold:
            await self.p.wait_for_timeout(hold)

    async def recap(self):
        await self.p.evaluate(CAPTION_JS, list(self.cap))

    async def card(self, kicker, title, body, hold):
        await self.p.set_content(CARD.format(kicker=kicker, title=title, body=body))
        await self.p.wait_for_timeout(hold)

    async def go(self, path, wait=1200):
        await self.p.goto(URL + path)
        await self.p.wait_for_timeout(wait)
        await self.recap()

    async def click(self, loc, wait=1200):
        await loc.scroll_into_view_if_needed()
        await loc.evaluate("e => { e.style.setProperty('outline', '3px solid #f2b950'); e.style.setProperty('outline-offset', '3px'); }")
        await self.p.wait_for_timeout(500)
        await loc.click()
        await self.p.wait_for_timeout(wait)
        await self.recap()

    async def show(self, loc, wait=2500):
        await loc.evaluate("e => e.scrollIntoView({behavior: 'smooth', block: 'center'})")
        await self.p.wait_for_timeout(wait)

    async def top(self, wait=600):
        await self.p.evaluate("window.scrollTo({top: 0, behavior: 'smooth'})")
        await self.p.wait_for_timeout(wait)

    async def login(self, user, role_line):
        await self.p.goto(URL + "/")
        await self.p.wait_for_timeout(700)
        out = self.p.get_by_role("button", name="Sign out")
        if await out.count():
            await out.click()
            await self.p.wait_for_timeout(700)
        await self.say(role_line, user)
        await self.click(self.p.get_by_role("button", name=user), wait=1300)

    async def open_doc(self, name, wait=1800):
        await self.go("/documents/", 900)
        await self.click(self.p.get_by_role("link", name=name).last, wait=wait)

    def text(self, t):
        return self.p.get_by_text(t, exact=False).first


async def main():
    tmp = Path(tempfile.mkdtemp(prefix="demo-frames-"))
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(channel="chrome")
        page = await browser.new_page(viewport={"width": W, "height": H})
        rec, d = Recorder(page, tmp), Demo(page)
        await page.set_content("<html><body style='background:#0f1422'></body></html>")
        await rec.start()
        p = page

        await d.card("Portfolio demo · all data fictional", "AI Document Intelligence",
                     "Supplier invoices arrive as PDFs and scans, and staff retype them.<br>This app reads them, "
                     "checks the numbers with code, and sends anything uncertain to a person.<br>"
                     "<b>Nothing is used until someone approves it.</b>", 7000)

        # 1. Upload
        await d.login("Nurul (uploader)", "Each person signs in with one role in one organisation.")
        await d.go("/upload/")
        await d.say("Nurul uploads four invoices and one fake 'PDF' that is really a program.", "Nurul · uploader", 1800)
        await p.set_input_files("input[type=file]", [str(SAMPLES / f) for f in
                                ["INV01_kedai.pdf", "INV09_kedai.jpg", "INV15_kedai.pdf", "INV19_aina.pdf", "BAD01_renamed_executable.pdf"]])
        await p.wait_for_timeout(2500)
        await d.say("Every file is checked by its contents, not its name. The fake PDF is refused and not kept; "
                    "the others are stored privately.", "Nurul · uploader")
        await d.show(d.text("This session"), 6000)
        await d.go("/documents/", 3500)
        await d.say("Processing runs in the background. A few seconds later each invoice has been read and checked.",
                    "Document register", 6000)

        # 2. Failure and retry
        await d.login("Pat (platform admin)", "Failures are visible and recoverable.")
        await d.go("/processing/")
        await d.say("For the demo, Pat simulates a storage outage on the next upload.", "Pat · platform admin")
        await d.click(p.get_by_role("button", name="Storage outage (3 failures)"), wait=1500)
        await d.login("Nurul (uploader)", "Nurul uploads one more invoice while storage is down.")
        await d.go("/upload/")
        await p.set_input_files("input[type=file]", [str(SAMPLES / "INV06_kedai.pdf")])
        await p.wait_for_timeout(2500)
        await d.login("Pat (platform admin)", "The job retries with a back-off, then stops and waits for a person.")
        await d.go("/processing/", 1000)
        for _ in range(12):
            if await p.get_by_role("button", name="Retry", exact=True).count():
                break
            await p.wait_for_timeout(2000)
            await d.go("/processing/", 600)
        await d.show(p.get_by_text("Jobs", exact=True).first, 3500)
        retry = p.get_by_role("button", name="Retry", exact=True)
        if await retry.count():
            await d.say("Storage is back. One click retries it; a retry never duplicates results.", "Pat · platform admin")
            await d.click(retry.first, wait=4000)
            await d.go("/processing/", 1500)
            await d.show(p.get_by_text("Jobs", exact=True).first, 3500)

        # 3. Evidence for every value
        await d.login("Mei Ling (compliance manager)", "Every value can be traced back to the page it came from.")
        await d.open_doc("INV09_kedai.jpg")
        await d.say("INV09 is a photo of a paper invoice, read by OCR. Each field has its page, confidence and how it was found.",
                    "Mei Ling · compliance manager")
        await d.show(d.text("Checks (done by code"), 5500)
        await d.say("The arithmetic is checked by code, not by AI: tax, total, line items, duplicate invoice numbers.",
                    "Mei Ling · compliance manager", 3500)
        await d.click(p.get_by_role("link", name="Show on page").last, wait=2500)
        await d.say("'Show on page' opens the original with a box around the value.", "Viewer", 6000)

        # 4. Personal data
        await d.open_doc("INV19_aina.pdf")
        await d.say("INV19 is from a sole proprietor: it carries an IC number, a bank account, a phone and an email.",
                    "Mei Ling · compliance manager")
        await d.show(d.text("Personal data found"), 4500)
        await d.say("They are masked by default. Mei Ling's role may reveal them; each reveal is written to the audit log.",
                    "Mei Ling · compliance manager")
        await d.click(p.get_by_role("button", name="Show full values"), wait=4000)
        await d.login("Hafiz (org admin)", "An org admin manages people, but cannot see personal data.")
        await d.open_doc("INV19_aina.pdf")
        await d.show(d.text("Personal data found"), 3000)
        await d.say("Hafiz sees the same invoice with the values masked and no reveal button.", "Hafiz · org admin", 4000)

        # 5. Review: blocked, corrected, second approval
        await d.login("Mei Ling (compliance manager)", "A person approves every invoice.")
        await d.open_doc("INV15_kedai.pdf")
        await d.say("INV15's total does not add up: 1,709.00 + 136.72 is not 1.00. Mei Ling assigns it to Ravi.",
                    "Mei Ling · compliance manager")
        sel = p.get_by_label("Reviewer")
        await sel.scroll_into_view_if_needed()
        await sel.focus()
        await p.wait_for_timeout(800)
        await sel.select_option(label="Ravi (reviewer)")
        await d.click(p.get_by_role("button", name="Assign"), wait=1800)
        await d.open_doc("INV01_kedai.pdf", wait=1200)
        sel = p.get_by_label("Reviewer")
        await sel.scroll_into_view_if_needed()
        await sel.focus()
        await p.wait_for_timeout(600)
        await sel.select_option(label="Ravi (reviewer)")
        await d.click(p.get_by_role("button", name="Assign"), wait=1200)

        await d.login("Ravi (reviewer)", "Ravi reviews what was assigned to him.")
        await d.open_doc("INV15_kedai.pdf")
        await d.show(d.text("Must be fixed before approval"), 1500)
        await d.say("Approval is blocked until the total is fixed. Ravi opens the reviewer screen.", "Ravi · reviewer", 3000)
        await d.click(p.get_by_role("link", name="Open reviewer screen"), wait=2500)
        await d.say("He checks the page, corrects the total and must give a reason.", "Ravi · reviewer", 2000)
        row = p.locator("table.record tbody tr").filter(has=p.get_by_role("cell", name="Total", exact=True)).first
        await d.click(row.get_by_role("button", name="Correct"), wait=800)
        await p.get_by_label("New Total", exact=True).fill("")
        await p.get_by_label("New Total", exact=True).type("1845.72", delay=90)
        await p.get_by_label("Reason", exact=True).type("Printed total is wrong; 1709.00 + 136.72 = 1845.72", delay=25)
        await d.click(p.get_by_role("button", name="Save"), wait=2500)
        await d.open_doc("INV15_kedai.pdf")
        await d.show(p.get_by_label("Approval note"), 1000)
        await d.say("Checks pass now. Because a total was changed, a second, different person must also approve.",
                    "Ravi · reviewer", 3000)
        await p.get_by_label("Approval note").type("Total corrected from the line items", delay=25)
        await d.click(p.get_by_role("button", name="Approve (then a second person)"), wait=2500)
        await d.show(d.text("Decision history"), 3500)
        await d.open_doc("INV01_kedai.pdf", wait=1200)
        await d.show(p.get_by_label("Approval note"), 800)
        await d.say("INV01 passed every check; Ravi approves it directly.", "Ravi · reviewer")
        await d.click(p.get_by_role("button", name="Approve", exact=True), wait=2000)

        await d.login("Mei Ling (compliance manager)", "The second approval comes from someone else.")
        await d.open_doc("INV15_kedai.pdf")
        await d.show(p.get_by_role("button", name="Give second approval"), 1500)
        await d.say("Mei Ling sees what was changed, by whom and why, and gives the second approval.", "Mei Ling · compliance manager", 3500)
        await d.click(p.get_by_role("button", name="Give second approval"), wait=2500)
        await d.show(d.text("Decision history"), 4500)

        # 6. Search and analytics
        await d.go("/search/")
        await d.say("Only approved invoices are searchable, and each result links to its page.", "Search")
        box = p.get_by_role("searchbox").first if await p.get_by_role("searchbox").count() else p.locator("input").first
        await box.type("Kedai", delay=120)
        await box.press("Enter")
        await p.wait_for_timeout(4500)
        await d.go("/analytics/", 2000)
        await d.say("Managers see quality at a glance: volumes, reasons for review, time to approve.", "Analytics", 5500)
        await p.mouse.wheel(0, 600)
        await p.wait_for_timeout(4000)

        # 7. Audit and deletion
        await d.go("/audit/", 2000)
        await d.say("Security & audit: alerts from the log, and an append-only record of who did what.", "Security & audit", 6000)
        await d.open_doc("INV01_kedai.pdf")
        await d.say("Deleting a document needs a reason. It removes the file, page text, record, personal data and search entries.",
                    "Mei Ling · compliance manager")
        await d.click(p.get_by_role("button", name="Delete…"), wait=800)
        await d.p.locator("input, textarea").last.type("Demo: supplier asked us to remove a duplicate", delay=20)
        await d.click(p.get_by_role("button", name="Delete permanently"), wait=2500)
        await d.go("/search/")
        box = p.get_by_role("searchbox").first if await p.get_by_role("searchbox").count() else p.locator("input").first
        await box.type("Kedai", delay=80)
        await box.press("Enter")
        await d.say("Search again: the deleted invoice is gone. The history keeps who deleted it and why, without the values.",
                    "Search", 5500)

        await d.card("What this shows", "Built for documents you can't afford to get wrong",
                     "Private, organisation-scoped files · background processing with visible failures<br>"
                     "AI reads, code checks the maths · personal data masked · two-person approval<br>"
                     "Audit log, retention and deletion · 224 automated tests · staging on AWS<br><br>"
                     "<span style='color:#8f99b0'>All invoices, companies and people in this video are fictional.</span>", 8000)
        end = await p.evaluate("performance.timeOrigin + performance.now()") / 1000
        await p.wait_for_timeout(500)
        lst = await rec.stop(max(end, rec.frames[-1][1] + 0.5))
        await browser.close()

    return lst, len(rec.frames), tmp


def encode(lst, frames, tmp):
    OUT.parent.mkdir(parents=True, exist_ok=True)
    ff = shutil.which("ffmpeg") or "ffmpeg"
    subprocess.run([ff, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst),
                    "-vf", f"scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,fps=25,format=yuv420p",
                    "-c:v", "libx264", "-crf", "23", "-preset", "medium", "-movflags", "+faststart", str(OUT)], check=True)
    print(f"{OUT} ({OUT.stat().st_size // 1024} KB, {frames} frames)")
    shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    encode(*asyncio.run(main()))
