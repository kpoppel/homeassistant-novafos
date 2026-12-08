"""Reusable Home Assistant sessions and onboarding progress for MitID approval."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
import logging
from secrets import token_urlsafe
from typing import Any
from xml.etree import ElementTree

from aiohttp import web

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.components.http import (
    KEY_HASS_USER,
    HomeAssistantView,
)
from homeassistant.components.http.auth import async_sign_path
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError

from . import AppAuthenticator, ApprovalFailed, FailureReason, T, approve

_LOGGER = logging.getLogger(__name__)
_SESSION_TTL = 120
_SVG = "http://www.w3.org/2000/svg"
_APPROVAL_TIMEOUT = 180
_TERMINAL = {"done", "error", "expired", "cancelled"}


@dataclass
class Session:
    """Private challenge state and short-lived setup result."""

    snapshot: dict[str, Any] = field(default_factory=lambda: {"status": "starting"})
    task: asyncio.Task[None] | None = None
    token: str | None = None
    cancel_requested: bool = False
    cleanup: asyncio.TimerHandle | None = None
    revision: int = 0
    changed: asyncio.Event = field(default_factory=asyncio.Event)

    def update(self, snapshot: dict[str, Any]) -> None:
        """Publish a challenge change to the setup flow and dashboard."""
        if self.snapshot != snapshot:
            self.snapshot = snapshot
            self.revision += 1
            self.changed.set()
            self.changed = asyncio.Event()


class MitIDLogin:
    """Manage the private setup and dashboard approval sessions."""

    def __init__(
        self,
        hass: HomeAssistant,
        domain: str,
        *,
        start_auth: Callable[[str, str], AppAuthenticator],
        list_entries: Callable[[], Mapping[str, str]],
        entry_portal: Callable[[str], str | None],
        sync: Callable[[str, str, str], Awaitable[None]],
    ) -> None:
        self.hass = hass
        self.domain = domain
        self.qr_path = f"/api/{domain}/mitid/qr"
        self._start_auth = start_auth
        self._list_entries = list_entries
        self._entry_portal = entry_portal
        self._sync = sync
        self.sessions: dict[str, Session] = {}
        self._initial_tokens: dict[str, tuple[str, asyncio.TimerHandle]] = {}

    def start(self, portal: str, username: str, entry_id: str | None = None) -> str:
        if any(
            session.task and not session.task.done()
            for session in self.sessions.values()
        ):
            raise HomeAssistantError("A MitID session is already running")
        username = username.strip()
        if not username or len(username) > 128:
            raise HomeAssistantError("Enter your MitID user ID")
        key = token_urlsafe(24)
        session = self.sessions[key] = Session()
        session.task = self.hass.async_create_background_task(
            self._run(key, session, portal, username, entry_id),
            f"{self.domain} MitID sign-in",
        )
        return key

    def cancel(self, key: str) -> None:
        session = self.sessions.get(key)
        if session is None or session.snapshot["status"] == "syncing":
            return
        running = session.task is not None and not session.task.done()
        if not running and session.token is None:
            return
        session.token = None
        session.cancel_requested = True
        session.update({"status": "cancelling" if running else "cancelled"})

    def take_setup_token(self, key: str) -> str | None:
        session = self.sessions.get(key)
        if session is None or session.token is None:
            return None
        self.sessions.pop(key)
        if session.cleanup:
            session.cleanup.cancel()
        token, session.token = session.token, None
        return token

    def setup_token(self, key: str) -> str | None:
        session = self.sessions.get(key)
        return session.token if session else None

    def stage_initial_token(self, unique_id: str, token: str) -> None:
        self.take_initial_token(unique_id)
        cleanup = asyncio.get_running_loop().call_later(
            _SESSION_TTL, self._initial_tokens.pop, unique_id, None
        )
        self._initial_tokens[unique_id] = (token, cleanup)

    def take_initial_token(self, unique_id: str | None) -> str | None:
        pending = self._initial_tokens.pop(unique_id, None) if unique_id else None
        if pending is None:
            return None
        token, cleanup = pending
        cleanup.cancel()
        return token

    async def _run(
        self,
        key: str,
        session: Session,
        portal: str,
        username: str,
        entry_id: str | None,
    ) -> None:
        pending: asyncio.Future[Any] | None = None

        def discard_abandoned_result(work: asyncio.Future[Any]) -> None:
            if not work.cancelled():
                work.exception()

        async def run(job: Callable[[], T]) -> T:
            nonlocal pending
            work = asyncio.ensure_future(self.hass.async_add_executor_job(job))
            pending = work
            try:
                return await asyncio.shield(work)
            except asyncio.CancelledError:
                work.add_done_callback(discard_abandoned_result)
                raise

        def show(challenge: dict[str, Any]) -> None:
            if session.cancel_requested:
                raise asyncio.CancelledError
            session.update(challenge)

        try:
            if session.cancel_requested:
                raise asyncio.CancelledError
            token = await approve(
                lambda: self._start_auth(portal, username),
                run,
                show,
                timeout=_APPROVAL_TIMEOUT,
                cancelled=lambda: session.cancel_requested,
            )
            if session.cancel_requested:
                raise asyncio.CancelledError
            if entry_id is None:
                session.token = token
            else:
                session.update({"status": "syncing"})
                await self._sync(entry_id, portal, token)
        except asyncio.CancelledError:
            session.update({"status": "cancelled"})
            raise
        except (
            Exception
        ) as err:  # vendor raises bare Exception with provider response bodies
            phase = session.snapshot["status"]
            if isinstance(err, TimeoutError) and phase != "syncing":
                if pending is not None and not pending.done():
                    # Do not permit a retry while a timed-out provider call still runs.
                    await asyncio.wait((pending,))
                session.update(
                    {"status": "cancelled" if session.cancel_requested else "expired"}
                )
                return
            if session.cancel_requested:
                session.update({"status": "cancelled"})
                return
            if phase == "syncing":
                reason = FailureReason.SYNC_FAILED
            elif isinstance(err, ApprovalFailed):
                reason = err.reason
            else:
                reason = FailureReason.APPROVAL_FAILED
            _LOGGER.warning(
                "%s MitID %s failed: %s (%s)",
                self.domain,
                phase,
                reason,
                type(err).__name__,
            )
            session.update({"status": "error", "reason": reason.value})
        else:
            session.update({"status": "done"})
        finally:
            session.cleanup = asyncio.get_running_loop().call_later(
                _SESSION_TTL, self.sessions.pop, key, None
            )

    def _qr_image_url(
        self, key: str, session: Session, refresh_token_id: str | None
    ) -> str | None:
        if len(session.snapshot.get("frames", [])) != 2:
            return None
        return async_sign_path(
            self.hass,
            f"{self.qr_path}/{key}/{session.revision}",
            timedelta(seconds=_APPROVAL_TIMEOUT),
            refresh_token_id=refresh_token_id,
        )

    def show_progress(
        self,
        flow: ConfigFlow,
        key: str,
        refresh_token_id: str | None,
        *,
        step_id: str = "mitid_wait",
        next_step_id: str = "mitid_result",
    ) -> ConfigFlowResult:
        """Show the current challenge using the flow's mitid_* translations."""
        session = self.sessions.get(key)
        if session is None or session.snapshot["status"] in _TERMINAL:
            return flow.async_show_progress_done(next_step_id=next_step_id)

        status = session.snapshot["status"]
        placeholders = None
        if status == "qr":
            if image_url := self._qr_image_url(key, session, refresh_token_id):
                placeholders = {"image_url": image_url}
            else:
                status = "starting"
        elif status == "otp":
            placeholders = {"code": session.snapshot["code"]}

        task = flow.async_get_progress_task()
        if task is None or task.done():
            task = self.hass.async_create_background_task(
                session.changed.wait(),
                f"Wait for the next {self.domain} MitID challenge",
            )
        return flow.async_show_progress(
            step_id=step_id,
            progress_action=f"mitid_{status}",
            description_placeholders=placeholders,
            progress_task=task,
        )

    @callback
    def async_register(self) -> None:
        """Register the admin-only QR view and domain-scoped websocket."""
        self.hass.http.register_view(MitIDQRView(self))

        @websocket_api.require_admin
        @websocket_api.websocket_command(
            {
                vol.Required("type"): f"{self.domain}/mitid",
                vol.Required("action"): vol.In(("list", "start", "status", "cancel")),
                vol.Optional("entry_id"): str,
                vol.Optional("username"): str,
                vol.Optional("session"): str,
            }
        )
        @callback
        def websocket_mitid(
            hass: HomeAssistant,
            connection: websocket_api.ActiveConnection,
            msg: dict[str, Any],
        ) -> None:
            action = msg["action"]
            if action == "list":
                result = dict(self._list_entries())
            elif action == "start":
                entry_id = msg.get("entry_id", "")
                portal = self._entry_portal(entry_id)
                if portal is None:
                    connection.send_error(
                        msg["id"], "not_found", "No MitID-enabled entry selected"
                    )
                    return
                try:
                    result = self.start(portal, msg.get("username", ""), entry_id)
                except HomeAssistantError as err:
                    connection.send_error(msg["id"], "cannot_start", str(err))
                    return
            elif action == "cancel":
                self.cancel(msg.get("session", ""))
                result = None
            else:
                key = msg.get("session", "")
                session = self.sessions.get(key)
                if session is None:
                    result = {"status": "expired"}
                elif session.snapshot["status"] == "qr":
                    image_url = self._qr_image_url(
                        key, session, connection.refresh_token_id
                    )
                    result = (
                        {"status": "qr", "image_url": image_url}
                        if image_url
                        else {"status": "starting"}
                    )
                else:
                    result = session.snapshot
            connection.send_result(msg["id"], result)

        websocket_api.async_register_command(self.hass, websocket_mitid)


class MitIDQRView(HomeAssistantView):
    """Render a short-lived two-frame challenge as a single animated image."""

    def __init__(self, login: MitIDLogin) -> None:
        self.url = f"{login.qr_path}/{{session_id}}/{{revision}}"
        self.name = f"api:{login.domain}:mitid:qr"
        self._login = login

    async def get(
        self, request: web.Request, session_id: str, revision: str
    ) -> web.Response:
        if not request[KEY_HASS_USER].is_admin:
            raise web.HTTPForbidden
        session = self._login.sessions.get(session_id)
        if (
            session is None
            or session.snapshot["status"] != "qr"
            or revision != str(session.revision)
        ):
            raise web.HTTPNotFound
        frames = session.snapshot.get("frames", [])
        if len(frames) != 2:
            raise web.HTTPNotFound

        image = ElementTree.Element(
            f"{{{_SVG}}}svg",
            {"width": "256", "height": "256", "viewBox": "0 0 256 256"},
        )
        for index, frame in enumerate(frames):
            qr = ElementTree.fromstring(frame)
            qr.set("width", "256")
            qr.set("height", "256")
            visibility = ("visible", "hidden") if index == 0 else ("hidden", "visible")
            qr.set("visibility", visibility[0])
            ElementTree.SubElement(
                qr,
                f"{{{_SVG}}}animate",
                attributeName="visibility",
                values=";".join(visibility),
                calcMode="discrete",
                dur="2s",
                repeatCount="indefinite",
            )
            image.append(qr)
        return web.Response(
            body=ElementTree.tostring(image),
            content_type="image/svg+xml",
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": "default-src 'none'",
            },
        )
