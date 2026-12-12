"""Page images, OCR engines and page-level evidence.

Every page ends up as a PageResult: its text, every word with a box (0..1 of the page picture the viewer shows), a
confidence, quality flags and the method used. Code measures quality; nothing here guesses at field values.

  digital PDF page with a text layer -> words and boxes straight from the PDF (method "pdf_text_layer")
  any other page                     -> rendered to a picture, cleaned up, OCR'd (method "ocr_tesseract" / "ocr_textract")
  OCR found too little / too unsure  -> method "unreadable": shown to people, who can type the text (manual fallback)
  no OCR engine configured           -> method "ocr_unavailable": same manual fallback

Engines: Tesseract (local, free; used for development, tests and the demo) and Amazon Textract (staging). Textract
runs synchronously on one page picture at a time, or asynchronously for a PDF already in S3 (start, then poll).
"""
import io
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field

import pypdfium2 as pdfium
from PIL import Image, ImageOps, ImageSequence, ImageStat

RENDER_DPI = 200                 # OCR resolution
VIEW_MAX_WIDTH = 1400            # page pictures stored for the viewer
LOW_CONTRAST_STDDEV = 12         # grey-level spread below this = faded scan
LOW_CONFIDENCE = 70              # mean word confidence (0-100) below this = flag for review
UNREADABLE_CONFIDENCE = 45       # below this, or fewer than MIN_WORDS words = unreadable, needs a person
MIN_WORDS = 5
# PDFium is not thread-safe: two workers rendering at once can crash the whole process. Every PDFium call
# in this app goes through this lock (OCR itself runs outside it, in Tesseract or Textract).
PDFIUM_LOCK = threading.RLock()


@dataclass
class PageResult:
    page: int
    method: str
    text: str = ""
    words: list = field(default_factory=list)       # [text, confidence 0-100, x0, y0, x1, y1] boxes are 0..1
    confidence: float | None = None                  # mean word confidence 0-100
    flags: list = field(default_factory=list)        # low_contrast, rotated_90/180/270, low_confidence, unreadable
    rotation: int = 0                                # degrees we turned the picture clockwise to make it upright
    engine: str = ""
    image: Image.Image | None = None                 # upright picture (for the viewer); not stored in the database
    image_key: str = ""                              # where that picture is stored


class OcrError(Exception):
    def __init__(self, category):
        super().__init__(category)
        self.category = category                     # "timeout", "unreadable_document", "storage_unavailable"


# ------------------------------------------------------------------ page pictures
def page_images(mime, data, dpi=RENDER_DPI):
    """Every page as a greyscale picture, in order."""
    if mime == "application/pdf":
        with PDFIUM_LOCK:
            pdf = pdfium.PdfDocument(data)
            try:
                return [pdf[i].render(scale=dpi / 72).to_pil().convert("L") for i in range(len(pdf))]
            finally:
                pdf.close()
    im = Image.open(io.BytesIO(data))
    return [ImageOps.exif_transpose(f.copy()).convert("L") for f in ImageSequence.Iterator(im)]


def pdf_text_pages(data):
    """Per page: (text, words with boxes) from a PDF's own text layer. Empty text = no text layer on that page."""
    with PDFIUM_LOCK:
        return _pdf_text_pages(data)


def _pdf_text_pages(data):
    out = []
    pdf = pdfium.PdfDocument(data)
    try:
        for i in range(len(pdf)):
            page = pdf[i]
            w, h = page.get_size()
            tp = page.get_textpage()
            text = tp.get_text_range().replace("\r\n", "\n").strip()
            words, cur, box = [], "", None
            for c in range(tp.count_chars()):
                ch = tp.get_text_range(c, 1)
                if not ch.strip():
                    if cur:
                        words.append([cur, 100.0, *_norm(box, w, h)])
                    cur, box = "", None
                    continue
                l, b, r, t = tp.get_charbox(c)
                cur += ch
                box = (l, b, r, t) if box is None else (min(box[0], l), min(box[1], b), max(box[2], r), max(box[3], t))
            if cur:
                words.append([cur, 100.0, *_norm(box, w, h)])
            tp.close()
            out.append((text, words))
    finally:
        pdf.close()
    return out


def _norm(box, w, h):
    l, b, r, t = box
    return [round(l / w, 4), round(1 - t / h, 4), round(r / w, 4), round(1 - b / h, 4)]


def view_picture(img):
    """Smaller copy of an upright page picture for the viewer (PNG bytes)."""
    if img.width > VIEW_MAX_WIDTH:
        img = img.resize((VIEW_MAX_WIDTH, round(img.height * VIEW_MAX_WIDTH / img.width)), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def redact(png_bytes, boxes, pad=0.003):
    """Black out regions (0..1 boxes) of a page picture; hides personal data from people without view_pii."""
    from PIL import ImageDraw
    im = Image.open(io.BytesIO(png_bytes)).convert("L")
    d = ImageDraw.Draw(im)
    for x0, y0, x1, y1 in boxes:
        d.rectangle(((x0 - pad) * im.width, (y0 - pad) * im.height, (x1 + pad) * im.width, (y1 + pad) * im.height), fill=0)
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def prepare(img):
    """Quality checks that need no OCR: faded scans get their contrast stretched. Returns (picture, flags)."""
    flags = []
    if ImageStat.Stat(img).stddev[0] < LOW_CONTRAST_STDDEV:
        flags.append("low_contrast")
        img = ImageOps.autocontrast(img, cutoff=1)
    return img, flags


def judge(words):
    """Confidence and flags from the words found (code, not the engine, decides what is readable)."""
    confs = [w[1] for w in words if w[1] >= 0]
    mean = round(sum(confs) / len(confs), 1) if confs else 0.0
    flags = []
    if len(words) < MIN_WORDS or mean < UNREADABLE_CONFIDENCE:
        flags.append("unreadable")
    elif mean < LOW_CONFIDENCE:
        flags.append("low_confidence")
    return mean, flags


# ------------------------------------------------------------------ Tesseract
def find_tesseract():
    exe = os.environ.get("DOCINTEL_TESSERACT") or shutil.which("tesseract")
    if not exe:
        for p in (r"C:\Program Files\Tesseract-OCR\tesseract.exe", "/usr/bin/tesseract", "/opt/homebrew/bin/tesseract"):
            if os.path.exists(p):
                exe = p
                break
    return exe


class TesseractOCR:
    name = "tesseract"
    method = "ocr_tesseract"

    def __init__(self, exe=None, lang="eng", timeout=60):
        self.exe = exe or find_tesseract()
        if not self.exe:
            raise RuntimeError("tesseract not found")
        self.lang, self.timeout = lang, timeout

    def version(self):
        out = subprocess.run([self.exe, "--version"], capture_output=True, text=True, timeout=10).stdout
        return out.split("\n")[0].strip()

    def _run(self, img, *args):
        buf = io.BytesIO()
        img.save(buf, "PNG")
        try:
            r = subprocess.run([self.exe, "stdin", "stdout", "--dpi", str(RENDER_DPI), *args], input=buf.getvalue(),
                               capture_output=True, timeout=self.timeout)
        except subprocess.TimeoutExpired:
            raise OcrError("timeout")
        return r.returncode, r.stdout.decode("utf-8", "replace")

    def orientation(self, img):
        """Clockwise degrees that make the page upright (0 if unsure or too little text to tell)."""
        code, out = self._run(img, "--psm", "0")
        rot = re.search(r"Rotate:\s*(\d+)", out)
        conf = re.search(r"Orientation confidence:\s*([\d.]+)", out)
        if code != 0 or not rot or not conf or float(conf.group(1)) < 2.0:
            return 0
        return int(rot.group(1)) % 360

    def read(self, img):
        """Words with boxes (0..1) and confidence, and the text in reading order."""
        code, out = self._run(img, "-l", self.lang, "--psm", "3", "tsv")
        if code != 0:
            raise OcrError("unreadable_document")
        words, lines = [], {}
        for row in out.splitlines()[1:]:
            c = row.split("\t")
            if len(c) < 12 or c[0] != "5" or not c[11].strip():
                continue
            left, top, w, h, conf = int(c[6]), int(c[7]), int(c[8]), int(c[9]), float(c[10])
            words.append([c[11], round(conf, 1), round(left / img.width, 4), round(top / img.height, 4),
                          round((left + w) / img.width, 4), round((top + h) / img.height, 4)])
            lines.setdefault((int(c[2]), int(c[3]), int(c[4])), []).append(c[11])
        text = "\n".join(" ".join(ws) for _, ws in sorted(lines.items()))
        return text, words

    def page(self, n, img):
        img, flags = prepare(img)
        rot = self.orientation(img)
        if rot:
            img = img.rotate(-rot, expand=True, fillcolor=255)
            flags.append(f"rotated_{rot}")
        text, words = self.read(img)
        conf, more = judge(words)
        return PageResult(n, "unreadable" if "unreadable" in more else self.method, text, words, conf, flags + more,
                          rot, self.name, img)


# ------------------------------------------------------------------ Amazon Textract
class TextractOCR:
    """Sync: DetectDocumentText on one page picture. Async: StartDocumentTextDetection on a PDF in S3, then poll."""
    name = "textract"
    method = "ocr_textract"

    def __init__(self, client=None, region=None, poll_seconds=(1, 2, 3, 5), max_wait=45, sleep=time.sleep,
                 sns_topic_arn=None, sns_role_arn=None):
        if client is None:
            import boto3
            client = boto3.client("textract", region_name=region)
        self.client, self.poll_seconds, self.max_wait, self.sleep = client, poll_seconds, max_wait, sleep
        self.notify = {"SNSTopicArn": sns_topic_arn, "RoleArn": sns_role_arn} if sns_topic_arn and sns_role_arn else None

    def version(self):
        return "amazon-textract DetectDocumentText"

    @staticmethod
    def _words(blocks, page=None):
        words, lines = [], []
        for b in blocks:
            if page is not None and b.get("Page", 1) != page:
                continue
            bb = b.get("Geometry", {}).get("BoundingBox", {})
            if b["BlockType"] == "WORD":
                x, y, w, h = bb.get("Left", 0), bb.get("Top", 0), bb.get("Width", 0), bb.get("Height", 0)
                words.append([b.get("Text", ""), round(b.get("Confidence", 0), 1), round(x, 4), round(y, 4),
                              round(x + w, 4), round(y + h, 4)])
            elif b["BlockType"] == "LINE":
                lines.append(b.get("Text", ""))
        return "\n".join(lines), words

    def _result(self, n, img, blocks, flags, page=None):
        text, words = self._words(blocks, page)
        conf, more = judge(words)
        return PageResult(n, "unreadable" if "unreadable" in more else self.method, text, words, conf, flags + more,
                          0, self.name, img)

    def page(self, n, img):
        img, flags = prepare(img)
        buf = io.BytesIO()
        img.save(buf, "PNG")
        try:
            r = self.client.detect_document_text(Document={"Bytes": buf.getvalue()})
        except Exception as e:                                       # noqa: BLE001
            raise OcrError(_aws_category(e))
        return self._result(n, img, r.get("Blocks", []), flags)

    # async, for multi-page PDFs that are already in S3
    def start(self, bucket, key, token):
        args = {"DocumentLocation": {"S3Object": {"Bucket": bucket, "Name": key}}, "ClientRequestToken": token[:64]}
        if self.notify:
            args["NotificationChannel"] = self.notify
        try:
            return self.client.start_document_text_detection(**args)["JobId"]
        except Exception as e:                                       # noqa: BLE001
            raise OcrError(_aws_category(e))

    def wait(self, job_id):
        """Poll until done. Returns all blocks. Raises OcrError('timeout') if still running after max_wait seconds,
        so the job is retried later and polling resumes with the same Textract job id."""
        waited, i = 0.0, 0
        while True:
            try:
                r = self.client.get_document_text_detection(JobId=job_id)
            except Exception as e:                                   # noqa: BLE001
                raise OcrError(_aws_category(e))
            status = r.get("JobStatus")
            if status in ("SUCCEEDED", "PARTIAL_SUCCESS"):
                blocks = list(r.get("Blocks", []))
                token = r.get("NextToken")
                while token:
                    r = self.client.get_document_text_detection(JobId=job_id, NextToken=token)
                    blocks += r.get("Blocks", [])
                    token = r.get("NextToken")
                return blocks
            if status == "FAILED":
                raise OcrError("unreadable_document")
            if waited >= self.max_wait:
                raise OcrError("timeout")
            pause = self.poll_seconds[min(i, len(self.poll_seconds) - 1)]
            self.sleep(pause)
            waited, i = waited + pause, i + 1

    def pages_from_blocks(self, blocks, images):
        """Async results mapped to pages (images: upright page pictures for the viewer)."""
        return [self._result(n, img, blocks, [], page=n) for n, img in enumerate(images, 1)]


UNAVAILABLE_CODES = ("SubscriptionRequiredException", "AccessDeniedException", "UnrecognizedClientException",
                     "OptInRequired", "AuthFailure")


def _aws_category(e):
    """Maps an AWS error to a category. The code is logged (no document content), so the real cause stays visible."""
    code = getattr(e, "response", {}).get("Error", {}).get("Code", "")
    logging.getLogger("docintel.ocr").warning("textract error: %s", code or type(e).__name__)
    if code in UNAVAILABLE_CODES:
        return "ocr_unavailable"                     # service not enabled for this account: retrying will not help
    if code in ("InvalidParameterException", "UnsupportedDocumentException", "BadDocumentException",
                "DocumentTooLargeException", "InvalidS3ObjectException"):
        return "unreadable_document"
    return "storage_unavailable" if code in ("ThrottlingException", "ProvisionedThroughputExceededException",
                                             "InternalServerError", "LimitExceededException") else "timeout"


def make_engine(kind=None):
    """DOCINTEL_OCR = tesseract (default when installed) | textract | none."""
    kind = (kind or os.environ.get("DOCINTEL_OCR") or "tesseract").lower()
    if kind == "none":
        return None
    if kind == "textract":
        return TextractOCR(region=os.environ.get("AWS_REGION"), sns_topic_arn=os.environ.get("DOCINTEL_TEXTRACT_SNS_TOPIC"),
                           sns_role_arn=os.environ.get("DOCINTEL_TEXTRACT_SNS_ROLE"))
    try:
        return TesseractOCR()
    except RuntimeError:
        return None
