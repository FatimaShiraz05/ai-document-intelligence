"""Upload checks, done by code before and after the bytes arrive. Rules come from config/fields.json.

precheck(): before upload — name, extension, declared size and declared type.
inspect():  after upload, on the stored bytes — real size, file signature, type agreement, and a structural parse
            (PDF: readable, not encrypted, no JavaScript/launch actions/embedded files, page limit;
             images: decodable, pixel limit, frame limit).
Every refusal has a stable code (for tests and metrics) and a plain-language message (for the user).
"""
import io
import json
import re
import unicodedata
from pathlib import Path

import pypdf
from PIL import Image

CONFIG = json.loads((Path(__file__).resolve().parents[1] / "config" / "fields.json").read_text(encoding="utf-8"))["upload"]
MAX_BYTES = CONFIG["max_bytes"]
MAX_PAGES = CONFIG["max_pages"]
MAX_PIXELS = 40_000_000                       # per page/frame; refuses decompression bombs
EXT_TO_MIME = {ext: mime for mime, spec in CONFIG["allowed_types"].items() for ext in spec["extensions"]}
MIME_ALIASES = {"image/jpg": "image/jpeg", "image/pjpeg": "image/jpeg", "image/x-png": "image/png",
                "image/tif": "image/tiff", "application/x-pdf": "application/pdf"}
GENERIC_TYPES = {"", "application/octet-stream", "binary/octet-stream"}
NAMES = {"application/pdf": "PDF", "image/png": "PNG image", "image/jpeg": "JPEG image", "image/tiff": "TIFF image"}
ACTIVE_PDF = (b"/JavaScript", b"/JS ", b"/JS(", b"/Launch", b"/EmbeddedFile", b"/RichMedia", b"/XFA")


class Rejected(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def clean_name(name):
    """Display name only (storage keys never use it): no folders, no control characters, at most 120 characters."""
    name = re.split(r"[\\/]", name or "")[-1]
    name = "".join(ch for ch in unicodedata.normalize("NFC", name) if unicodedata.category(ch)[0] != "C")
    name = re.sub(r"\s+", " ", name).strip().lstrip(".")
    if len(name) > 120:
        stem, dot, ext = name.rpartition(".")
        name = (stem[: 119 - len(ext)] + "." + ext) if dot and len(ext) <= 5 else name[:120]
    return name


def precheck(filename, size, declared_mime):
    name = clean_name(filename)
    ext = Path(name).suffix.lower()
    if not name or not Path(name).stem:
        raise Rejected("bad_name", "The file needs a name.")
    if ext not in EXT_TO_MIME:
        raise Rejected("unsupported_type", "Only PDF, PNG, JPEG and TIFF files are accepted.")
    if size <= 0:
        raise Rejected("empty_file", "The file is empty.")
    if size > MAX_BYTES:
        raise Rejected("too_large", f"The file is {size / 1048576:.1f} MB. The limit is {MAX_BYTES // 1048576} MB.")
    declared = MIME_ALIASES.get((declared_mime or "").lower(), (declared_mime or "").lower())
    if declared not in GENERIC_TYPES and declared != EXT_TO_MIME[ext]:
        raise Rejected("type_mismatch", f"The file is named {ext} but your browser says it is {declared}.")
    return name, ext, EXT_TO_MIME[ext]


def sniff(data):
    for mime, spec in CONFIG["allowed_types"].items():
        sigs = spec["signature_hex"] if isinstance(spec["signature_hex"], list) else [spec["signature_hex"]]
        if any(data[: len(s) // 2].hex() == s for s in sigs):
            return mime
    return None


def inspect(data, ext):
    """Returns {"mime", "pages"} or raises Rejected. `data` is the stored object, never trusted."""
    if not data:
        raise Rejected("empty_file", "The file is empty.")
    if len(data) > MAX_BYTES:
        raise Rejected("too_large", f"The file is larger than {MAX_BYTES // 1048576} MB.")
    expected = EXT_TO_MIME[ext]
    found = sniff(data)
    if found is None:
        if data[:2] == b"MZ" or data[:4] == b"\x7fELF":
            raise Rejected("signature_mismatch", f"This is not a {NAMES[expected]}: its contents look like a program.")
        raise Rejected("signature_mismatch", f"This is not a {NAMES[expected]}: the contents do not match the file type.")
    if found != expected:
        raise Rejected("extension_signature_mismatch",
                       f"The file is named {ext} but its contents are a {NAMES[found]}. Rename it or export it again.")
    pages = _pdf_pages(data) if found == "application/pdf" else _image_pages(data)
    if pages > MAX_PAGES:
        raise Rejected("too_many_pages", f"The file has {pages} pages. The limit is {MAX_PAGES}.")
    return {"mime": found, "pages": pages}


def _pdf_pages(data):
    if any(m in data for m in ACTIVE_PDF):
        raise Rejected("active_content", "This PDF contains scripts, attachments or forms that run code. Print it to a plain PDF.")
    if b"%%EOF" not in data[-2048:]:
        raise Rejected("malformed_pdf", "The PDF is damaged or incomplete (no end marker). Export or download it again.")
    try:
        reader = pypdf.PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted:
            raise Rejected("encrypted_pdf", "The PDF is password-protected. Remove the password and upload again.")
        n = len(reader.pages)
        reader.pages[0].mediabox                    # touch the first page so a broken page tree fails here
    except Rejected:
        raise
    except Exception:
        raise Rejected("malformed_pdf", "The PDF is damaged and cannot be read. Export or download it again.")
    if n == 0:
        raise Rejected("malformed_pdf", "The PDF has no pages.")
    return n


def _image_pages(data):
    try:
        with Image.open(io.BytesIO(data)) as im:
            frames = getattr(im, "n_frames", 1)
            if frames > MAX_PAGES:
                raise Rejected("too_many_pages", f"The image has {frames} pages. The limit is {MAX_PAGES}.")
            for i in range(frames):
                im.seek(i)
                if im.width * im.height > MAX_PIXELS:
                    raise Rejected("image_too_big", "The image is too large in pixels. Scan at 300 dpi or less.")
                if min(im.width, im.height) < 200:
                    raise Rejected("image_too_small", "The image is too small to read. Scan at 150 dpi or more.")
                im.load()                           # full decode: a truncated or corrupt image fails here
    except Rejected:
        raise
    except Exception:
        raise Rejected("malformed_image", "The image is damaged and cannot be read.")
    return frames
