"""One MuPDF execution lane shared by the desktop windows and dialogs."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from typing import Callable, ParamSpec, TypeVar

from PySide6.QtCore import QObject, Qt, Signal, Slot
from shiboken6 import isValid

_Result = TypeVar("_Result")
_Params = ParamSpec("_Params")
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pdf-engine")


def call_pdf(
    operation: Callable[_Params, _Result],
    *args: _Params.args,
    **kwargs: _Params.kwargs,
) -> _Result:
    """Run a synchronous desktop operation on the PDF thread."""

    return _executor.submit(operation, *args, **kwargs).result()


class PdfJobs(QObject):
    """Hold Qt workers until their queued GUI results have been delivered."""

    completed = Signal(object, object)

    def __init__(self, parent: QObject) -> None:
        super().__init__(parent)
        self.pending: set[Future[None]] = set()
        self.completed.connect(self._retire, Qt.ConnectionType.QueuedConnection)

    def start(self, worker: QObject, operation: Callable[[], None]) -> Future[None]:
        job = _executor.submit(operation)
        self.pending.add(job)
        job.add_done_callback(lambda future: self._notify_completed(future, worker))
        return job

    def _notify_completed(self, job: Future[None], worker: QObject) -> None:
        try:
            self.completed.emit(job, worker)
        except RuntimeError:
            if isValid(self):
                raise

    @Slot(object, object)
    def _retire(self, job: Future[None], worker: QObject) -> None:
        self.pending.discard(job)
        worker.deleteLater()
