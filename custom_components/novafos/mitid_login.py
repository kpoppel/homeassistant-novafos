"""Novafos' adapter for user-initiated MitID approval."""

from __future__ import annotations

import logging
from pathlib import Path
import re
from urllib.parse import parse_qs, urlsplit

from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN, METHOD, MITID, PORTAL
from .mitid.home_assistant import MitIDLogin
from .mitid.kmd_mitid_auth import KMDMitIDAuthenticator
from .pynovafos.novafos import Novafos

_LOGGER = logging.getLogger(__name__)
PANEL = "novafos-mitid"
_HOST = "minforsyning-2.kmd.dk"


def portal_url(value: str) -> str:
    """Validate and canonicalize the public Min Forsyning tenant URL."""
    parsed = urlsplit(value.strip())
    query = parse_qs(parsed.query, keep_blank_values=True)
    plant = query.get("plant", [])
    utility = query.get("utility", ["0"])
    if (
        parsed.scheme != "https"
        or parsed.netloc != _HOST
        or parsed.path not in ("", "/")
        or len(plant) != 1
        or len(utility) != 1
        or not re.fullmatch(r"[0-9]{1,4}", plant[0])
        or not re.fullmatch(r"[0-9]{1,3}", utility[0])
    ):
        raise ValueError("Expected a Min Forsyning 2 URL with plant and utility")
    return f"https://{_HOST}/?plant={int(plant[0])}&utility={int(utility[0])}"


def _start_auth(portal: str, username: str) -> KMDMitIDAuthenticator:
    auth = KMDMitIDAuthenticator()
    auth.start_session(portal, username)
    return auth


def _mitid_entries(hass: HomeAssistant) -> dict[str, ConfigEntry]:
    return {
        entry.entry_id: entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.options.get(METHOD) == MITID
        and entry.entry_id in hass.data.get(DOMAIN, {})
    }


async def _sync_entries(
    hass: HomeAssistant, entry_id: str, portal: str, token: str
) -> None:
    entries = _mitid_entries(hass)
    if entry_id not in entries or entries[entry_id].options.get(PORTAL) != portal:
        raise HomeAssistantError(
            "The selected Novafos entry is no longer configured for this login"
        )
    api = Novafos(timezone=hass.config.time_zone)
    try:
        customers = await hass.async_add_executor_job(api.get_customers, token)
    finally:
        api.clear_access_token()
    customer_ids = {str(customer["Id"]) for customer in customers}
    if entries[entry_id].data.get("customer_id") not in customer_ids:
        raise HomeAssistantError("The MitID login cannot access the selected meter")
    failures = 0
    for candidate_id, entry in entries.items():
        if (
            entry.options.get(PORTAL) != portal
            or entry.data.get("customer_id") not in customer_ids
        ):
            continue
        runtime = hass.data[DOMAIN].get(candidate_id)
        if runtime is None:
            continue
        try:
            await runtime["coordinator"].async_sync_with_token(token)
        except HomeAssistantError:
            _LOGGER.warning(
                "MitID data refresh failed for Novafos entry %s", candidate_id
            )
            failures += 1
    if failures:
        raise HomeAssistantError("One or more Novafos meters could not be updated")


def create_mitid_login(hass: HomeAssistant) -> MitIDLogin:
    """Connect the shared approval UI to Novafos meter entries."""

    def entry_portal(entry_id: str) -> str | None:
        entry = _mitid_entries(hass).get(entry_id)
        portal = entry.options.get(PORTAL) if entry is not None else None
        return portal if isinstance(portal, str) else None

    return MitIDLogin(
        hass,
        DOMAIN,
        start_auth=_start_auth,
        list_entries=lambda: {
            key: entry.title for key, entry in _mitid_entries(hass).items()
        },
        entry_portal=entry_portal,
        sync=lambda entry_id, portal, token: _sync_entries(
            hass, entry_id, portal, token
        ),
    )


async def async_register_mitid(hass: HomeAssistant) -> None:
    """Serve the Novafos UI and register its MitID transport."""
    root = Path(__file__).parent
    url = f"/{DOMAIN}_static/mitid.js"
    await hass.http.async_register_static_paths(
        [
            StaticPathConfig(url, str(root / "mitid_panel.js"), False),
            StaticPathConfig(
                f"/{DOMAIN}_static/mitid-ui.js",
                str(root / "mitid" / "mitid_ui.js"),
                False,
            ),
        ]
    )
    login = create_mitid_login(hass)
    await login.async_register(PANEL, url)
    hass.data[PANEL] = login
