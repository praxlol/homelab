"""Surgical Devices mail bridge: an MCP server Claude connects to.

Tools:
  list_mail_folders   – folders in the mailbox
  search_emails       – find emails (newest first)
  read_email          – headers, body text, attachment list
  get_attachment      – PDF pages as images + text, images, Word/Excel as text
  list_drive_files    – files in the work Google Drive folder
  create_draft        – save a draft (with Drive attachments) to the Drafts folder;
                        you review and press Send from your phone or Betterbird

Nothing is ever sent from here, and nothing in the mailbox is changed except
new drafts being added.
"""

from __future__ import annotations

import logging
import time
from collections import deque

from attachments import render
from config import load_settings
from drive import Drive
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.auth.providers.google import GoogleProvider
from fastmcp.server.dependencies import get_access_token
from fastmcp.utilities.types import Image
from mail_imap import (
    Mailbox,
    body_text,
    build_draft,
    build_search_criteria,
    header_summary,
    list_attachments,
    split_addresses,
    valid_address,
)
from starlette.requests import Request
from starlette.responses import PlainTextResponse

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("mail-mcp")

S = load_settings()
mailbox = Mailbox(S.imap_host, S.imap_port, S.imap_user, S.imap_password)
drive = Drive.from_service_account(S.drive_sa_file, S.drive_folder_id)
_draft_times: deque[float] = deque()

auth = GoogleProvider(
    client_id=S.google_client_id,
    client_secret=S.google_client_secret,
    base_url=S.base_url,
    required_scopes=["openid", "https://www.googleapis.com/auth/userinfo.email"],
)
mcp = FastMCP("Surgical Devices Mail", auth=auth)


def _require_owner() -> None:
    """Only the configured Google account may use any tool (fails closed)."""
    token = get_access_token()
    email = ((token.claims or {}).get("email") if token else None) or ""
    if email.lower() != S.allowed_email:
        log.warning("Rejected tool call from %r", email or "unknown")
        raise ToolError("This Google account is not allowed to use this mailbox.")


def _wrap(fn):
    try:
        return fn()
    except ToolError:
        raise
    except (LookupError, PermissionError, ValueError) as e:
        raise ToolError(str(e)) from e
    except Exception as e:  # don't leak stack traces / server details
        log.exception("Tool failed")
        raise ToolError(f"Mail server error: {type(e).__name__}") from e


@mcp.custom_route("/health", methods=["GET"])
async def health(_: Request) -> PlainTextResponse:
    return PlainTextResponse("ok")


@mcp.tool(annotations={"readOnlyHint": True})
def list_mail_folders():
    """List the mailbox folders (Inbox, Sent, Drafts, subfolders)."""
    _require_owner()
    return _wrap(lambda: [f["name"] for f in mailbox.folders()])


@mcp.tool(annotations={"readOnlyHint": True})
def search_emails(
    folder: str = "INBOX",
    sender: str | None = None,
    to: str | None = None,
    subject: str | None = None,
    text: str | None = None,
    since: str | None = None,
    before: str | None = None,
    unseen_only: bool = False,
    with_attachments_only: bool = False,
    limit: int = 20,
):
    """Search emails, newest first. Dates are YYYY-MM-DD (since is inclusive,
    before is exclusive). sender/to/subject/text are substring matches.
    Returns uid, date, from, to, subject for each match; use read_email with the uid."""
    _require_owner()
    limit = max(1, min(limit, 100))
    criteria = build_search_criteria(
        sender, to, subject, text, since, before, unseen_only, with_attachments_only
    )
    return _wrap(lambda: mailbox.search(folder, criteria, limit))


@mcp.tool(annotations={"readOnlyHint": True})
def read_email(uid: int, folder: str = "INBOX"):
    """Read one email: headers, body text and its list of attachments
    (index, filename, type, size). Does not mark the email as read."""
    _require_owner()

    def run():
        msg = mailbox.fetch(folder, uid)
        out = header_summary(msg)
        out["uid"] = uid
        out["folder"] = folder
        out["body"] = body_text(msg)
        out["attachments"] = [a.summary() for a in list_attachments(msg)]
        return out

    return _wrap(run)


@mcp.tool(annotations={"readOnlyHint": True})
def get_attachment(uid: int, index: int, folder: str = "INBOX", pages: str | None = None):
    """Open an attachment from an email (index from read_email).
    PDFs come back as page images plus any text layer (use pages='1-4' to choose
    pages; a few pages per call). Images come back as images; Word and Excel
    files as text."""
    _require_owner()

    def run():
        msg = mailbox.fetch(folder, uid)
        atts = list_attachments(msg)
        match = next((a for a in atts if a.index == index), None)
        if match is None:
            raise LookupError(f"Email {uid} has no attachment number {index}")
        r = render(match.filename, match.content_type, match.payload(), pages, S.max_pdf_pages)
        content: list = [f"{match.filename}: {r.note}"]
        content += [Image(data=img, format="jpeg") for img in r.images]
        if r.text.strip():
            content.append(r.text)
        return content

    return _wrap(run)


@mcp.tool(annotations={"readOnlyHint": True})
def list_drive_files(name_contains: str | None = None, limit: int = 100):
    """List files in the work Google Drive folder (and subfolders) that can be
    attached to drafts. Returns id, path, type, size and modified time."""
    _require_owner()
    return _wrap(lambda: drive.list_files(name_contains, max(1, min(limit, 500))))


@mcp.tool(annotations={"readOnlyHint": False, "destructiveHint": False})
def create_draft(
    to: list[str],
    subject: str,
    body: str,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    drive_file_ids: list[str] | None = None,
    reply_to_uid: int | None = None,
    reply_to_folder: str = "INBOX",
):
    """Save an email as a DRAFT in the mailbox's Drafts folder. It is NOT sent:
    the user reviews it and presses Send from their phone or Betterbird.
    Attach Google Drive files by id (from list_drive_files); Google Docs/Slides
    are attached as PDF and Google Sheets as .xlsx. Set reply_to_uid to make the
    draft a reply in the same thread."""
    _require_owner()

    def run():
        now = time.time()
        while _draft_times and now - _draft_times[0] > 3600:
            _draft_times.popleft()
        if len(_draft_times) >= S.max_drafts_per_hour:
            raise ToolError("Draft limit reached for this hour; try again later.")

        to_l, cc_l, bcc_l = split_addresses(to), split_addresses(cc), split_addresses(bcc)
        if not to_l:
            raise ValueError("At least one valid 'to' address is needed")
        bad = [a for a in to_l + cc_l + bcc_l if not valid_address(a)]
        if bad:
            raise ValueError(f"Invalid address(es): {', '.join(bad)}")

        files = []
        total = 0
        for fid in drive_file_ids or []:
            f = drive.download(fid)
            total += len(f.data)
            if total > S.max_attachment_mb * 1024 * 1024:
                raise ValueError(f"Attachments exceed {S.max_attachment_mb} MB")
            files.append((f.name, f.mime_type, f.data))

        original = mailbox.fetch(reply_to_folder, reply_to_uid) if reply_to_uid else None
        msg = build_draft(
            from_addr=S.imap_user,
            from_name=S.mail_from_name,
            to=to_l,
            cc=cc_l,
            bcc=bcc_l,
            subject=subject,
            body=body,
            attachments=files,
            reply_to=original,
        )
        folder = mailbox.drafts_folder(S.drafts_folder)
        mailbox.append_draft(folder, msg)
        _draft_times.append(now)
        log.info(
            "Draft saved to=%s cc=%s subject=%r attachments=%s",
            to_l, cc_l, msg["Subject"], [n for n, _, _ in files],
        )
        return {
            "saved_to": folder,
            "subject": msg["Subject"],
            "to": to_l,
            "cc": cc_l,
            "attachments": [n for n, _, _ in files],
            "status": "Draft saved. Not sent: review and send it from your mail app.",
        }

    return _wrap(run)


if __name__ == "__main__":
    mcp.run(transport="http", host="0.0.0.0", port=8000)
