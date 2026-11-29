"""IMAP access to the cPanel mailbox.

Reading never changes the mailbox: folders are opened read-only (EXAMINE) and
messages are fetched with BODY.PEEK, so nothing is marked as read.
The only write is APPEND of a new draft into the Drafts folder.
"""

from __future__ import annotations

import datetime as dt
import email
import email.policy
import html
import imaplib
import re
import ssl
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from email.header import decode_header, make_header
from email.message import EmailMessage, Message
from email.utils import formatdate, getaddresses, make_msgid, parseaddr

_LIST_RE = re.compile(r'\((?P<flags>[^)]*)\) (?P<delim>"[^"]*"|NIL) (?P<name>.+)$')
_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
_SIGNATURE_IMAGE_BYTES = 30_000  # small inline images are usually logos


# --------------------------------------------------------------------------- helpers


def decode_str(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def quote_mailbox(name: str) -> str:
    """Quote a mailbox name for IMAP commands."""
    if name.startswith('"') and name.endswith('"'):
        return name
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def parse_list_line(line: bytes | str) -> tuple[list[str], str] | None:
    """Parse one LIST response line into (flags, mailbox name)."""
    text = line.decode("utf-8", "replace") if isinstance(line, bytes) else line
    m = _LIST_RE.match(text.strip())
    if not m:
        return None
    flags = m.group("flags").split()
    name = m.group("name").strip()
    if name.startswith('"') and name.endswith('"'):
        name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return flags, name


def imap_date(iso: str) -> str:
    """'2026-11-23' -> '23-Nov-2026' (IMAP SEARCH date format)."""
    d = dt.date.fromisoformat(iso)
    return f"{d.day:02d}-{_MONTHS[d.month - 1]}-{d.year}"


def _q(term: str) -> str:
    term = term.replace("\r", " ").replace("\n", " ")
    return '"' + term.replace("\\", "\\\\").replace('"', '\\"') + '"'


def build_search_criteria(
    sender: str | None = None,
    to: str | None = None,
    subject: str | None = None,
    text: str | None = None,
    since: str | None = None,
    before: str | None = None,
    unseen_only: bool = False,
    has_attachment_hint: bool = False,
) -> list[str]:
    """Build IMAP SEARCH criteria (ASCII terms; non-ASCII characters are dropped)."""

    def ascii_only(s: str) -> str:
        return s.encode("ascii", "ignore").decode()

    crit: list[str] = []
    if sender:
        crit += ["FROM", _q(ascii_only(sender))]
    if to:
        crit += ["TO", _q(ascii_only(to))]
    if subject:
        crit += ["SUBJECT", _q(ascii_only(subject))]
    if text:
        crit += ["TEXT", _q(ascii_only(text))]
    if since:
        crit += ["SINCE", imap_date(since)]
    if before:
        crit += ["BEFORE", imap_date(before)]
    if unseen_only:
        crit.append("UNSEEN")
    if has_attachment_hint:
        # Most mail with attachments is multipart/mixed
        crit += ["HEADER", "Content-Type", _q("multipart/mixed")]
    return crit or ["ALL"]


def html_to_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style).*?</\1>", " ", raw)
    raw = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", raw)
    raw = re.sub(r"<[^>]+>", " ", raw)
    raw = html.unescape(raw)
    raw = re.sub(r"[ \t\r\f\v]+", " ", raw)
    return re.sub(r"\n\s*\n+", "\n\n", raw).strip()


@dataclass
class Attachment:
    index: int
    filename: str
    content_type: str
    size: int
    likely_signature_image: bool
    part: Message = field(repr=False)

    def payload(self) -> bytes:
        return self.part.get_payload(decode=True) or b""

    def summary(self) -> dict:
        return {
            "index": self.index,
            "filename": self.filename,
            "content_type": self.content_type,
            "size_kb": round(self.size / 1024, 1),
            "likely_signature_image": self.likely_signature_image,
        }


def list_attachments(msg: Message) -> list[Attachment]:
    out: list[Attachment] = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        filename = decode_str(part.get_filename())
        disposition = (part.get_content_disposition() or "").lower()
        ctype = part.get_content_type()
        if not filename and disposition != "attachment":
            continue
        data = part.get_payload(decode=True) or b""
        if not filename:
            ext = ctype.split("/")[-1]
            filename = f"attachment-{len(out) + 1}.{ext}"
        out.append(
            Attachment(
                index=len(out) + 1,
                filename=filename,
                content_type=ctype,
                size=len(data),
                likely_signature_image=ctype.startswith("image/")
                and len(data) < _SIGNATURE_IMAGE_BYTES,
                part=part,
            )
        )
    return out


def body_text(msg: Message, limit: int = 20_000) -> str:
    plain, rich = None, None
    for part in msg.walk():
        if part.is_multipart() or part.get_filename():
            continue
        ctype = part.get_content_type()
        if ctype not in ("text/plain", "text/html"):
            continue
        charset = part.get_content_charset() or "utf-8"
        try:
            text = (part.get_payload(decode=True) or b"").decode(charset, "replace")
        except LookupError:
            text = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
        if ctype == "text/plain" and plain is None:
            plain = text
        elif ctype == "text/html" and rich is None:
            rich = text
    text = plain if plain and plain.strip() else html_to_text(rich or "")
    if len(text) > limit:
        text = text[:limit] + "\n…[truncated]"
    return text.strip()


def header_summary(msg: Message) -> dict:
    return {
        "from": decode_str(msg.get("From")),
        "to": decode_str(msg.get("To")),
        "cc": decode_str(msg.get("Cc")),
        "date": msg.get("Date", ""),
        "subject": decode_str(msg.get("Subject")),
        "message_id": msg.get("Message-ID", ""),
    }


def build_draft(
    *,
    from_addr: str,
    from_name: str,
    to: list[str],
    subject: str,
    body: str,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    attachments: list[tuple[str, str, bytes]] | None = None,
    reply_to: Message | None = None,
) -> EmailMessage:
    """Build the draft message. attachments: (filename, mime type, data)."""
    msg = EmailMessage()
    msg["From"] = f"{from_name} <{from_addr}>" if from_name else from_addr
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    if bcc:
        msg["Bcc"] = ", ".join(bcc)
    if reply_to is not None:
        original_id = reply_to.get("Message-ID", "").strip()
        refs = (reply_to.get("References", "") + " " + original_id).strip()
        if original_id:
            msg["In-Reply-To"] = original_id
            msg["References"] = refs
        if not re.match(r"(?i)^\s*re:", subject):
            subject = "Re: " + subject
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    domain = from_addr.split("@")[-1]
    msg["Message-ID"] = make_msgid(domain=domain)
    msg.set_content(body)
    for filename, mime, data in attachments or []:
        maintype, _, subtype = (mime or "application/octet-stream").partition("/")
        msg.add_attachment(
            data, maintype=maintype, subtype=subtype or "octet-stream", filename=filename
        )
    return msg


def split_addresses(value: str | list[str] | None) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        value = [value]
    out = []
    for name, addr in getaddresses(value):
        if addr and "@" in addr:
            out.append(f"{name} <{addr}>" if name else addr)
    return out


def valid_address(addr: str) -> bool:
    _, a = parseaddr(addr)
    return bool(re.fullmatch(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+", a))


# --------------------------------------------------------------------------- client


class Mailbox:
    def __init__(self, host: str, port: int, user: str, password: str):
        self.host, self.port, self.user, self._password = host, port, user, password
        self._drafts_cache: str | None = None

    @contextmanager
    def connect(self):
        ctx = ssl.create_default_context()
        conn = imaplib.IMAP4_SSL(self.host, self.port, ssl_context=ctx, timeout=30)
        try:
            conn.login(self.user, self._password)
            yield conn
        finally:
            try:
                conn.logout()
            except Exception:
                pass

    # -- folders
    def folders(self) -> list[dict]:
        with self.connect() as c:
            _, data = c.list()
        out = []
        for line in data or []:
            parsed = parse_list_line(line) if line else None
            if parsed:
                flags, name = parsed
                out.append({"name": name, "flags": flags})
        return out

    def drafts_folder(self, configured: str = "") -> str:
        if configured:
            return configured
        if self._drafts_cache:
            return self._drafts_cache
        names = []
        for f in self.folders():
            if "\\Drafts" in f["flags"]:
                self._drafts_cache = f["name"]
                return f["name"]
            names.append(f["name"])
        for guess in ("INBOX.Drafts", "Drafts", "INBOX/Drafts"):
            if guess in names:
                self._drafts_cache = guess
                return guess
        raise RuntimeError("Could not find the Drafts folder; set IMAP_DRAFTS_FOLDER")

    # -- reading
    def search(self, folder: str, criteria: list[str], limit: int) -> list[dict]:
        with self.connect() as c:
            typ, _ = c.select(quote_mailbox(folder), readonly=True)
            if typ != "OK":
                raise RuntimeError(f"Cannot open folder {folder!r}")
            typ, data = c.uid("SEARCH", *criteria)
            if typ != "OK":
                raise RuntimeError("Search failed")
            uids = (data[0] or b"").split()
            uids = uids[-limit:][::-1]  # newest first
            if not uids:
                return []
            typ, data = c.uid(
                "FETCH",
                b",".join(uids).decode(),
                "(UID RFC822.SIZE BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE CONTENT-TYPE)])",
            )
        results: dict[str, dict] = {}
        for item in data or []:
            if not isinstance(item, tuple):
                continue
            meta = item[0].decode("utf-8", "replace")
            uid_m = re.search(r"UID (\d+)", meta)
            size_m = re.search(r"RFC822\.SIZE (\d+)", meta)
            if not uid_m:
                continue
            hdr = email.message_from_bytes(item[1], policy=email.policy.compat32)
            results[uid_m.group(1)] = {
                "uid": int(uid_m.group(1)),
                "date": hdr.get("Date", ""),
                "from": decode_str(hdr.get("From")),
                "to": decode_str(hdr.get("To")),
                "subject": decode_str(hdr.get("Subject")),
                "size_kb": round(int(size_m.group(1)) / 1024, 1) if size_m else None,
                "probably_has_attachments": "multipart/mixed"
                in (hdr.get("Content-Type") or "").lower(),
            }
        return [results[u.decode()] for u in uids if u.decode() in results]

    def fetch(self, folder: str, uid: int) -> Message:
        with self.connect() as c:
            typ, _ = c.select(quote_mailbox(folder), readonly=True)
            if typ != "OK":
                raise RuntimeError(f"Cannot open folder {folder!r}")
            typ, data = c.uid("FETCH", str(int(uid)), "(BODY.PEEK[])")
        for item in data or []:
            if isinstance(item, tuple):
                return email.message_from_bytes(item[1], policy=email.policy.compat32)
        raise LookupError(f"No message with UID {uid} in {folder}")

    # -- the one write: save a draft
    def append_draft(self, folder: str, msg: EmailMessage) -> None:
        with self.connect() as c:
            typ, data = c.append(
                quote_mailbox(folder),
                r"(\Draft \Seen)",
                imaplib.Time2Internaldate(time.time()),
                msg.as_bytes(),
            )
            if typ != "OK":
                raise RuntimeError(f"Saving the draft failed: {data!r}")
