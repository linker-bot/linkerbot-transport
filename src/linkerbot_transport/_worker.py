"""Worker completion independent of an interpreter thread join's bookkeeping."""

import threading
import time

from .errors import TransportError


def log_failure(log, *args, **kwargs):
    """A broken application log handler must not interrupt fault cleanup."""
    try:
        log(*args, **kwargs)
    except Exception:
        pass


def notify_dispatcher_failure(receipts, failure, error, callback, logger):
    """The dispatcher already latched this fault. There is no second notifier."""
    try:
        receipts.fail_all(failure)
    finally:
        if callback is not None:
            try:
                callback(error)
            except Exception:
                log_failure(logger.exception, "Error in on_bus_error callback")


class WorkerThread(threading.Thread):
    """Signal only after the target and all of its cleanup have returned.

    CPython 3.10 can mark a running Thread stopped when join is interrupted.
    Resource owners wait on this handoff instead of inferring exit from that
    bookkeeping. An interrupted start retains this object until actual exit.
    """

    def __init__(self, *, on_failure=None, **kwargs):
        super().__init__(**kwargs)
        self.exited = threading.Event()
        self._on_failure = on_failure

    def run(self) -> None:
        try:
            super().run()
        except BaseException as error:
            # Do not swallow a process interrupt. Retire the dispatcher first
            # so clients cannot keep sending after losing its receiver.
            if self._on_failure is not None:
                try:
                    self._on_failure(TransportError(f"{self.name} exited", cause=error))
                except BaseException as cleanup:
                    # A receipt callback can also interrupt the failure path.
                    # Preserve the original worker exit as the primary error.
                    raise error from cleanup
            raise
        finally:
            self._on_failure = None
            self.exited.set()

    def wait_exited(self, timeout: float) -> bool:
        """Wait for cleanup and thread termination within the same deadline."""
        deadline = time.monotonic() + timeout
        if not self.exited.wait(timeout=timeout):
            return False
        # The handoff proves resource cleanup, but run() can still be returning.
        # Join only after that proof; interrupted CPython joins can lie earlier.
        self.join(timeout=max(0.0, deadline - time.monotonic()))
        return not self.is_alive()
