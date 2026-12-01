"""Tiny cooperative progress / cancellation hooks shared by long-running pipelines."""

from __future__ import annotations

from typing import Callable

ProgressCallback = Callable[[int, int, str], None]
CancelCheck = Callable[[], bool]


class OperationCanceled(Exception):
    """Raised at a safe checkpoint when the user asked to cancel a background job."""

    def __init__(self, message: str = "任务已被取消") -> None:
        super().__init__(message)


def report(on_progress: ProgressCallback | None, current: int, total: int, text: str = "") -> None:
    if on_progress is not None:
        on_progress(int(current), int(total), text)


def checkpoint(should_cancel: CancelCheck | None) -> None:
    if should_cancel is not None and should_cancel():
        raise OperationCanceled()
