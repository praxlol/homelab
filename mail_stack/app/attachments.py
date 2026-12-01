"""Turn attachments into something Claude can read: page images and/or text."""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field

from PIL import Image as PILImage

MAX_IMAGE_WIDTH = 1400
JPEG_QUALITY = 80
MAX_TEXT = 40_000


@dataclass
class Rendered:
    text: str = ""
    images: list[bytes] = field(default_factory=list)  # JPEG bytes
    note: str = ""


def parse_pages(spec: str | None, page_count: int, max_pages: int) -> list[int]:
    """'1-3,5' -> [0,1,2,4] (0-based), clipped to the document and max_pages."""
    if not spec:
        return list(range(min(page_count, max_pages)))
    wanted: list[int] = []
    for chunk in spec.replace(" ", "").split(","):
        if not chunk:
            continue
        if "-" in chunk:
            a, b = chunk.split("-", 1)
            start, end = int(a or 1), int(b or page_count)
        else:
            start = end = int(chunk)
        for p in range(max(start, 1), min(end, page_count) + 1):
            if p - 1 not in wanted:
                wanted.append(p - 1)
    return wanted[:max_pages]


def _to_jpeg(img: PILImage.Image) -> bytes:
    if img.mode not in ("RGB", "L"):
        bg = PILImage.new("RGB", img.size, "white")
        bg.paste(img, mask=img.split()[-1] if img.mode in ("RGBA", "LA") else None)
        img = bg
    if img.width > MAX_IMAGE_WIDTH:
        img = img.resize(
            (MAX_IMAGE_WIDTH, round(img.height * MAX_IMAGE_WIDTH / img.width)),
            PILImage.LANCZOS,
        )
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=JPEG_QUALITY, optimize=True)
    return buf.getvalue()


def render_pdf(data: bytes, pages: str | None, max_pages: int) -> Rendered:
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(data)
    try:
        total = len(doc)
        chosen = parse_pages(pages, total, max_pages)
        out = Rendered()
        texts = []
        for i in chosen:
            page = doc[i]
            width_pt = page.get_width() or 612
            scale = min(2.0, MAX_IMAGE_WIDTH / width_pt)
            out.images.append(_to_jpeg(page.render(scale=scale).to_pil()))
            tp = page.get_textpage()
            texts.append(f"--- page {i + 1} ---\n{tp.get_text_range().strip()}")
            tp.close()
            page.close()
        out.text = "\n\n".join(texts)[:MAX_TEXT]
        shown = ", ".join(str(i + 1) for i in chosen)
        out.note = f"PDF with {total} page(s); showing page(s) {shown}."
        if len(chosen) < total:
            out.note += " Ask for more with the pages argument, e.g. pages='9-16'."
        return out
    finally:
        doc.close()


def render_image(data: bytes) -> Rendered:
    img = PILImage.open(io.BytesIO(data))
    img.load()
    return Rendered(images=[_to_jpeg(img)], note=f"Image {img.width}x{img.height}.")


def render_docx(data: bytes) -> Rendered:
    import docx

    d = docx.Document(io.BytesIO(data))
    lines = [p.text for p in d.paragraphs if p.text.strip()]
    for t_index, table in enumerate(d.tables, 1):
        lines.append(f"--- table {t_index} ---")
        for row in table.rows:
            cells = []
            for cell in row.cells:
                value = " ".join(cell.text.split())
                if not cells or cells[-1] != value:  # merged cells repeat
                    cells.append(value)
            if any(cells):
                lines.append(" | ".join(cells))
    return Rendered(text="\n".join(lines)[:MAX_TEXT], note="Word document (text only).")


def render_xlsx(data: bytes) -> Rendered:
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    parts = []
    for ws in wb.worksheets:
        buf = io.StringIO()
        writer = csv.writer(buf)
        for row in ws.iter_rows(values_only=True):
            if any(v is not None for v in row):
                writer.writerow(["" if v is None else v for v in row])
        parts.append(f"--- sheet: {ws.title} ---\n{buf.getvalue()}")
    return Rendered(text="\n".join(parts)[:MAX_TEXT], note="Spreadsheet (as CSV).")


def render(filename: str, content_type: str, data: bytes, pages: str | None, max_pages: int) -> Rendered:
    name = filename.lower()
    ctype = (content_type or "").lower()
    if ctype == "application/pdf" or name.endswith(".pdf"):
        return render_pdf(data, pages, max_pages)
    if ctype.startswith("image/") or name.endswith((".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff", ".webp")):
        return render_image(data)
    if name.endswith(".docx") or "wordprocessingml" in ctype:
        return render_docx(data)
    if name.endswith((".xlsx", ".xlsm")) or "spreadsheetml" in ctype:
        return render_xlsx(data)
    if ctype.startswith("text/") or name.endswith((".txt", ".csv")):
        return Rendered(text=data.decode("utf-8", "replace")[:MAX_TEXT], note="Text file.")
    return Rendered(note=f"Can't display {content_type or 'this file type'} ({filename}).")
