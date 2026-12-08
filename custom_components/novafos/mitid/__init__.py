"""Portable MitID app approval; no Home Assistant or Novafos dependencies."""

from collections.abc import Awaitable, Callable
from typing import Any, Protocol, TypeVar
import asyncio

T = TypeVar("T")


class Executor(Protocol):
    def __call__(self, job: Callable[[], T], /) -> Awaitable[T]: ...


class AppAuthenticator(Protocol):
    def poll_once(self) -> dict[str, Any]: ...

    def finalize_and_exchange_token(self) -> str: ...


class ApprovalFailed(RuntimeError):
    """The MitID app did not approve the login."""


async def approve(
    start: Callable[[], AppAuthenticator],
    run: Executor,
    publish: Callable[[dict[str, Any]], None],
    *,
    timeout: float = 180,
    cancelled: Callable[[], bool] = lambda: False,
) -> str:
    """Wait for user approval and return one access token to the caller."""
    async with asyncio.timeout(timeout):
        auth = await run(start)
        while True:
            if cancelled():
                raise asyncio.CancelledError
            result = await run(auth.poll_once)
            if cancelled():
                raise asyncio.CancelledError
            match result["status"]:
                case "qr_ready":
                    publish({"status": "qr", "frames": result.get("qr_frames", [])})
                case "otp_ready":
                    publish({"status": "otp", "code": result["otp_code"]})
                case "verified":
                    publish({"status": "verified"})
                case "waiting":
                    pass
                case "completed":
                    publish({"status": "verified"})
                    return await run(auth.finalize_and_exchange_token)
                case _:
                    raise ApprovalFailed("MitID app approval failed")
            await asyncio.sleep(0.5)
