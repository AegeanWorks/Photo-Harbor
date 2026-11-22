"""One background rebuild of the cached Similar groups."""

import threading


class SimilarBuilder:
    def __init__(self, catalog, radius: int = 8) -> None:
        self._catalog = catalog
        self._radius = radius
        self._lock = threading.Lock()
        self._thread = None
        self._error = None
        self._cancel_event = threading.Event()
        self._cancelled = False

    def start(self) -> bool:
        """Start a rebuild unless one is already running; True when this call started it."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._error = None
            self._cancelled = False
            self._cancel_event.clear()
            self._thread = threading.Thread(target=self._run, name="harbor-similar",
                                            daemon=True)
            self._thread.start()
            return True

    def running(self) -> bool:
        with self._lock:
            return bool(self._thread is not None and self._thread.is_alive())

    def error(self):
        with self._lock:
            return self._error

    def cancelled(self) -> bool:
        """Whether the last build was stopped by cancel() rather than finishing."""
        with self._lock:
            return self._cancelled

    def cancel(self) -> bool:
        """Signal the current rebuild to stop; True when there was a running build."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                self._cancel_event.set()
                return True
            return False

    def _run(self) -> None:
        try:
            self._catalog.rebuild_groups(radius=self._radius, cancel_event=self._cancel_event)
        except Exception as exc:  # hygiene: allow the background worker reports any failure
            with self._lock:
                self._error = str(exc)
        finally:
            if self._cancel_event.is_set():
                with self._lock:
                    self._cancelled = True
