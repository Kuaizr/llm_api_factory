"""Join transport and adapter completion without blocking raw EOF propagation."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass


_Finalizer = Callable[[bool | None], Awaitable[None]]


@dataclass
class AdapterStreamState:
    outcome: bool | None = None
    native_usage: dict | None = None
    _finalizer: _Finalizer | None = None

    def record_native_usage(self, payload: dict) -> None:
        self.native_usage = payload

    def record_terminal(self, success: bool) -> None:
        self.outcome = success

    def defer(self, finalizer: _Finalizer) -> None:
        self._finalizer = finalizer

    async def finalize(self) -> None:
        finalizer, self._finalizer = self._finalizer, None
        if finalizer is not None:
            await finalizer(self.outcome)


def resolve_adapter_outcome(
    outcome: bool | None, stream_failed: bool, failure_reason: str | None
) -> tuple[bool, bool, str | None]:
    if stream_failed:
        return False, True, failure_reason
    if outcome is True:
        return True, False, None
    if failure_reason == "client_disconnect" and outcome is None:
        return False, False, failure_reason
    reason = "translation_error" if failure_reason == "client_disconnect" else (
        failure_reason or "incomplete_translated_stream"
    )
    return False, False, reason
