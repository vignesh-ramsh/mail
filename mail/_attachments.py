"""mail._attachments - what may be attached to an email.

An attachment names where its content is; the bytes are read by the worker, right before sending:

  * `{"file": "<file id>"}`          a file kept by the filer plugin. The usual way.
  * `{"source": "https://..."}`      fetched with `arc.http`, so never from this machine or the private network.
  * `{"source": "/a/path"}`          only from the folders in the `mail_attachment_folders` setting (none by default).

Any of these may have come from a user, so each is checked when `arc.mail.send` is called, to say no at once, and again
when it is read, as a name may point elsewhere by then and a file may have been replaced by a link.
"""

from __future__ import annotations

import asyncio
import mimetypes
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import arc

from .providers import Attachment

FOLDERS_KEY = "mail_attachment_folders"
MAX_MB_KEY = "mail_attachment_max_mb"
DEFAULT_MAX_MB = 25

_project_root: Path | None = None


class AttachmentRefused(ValueError):
    """This may not be attached. The message is for the log; a web client gets `public_message`."""

    http_status = 400
    http_code = "attachment_refused"
    public_message = "This file can't be attached."


def _parse_folders(text: str | None) -> list[str]:
    folders = [item.strip() for item in (text or "").split(",") if item.strip()]
    for folder in folders:
        if not folder.startswith("/"):
            raise ValueError(f"{FOLDERS_KEY}: {folder!r} must be a full path, starting with /.")
    return folders


def declare(kernel: Any) -> None:
    global _project_root
    _project_root = kernel.project_root
    kernel.settings.declare(
        FOLDERS_KEY,
        type=str,
        default="",
        check=_parse_folders,
        operator_only=True,
        doc="Folders on this server that emails may attach files from by path, as a comma-separated list of full paths "
        "such as `/var/data/invoices`. Everything in and below them can be sent. Empty (the default): none, attach "
        "files kept by the filer plugin instead.",
    )
    kernel.settings.declare(
        MAX_MB_KEY,
        type=int,
        default=DEFAULT_MAX_MB,
        doc="The largest file one email attachment may be, in MB (default 25; many mail servers take no more).",
    )


def _max_bytes() -> int:
    return max(1, int(arc.settings.get(MAX_MB_KEY) or DEFAULT_MAX_MB)) * 1024 * 1024


def _is_url(source: str) -> bool:
    return "://" in source


async def accept(attachments: list[dict[str, Any]] | None, *, from_terminal: bool = False) -> list[dict[str, Any]]:
    """What crosses the queue for `attachments`, checked. `from_terminal`: `arc mail send-test`, typed by someone with a
    shell on this server, who may attach any file they can read."""
    accepted = []
    for given in attachments or []:
        file_id, source = given.get("file"), given.get("source")
        if bool(file_id) == bool(source):
            raise ValueError('an attachment needs exactly one of "file" (a filer file id) or "source" (a URL or a path)')
        meta = {"filename": given.get("filename"), "mimetype": given.get("mimetype")}
        if file_id:
            row = await _file_row(str(file_id), checked=given.get("checked") is True)
            meta |= {"file": row["file_id"]}
            meta["filename"] = meta["filename"] or row["original_filename"]
            meta["mimetype"] = meta["mimetype"] or row["content_type"]
        elif _is_url(str(source)):
            try:
                await arc.http.check(source)
            except arc.http.Unreachable:
                pass  # no answer from the DNS server just now: the worker asks again
            meta |= {"source": source}
            meta["filename"] = meta["filename"] or unquote(urlsplit(source).path.rpartition("/")[2]) or "attachment"
        else:
            path = Path(source).resolve() if from_terminal else _allowed_path(source)
            if not path.is_file():
                raise FileNotFoundError(f"attachment source not found: {source}")
            meta |= {"source": str(path), **({"from_terminal": True} if from_terminal else {})}
            meta["filename"] = meta["filename"] or path.name
        accepted.append(meta)
    return accepted


async def load(meta: dict[str, Any]) -> Attachment:
    """The content of one attachment, as `accept` described it."""
    filename, most = meta["filename"], _max_bytes()
    if meta.get("file"):
        _, content = await arc.filer.read_file(meta["file"], max_bytes=most)
    elif _is_url(meta["source"]):
        response = await arc.http.get(meta["source"], max_bytes=most)
        response.raise_for_status()
        content = response.content
    else:
        path = Path(meta["source"]) if meta.get("from_terminal") else _allowed_path(meta["source"])
        # in a thread: reading a large file must not hold up every other job of this worker
        content = await asyncio.to_thread(_read, path, most)
    return Attachment(filename=filename, content=content, mimetype=meta.get("mimetype") or mimetypes.guess_type(filename)[0])


def _read(path: Path, most: int) -> bytes:
    with open(path, "rb") as handle:
        content = handle.read(most + 1)
    if len(content) > most:
        raise AttachmentRefused(f"{path} is larger than {MAX_MB_KEY} allows")
    return content


async def _file_row(file_id: str, *, checked: bool) -> dict[str, Any]:
    filer = getattr(arc, "filer", None)
    if filer is None:
        raise AttachmentRefused("a file id can only be attached with the filer plugin installed")
    row = await filer.get_file(file_id)
    if row is None or not (checked or filer.may_read(row)):
        # the same answer for both: which ids exist is nobody's business
        raise AttachmentRefused(
            f"file {file_id!r} does not exist, or is private and was uploaded by someone else. If your code has checked "
            f'that this user may read it, say so: {{"file": ..., "checked": True}}'
        )
    if row["status"] not in ("clean", "skipped"):
        raise AttachmentRefused(f"file {file_id!r} can't be attached: its status is {row['status']}")
    if row["size_bytes"] > _max_bytes():
        raise AttachmentRefused(f"file {file_id!r} is larger than {MAX_MB_KEY} allows")
    return row


def _allowed_path(source: str) -> Path:
    """`source` with every link followed, if it is in one of the allowed folders. Never ARC's own `.arc` folder, which
    holds the settings and the key they are encrypted with."""
    path = Path(source).resolve()
    folders = [Path(folder).resolve() for folder in _parse_folders(arc.settings.get(FOLDERS_KEY))]
    private = (_project_root / ".arc").resolve() if _project_root is not None else None
    if not any(path.is_relative_to(folder) for folder in folders) or (private and path.is_relative_to(private)):
        raise AttachmentRefused(f"{source!r} is in none of the folders in {FOLDERS_KEY}")
    return path
