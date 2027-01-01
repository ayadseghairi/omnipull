"""Adaptive multi-connection transfer that writes straight into the final file.

* Connections are added only while they make the whole transfer faster, and
  dropped again when they do not help or the server refuses them.
* An idle connection takes over half of the slowest remaining range, so a
  download never waits for a single slow connection.
* Progress is stored next to the partial file and survives pauses and crashes.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

READ_SIZE = 256 * 1024
MIN_SPLIT = 256 * 1024
INITIAL_CONNECTIONS = 2
STALL_TIMEOUT = 15
MAX_FAILURES = 6
SETTLE_SECONDS = 0.5
MEASURE_SECONDS = 1.0
REPROBE_SECONDS = 20.0
MIN_GAIN = 1.12
BUSY_STATUSES = {403, 408, 425, 429, 500, 502, 503, 504, 509}


class RangeUnsupported(Exception):
    """The server ignored a byte range or the remote file changed."""


class SourceMismatch(Exception):
    """A mirror serves something else than the primary source."""


class _Surplus(Exception):
    """Worker gave its slot back because fewer connections are wanted."""


class _Stop(Exception):
    """Worker must end because the transfer stopped or it is surplus."""


class RateLimiter:
    """One byte budget shared by every connection of every download."""

    def __init__(self, limit: int = 0) -> None:
        self.limit = limit
        self._next = 0.0
        self._lock = threading.Lock()

    def block_size(self) -> int:
        return READ_SIZE if self.limit <= 0 else max(4096, min(READ_SIZE, self.limit // 20))

    def wait(self, amount: int, cancelled: Callable[[], bool] = lambda: False) -> None:
        limit = self.limit
        if limit <= 0:
            return
        with self._lock:
            self._next = max(time.monotonic(), self._next) + amount / limit
            ready = self._next
        while not cancelled():
            delay = ready - time.monotonic()
            if delay <= 0:
                return
            time.sleep(min(delay, 0.2))


@dataclass
class Source:
    url: str
    validator: str = ""
    primary: bool = True


@dataclass(eq=False)
class Segment:
    pos: int
    end: int
    owned: bool = False
    speed: float = 0.0

    @property
    def remaining(self) -> int:
        return max(0, self.end - self.pos + 1)


@dataclass
class PartialState:
    """Sidecar that lists the byte ranges still missing from a partial file."""

    path: Path
    total: int = 0
    validator: str = ""
    missing: list[tuple[int, int]] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path, part: Path) -> "PartialState | None":
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            total = int(data["total"])
            missing = [(int(start), int(end)) for start, end in data["missing"]]
            size = part.stat().st_size
        except (OSError, ValueError, KeyError, TypeError):
            return None
        valid = (
            total > 0 and size == total and data.get("validator")
            and all(0 <= start <= end < total for start, end in missing)
        )
        return cls(path, total, str(data["validator"]), missing) if valid else None

    def save(self) -> None:
        temporary = self.path.with_name(self.path.name + ".tmp")
        temporary.write_text(
            json.dumps({
                "total": self.total, "validator": self.validator, "missing": self.missing,
            }),
            encoding="utf-8",
        )
        temporary.replace(self.path)


class ConnectionTuner:
    """Hill-climb the connection count using measured total throughput."""

    def __init__(self, start: int, maximum: int) -> None:
        self.maximum = max(1, maximum)
        self.level = max(1, min(start, self.maximum))
        self._accepted = (0, 0.0)
        self._climbing = True
        self._mark: tuple[float, int] | None = None
        self._changed_at = 0.0

    @property
    def best(self) -> int:
        return min(self._accepted[0] or self.level, self.maximum)

    def _set(self, level: int, now: float) -> None:
        self.level = max(1, min(level, self.maximum))
        self._mark = None
        self._changed_at = now

    def refuse(self, working: int, now: float) -> None:
        """The server rejected a connection while `working` others succeed."""
        self.maximum = max(1, min(self.maximum, working))
        self._climbing = False
        self._set(min(self.level, self.maximum), now)

    def update(self, now: float, received: int) -> int:
        if not self._changed_at:
            self._changed_at = now
        if now - self._changed_at < SETTLE_SECONDS:
            return self.level
        if self._mark is None:
            self._mark = (now, received)
            return self.level
        started, before = self._mark
        elapsed = now - started
        if self._climbing:
            if elapsed < MEASURE_SECONDS:
                return self.level
            rate = (received - before) / elapsed
            level, accepted_rate = self._accepted
            if level and rate < accepted_rate * MIN_GAIN:
                self._climbing = False
                self._set(level, now)
            else:
                self._accepted = (self.level, rate)
                if self.level < self.maximum:
                    self._set(self.level * 2, now)
                else:
                    self._climbing = False
                    self._set(self.level, now)
        elif elapsed >= REPROBE_SECONDS and self.level < self.maximum:
            self._accepted = (self.level, (received - before) / elapsed)
            self._climbing = True
            self._set(self.level + max(1, self.level // 2), now)
        return self.level


class SegmentedTransfer:
    def __init__(
        self,
        *,
        opener: urllib.request.OpenerDirector,
        sources: list[Source],
        headers: dict[str, str],
        part: Path,
        state: PartialState,
        first_response: Any,
        max_connections: int,
        start_connections: int,
        limiter: RateLimiter,
        paused: Callable[[], bool],
        report: Callable[["SegmentedTransfer"], None],
    ) -> None:
        self.opener = opener
        self.sources = list(sources)
        self.headers = headers
        self.part = part
        self.state = state
        self.total = state.total
        self.limiter = limiter
        self.paused = paused
        self.report = report
        self.segments = [Segment(start, end) for start, end in state.missing]
        self.received = self.total - sum(segment.remaining for segment in self.segments)
        self.tuner = ConnectionTuner(start_connections, max_connections)
        self.active = 0
        self.desired = self.tuner.level
        self.error: BaseException | None = None
        self._first_response = first_response
        self._session = 0
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._workers: list[threading.Thread] = []
        self._next_source = 0
        self._retry_at = 0.0
        self._samples: deque[tuple[float, int]] = deque([(time.monotonic(), 0)])

    # Controller -----------------------------------------------------------

    @property
    def speed(self) -> float:
        started, before = self._samples[0]
        now, after = self._samples[-1]
        return (after - before) / (now - started) if now > started else 0.0

    def run(self) -> bool:
        """Transfer everything. Returns False when paused; raises on failure."""
        last_save = last_report = 0.0
        try:
            while True:
                now = time.monotonic()
                with self._lock:
                    finished = all(not segment.remaining for segment in self.segments)
                    failure = self.error
                if finished:
                    return True
                if failure is not None:
                    raise failure
                if self.paused():
                    return False
                if self._first_response is None or self.active:
                    self.desired = self.tuner.update(now, self._session)
                self._spawn()
                if now - last_report >= 0.25:
                    last_report = now
                    self._samples.append((now, self._session))
                    while now - self._samples[0][0] > 4 and len(self._samples) > 2:
                        self._samples.popleft()
                    self.report(self)
                if now - last_save >= 1.0:
                    last_save = now
                    self.save()
                self._wake.wait(0.1)
                self._wake.clear()
        finally:
            self._stop.set()
            for worker in self._workers:
                # A worker blocked on a dead socket never writes after the stop flag.
                worker.join(timeout=2)
            self._samples.append((time.monotonic(), self._session))
            self.save()
            self.report(self)

    def save(self) -> None:
        with self._lock:
            self.state.missing = sorted(
                (segment.pos, segment.end) for segment in self.segments if segment.remaining
            )
        self.state.save()

    def _spawn(self) -> None:
        self._workers = [worker for worker in self._workers if worker.is_alive()]
        while True:
            with self._lock:
                if self.active >= self.desired or (
                    self.active and time.monotonic() < self._retry_at
                ):
                    return
                segment = self._take()
                if segment is None:
                    return
                response, self._first_response = self._first_response, None
                self.active += 1
            worker = threading.Thread(
                target=self._work, args=(segment, response), daemon=True, name="omnipull-segment"
            )
            self._workers.append(worker)
            worker.start()

    def _take(self) -> Segment | None:
        """Claim an idle range, or the second half of the slowest active one."""
        idle = [segment for segment in self.segments if segment.remaining and not segment.owned]
        if idle:
            segment = min(idle, key=lambda entry: entry.pos)
            segment.owned = True
            return segment
        slowest, longest = None, 2.0
        for segment in self.segments:
            if segment.remaining < 2 * MIN_SPLIT:
                continue
            seconds = (
                segment.remaining / segment.speed if segment.speed
                else float("inf") if segment.remaining >= 4 * MIN_SPLIT else 0.0
            )
            if seconds > longest:
                slowest, longest = segment, seconds
        if slowest is None:
            return None
        middle = slowest.pos + slowest.remaining // 2
        taken = Segment(middle, slowest.end, owned=True)
        slowest.end = middle - 1
        self.segments = [segment for segment in self.segments if segment.remaining]
        self.segments.append(taken)
        return taken

    # Workers --------------------------------------------------------------

    def _work(self, segment: Segment | None, response: Any) -> None:
        failures = 0
        released = False
        try:
            while segment is not None:
                before = segment.pos
                source = self._source() if response is None else self.sources[0]
                try:
                    self._fetch(segment, source, response)
                    failures = 0
                except _Stop:
                    return
                except _Surplus:
                    released = True
                    return
                except SourceMismatch as exc:
                    if not self._drop(source):
                        self._fail(exc)
                        return
                    response = None
                    continue
                except RangeUnsupported as exc:
                    self._fail(exc)
                    return
                except Exception as exc:
                    response = None
                    if not source.primary and self._drop(source):
                        continue
                    failures = 1 if segment.pos > before else failures + 1
                    if self._step_back(exc):
                        return
                    if self._permanent(exc, failures):
                        self._fail(exc)
                        return
                    self._pause(_retry_delay(exc, failures))
                    continue
                response = None
                with self._lock:
                    segment.owned = False
                    surplus = self.active > self.desired
                    segment = None if surplus or self._stop.is_set() else self._take()
        finally:
            with self._lock:
                if segment is not None:
                    segment.owned = False
                    segment.speed = 0.0
                if not released:
                    self.active -= 1
            self._wake.set()

    def _source(self) -> Source:
        with self._lock:
            self._next_source += 1
            return self.sources[(self._next_source - 1) % len(self.sources)]

    def _drop(self, source: Source) -> bool:
        """Stop using a broken mirror. The primary source is never dropped."""
        with self._lock:
            if source.primary:
                return False
            if source in self.sources:
                self.sources.remove(source)
            return True

    def _fail(self, error: BaseException) -> None:
        with self._lock:
            self.error = self.error or error
        self._wake.set()

    def _step_back(self, error: Exception) -> bool:
        """Treat a refused extra connection as a limit, not as a failure."""
        refused = (
            error.code in BUSY_STATUSES
            if isinstance(error, urllib.error.HTTPError)
            else isinstance(error, (OSError, urllib.error.URLError))
        )
        with self._lock:
            if not refused or self.active < 2:
                return False
            now = time.monotonic()
            self.tuner.refuse(self.active - 1, now)
            self.desired = self.tuner.level
            self._retry_at = now + 1.0
            return True

    def _permanent(self, error: Exception, failures: int) -> bool:
        if isinstance(error, urllib.error.HTTPError) and error.code not in BUSY_STATUSES:
            return True
        if isinstance(error, urllib.error.HTTPError) and error.code == 403:
            return failures >= 2
        return failures >= MAX_FAILURES

    def _pause(self, seconds: float) -> None:
        self._stop.wait(seconds)

    def _open(self, segment: Segment, source: Source) -> Any:
        start = segment.pos
        headers = dict(self.headers)
        if not source.primary:
            headers = {
                name: value for name, value in headers.items()
                if name.lower() not in {"cookie", "authorization"}
            }
        headers["Range"] = f"bytes={start}-{segment.end}"
        if source.primary and source.validator and not source.validator.startswith("W/"):
            headers["If-Range"] = source.validator
        response = self.opener.open(
            urllib.request.Request(source.url, headers=headers), timeout=STALL_TIMEOUT
        )
        content_range = response.headers.get("Content-Range", "")
        if (
            response.status != 206
            or not content_range.startswith(f"bytes {start}-")
            or not content_range.endswith(f"/{self.total}")
        ):
            response.close()
            if source.primary:
                raise RangeUnsupported("The server stopped honoring byte ranges")
            raise SourceMismatch("Mirror file differs from the primary source")
        return response

    def _fetch(self, segment: Segment, source: Source, response: Any) -> None:
        if response is None:
            response = self._open(segment, source)
        with response, self.part.open("r+b", buffering=0) as output:
            output.seek(segment.pos)
            window_start, window_bytes = time.monotonic(), 0
            while True:
                if self._stop.is_set() or self.paused():
                    raise _Stop
                with self._lock:
                    if not segment.remaining:
                        return
                    if self.active > self.desired:
                        self.active -= 1
                        raise _Surplus
                    wanted = min(segment.remaining, self.limiter.block_size())
                data = response.read1(wanted)
                if not data:
                    raise ConnectionError("The connection closed before all bytes arrived")
                self.limiter.wait(len(data), self._stop.is_set)
                if self._stop.is_set():
                    raise _Stop
                view = memoryview(data)
                while view:
                    view = view[output.write(view):]
                with self._lock:
                    # Another worker may have taken the tail meanwhile; bytes past
                    # the new end are identical and simply not counted twice.
                    accepted = min(len(data), segment.remaining)
                    segment.pos += accepted
                    self.received += accepted
                    self._session += accepted
                window_bytes += len(data)
                elapsed = time.monotonic() - window_start
                if elapsed >= 1.0:
                    segment.speed = window_bytes / elapsed
                    window_start, window_bytes = time.monotonic(), 0

    # Presentation ---------------------------------------------------------

    def cells(self, count: int) -> list[dict[str, Any]]:
        """Describe the file as equal cells for the chunk visualizer."""
        with self._lock:
            missing = [
                (segment.pos, segment.end, segment.owned, segment.speed)
                for segment in self.segments if segment.remaining
            ]
        cells = []
        for index in range(count):
            first = self.total * index // count
            last = self.total * (index + 1) // count - 1
            size = last - first + 1
            left = 0
            speed = 0.0
            active = False
            for start, end, owned, rate in missing:
                left += max(0, min(end, last) - max(start, first) + 1)
                if owned and first <= start <= last:
                    active = True
                    speed += rate
            done = left == 0
            cells.append({
                "status": "completed" if done else "downloading" if active else "pending",
                "received": size - left, "total": size, "speed": speed, "verified": done,
            })
        return cells


def _retry_delay(error: Exception, failures: int) -> float:
    if isinstance(error, urllib.error.HTTPError):
        value = str(error.headers.get("Retry-After", "") if error.headers else "")
        if value.isdigit():
            return min(60.0, float(value))
    return min(16.0, 0.5 * 2 ** failures)
