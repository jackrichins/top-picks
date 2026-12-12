#!/usr/bin/env python3
"""Kindle edition (text only): bundle the last day's article picks into an EPUB and email it to your Kindle.

Reads state/picks.json (written by curate.py), fetches each article's full text,
groups articles into sections, adds a dated cover, and sends the book to your
Send to Kindle address.

Needs these environment variables (GitHub secrets) to send:
  KINDLE_EMAIL    your Send to Kindle address, like name_abc@kindle.com
  SMTP_USER       the sending address (must be on Amazon's approved list)
  SMTP_PASSWORD   for Gmail, an app password
  SMTP_HOST       optional, default smtp.gmail.com
"""
import argparse
import html
import io
import json
import os
import re
import smtplib
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

import numpy as np
import requests
import trafilatura
import yaml
from ebooklib import epub
from PIL import Image

import cover
from curate import load_feeds

ROOT = Path(__file__).resolve().parent
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"
VIDEO_HOSTS = ("youtube.com", "youtu.be", "vimeo.com")
YOUTUBE_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com")


def is_youtube(url):
    host = urlparse(url or "").netloc.lower().split(":")[0]
    return any(host == h or host.endswith("." + h) for h in YOUTUBE_HOSTS)


STRIP_LINK_HOSTS = []  # set from config.yaml (kindle.strip_link_hosts)

CSS = """
body { font-family: serif; line-height: 1.45; }
h1 { font-size: 1.5em; margin: 0 0 0.3em; }
h2.section { font-family: sans-serif; font-size: 1.0em; text-transform: uppercase; letter-spacing: 0.08em;
             border-bottom: 1px solid #000; margin-top: 1.4em; }
p.meta { font-family: sans-serif; font-size: 0.8em; color: #444; margin: 0 0 0.2em; }
p.why { font-size: 0.9em; font-style: italic; margin: 0 0 1.2em; }
img { max-width: 100%; height: auto; }
table { border-collapse: collapse; margin: 0.8em 0; font-size: 0.9em; }
th, td { border: 1px solid #000; padding: 0.2em 0.4em; text-align: left; vertical-align: top; }
th { font-weight: bold; }
div.code { font-family: monospace; font-size: 0.8em; white-space: pre-wrap; margin: 0.8em 0; }
figure { margin: 1em 0; }
.front li { margin-bottom: 0.6em; }
h3 { font-family: sans-serif; font-size: 1.0em; margin: 1.1em 0 0.2em; }
.front .why { font-size: 0.85em; font-style: italic; }
"""


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def fetch_image(url, idx):
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=15)
        r.raise_for_status()
        im = Image.open(io.BytesIO(r.content))
        if im.width < 200 or im.height < 120:  # skip icons and tracking pixels
            return None
        im = im.convert("L")
        im.thumbnail((1000, 1400))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=70)
        return epub.EpubItem(uid=f"img{idx}", file_name=f"images/img{idx}.jpg",
                             media_type="image/jpeg", content=buf.getvalue())
    except Exception:  # noqa: BLE001  a broken image should never sink the edition
        return None


BLOCK_TAGS = {"div", "p", "ul", "ol", "li", "h1", "h2", "h3", "h4", "h5", "h6", "figure", "figcaption",
              "table", "thead", "tbody", "tr", "td", "th", "blockquote", "pre", "hr"}
INLINE_TAGS = {"a", "span", "em", "strong", "b", "i", "small", "cite", "q", "code", "sup", "sub"}


def normalize_xhtml(body):
    """Parse article HTML and fix structure a Kindle may reject: block elements inside inline ones
    (or inside <p>), and links with characters that aren't legal in URLs."""
    from urllib.parse import quote
    import lxml.html
    from lxml import etree
    try:
        root = lxml.html.fragment_fromstring(body, create_parent="div")
    except Exception:  # noqa: BLE001  unparseable: fall back to plain text
        return "<p>" + html.escape(re.sub(r"<[^>]+>", " ", body)) + "</p>"
    changed = True
    while changed:  # repeat until no inline element (or <p>) holds a block element
        changed = False
        for el in list(root.iter()):
            if not isinstance(el.tag, str) or el is root:
                continue
            if el.tag in INLINE_TAGS | {"p"} and any(isinstance(c.tag, str) and c.tag in BLOCK_TAGS for c in el.iterdescendants()):
                if el.tag == "p":
                    el.tag = "div"
                else:
                    el.drop_tag()
                changed = True
                break
    for el in root.iter("a"):
        if el.get("href"):
            el.set("href", quote(el.get("href"), safe=":/?#&=%+@;,.~-_!$'()*"))
    for el in root.iter("img"):
        if el.get("src"):
            el.set("src", quote(el.get("src"), safe=":/?#&=%+@;,.~-_!$'()*"))
    out = etree.tostring(root, method="xml", encoding="unicode")
    return re.sub(r"^<div>|</div>$", "", out)


ARCHIVE_HOSTS = {"archive.ph", "archive.is", "archive.today", "archive.li", "archive.md", "archive.vn", "archive.fo"}
MAX_PDF_PAGES = 40


def is_archive(url):
    return urlparse(url).netloc.lower().removeprefix("www.") in ARCHIVE_HOSTS


def archive_original(url):
    """The original page an archive.ph link points at, or None. Handles outbound links
    (archive.ph/o/<id>/<url>), dated snapshots (archive.ph/2026.11.13-112631/<url>) and archive.ph/newest/<url>.
    Short snapshot links (archive.ph/AbCd1) don't name the original."""
    m = re.match(r"https?://(?:www\.)?archive\.[a-z]+/(?:o/[A-Za-z0-9]+|[0-9][0-9.]*-?[0-9]*|newest|oldest)/(https?://.+)$",
                 url or "")
    return m.group(1) if m and is_archive(url) else None


def title_from_url(url):
    """A readable title from a link's file name, like 'June 18 1982 Bigfoot Tracks Investigation Umatilla NF'."""
    from urllib.parse import unquote
    name = unquote(urlparse(url).path.rstrip("/").rsplit("/", 1)[-1])
    name = re.sub(r"\.(pdf|html?|aspx?|php)$", "", name, flags=re.I)
    if not re.search(r"\.pdf$", urlparse(url).path, re.I):
        name = name.replace("-", " ")  # web page slugs like exclusive-apple-tv-neuromancer
    name = re.sub(r"\s+", " ", re.sub(r"[_+]", " ", name)).strip()
    return name[:1].upper() + name[1:]


def image_item(im, uid):
    im = im.convert("L")
    im.thumbnail((1000, 1400))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=70)
    return epub.EpubItem(uid=f"img{uid}", file_name=f"images/img{uid}.jpg", media_type="image/jpeg",
                         content=buf.getvalue())


def _paragraphs(text):
    """Plain extracted text to <p> blocks: blank lines split paragraphs, single line breaks are joined."""
    text = re.sub(r"(\w)-\n(\w)", r"\1\2", text.replace("\r", ""))  # words hyphenated across lines
    out = []
    for para in re.split(r"\n\s*\n", text):
        para = re.sub(r"\s*\n\s*", " ", para).strip()
        if len(re.sub(r"[^A-Za-z0-9]", "", para)) >= 3:  # drop stray marks and page furniture
            out.append(f"<p>{html.escape(para)}</p>")
    return "".join(out)


MAX_PDF_PHOTOS = 24
TRANSCRIPTS = {}  # "<item id>_p<page>": Claude's transcription of a scanned page (see --ocr-export)
MAX_TRANSCRIBE_PAGES = 40  # per edition; pages past this use Tesseract alone


def _regions(mask, w, h, size, min_area=0.012, min_side=0.08):
    """Bounding boxes of the large blobs in a boolean mask, after smoothing it at the given size."""
    from scipy import ndimage as ndi
    k = np.ones((size, size))
    mask = ndi.binary_fill_holes(ndi.binary_closing(ndi.binary_opening(mask, k), k))
    lab, _ = ndi.label(mask)
    out = []
    for sl in ndi.find_objects(lab):
        y0, y1, x0, x1 = sl[0].start, sl[0].stop, sl[1].start, sl[1].stop
        if (x1 - x0) * (y1 - y0) >= min_area * w * h and x1 - x0 >= min_side * w and y1 - y0 >= min_side * h:
            out.append((x0, y0, x1, y1))
    return out


def find_photos(im, ocr=None):
    """Boxes around the photos on a scanned page (a grayscale PIL image), so they can be cropped out.
    Two kinds: continuous-tone photos (newspapers, prints) are darker than the paper but smooth, unlike type;
    grainy photocopied photos keep coarse light-and-dark structure that body text loses once blurred.
    Candidates that OCR finds full of words are text columns, and wide banners at the very top are
    mastheads, so both are dropped."""
    from scipy import ndimage as ndi
    g = np.asarray(im, dtype=np.float32)
    h, w = g.shape
    s = min(w, h)
    k = max(9, int(0.03 * s))
    mean = ndi.uniform_filter(g, k)
    fine = ndi.uniform_filter(np.abs(g - ndi.gaussian_filter(g, 1.5)), k)
    inked = mean < 235
    if not inked.any():
        return []
    paper = np.percentile(g[g > 60], 80) if (g > 60).any() else 255
    boxes = _regions((mean < paper - 25) & (fine < 0.55 * np.median(fine[inked])), w, h, max(5, int(0.02 * s)))
    blur = ndi.gaussian_filter(g, 0.006 * s)
    k2 = max(9, int(0.05 * s))
    m = ndi.uniform_filter(blur, k2)
    std = np.sqrt(np.maximum(ndi.uniform_filter(blur * blur, k2) - m * m, 0))
    boxes += [b for b in _regions(std > 22, w, h, k2 // 2) if (b[2] - b[0]) * (b[3] - b[1]) < 0.45 * w * h]
    keep = []
    for b in sorted(boxes, key=lambda b: -(b[2] - b[0]) * (b[3] - b[1])):
        if any(b[0] >= o[0] - 10 and b[1] >= o[1] - 10 and b[2] <= o[2] + 10 and b[3] <= o[3] + 10 for o in keep):
            continue  # inside a photo we already have
        bw, bh = b[2] - b[0], b[3] - b[1]
        if b[1] < 0.15 * h and bw > 2.5 * bh:
            continue  # a masthead or letterhead banner
        if ocr:
            try:
                d = ocr.image_to_data(im.crop(b), output_type=ocr.Output.DICT)
                words = sum(1 for t, c in zip(d["text"], d["conf"])
                            if float(c) > 70 and len(re.sub(r"[^A-Za-z]", "", t)) >= 3)
                if words / (bw * bh / 1e5) > 10:
                    continue  # mostly words: a column of text, not a photo
            except Exception:  # noqa: BLE001
                pass
        keep.append(b)
    return sorted(keep, key=lambda b: (b[1] // 50, b[0]))  # reading order: top to bottom, left to right


MAX_TABLE_COLUMNS = 5  # wider tables become pictures: a Paperwhite page is too narrow to read them as text


def find_ruled_tables(im):
    """Boxes around ruled tables (grids of long horizontal and vertical lines) on a scanned page.
    OCR scrambles tables, so these are kept as pictures."""
    from scipy import ndimage as ndi
    g = np.asarray(im, dtype=np.float32)
    h, w = g.shape
    ink = g < 160
    solid = ndi.binary_opening(ink, np.ones((9, 9)))  # dark areas (photos, edges), not thin rules
    horiz = ndi.binary_opening(ink, np.ones((1, max(20, int(0.08 * w))))) & ~solid
    vert = ndi.binary_opening(ink, np.ones((max(15, int(0.025 * h)), 1))) & ~solid
    grid = ndi.binary_dilation(horiz | vert, np.ones((5, 5)))
    lab, _ = ndi.label(grid)
    out = []
    for sl in ndi.find_objects(lab):
        y0, y1, x0, x1 = sl[0].start, sl[0].stop, sl[1].start, sl[1].stop
        if x1 - x0 < 0.15 * w or y1 - y0 < 0.03 * h:
            continue
        hl = ndi.label(horiz[y0:y1, x0:x1])[1]
        vl = ndi.label(ndi.binary_dilation(vert[y0:y1, x0:x1], np.ones((1, 3))))[1]
        if hl >= 3 and vl >= 3 and (g[y0:y1, x0:x1] > 200).mean() > 0.6:  # 2+ rows and columns, light inside
            pad = 6
            out.append((max(0, x0 - pad), max(0, y0 - pad), min(w, x1 + pad), min(h, y1 + pad)))
    return out


def _overlaps(a, b):
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def table_html(rows):
    rows = [[re.sub(r"\s+", " ", c or "").strip() for c in r] for r in rows if any((c or "").strip() for c in r)]
    if not rows:
        return ""
    head, *body = rows
    th = "".join(f"<th>{html.escape(c)}</th>" for c in head)
    tr = "".join("<tr>" + "".join(f"<td>{html.escape(c)}</td>" for c in r) + "</tr>" for r in body)
    return f"<table><thead><tr>{th}</tr></thead><tbody>{tr}</tbody></table>"


def _lines_html(lines):
    """pdfplumber text lines (with positions) to paragraphs: a bigger vertical gap starts a new one."""
    out, para, prev = [], [], None
    for ln in lines:
        height = ln["bottom"] - ln["top"]
        if prev is not None and ln["top"] - prev["bottom"] > 0.6 * height:
            out.append("\n".join(para))
            para = []
        para.append(ln["text"])
        prev = ln
    if para:
        out.append("\n".join(para))
    return _paragraphs("\n\n".join(out))


def text_pdf_page_html(plumb_page, render_page, add_image, name):
    """A text PDF page with tables: its text and tables in reading order. Tables of up to MAX_TABLE_COLUMNS
    columns become real tables; wider ones (or ones that don't extract cleanly) become pictures."""
    tables = sorted(plumb_page.find_tables(), key=lambda t: t.bbox[1])
    boxes = [t.bbox for t in tables]
    lines = [ln for ln in plumb_page.extract_text_lines()
             if not any(b[0] - 2 <= (ln["x0"] + ln["x1"]) / 2 <= b[2] + 2 and b[1] - 2 <= (ln["top"] + ln["bottom"]) / 2 <= b[3] + 2
                        for b in boxes)]
    out, k = [], 0
    for j, t in enumerate(tables):
        above = [ln for ln in lines[k:] if ln["bottom"] <= t.bbox[1] + 2]
        out.append(_lines_html(above))
        k += len(above)
        rows = t.extract()
        cols = max((len(r) for r in rows), default=0)
        if 2 <= cols <= MAX_TABLE_COLUMNS and len(rows) >= 2:
            out.append(table_html(rows))
        else:
            scale = 3.0
            im = render_page.render(scale=scale).to_pil().convert("L")
            x0, top, x1, bottom = t.bbox
            out.append(add_image(im.crop((int((x0 - 4) * scale), int((top - 4) * scale),
                                          int((x1 + 4) * scale), int((bottom + 4) * scale))), f"{name}_t{j}", "Table"))
    out.append(_lines_html(lines[k:]))
    return "".join(out)


def pdf_body(data, uid, want_images):
    """Turn a PDF into reading HTML: its text, plus the photos in it, without whole-page images (they're
    unreadable on a Kindle). Text PDFs become paragraphs and keep their embedded pictures. Scanned pages
    (little real text, or a full-page picture) are read with OCR, and any photos on them are cropped out.
    Without Tesseract there's no OCR, so scanned pages fall back to page images. Returns (html, [image items])."""
    import pypdfium2 as pdfium
    from pdfminer.high_level import extract_text
    try:
        import pytesseract
        pytesseract.get_tesseract_version()
    except Exception:  # noqa: BLE001
        pytesseract = None
    import pdfplumber
    doc = pdfium.PdfDocument(data)
    n = len(doc)
    parts, images = [], []
    try:
        plumb = pdfplumber.open(io.BytesIO(data))
    except Exception:  # noqa: BLE001
        plumb = None

    def add_image(im, name, alt):
        if len(images) >= MAX_PDF_PHOTOS:
            return ""
        item = image_item(im, f"{uid}_{name}")
        images.append(item)
        return f'<figure><img src="{item.file_name}" alt="{alt}"/></figure>'

    for i in range(min(n, MAX_PDF_PAGES)):
        page = doc[i]
        try:
            text = extract_text(io.BytesIO(data), page_numbers=[i]) or ""
        except Exception:  # noqa: BLE001
            text = ""
        pw, ph = page.get_size()
        pictures = []
        for obj in page.get_objects(filter=[pdfium.raw.FPDF_PAGEOBJ_IMAGE]):
            l, b, r, t = obj.get_bounds() if hasattr(obj, "get_bounds") else obj.get_pos()
            pictures.append((obj, (r - l) * (t - b) / (pw * ph)))
        scanned = any(frac > 0.5 for _, frac in pictures) or len(text.strip()) < 200
        figures = []
        if scanned:
            im = page.render(scale=2.0).to_pil().convert("L")
            if pytesseract:
                tables = find_ruled_tables(im) if want_images else []
                photos = [p for p in (find_photos(im, pytesseract) if want_images else [])
                          if not any(_overlaps(p, t) for t in tables)]
                for j, box in enumerate(tables):
                    figures.append(add_image(im.crop(box), f"p{i}_t{j}", "Table"))
                for j, box in enumerate(photos):
                    figures.append(add_image(im.crop(box), f"p{i}_{j}", "Photo"))
                try:
                    if f"{uid}_p{i}" in TRANSCRIPTS:  # Claude read this page: far better than Tesseract
                        text = TRANSCRIPTS[f"{uid}_p{i}"]
                        raise StopIteration
                    text = pytesseract.image_to_string(im)
                    if photos or tables:  # blank them so OCR doesn't read them as garbage text, unless that
                        clean = im.copy()  # confuses its column finding (it can on newspaper pages)
                        for box in photos + tables:
                            clean.paste(255, box)
                        alt = pytesseract.image_to_string(clean)
                        if len(alt.strip()) >= 0.3 * len(text.strip()):  # a collapse means it lost the columns
                            text = alt
                except StopIteration:
                    pass
                except Exception as e:  # noqa: BLE001
                    log(f"  ! OCR failed on page {i + 1}: {e}")
            elif f"{uid}_p{i}" in TRANSCRIPTS:
                text = TRANSCRIPTS[f"{uid}_p{i}"]
            elif want_images:
                figures.append(add_image(im, f"p{i}", f"Page {i + 1}"))
        elif want_images:
            for j, (obj, frac) in enumerate(pictures):
                if 0.02 < frac <= 0.5:  # a real picture, not a speck or the page background
                    try:
                        figures.append(add_image(obj.get_bitmap(render=True).to_pil(), f"p{i}_{j}", "Picture"))
                    except Exception:  # noqa: BLE001
                        pass
        page_html = None
        if not scanned and plumb is not None:
            try:
                pp = plumb.pages[i]
                if pp.find_tables():
                    page_html = text_pdf_page_html(pp, page, add_image if want_images else (lambda *a: ""), f"p{i}")
            except Exception as e:  # noqa: BLE001  fall back to plain text
                log(f"  ! table extraction failed on page {i + 1}: {e}")
        parts.append(page_html if page_html is not None else _paragraphs(text))
        parts.extend(f for f in figures if f)
    if plumb is not None:
        plumb.close()
    doc.close()
    if n > MAX_PDF_PAGES:
        parts.append(f"<p><i>The first {MAX_PDF_PAGES} of {n} pages are included.</i></p>")
    # a sentence that runs over a page break shouldn't split into two paragraphs
    out = re.sub(r"(?<=[a-z,;-])</p><p>(?=[a-z])", " ", "".join(parts))
    return out, images


PREFETCHED = []  # folder of archive.ph pages fetched on Jack's Mac (see --archive-links and --prefetched)


def prefetch_name(url):
    import hashlib
    return hashlib.sha1(url.encode()).hexdigest()[:16] + ".html"


def _sources(url):
    """Where to read a link from. archive.ph refuses cloud machines, so for its links try the copy fetched
    on Jack's Mac first, then the original page the link names (archive.ph/o/ links only give a stub)."""
    if not is_archive(url):
        return [url]
    saved = Path(PREFETCHED[0]) / prefetch_name(url) if PREFETCHED else None
    return ([saved] if saved and saved.exists() and saved.stat().st_size > 0 else []) + \
           ([archive_original(url)] if archive_original(url) else [])


def _fetch(src):
    if isinstance(src, Path):
        return src.read_bytes(), ""
    r = requests.get(src, headers={"User-Agent": UA}, timeout=40)
    r.raise_for_status()
    return r.content, r.headers.get("content-type", "")


def _strips(im, max_h=1400):
    """Split a tall page image into strips Claude can read at full resolution, cutting at blank rows."""
    g = np.asarray(im, dtype=np.float32)
    out, top = [], 0
    while im.height - top > max_h:
        lo, hi = top + int(max_h * 0.75), top + max_h
        rows = g[lo:hi].mean(axis=1)
        cut = lo + int(np.argmax(rows))  # the whitest row in the window: between lines of text
        out.append(im.crop((0, top, im.width, cut)))
        top = cut
    out.append(im.crop((0, top, im.width, im.height)))
    return out


def ocr_export(picks, folder):
    """Save the scanned PDF pages in this edition as images (plus Tesseract's draft) for Claude to
    transcribe. Writes <folder>/manifest.json: [{key, title, page, pages, images, draft}]."""
    import pypdfium2 as pdfium
    try:
        import pytesseract
    except Exception:  # noqa: BLE001
        pytesseract = None
    from pdfminer.high_level import extract_text
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    manifest, budget = [], MAX_TRANSCRIBE_PAGES
    for p in picks:
        if budget <= 0 or len(re.sub(r"<[^>]+>", "", p.get("content_html") or "")) >= 400:
            continue
        data = None
        for src in _sources(p.get("link") or ""):
            try:
                content, ctype = _fetch(src)
            except Exception:  # noqa: BLE001
                continue
            if "pdf" in ctype.lower() or content[:5] == b"%PDF-":
                data = content
                break
        if not data:
            continue
        doc = pdfium.PdfDocument(data)
        for i in range(min(len(doc), MAX_PDF_PAGES)):
            if budget <= 0:
                break
            page = doc[i]
            try:
                text = extract_text(io.BytesIO(data), page_numbers=[i]) or ""
            except Exception:  # noqa: BLE001
                text = ""
            pw, ph = page.get_size()
            big = any(((lambda b: (b[2] - b[0]) * (b[3] - b[1]))(o.get_bounds() if hasattr(o, "get_bounds") else o.get_pos()))
                      > 0.5 * pw * ph for o in page.get_objects(filter=[pdfium.raw.FPDF_PAGEOBJ_IMAGE]))
            if not (big or len(text.strip()) < 200):
                continue  # real text: nothing to transcribe
            im = page.render(scale=max(2.0, 1600 / pw)).to_pil().convert("L")  # about 1600 pixels wide
            key = f"{p['id']}_p{i}"
            files = []
            for k, strip in enumerate(_strips(im)):
                f = folder / f"{re.sub(r'[^A-Za-z0-9_-]', '-', key)}_{k}.png"
                strip.save(f)
                files.append(str(f))
            draft = ""
            if pytesseract:
                try:
                    draft = pytesseract.image_to_string(im)
                except Exception:  # noqa: BLE001
                    pass
            manifest.append({"key": key, "title": p.get("title"), "page": i + 1, "pages": len(doc),
                             "images": files, "draft": draft})
            budget -= 1
        doc.close()
    (folder / "manifest.json").write_text(json.dumps(manifest, indent=1, ensure_ascii=False))
    log(f"{len(manifest)} scanned PDF pages to transcribe in {folder}")


def full_text(pick, want_images, max_images):
    """Return (body_html, [image items]). Falls back to the summary when extraction fails."""
    url = pick.get("link") or ""
    body = pick.get("content_html")  # full text saved by curate.py, images included
    if len(re.sub(r"<[^>]+>", "", body or "")) < 400 and "<img" not in (body or ""):
        sources = _sources(url)
        body = None
        for src in sources:
            try:
                content, ctype = _fetch(src)
                if "pdf" in ctype.lower() or content[:5] == b"%PDF-":
                    pbody, images = pdf_body(content, pick["id"], want_images)
                    if len(re.sub(r"<[^>]+>", "", pbody)) >= 200 or images:
                        return normalize_xhtml(pbody), images
                    continue
                page = content.decode("utf-8", "replace")
                found = trafilatura.extract(page, url=url, output_format="html",
                                            include_images=want_images, include_links=False, include_tables=True,
                                            favor_recall=True)
                if len(re.sub(r"<[^>]+>", "", found or "")) < 400 and "<img" not in (found or ""):
                    continue
                body = found
                if pick.get("title_from_link"):  # a placeholder title: use the page's real headline
                    meta = trafilatura.extract_metadata(page)
                    if meta and meta.title and meta.title.strip().lower() not in ARCHIVE_HOSTS:
                        # drop a trailing site name, like "... | WIRED" (archive.ph may truncate it to "| WIR...")
                        pick["title"] = re.sub(r"\s+\|\s+[^|]{1,30}$", "", re.sub(r"\s+", " ", meta.title).strip())
                break
            except Exception as e:  # noqa: BLE001
                log(f"  ! {src}: {e}")

    text_len = len(re.sub(r"<[^>]+>", "", body or ""))
    if not body or (text_len < 400 and "<img" not in body):
        return (f"<p>{html.escape(pick.get('summary') or '')}</p>"
                f"<p><i>Full text wasn't available. Read it online: {html.escape(url)}</i></p>"), []

    body = re.sub(r"(?is)^.*?<body[^>]*>|</body>.*$", "", body)
    body = re.sub(r"(?is)<(/?)(main|doc|article)[^>]*>", "", body)
    # drop HTML comments (like WordPress <!--more-->), CDATA, and processing instructions: ebooklib's
    # nav builder crashes on comment nodes and then silently leaves nav.xhtml out of the EPUB, which
    # Send to Kindle rejects with E999
    body = re.sub(r"(?s)<!--.*?-->|<!\[CDATA\[.*?\]\]>|<\?.*?\?>", "", body)
    # plain reading markup only: drop widgets (with their contents), unwrap any other unknown tag
    body = re.sub(r"(?is)<(svg|button|script|style|form|noscript|select|textarea|nav|aside|template)\b.*?</\1\s*>", "", body)
    body = re.sub(r"(?is)<(source|input|link|meta)\b[^>]*>", "", body)
    allowed = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "blockquote", "em", "strong", "b", "i",
               "a", "img", "figure", "figcaption", "table", "thead", "tbody", "tr", "td", "th", "br", "hr", "pre",
               "code", "div", "span", "sup", "sub", "small", "cite", "q"}
    body = re.sub(r"</?([a-zA-Z][a-zA-Z0-9:-]*)\b[^>]*>",
                  lambda m: m.group(0) if m.group(1).lower() in allowed else "", body)
    # keep only safe attributes (pages sometimes carry framework attributes like x-bind:class that break EPUB)
    def clean_tag(m):
        name, attrs = m.group(1), m.group(2) or ""
        keep = re.findall(r'\s(href|src|alt|colspan|rowspan)\s*=\s*("[^"]*"|\'[^\']*\')', attrs, re.I)
        closing = "/" if attrs.rstrip().endswith("/") else ""
        return "<" + name + "".join(f" {a.lower()}={v}" for a, v in keep) + closing + ">"
    body = re.sub(r"<([a-zA-Z][a-zA-Z0-9]*)(\s[^<>]*)?>", clean_tag, body)
    body = re.sub(r'href="(https?://[^"?]+)\?[^"]*"', lambda m: f'href="{m.group(1)}"' if len(m.group(0)) > 200 else m.group(0), body)
    # keep links to regular web pages; unwrap links the Kindle browser can't load (video, social)
    def link(m):
        href = re.search(r'href="([^"]+)"', m.group(1))
        host = urlparse(html.unescape(href.group(1))).netloc.lower().removeprefix("www.") if href else ""
        blocked = not host or any(host == b or host.endswith("." + b) for b in STRIP_LINK_HOSTS)
        return m.group(2) if blocked else f'<a href="{href.group(1)}">{m.group(2)}</a>'
    body = re.sub(r"(?is)<a\b([^>]*)>(.*?)</a>", link, body)
    # no audio or video on the Kindle: drop players and embeds
    body = re.sub(r"(?is)<(video|audio|iframe|object|embed)\b.*?(</\1>|/>)", "", body)
    # code and table-like blocks: trafilatura emits <code><pre>; make them valid block divs
    body = re.sub(r"(?is)<code>\s*<pre[^>]*>", '<div class="code">', body)
    body = re.sub(r"(?is)</pre>\s*</code>", "</div>", body)
    body = re.sub(r"(?is)<pre[^>]*>", '<div class="code">', body).replace("</pre>", "</div>")
    images = []
    if want_images:
        def swap(m):
            if len(images) >= max_images:
                return ""
            src = urljoin(url, html.unescape(m.group(1)))
            item = fetch_image(src, f"{pick['id']}_{len(images)}")
            if not item:
                return ""
            images.append(item)
            return f'<img src="{item.file_name}" alt=""/>'
        body = re.sub(r'(?is)<img[^>]*?src="([^"]+)"[^>]*/?>', swap, body)
    else:
        body = re.sub(r"(?is)<img[^>]*>", "", body)
    return normalize_xhtml(body), images


APPLE_EPOCH = 978307200  # Reeder stores save dates as seconds since 2001-01-01


def later_items(kc, sent_ids):
    """New articles from Reeder's Later tag (a shared JSON feed), skipping video, audio, and social posts."""
    items = []
    # the feed link is private (anyone with it can read the list), so it normally comes from the
    # REEDER_LATER_FEED environment variable rather than this public repo
    sources = list(kc.get("later_feeds") or []) + [u for u in os.environ.get("REEDER_LATER_FEED", "").split() if u]
    for src in sources:
        try:
            if src.startswith("http"):
                r = requests.get(src, headers={"User-Agent": UA}, timeout=25)
                r.raise_for_status()
                data = r.json()
            else:
                data = json.loads(Path(src).read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001  the edition still goes out without them
            log(f"  ! Later feed {src}: {e}")
            continue
        tag = data.get("title") or "Later"
        for e in data.get("items", []):
            raw_url = e.get("url") or e.get("external_url") or ""
            url = raw_url
            original = archive_original(url) or url  # for archive.ph links, the page it archived
            host = urlparse(original).netloc.lower().removeprefix("www.")
            meta = e.get("_reeder") or {}
            media_types = {m.get("type") for m in meta.get("media") or []}
            if (not url or any(host == b or host.endswith("." + b) for b in STRIP_LINK_HOSTS)
                    or any(str(a.get("mime_type", "")).startswith(("audio", "video")) for a in e.get("attachments") or [])
                    or media_types & {"video", "audio"}):
                continue
            iid = "later-" + re.sub(r"[^a-z0-9]+", "-", (e.get("id") or raw_url).lower())[-60:]
            if iid in sent_ids:
                continue
            saved = datetime.fromtimestamp(meta["date"] + APPLE_EPOCH, timezone.utc) if meta.get("date") else None
            keep_all = tag.lower() in {t.lower() for t in kc.get("later_include_all", [])}
            if not keep_all and (not saved or saved < datetime.now(timezone.utc) - timedelta(days=kc.get("later_window_days", 7))):
                continue  # only articles saved within the last week, except tags listed in later_include_all
            text = e.get("content_text") or re.sub(r"<[^>]+>", " ", e.get("content_html") or "")
            title = e.get("title") or (text.strip().split(". ")[0][:90] if text.strip() else host)
            placeholder = title.strip().lower().removeprefix("www.") in ARCHIVE_HOSTS | {host, ""}
            if placeholder and title_from_url(original):
                title = title_from_url(original)  # Reeder titles archive links by host, like "archive.is"
            items.append({"id": iid, "kind": "article", "title": title, "link": url, "feed": host or "Later",
                          "title_from_link": placeholder,
                          "folder": "__later__", "summary": text[:500], "score": 8,
                          "reason": f"You saved this to {tag} in Reeder.",
                          "content_html": e.get("content_html") or "", "saved": saved, "keep_all": keep_all})
    seen_links, unique = set(), []
    items.sort(key=lambda i: not i["keep_all"])  # a copy from a later_include_all tag wins duplicates
    for i in items:  # the same article saved to both Later and Links appears once
        key = i["link"].split("#")[0].rstrip("/")
        if key not in seen_links:
            seen_links.add(key)
            unique.append(i)
    items = unique
    items.sort(key=lambda i: i["saved"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    keep = [i for i in items if i["keep_all"]]  # later_include_all tags are never capped
    rest = [i for i in items if not i["keep_all"]]
    return keep + rest[: max(0, kc.get("later_max", 40) - len(keep))]


def techmeme_top(limit=15):
    """The day's top stories from Techmeme's Top News column: headline, lede, source, link."""
    r = requests.get("https://www.techmeme.com/", headers={"User-Agent": UA}, timeout=25)
    r.raise_for_status()
    page = r.text
    start = page.find('<DIV ID="topcol1">')
    end = page.find('<DIV ID="topcol2"', start)
    col = page[start:end if end > 0 else None]
    stories = []
    for clus in col.split('<DIV CLASS="clus">')[1:]:
        m = re.search(r'<A CLASS="ourh" HREF="([^"]+)">(.*?)</A></STRONG>(.*?)</DIV>', clus, re.S)
        if not m:
            continue
        cite = re.search(r"<CITE>(.*?)</CITE>", clus, re.S)
        source = re.sub(r"<[^>]+>", "", cite.group(1)).strip().rstrip(":") if cite else ""
        lede = html.unescape(re.sub(r"<[^>]+>", "", m.group(3))).replace("\u2014", "").strip(" \u00a0-")
        more = len(re.findall(r"<A HREF=", clus.split('CLASS="drhed"')[-1])) if 'CLASS="drhed"' in clus else 0
        stories.append({"rank": len(stories) + 1, "headline": html.unescape(re.sub(r"<[^>]+>", "", m.group(2))),
                        "lede": lede[:400], "source": html.unescape(source), "link": m.group(1),
                        "coverage": more})
        if len(stories) >= limit:
            break
    return stories


def briefing_chapter(path, style):
    """Build the Techmeme briefing article from Claude's summaries (JSON written during the run)."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    items = data.get("items") or []
    if not items:
        return None
    parts = ["<h1>The Day in Tech</h1>",
             "<p class='meta'>Techmeme's top stories, summarized by Claude</p>"]
    for it in items:
        raw = it.get("link") or ""
        link = html.escape(raw.split("?")[0] if len(raw) > 200 else raw)
        src = html.escape(it.get("source") or "")
        parts.append(f"<h3>{html.escape(it.get('topic') or '')}</h3>"
                     f"<p>{html.escape(it.get('summary') or '')}"
                     + (f" <span class='meta'>({src})</span>" if src else "")
                     + (f" <a href=\"{link}\">Read more</a>" if link else "") + "</p>")
    ch = epub.EpubHtml(title="The Day in Tech", file_name="briefing.xhtml", lang="en")
    ch.content = "".join(parts)
    ch.add_item(style)
    return ch


def build(cfg, picks, out_path, briefing=None):
    kc = cfg["kindle"]
    tz = ZoneInfo(kc.get("timezone", "America/Los_Angeles"))
    today = datetime.now(tz)
    date_label = f"{today:%A, %B} {today.day}, {today.year}"
    title = f"{kc.get('title', 'Top Picks')}, {today:%a %b} {today.day}"

    folder_map = {f: s for s, folders in kc["sections"].items() for f in folders}
    later_name = kc.get("later_section", "Saved for Later")
    folder_map["__later__"] = later_name
    order = [later_name] + list(kc["sections"]) + [kc.get("other_section", "More")]
    for p in picks:
        p["section"] = folder_map.get(p.get("folder"), order[-1])
    picks.sort(key=lambda p: (order.index(p["section"]), -p.get("score", 0)))

    log(f"Fetching full text for {len(picks)} articles")
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda p: full_text(p, kc.get("images", True), kc.get("max_images", 4)), picks))

    book = epub.EpubBook()
    # every edition needs its own identifier: a Kindle treats two books with the same one as the same
    # document, and a second edition on the same day then gets stuck downloading
    book.set_identifier(f"richins-reader-{today:%Y%m%d-%H%M%S}")
    book.set_title(title)
    book.set_language("en")
    book.add_author("Top Picks")
    # cover headlines: real top stories first; always-include items (score 10 by rule) rank like a 7
    top = sorted(picks, key=lambda p: -(7 if (p.get("reason") or "").startswith("On your always-include")
                                       else p.get("score", 0)))
    start = datetime.fromisoformat(str(kc.get("start_date", today.date()))).date()
    issue = max(1, (today.date() - start).days + 1)
    volume = ["I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X"][min(9, max(0, (issue - 1) // 365))]
    pod = cfg.get("podcasts", {})
    feed_count = sum(1 for f in load_feeds(ROOT / cfg.get("opml", "feeds.opml"))
                     if f["title"] not in set(cfg.get("exclude") or [])
                     and (pod.get("enabled", True) or f["folder"] != pod.get("folder")))
    book.set_cover("cover.jpg", cover.make_cover(
        kc.get("title", "Top Picks"), kc.get("tagline", ""), date_label,
        f"Vol. {volume}, No. {issue}", kc.get("place", ""), top, feed_count,
        sasquatch=kc.get("sasquatch", False)))
    style = epub.EpubItem(uid="style", file_name="style.css", media_type="text/css", content=CSS)
    book.add_item(style)

    # Front page: every headline by section
    front_html = [f"<h1>{html.escape(kc.get('title', 'Top Picks'))}</h1><p class='meta'>{date_label}</p>"]
    chapters, toc, spine = [], [], []
    for sec in order:
        items = [(p, r) for p, r in zip(picks, results) if p["section"] == sec]
        if not items:
            continue
        front_html.append(f"<h2 class='section'>{html.escape(sec)}</h2><ul class='front'>")
        sec_chapters = []
        for p, (body, images) in items:
            n = len(chapters) + 1
            fname = f"a{n:02d}.xhtml"
            front_html.append(f"<li><a href='{fname}'>{html.escape(p['title'])}</a> "
                              f"<span class='meta'>({html.escape(p['feed'])})</span></li>")
            ch = epub.EpubHtml(title=p["title"], file_name=fname, lang="en")
            # the feed name links to the original page, so highlights can be traced back to it
            # (kindle_notes.py on Jack's Mac reads this link when it files Kindle highlights in Apple Notes)
            url = archive_original(p.get("link") or "") or p.get("link") or ""
            feed = html.escape(p["feed"])
            if url.startswith(("http://", "https://")):
                feed = f"<a class='source' href=\"{html.escape(url, quote=True)}\">{feed}</a>"
            ch.content = (f"<h1>{html.escape(p['title'])}</h1>"
                          f"<p class='meta'>{feed} | {html.escape(sec)}</p>{body}")
            ch.add_item(style)
            for im in images:
                book.add_item(im)
            book.add_item(ch)
            chapters.append(ch)
            sec_chapters.append(ch)
        front_html.append("</ul>")
        toc.append((epub.Section(sec, href=sec_chapters[0].file_name), sec_chapters))

    if cover.PHOTO.exists():
        front_html.append("<p class='meta'>Cover art of Mount Rainier adapted from \"Aerial Seattle and Mt Rainier\" by Liesl Matthies, "
                          "CC BY-SA 3.0 (commons.wikimedia.org): outline traced, tones simplified.</p>")
    brief = briefing_chapter(briefing, style) if briefing else None
    if brief:
        links = [i.get("link") for i in json.loads(Path(briefing).read_text()).get("items", []) if i.get("link")]
        (ROOT / "state" / "briefing_pending.json").write_text(json.dumps(links))
    if brief:
        book.add_item(brief)
        front_html.insert(1, "<h2 class='section'>The Day in Tech</h2><ul class='front'><li>"
                             "<a href='briefing.xhtml'>Techmeme's top stories in a few sentences each</a></li></ul>")
    front = epub.EpubHtml(title="Front Page", file_name="front.xhtml", lang="en")
    front.content = "".join(front_html)
    front.add_item(style)
    book.add_item(front)
    book.toc = [epub.Link("front.xhtml", "Front Page", "front")] + (
        [epub.Link("briefing.xhtml", "The Day in Tech", "briefing")] if brief else []) + toc
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    cover_page = book.get_item_with_id("cover")
    if cover_page is not None:
        cover_page.is_linear = True  # keep the cover page in the reading order
    book.spine = ["cover", front] + ([brief] if brief else []) + chapters
    # raise_exceptions: by default ebooklib swallows write errors and leaves a broken, partial EPUB
    epub.write_epub(str(out_path), book, {"raise_exceptions": True})
    import zipfile
    with zipfile.ZipFile(out_path) as z:
        names = set(z.namelist())
    missing = [f"EPUB/{i.file_name}" for i in book.get_items() if f"EPUB/{i.file_name}" not in names]
    if missing:
        raise RuntimeError(f"EPUB is missing files listed in its manifest: {missing}")
    return title


def send(path, title):
    to, user, pw = os.environ.get("KINDLE_EMAIL"), os.environ.get("SMTP_USER"), os.environ.get("SMTP_PASSWORD")
    if not (to and user and pw):
        log("Kindle email secrets not set; built the file but did not send it.")
        return False
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = title, user, to
    msg.set_content("Your Top Picks Kindle edition is attached.")
    safe = re.sub(r"[^A-Za-z0-9]+", "-", title).strip("-") + ".epub"
    msg.add_attachment(path.read_bytes(), maintype="application", subtype="epub+zip", filename=safe)
    with smtplib.SMTP_SSL(os.environ.get("SMTP_HOST", "smtp.gmail.com"), 465) as s:
        s.login(user, pw)
        s.send_message(msg)
    log(f"Sent {safe} to {to}")
    return True


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-send", action="store_true", help="build the EPUB only")
    ap.add_argument("--out", default="kindle-edition.epub")
    ap.add_argument("--techmeme-export", metavar="FILE",
                    help="save Techmeme's top stories as JSON for Claude to summarize, then exit")
    ap.add_argument("--briefing", metavar="FILE",
                    help="JSON of Claude's Techmeme summaries to include as 'The Day in Tech'")
    ap.add_argument("--mark-sent", action="store_true",
                    help="record that the edition was sent (when Mail on the Mac sent it) and exit")
    ap.add_argument("--archive-links", metavar="FILE",
                    help="list new saved archive.ph pages (which refuse cloud machines) as JSON [{url, file}] "
                         "so they can be fetched on the Mac, then exit")
    ap.add_argument("--prefetched", metavar="DIR",
                    help="folder of archive.ph pages fetched on the Mac, named as --archive-links says")
    ap.add_argument("--ocr-export", metavar="DIR",
                    help="save this edition's scanned PDF pages as images for Claude to transcribe, then exit")
    ap.add_argument("--transcripts", metavar="FILE",
                    help='JSON {"<key>": "text"} of Claude\'s transcriptions of the pages from --ocr-export')
    args = ap.parse_args()
    if args.transcripts:
        TRANSCRIPTS.update(json.loads(Path(args.transcripts).read_text(encoding="utf-8")))
    if args.prefetched:
        PREFETCHED[:] = [args.prefetched]

    cfg = yaml.safe_load((ROOT / "config.yaml").read_text())
    kc = cfg.get("kindle") or {}
    last_path = ROOT / "state" / "kindle_last.json"
    if args.techmeme_export:
        stories = techmeme_top(kc.get("techmeme_stories", 15))
        done_path = ROOT / "state" / "briefed.json"
        done = set(json.loads(done_path.read_text())) if done_path.exists() else set()
        for s in stories:
            s["already_briefed"] = s["link"] in done
        Path(args.techmeme_export).write_text(json.dumps(stories, indent=1, ensure_ascii=False))
        log(f"Saved {len(stories)} Techmeme top stories to {args.techmeme_export}")
        return
    if args.mark_sent:
        last_path.write_text(json.dumps({"sent": datetime.now(timezone.utc).isoformat()}))
        bp, bd = ROOT / "state" / "briefing_pending.json", ROOT / "state" / "briefed.json"
        if bp.exists():
            done = json.loads(bd.read_text()) if bd.exists() else []
            done = (done + [l for l in json.loads(bp.read_text()) if l not in done])[-300:]
            bd.write_text(json.dumps(done))
            bp.unlink()
        pending, sent = ROOT / "state" / "later_pending.json", ROOT / "state" / "later_sent.json"
        if pending.exists():
            done = set(json.loads(sent.read_text())) if sent.exists() else set()
            done |= set(json.loads(pending.read_text()))
            sent.write_text(json.dumps(sorted(done)))
            pending.unlink()
        log("Recorded the Kindle edition as sent.")
        return
    STRIP_LINK_HOSTS[:] = kc.get("strip_link_hosts") or []
    if args.archive_links:
        sent_path = ROOT / "state" / "later_sent.json"
        sent_ids = set(json.loads(sent_path.read_text())) if sent_path.exists() else set()
        links = [{"url": i["link"], "file": prefetch_name(i["link"])}
                 for i in later_items(kc, sent_ids) if is_archive(i["link"])]
        Path(args.archive_links).write_text(json.dumps(links, indent=1))
        log(f"{len(links)} saved archive.ph pages to fetch on the Mac")
        return
    if not kc.get("enabled"):
        log("Kindle edition is turned off in config.yaml.")
        return
    picks = json.loads((ROOT / "state" / "picks.json").read_text(encoding="utf-8"))
    # skip everything from YouTube feeds (videos, Shorts, community posts), whatever the item links to
    # (a few YouTube channels share a name with a site's article feed, like MacStories or Rivian: those
    # are matched by their youtube.com links instead, so the site's articles stay in)
    all_feeds = load_feeds(ROOT / cfg.get("opml", "feeds.opml"))
    youtube_feeds = ({f["title"] for f in all_feeds if is_youtube(f["url"])}
                     - {f["title"] for f in all_feeds if not is_youtube(f["url"])})
    # everything picked since the last edition that was sent (first edition: the last day)
    try:
        since = datetime.fromisoformat(json.loads(last_path.read_text())["sent"])
    except (FileNotFoundError, KeyError, ValueError):
        since = datetime.now(timezone.utc) - timedelta(hours=kc.get("window_hours", 24))
    picks = [p for p in picks if p.get("kind") == "article"
             and datetime.fromisoformat(p["picked"]) >= since
             and not p.get("enclosure")  # no podcast episodes or other audio/video files
             and not urlparse(p.get("link") or "").netloc.removeprefix("www.").startswith(VIDEO_HOSTS)
             and p.get("feed") not in youtube_feeds and not is_youtube(p.get("link"))]
    skip = re.compile("|".join(cfg.get("skip_title_patterns") or ["$^"]), re.I)
    picks = [p for p in picks if not skip.search(p.get("title") or "")]
    picks = sorted(picks, key=lambda p: -p.get("score", 0))[: kc.get("max_articles", 25)]
    sent_path = ROOT / "state" / "later_sent.json"
    sent_ids = set(json.loads(sent_path.read_text())) if sent_path.exists() else set()
    later = later_items(kc, sent_ids)
    known = {p.get("link") for p in picks}
    later = [i for i in later if i["link"] not in known]
    (ROOT / "state" / "later_pending.json").write_text(json.dumps([i["id"] for i in later]))
    if later:
        log(f"Adding {len(later)} articles from your Later list")
    picks = later + picks
    if args.ocr_export:
        ocr_export(picks, args.ocr_export)
        return
    if len(picks) < kc.get("min_articles", 3):
        log(f"Only {len(picks)} articles today; skipping the Kindle edition.")
        return

    out = ROOT / args.out
    title = build(cfg, picks, out, briefing=args.briefing)
    log(f"Built {out.name} ({out.stat().st_size // 1024} KB, {len(picks)} articles)")
    print(json.dumps({"file": str(out), "title": title, "articles": len(picks)}))
    if not args.no_send and send(out, title):
        last_path.write_text(json.dumps({"sent": datetime.now(timezone.utc).isoformat(), "title": title}))


if __name__ == "__main__":
    main()
