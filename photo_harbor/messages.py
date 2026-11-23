"""Transport-free request and reply values, so the API can be tested without sockets."""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Optional

from .errors import HarborError
from .records import Identity

MAX_JSON_BYTES = 64 * 1024
READ_BLOCK = 64 * 1024
NO_STORE = (("Cache-Control", "no-store"),)


def _read_body(body: BinaryIO, limit: int) -> bytes:
    """Read up to ``limit`` bytes plus one, even when a chunked stream stops at every chunk.
    The extra byte lets the caller tell an oversized body from one that exactly fills the cap."""
    chunks = []
    total = 0
    while total <= limit:
        block = body.read(min(READ_BLOCK, limit + 1 - total))
        if not block:
            break
        chunks.append(block)
        total += len(block)
    return b"".join(chunks)


@dataclass(frozen=True)
class Request:
    method: str
    path: str
    query: dict = field(default_factory=dict)
    headers: dict = field(default_factory=dict)
    cookies: dict = field(default_factory=dict)
    body: Optional[BinaryIO] = None
    length: Optional[int] = 0  # None: chunked, read until the body ends
    identity: Optional[Identity] = None
    client: str = ""

    @property
    def profile(self) -> str:
        """The caller's profile id; the owner's when the route is public."""
        return self.identity.profile if self.identity else "main"

    @property
    def owner(self) -> bool:
        return bool(self.identity and self.identity.owner)

    def header(self, name: str, default: str = "") -> str:
        return self.headers.get(name.lower(), default)

    def arg(self, name: str, default: str = "") -> str:
        return self.query.get(name, default)

    def json(self) -> dict:
        """The body as a JSON object, or HarborError for anything else."""
        if self.body is None:
            raw = b""
        elif self.length is not None and self.length > MAX_JSON_BYTES:
            raw = None
        else:
            cap = MAX_JSON_BYTES if self.length is None else self.length
            raw = _read_body(self.body, cap)
        if raw is None or len(raw) > MAX_JSON_BYTES:
            raise HarborError("the request body was refused",
                              f"a JSON body must be at most {MAX_JSON_BYTES} bytes",
                              "send a small JSON object as the request body", status=413)
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            data = None
        if not isinstance(data, dict):
            raise HarborError("the request body is not a JSON object",
                              "the server could not read it as {\"name\": value} pairs",
                              "set the Shortcut's Request Body to JSON")
        return data


@dataclass(frozen=True)
class Reply:
    status: int
    body: bytes = b""
    content_type: str = "application/json; charset=utf-8"
    headers: tuple = ()
    file: Optional[Path] = None
    delete_after: bool = False


def json_reply(data, status: int = 200, headers: tuple = ()) -> Reply:
    return Reply(status, json.dumps(data, ensure_ascii=False).encode("utf-8"),
                 headers=NO_STORE + tuple(headers))


def range_unsatisfiable(value: Optional[str], size: int) -> bool:
    """Whether ``value`` is a well-formed single range that cannot be served.

    ``None`` from :func:`parse_range` also covers a missing, malformed or
    multi-range header, which HTTP says should be ignored and served in full.
    Only a syntactically valid range whose first byte is past the end (or whose
    start exceeds its end) is an error the client needs to hear about.
    """
    if not value or not value.startswith("bytes=") or "," in value or size == 0:
        return False
    first_text, _, last_text = value[6:].strip().partition("-")
    try:
        if first_text == "":
            int(last_text)
            return False  # suffix ranges clamp to the whole file
        first = int(first_text)
        last = min(int(last_text), size - 1) if last_text else size - 1
    except ValueError:
        return False
    return first >= size or first > last


def error_reply(error: HarborError) -> Reply:
    return json_reply(error.as_dict(), status=error.status)


def parse_range(value: Optional[str], size: int) -> Optional[tuple]:
    """``(first, last)`` for one satisfiable ``bytes=`` range, else None for the whole file."""
    if not value or not value.startswith("bytes=") or "," in value or size == 0:
        return None
    first_text, _, last_text = value[6:].strip().partition("-")
    try:
        if first_text == "":
            first, last = max(size - int(last_text), 0), size - 1
        else:
            first = int(first_text)
            last = min(int(last_text), size - 1) if last_text else size - 1
    except ValueError:
        return None
    if first < 0 or first > last:
        return None
    return first, last
