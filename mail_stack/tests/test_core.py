import email
import email.policy
import io
import sys
from email.message import EmailMessage
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from attachments import parse_pages, render
from drive import Drive
from mail_imap import (
    body_text,
    build_draft,
    build_search_criteria,
    imap_date,
    list_attachments,
    parse_list_line,
    quote_mailbox,
    split_addresses,
    valid_address,
)

# ----------------------------------------------------------------- IMAP helpers


def test_parse_list_line_cpanel_style():
    flags, name = parse_list_line(b'(\\HasNoChildren \\Drafts) "." "INBOX.Drafts"')
    assert "\\Drafts" in flags and name == "INBOX.Drafts"
    flags, name = parse_list_line(b'(\\HasNoChildren) "." INBOX')
    assert name == "INBOX"
    assert parse_list_line(b"garbage") is None


def test_search_criteria_and_dates():
    assert imap_date("2026-11-03") == "03-Nov-2026"
    c = build_search_criteria(sender="theatre@mediclinic.co.za", subject='list "x"', since="2026-11-20")
    assert c == ["FROM", '"theatre@mediclinic.co.za"', "SUBJECT", '"list \\"x\\""', "SINCE", "20-Nov-2026"]
    assert build_search_criteria() == ["ALL"]
    assert quote_mailbox("INBOX.Sent Items") == '"INBOX.Sent Items"'


def test_addresses():
    assert split_addresses("A <a@x.co.za>, b@y.com") == ["A <a@x.co.za>", "b@y.com"]
    assert valid_address("A <a@x.co.za>") and not valid_address("nope")


# ----------------------------------------------------------------- messages


def _pdf_bytes(pages=3) -> bytes:
    imgs = []
    for i in range(pages):
        im = Image.new("RGB", (612, 792), "white")
        ImageDraw.Draw(im).text((50, 50), f"Theatre list page {i + 1}", fill="black")
        imgs.append(im)
    buf = io.BytesIO()
    imgs[0].save(buf, "PDF", save_all=True, append_images=imgs[1:])
    return buf.getvalue()


def _png_bytes(size=(40, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, "red").save(buf, "PNG")
    return buf.getvalue()


def _booking_email() -> email.message.Message:
    m = EmailMessage()
    m["From"] = "Theatre <theatre@hospital.co.za>"
    m["To"] = "pascaleb@surgicaldevices.co.za"
    m["Subject"] = "=?utf-8?q?Theatre_list_=E2=80=93_23_Nov?="
    m["Message-ID"] = "<orig-1@hospital.co.za>"
    m.set_content("Please see attached.")
    m.add_alternative("<p>Please <b>see</b> attached.</p>", subtype="html")
    m.add_attachment(_pdf_bytes(), maintype="application", subtype="pdf", filename="Theatre list.pdf")
    m.add_attachment(_png_bytes(), maintype="image", subtype="png", filename="image001.png")
    return email.message_from_bytes(m.as_bytes(), policy=email.policy.compat32)


def test_attachments_and_body():
    msg = _booking_email()
    atts = list_attachments(msg)
    assert [a.filename for a in atts] == ["Theatre list.pdf", "image001.png"]
    assert atts[1].likely_signature_image and not atts[0].likely_signature_image
    assert body_text(msg) == "Please see attached."


def test_render_pdf_pages_and_text():
    r = render("x.pdf", "application/pdf", _pdf_bytes(5), "2-3", 8)
    assert len(r.images) == 2 and r.images[0][:2] == b"\xff\xd8"  # JPEG
    assert "page 2" in r.note or "2, 3" in r.note
    assert parse_pages(None, 20, 8) == list(range(8))
    assert parse_pages("1,3-4,99", 5, 8) == [0, 2, 3]


def test_render_docx_and_image():
    import docx

    d = docx.Document()
    d.add_paragraph("Hospital: NETCARE AKASIA")
    t = d.add_table(rows=1, cols=2)
    t.rows[0].cells[0].text, t.rows[0].cells[1].text = "Procedure", "LAP TATME"
    buf = io.BytesIO()
    d.save(buf)
    r = render("b.docx", "", buf.getvalue(), None, 8)
    assert "NETCARE AKASIA" in r.text and "Procedure | LAP TATME" in r.text
    assert len(render("a.png", "image/png", _png_bytes((3000, 1000)), None, 8).images) == 1


def test_build_draft_reply_with_attachment():
    original = _booking_email()
    msg = build_draft(
        from_addr="pascaleb@surgicaldevices.co.za",
        from_name="Pascale",
        to=["theatre@hospital.co.za"],
        cc=["boss@surgicaldevices.co.za"],
        subject="Theatre list – 23 Nov",
        body="Hi, stock count attached.",
        attachments=[("Stock count.pdf", "application/pdf", _pdf_bytes(1))],
        reply_to=original,
    )
    assert msg["Subject"] == "Re: Theatre list – 23 Nov"
    assert msg["In-Reply-To"] == "<orig-1@hospital.co.za>"
    assert msg["From"] == "Pascale <pascaleb@surgicaldevices.co.za>"
    parsed = email.message_from_bytes(msg.as_bytes(), policy=email.policy.default)
    names = [p.get_filename() for p in parsed.iter_attachments()]
    assert names == ["Stock count.pdf"]


# ----------------------------------------------------------------- Drive scope


class _Req:
    def __init__(self, value):
        self.value = value

    def execute(self):
        if isinstance(self.value, Exception):
            raise self.value
        return self.value


class _Files:
    def __init__(self, metas, blobs):
        self.metas, self.blobs = metas, blobs

    def get(self, fileId, fields=None, supportsAllDrives=None):
        return _Req(self.metas.get(fileId, KeyError(fileId)))

    def get_media(self, fileId, supportsAllDrives=None):
        return _Req(self.blobs[fileId])

    def export(self, fileId, mimeType):
        return _Req(b"%PDF-exported")


class _Svc:
    def __init__(self, metas, blobs):
        self._f = _Files(metas, blobs)

    def files(self):
        return self._f


def test_drive_only_allows_files_in_work_folder():
    metas = {
        "sub": {"id": "sub", "name": "Counts", "mimeType": "application/vnd.google-apps.folder", "parents": ["ROOT"]},
        "inside": {"id": "inside", "name": "count.pdf", "mimeType": "application/pdf", "parents": ["sub"]},
        "gdoc": {"id": "gdoc", "name": "Letter", "mimeType": "application/vnd.google-apps.document", "parents": ["ROOT"]},
        "outside": {"id": "outside", "name": "tax.pdf", "mimeType": "application/pdf", "parents": ["OTHER"]},
        "OTHER": {"id": "OTHER", "name": "Personal", "mimeType": "application/vnd.google-apps.folder", "parents": []},
    }
    d = Drive(_Svc(metas, {"inside": b"%PDF-1"}), "ROOT")
    assert d.download("inside").data == b"%PDF-1"
    g = d.download("gdoc")
    assert g.name == "Letter.pdf" and g.mime_type == "application/pdf"
    with pytest.raises(PermissionError):
        d.download("outside")
