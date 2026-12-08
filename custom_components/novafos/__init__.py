"""The novafos integration."""

from __future__ import annotations

from .coordinator import NovafosUpdateCoordinator
from .services import async_setup_services

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv

from .const import DOMAIN, METHOD, MITID
from .mitid_login import MITID_LOGIN, async_register_mitid

# The Novafos integration - not on PyPi, just bundled here.
# Contrary to:
# https://developers.home-assistant.io/docs/creating_component_code_review#4-communication-with-devicesservices
from .pynovafos.novafos import Novafos

# Development help
import logging

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PLATFORMS: list[Platform] = [Platform.SENSOR]


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register the MitID UI, including before the first meter is configured."""
    await async_register_mitid(hass)
    return True


async def update_listener(hass: HomeAssistant, entry: ConfigEntry):
    """Handle options update.
    options are available at entry.options['']

    This code added because of reCAPTCHA login screen
    """
    _LOGGER.debug("Options updated for Novafos entry %s", entry.entry_id)
    # Ensure the coordinator picks up the updated token/options
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    # Update coordinator local copies from the stored entry options
    coordinator.access_token = entry.options.get("access_token", "")
    coordinator.access_token_date_updated = entry.options.get(
        "access_token_date_updated", ""
    )
    if entry.options.get(METHOD) != MITID:
        await coordinator.async_request_refresh()
    elif entry.options.get(
        "use_external_statistics", entry.data.get("use_external_statistics", True)
    ):
        await coordinator.async_backfill_external_statistics()


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Novafos from a config entry."""
    _LOGGER.debug(f"Novafos ConfigData: {entry.data}")

    # Use the coordinator which handles regular fetch of API data.
    api = Novafos(
        timezone=hass.config.time_zone,
        customer_id=entry.data.get("customer_id"),
        measurement_point_id=entry.data.get("measurement_point_id"),
    )
    coordinator = NovafosUpdateCoordinator(hass, api, entry)
    await coordinator.async_refresh()
    # This one repeats connecting to the API until first success.
    # NOTE: Disabled because of login screen reCAPTCHA - need a valid token to perform refresh.
    # await coordinator.async_config_entry_first_refresh()

    # Add the HomeAssistant specific API to the Novafos integration.
    # The Sensor entity in the integration will call function here to do its thing.
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = {"coordinator": coordinator}

    # NOTE: Added because of login screen reCAPTCHA:
    # Option to add a listener which is called whenever configuration options is changed on the integration
    entry.async_on_unload(entry.add_update_listener(update_listener))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    await async_setup_services(hass, coordinator)

    login = hass.data[MITID_LOGIN]
    if initial_token := login.take_initial_token(entry.unique_id):
        entry.async_create_background_task(
            hass,
            _async_initial_mitid_sync(coordinator, initial_token),
            f"Novafos initial MitID sync for {entry.entry_id}",
        )

    return True


async def _async_initial_mitid_sync(
    coordinator: NovafosUpdateCoordinator, token: str
) -> None:
    """Import MitID history without blocking entry setup."""
    try:
        await coordinator.async_sync_with_token(token)
    except HomeAssistantError:
        _LOGGER.warning(
            "Initial MitID sync failed for %s; use Sync with MitID to retry",
            coordinator.entry.entry_id,
        )


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id)

    return unload_ok


async def async_migrate_entry(hass, config_entry: ConfigEntry) -> bool:
    """Handle migration of setup entry data from one version to the next."""
    _LOGGER.info("Migrating from version %s", config_entry.version)

    if config_entry.version == 1:
        new = {**config_entry.options}
        # Data:
        # {'supplierid': '...', 'password': '...', 'username': '...', 'access_token': <string>, 'access_token_date_updated': <string (and hidden)>}
        new["access_token"] = ""
        new["access_token_date_updated"] = ""

        config_entry.version = 2
        hass.config_entries.async_update_entry(config_entry, options=new)

        _LOGGER.info("Migration to version %s successful", config_entry.version)

    if config_entry.version == 2:
        new = {**config_entry.options}
        data = {**config_entry.data}
        # Data:
        # {'supplierid': '...', 'password': '...', 'username': '...', 'access_token': <string>, 'access_token_date_updated': <string (and hidden)>,
        #  'login_method: <selection>, 'novafos_login_docker': <string>}
        #
        # username and password is migrated to options because they are not necessary when using the token login method.
        data["login_method"] = "Token based"  # default to token login
        new["container_url"] = "http://localhost:5000/novafos-token/"
        new["username"] = data.pop("username")
        new["password"] = data.pop("password")
        config_entry.version = 3
        hass.config_entries.async_update_entry(config_entry, options=new)
        hass.config_entries.async_update_entry(config_entry, data=data)

        _LOGGER.info("Migration to version %s successful", config_entry.version)

    if config_entry.version == 3:
        new = {**config_entry.options}
        data = {**config_entry.data}

        _LOGGER.debug(new)
        _LOGGER.debug(data)

        if "username" in new:
            del new["username"]
        if "password" in new:
            del new["password"]
        if "container_url" in new:
            del new["container_url"]
        if "supplierid" in data:
            del data["supplierid"]
        del data["login_method"]

        _LOGGER.debug("After:")
        _LOGGER.debug(new)
        _LOGGER.debug(data)

        hass.config_entries.async_update_entry(
            config_entry, data=data, options=new, version=4
        )

        _LOGGER.info("Migration to version %s successful", config_entry.version)

    return True
