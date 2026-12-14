"""PDF text extraction and cleanup (headers, hyphenation, paragraphs).

Quick check: .venv/bin/python -m app.text.pdf file.pdf [n_chunks]
"""
import re
import sys
import time
import unicodedata
from collections import Counter

import pymupdf as fitz

from .chunking import chunk_paragraph

LIGATURES = {"ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl",
             "­": "", "​": ""}
PAGE_NUMBER = re.compile(r"^\s*(\d{1,4}|[ivxlcdm]{1,6})\s*$", re.IGNORECASE)
MIN_IMAGE_SIDE = 32  # points; smaller ones are bullets, rules and icons
FULL_PAGE = 0.85  # fraction of the page area from which an image counts as background
IMAGE_DPI = 150


class Block(str):
    """Cleaned text block that remembers its vertical position on the page."""

    def __new__(cls, text: str, top: float = 0.0):
        block = super().__new__(cls, text)
        block.top = top
        return block


def _clean_block(text: str) -> str:
    for k, v in LIGATURES.items():
        text = text.replace(k, v)
    text = unicodedata.normalize("NFC", text)
    text = re.sub(r"(\w)-\n(\w)", r"\1\2", text)  # word hyphenated at the end of a line
    text = re.sub(r"\s*\n\s*", " ", text)
    return re.sub(r"[ \t ]+", " ", text).strip()


def _signature(text: str) -> str:
    """Normalized form used to detect repeated headers/footers (ignores numbers)."""
    return re.sub(r"\d+", "#", text.lower())[:80]


def extract_blocks(path: str, progress=None) -> list[list[Block]]:
    """Returns, per page, the list of cleaned text blocks."""
    pages = []
    with fitz.open(path) as doc:
        n = doc.page_count
        for i, page in enumerate(doc):
            blocks = page.get_text("blocks", sort=True)
            pages.append([Block(_clean_block(b[4]), b[1]) for b in blocks if b[6] == 0])
            if progress and (i % 10 == 0 or i == n - 1):
                progress(i + 1, n)
    return pages


def remove_headers(pages: list[list[str]]) -> list[list[str]]:
    n = len(pages)
    counts = Counter()
    for blocks in pages:
        # only the page edges tend to be headers/footers
        edge = {_signature(b) for b in blocks[:2] + blocks[-2:] if len(b) < 100}
        counts.update(edge)
    threshold = max(3, int(n * 0.3))
    repeated = {s for s, c in counts.items() if c >= threshold}
    out = []
    for blocks in pages:
        kept = []
        for idx, b in enumerate(blocks):
            at_edge = idx < 2 or idx >= len(blocks) - 2
            if not b or PAGE_NUMBER.match(b):
                continue
            if at_edge and len(b) < 100 and _signature(b) in repeated:
                continue
            kept.append(b)
        out.append(kept)
    return out


def merge_paragraphs(blocks: list[str]) -> list[str]:
    """Joins blocks that continue the same sentence (previous block has no final punctuation)."""
    paras = []
    for b in blocks:
        if paras and not re.search(r"[.!?…:\"”»)]$", paras[-1]) and b[:1].islower():
            prev = paras[-1]
            joined = prev[:-1] + b if prev.endswith("-") else prev + " " + b
            paras[-1] = Block(joined, getattr(prev, "top", 0.0))
        else:
            paras.append(b)
    return paras


def extract_images(path: str) -> list[list[dict]]:
    """Returns, per page, the images worth showing: {"box": [x0, y0, x1, y1], "width": fraction of the page}.

    The box is in the coordinates of the unrotated page, the same ones used by the text blocks.
    """
    pages, repeats = [], Counter()
    with fitz.open(path) as doc:
        for page in doc:
            bounds = page.rect * page.derotation_matrix
            has_text = bool(page.get_text().strip())
            found = {}
            for info in page.get_image_info(hashes=True):
                box = fitz.Rect(info["bbox"]) & bounds
                if box.is_empty or min(box.width, box.height) < MIN_IMAGE_SIDE:
                    continue
                if has_text and box.get_area() >= FULL_PAGE * bounds.get_area():
                    continue  # background art, or a scanned page that already has an OCR layer
                shown = box * page.rotation_matrix
                found[tuple(round(v, 1) for v in box)] = {
                    "box": [round(v, 2) for v in box],
                    "width": round(shown.width / page.rect.width, 3),
                    "digest": info["digest"],
                }
            images = sorted(found.values(), key=lambda im: (im["box"][1], im["box"][0]))
            repeats.update({im["digest"] for im in images})
            pages.append(images)
    threshold = max(3, int(len(pages) * 0.3))  # logos and ornaments repeated across pages
    return [[{"box": im["box"], "width": im["width"]} for im in images if repeats[im["digest"]] < threshold]
            for images in pages]


def render_image(path: str, page: int, box: list[float]) -> bytes:
    """PNG of one region of a page, as a PDF viewer would display it."""
    with fitz.open(path) as doc:
        target = doc[page]
        return target.get_pixmap(clip=fitz.Rect(box) * target.rotation_matrix, dpi=IMAGE_DPI).tobytes("png")


def _place_images(images: list[dict], paras: list[str]) -> list[dict]:
    """Anchors each image before the first paragraph that starts below its top edge."""
    starts, offset = [], 0
    for para in paras:
        starts.append((getattr(para, "top", 0.0), offset))
        offset += len(para) + 2
    end = max(0, offset - 2)
    placed = [{**im, "at": next((at for top, at in starts if top >= im["box"][1]), end)} for im in images]
    return sorted(placed, key=lambda im: im["at"])


def build_document(path: str, progress=None) -> dict:
    """Extracts and splits the PDF.

    Returns {"pages": [{"text", "first", "last", "images"}], "chunks": [...]}.
    """
    pages = remove_headers(extract_blocks(path, progress))
    images = extract_images(path)
    out_pages, chunks = [], []
    for pno, blocks in enumerate(pages):
        paras = merge_paragraphs(blocks)
        page_text = "\n\n".join(paras)
        first = len(chunks)
        offset = 0
        for para in paras:
            for s, e in chunk_paragraph(para):
                # keep offsets free of surrounding whitespace
                while s < e and para[s].isspace():
                    s += 1
                while e > s and para[e - 1].isspace():
                    e -= 1
                piece = para[s:e]
                if not re.search(r"\w{2,}", piece):
                    continue
                chunks.append({"page": pno, "start": offset + s, "end": offset + e, "text": piece})
            offset += len(para) + 2
        out_pages.append({"text": page_text, "first": first, "last": len(chunks) - 1,
                          "images": _place_images(images[pno], paras)})
    return {"pages": out_pages, "chunks": chunks}


if __name__ == "__main__":
    t0 = time.time()
    doc = build_document(sys.argv[1], lambda i, n: print(f"\r{i}/{n}", end="", file=sys.stderr))
    print(f"\npages={len(doc['pages'])} chunks={len(doc['chunks'])} time={time.time() - t0:.1f}s")
    lens = [len(c["text"]) for c in doc["chunks"]]
    if lens:
        print(f"chars: min={min(lens)} mean={sum(lens) / len(lens):.0f} max={max(lens)}")
    for c in doc["chunks"][: int(sys.argv[2]) if len(sys.argv) > 2 else 8]:
        print(f"[p{c['page'] + 1}] {c['text']!r}")
