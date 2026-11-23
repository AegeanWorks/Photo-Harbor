"""Request-body readers that know when the body is used up, so a keep-alive connection is only
reused once nothing of the previous request is left unread."""

from typing import BinaryIO, Optional

from .errors import HarborError

MAX_CHUNK_LINE = 1024


class LengthReader:
    """At most ``length`` bytes of a ``Content-Length`` body."""

    def __init__(self, raw: BinaryIO, length: int) -> None:
        if length < 0:
            raise HarborError("the body length is negative",
                              f"Content-Length of {length} cannot be read",
                              "send a normal positive Content-Length", status=400)
        self._raw = raw
        self._left = length

    @property
    def exhausted(self) -> bool:
        return self._left == 0

    @property
    def remaining(self) -> Optional[int]:
        """Bytes still owed, or None when the peer closed before sending them all."""
        return self._left if self._left >= 0 else None

    def read(self, size: int = -1) -> bytes:
        want = max(0, self._left if size < 0 else min(size, self._left))
        data = self._raw.read(want) if want else b""
        self._left -= len(data)
        if want and not data:
            self._left = -1
        return data


class ChunkedReader:
    """The decoded bytes of a ``Transfer-Encoding: chunked`` body."""

    def __init__(self, raw: BinaryIO) -> None:
        self._raw = raw
        self._left = 0
        self._done = False

    @property
    def exhausted(self) -> bool:
        return self._done

    def read(self, size: int = -1) -> bytes:
        """Up to ``size`` decoded bytes; b"" once the terminating chunk is reached."""
        if self._done:
            return b""
        if self._left == 0:
            self._left = self._next_size()
            if self._left == 0:
                self._finish()
                return b""
        want = max(0, self._left if size < 0 else min(size, self._left))
        data = self._raw.read(want)
        if not data:
            raise HarborError("the upload stopped mid-chunk", "the connection closed early",
                              "keep the phone on Wi-Fi; the next sync sends it again")
        self._left -= len(data)
        if self._left == 0:
            self._raw.readline(MAX_CHUNK_LINE)
        return data

    def _next_size(self) -> int:
        line = self._raw.readline(MAX_CHUNK_LINE).split(b";", 1)[0].strip()
        try:
            value = int(line, 16)
        except ValueError as exc:
            raise HarborError("the upload's chunk framing is broken", f"bad chunk size {line!r}",
                              "send the file with a Content-Length instead") from exc
        if value < 0:
            # int("-1", 16) is -1; leaving it in _left would make read() call
            # raw.read(-1) and block until the socket times out.
            raise HarborError("the upload's chunk framing is broken",
                              f"negative chunk size {line!r}",
                              "send the file with a Content-Length instead")
        return value

    def _finish(self) -> None:
        self._done = True
        while self._raw.readline(MAX_CHUNK_LINE).strip():
            pass
