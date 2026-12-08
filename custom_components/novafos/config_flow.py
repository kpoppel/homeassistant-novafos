"""Config flow for Novafos integration."""

from __future__ import annotations

from typing import Any
from datetime import datetime

import voluptuous as vol

from .const import DOMAIN

from homeassistant.core import callback
from homeassistant.config_entries import ConfigFlowResult
from homeassistant import config_entries
from homeassistant.components.http.auth import (
    KEY_HASS_REFRESH_TOKEN_ID,
    current_request,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.const import CONF_NAME
from homeassistant.helpers.selector import SelectSelector, SelectSelectorConfig
from homeassistant.setup import async_setup_component

from .const import DEFAULT_NAME, MANUAL, METHOD, MITID, PORTAL
from .mitid import FailureReason
from .mitid.home_assistant import MitIDLogin
from .mitid.kmd_mitid_auth import portal_url
from .mitid_login import MITID_LOGIN
from .pynovafos.novafos import HTTPFailed, LoginFailed, Novafos

import logging

_LOGGER = logging.getLogger(__name__)

AUTH_METHOD = SelectSelector(
    SelectSelectorConfig(options=[MANUAL, MITID], translation_key=METHOD)
)

# (plant, utility) pairs from the Novafos billing page and supplier login links.
_PORTAL_TENANTS = {
    "alleroed": (642, 0),
    "ballerup": (378, 0),
    "egedal": (378, 0),
    "furesoe": (378, 0),
    "frederikssund": (642, 0),
    "gentofte": (676, 0),
    "gladsaxe": (676, 0),
    "hoersholm": (378, 0),
    "rudersdal": (642, 0),
    "fredensborg": (62, 0),
    "broenderslev_forsyning": (682, 0),
    "energi_ikast": (464, 0),
    "nyborg_forsyning": (120, 0),
    "samn_forsyning": (654, 0),
    "silkeborg_forsyning": (179, 1),
    "vand_og_affald": (640, 0),
    "vandmiljoe_randers": (646, 3),
}
_MUNICIPALITY = "municipality"
_MANUAL_PORTAL = "manual_portal"
_MITID_MUNICIPALITY = SelectSelector(
    SelectSelectorConfig(
        options=[*_PORTAL_TENANTS, _MANUAL_PORTAL],
        translation_key=_MUNICIPALITY,
    )
)


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for novafos."""

    VERSION = 4
    MINOR_VERSION = 0

    data: dict[str, Any]
    options: dict[str, Any]
    _mitid_session: str | None = None
    _mitid_refresh_token_id: str | None = None
    _mitid_municipality_portal: str | None = None

    @property
    def _mitid_login(self) -> MitIDLogin:
        return self.hass.data[MITID_LOGIN]

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        # Setup a name for the integration instance
        data_schema = {
            vol.Optional(CONF_NAME, default=DEFAULT_NAME): str,
            vol.Optional("use_external_statistics", default=True): bool,
            vol.Optional(METHOD, default=MITID): AUTH_METHOD,
        }

        # First run - present dialog:
        if user_input is None:
            return self.async_show_form(
                step_id="user", data_schema=vol.Schema(data_schema)
            )

        self.data = {key: value for key, value in user_input.items() if key != METHOD}
        self.options = {METHOD: user_input.get(METHOD, MITID)}
        if self.options[METHOD] == MITID:
            return await self.async_step_mitid_municipality()
        return await self.async_step_manual_token_flow()

    async def async_step_mitid_municipality(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose a Min Forsyning portal or enter its URL manually."""
        if user_input is not None:
            selection = user_input[_MUNICIPALITY]
            if selection == _MANUAL_PORTAL:
                self._mitid_municipality_portal = None
            else:
                plant, utility = _PORTAL_TENANTS[selection]
                self._mitid_municipality_portal = (
                    f"https://minforsyning-2.kmd.dk/?plant={plant}&utility={utility}"
                )
            return await self.async_step_mitid_start()
        return self.async_show_form(
            step_id="mitid_municipality",
            data_schema=vol.Schema({vol.Required(_MUNICIPALITY): _MITID_MUNICIPALITY}),
        )

    async def async_step_mitid_start(
        self, user_input: dict[str, Any] | None = None, *, error: str | None = None
    ) -> ConfigFlowResult:
        """Collect the user ID and a tenant URL only if entered manually."""
        if user_input is not None:
            try:
                portal = portal_url(
                    self._mitid_municipality_portal or user_input[PORTAL]
                )
            except ValueError:
                error = "invalid_portal"
            else:
                if not user_input["mitid_username"].strip():
                    error = "invalid_auth"
                elif not await async_setup_component(self.hass, DOMAIN, {}):
                    error = "cannot_connect"
                else:
                    try:
                        self._mitid_session = self._mitid_login.start(
                            portal, user_input["mitid_username"]
                        )
                    except HomeAssistantError:
                        error = "mitid_busy"
                    else:
                        request = current_request.get()
                        self._mitid_refresh_token_id = (
                            request.get(KEY_HASS_REFRESH_TOKEN_ID)
                            if request is not None
                            else None
                        )
                        self.options[PORTAL] = portal
                        return await self.async_step_mitid_wait()
        data_schema: dict[vol.Required, type[str] | vol.All] = {}
        if self._mitid_municipality_portal is None:
            data_schema[vol.Required(PORTAL, default=self.options.get(PORTAL, ""))] = (
                str
            )
        data_schema[vol.Required("mitid_username")] = vol.All(
            str, vol.Length(min=1, max=128)
        )
        return self.async_show_form(
            step_id="mitid_start",
            data_schema=vol.Schema(data_schema),
            errors={"base": error} if error else {},
        )

    async def async_step_mitid_wait(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Display each challenge as the provider updates it."""
        assert self._mitid_session is not None
        return self._mitid_login.show_progress(
            self, self._mitid_session, self._mitid_refresh_token_id
        )

    async def async_step_mitid_result(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Discover addresses after approval, or let the user retry."""
        assert self._mitid_session is not None
        token = self._mitid_login.setup_token(self._mitid_session)
        if token is not None:
            error = await self._async_get_customers(token, one_shot=True)
            if error is None:
                return await self.async_step_address()
        else:
            session = self._mitid_login.sessions.get(self._mitid_session)
            error = "mitid_retry"
            if session is not None and session.snapshot["status"] == "error":
                error = {
                    FailureReason.USER_NOT_FOUND: "mitid_user_not_found",
                    FailureReason.PORTAL_SETUP_REQUIRED: "mitid_portal_setup_required",
                }.get(session.snapshot.get("reason"), "mitid_failed")
        self._mitid_login.cancel(self._mitid_session)
        self._mitid_session = None
        return await self.async_step_mitid_start(error=error)

    @callback
    def async_remove(self) -> None:
        """Cancel an unfinished MitID session when setup closes."""
        if self._mitid_session is not None:
            self._mitid_login.cancel(self._mitid_session)

    async def _async_get_customers(self, token: str, *, one_shot: bool) -> str | None:
        self._api = Novafos(timezone=self.hass.config.time_zone)
        try:
            customers = await self.hass.async_add_executor_job(
                self._api.get_customers, token
            )
            self._customers = {str(customer["Id"]): customer for customer in customers}
        except LoginFailed:
            return "invalid_auth"
        except (HTTPFailed, KeyError, TypeError):
            return "cannot_connect"
        finally:
            if one_shot:
                self._api.clear_access_token()
        return None if self._customers else "no_addresses"

    async def async_step_manual_token_flow(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Validate a token and discover the available addresses."""
        errors = {}
        if user_input is not None:
            error = await self._async_get_customers(
                user_input["access_token"], one_shot=False
            )
            if error is None:
                self.options["access_token"] = user_input["access_token"]
                self.options["access_token_date_updated"] = datetime.now().strftime(
                    "%Y-%m-%dT%H:%M:%S"
                )
                return await self.async_step_address()
            errors["base"] = error
        return self.async_show_form(
            step_id="manual_token_flow",
            data_schema=vol.Schema({vol.Required("access_token"): str}),
            errors=errors,
        )

    async def async_step_address(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select an address, automatically selecting the only address."""
        errors = {}
        if user_input is None and len(self._customers) == 1:
            user_input = {"customer_id": next(iter(self._customers))}
        if user_input is not None:
            customer_id = user_input["customer_id"]
            if customer_id not in self._customers:
                errors["base"] = "invalid_address"
            else:
                one_shot = self.options.get(METHOD) == MITID
                args: tuple[str, ...] = (customer_id,)
                if one_shot:
                    assert self._mitid_session is not None
                    token = self._mitid_login.setup_token(self._mitid_session)
                    if token is None:
                        return await self.async_step_mitid_start(error="mitid_retry")
                    args = (customer_id, token)
                try:
                    meters = await self.hass.async_add_executor_job(
                        self._api.get_meters, *args
                    )
                except LoginFailed:
                    if one_shot:
                        self._mitid_login.cancel(self._mitid_session)
                        return await self.async_step_mitid_start(error="invalid_auth")
                    return self.async_show_form(
                        step_id="manual_token_flow",
                        data_schema=vol.Schema({vol.Required("access_token"): str}),
                        errors={"base": "invalid_auth"},
                    )
                except HTTPFailed:
                    errors["base"] = "cannot_connect"
                else:
                    self._meters = {
                        str(meter["MeasurementPointId"]): meter for meter in meters
                    }
                    if self._meters:
                        customer = self._customers[customer_id]
                        self.data["customer_id"] = customer_id
                        self.data["address"] = (
                            customer.get("StreetAddress") or customer_id
                        )
                        return await self.async_step_metering()
                    errors["base"] = "no_meters"
                finally:
                    if one_shot:
                        self._api.clear_access_token()
        addresses = {
            customer_id: ", ".join(
                str(part)
                for part in (
                    customer.get("StreetAddress"),
                    customer.get("City"),
                    customer.get("Number"),
                )
                if part is not None and part != ""
            )
            or customer_id
            for customer_id, customer in self._customers.items()
        }
        return self.async_show_form(
            step_id="address",
            data_schema=vol.Schema({vol.Required("customer_id"): vol.In(addresses)}),
            errors=errors,
        )

    async def async_step_metering(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select one water or heating measurement point."""
        errors = {}
        if user_input is None and len(self._meters) == 1:
            user_input = {"measurement_point_id": next(iter(self._meters))}
        if user_input is not None:
            measurement_point_id = user_input["measurement_point_id"]
            if measurement_point_id not in self._meters:
                errors["base"] = "invalid_meter"
            else:
                meter = self._meters[measurement_point_id]
                unique_id = f"{self.data['customer_id']}_{measurement_point_id}"
                await self.async_set_unique_id(unique_id)
                self._abort_if_unique_id_configured()
                if self.options.get(METHOD) == MITID:
                    assert self._mitid_session is not None
                    token = self._mitid_login.take_setup_token(self._mitid_session)
                    if token is None:
                        return await self.async_step_mitid_start(error="mitid_retry")
                    self._mitid_login.stage_initial_token(unique_id, token)
                self.data["measurement_point_id"] = measurement_point_id
                self.data["meter_type"] = meter["type"]
                return self.async_create_entry(
                    title=f"{self.data['name']}: {self.data['address']} ({meter['type']})",
                    data=self.data,
                    options=self.options,
                )
        meters = {
            point_id: f"{meter['type'].title()} ({point_id})"
            for point_id, meter in self._meters.items()
        }
        return self.async_show_form(
            step_id="metering",
            data_schema=vol.Schema(
                {vol.Required("measurement_point_id"): vol.In(meters)}
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        """Get the options flow for this handler."""
        return OptionsFlowHandler(config_entry)

    # def async_step_reconfigure(self, user_input: Optional[Dict[str, Any]] = None) -> FlowResult:
    #    pass


class OptionsFlowHandler(config_entries.OptionsFlow):
    """Handle an option flow.  This is the flow when reconfiguring after adding the integration"""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        """Initialize options flow."""
        self._config_entry = config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle options flow."""

        current_method = self._config_entry.options.get(METHOD, MANUAL)
        errors = {}
        if user_input is not None and user_input.get(METHOD) == MITID:
            mitid_options = {
                key: value
                for key, value in user_input.items()
                if key not in {"access_token", "access_token_date_updated", PORTAL}
            }
            if current_method != MITID:
                self._mitid_options = mitid_options
                return await self.async_step_mitid_settings()
            try:
                mitid_options[PORTAL] = portal_url(
                    user_input.get(PORTAL, self._config_entry.options[PORTAL])
                )
            except ValueError:
                errors["base"] = "invalid_portal"
            else:
                return self.async_create_entry(title="", data=mitid_options)

        if user_input is None or errors:
            # Default to empty string.  This is used to make sure we can detect reasonable changes
            # to avoid hitting the API with bad data.
            data_schema = {
                vol.Optional(METHOD, default=current_method): AUTH_METHOD,
                vol.Optional("access_token", default=""): str,
                vol.Optional(
                    "use_external_statistics",
                    default=self._config_entry.options.get(
                        "use_external_statistics",
                        self._config_entry.data.get("use_external_statistics", True),
                    ),
                ): bool,
            }
            if current_method == MITID:
                data_schema[
                    vol.Optional(PORTAL, default=self._config_entry.options[PORTAL])
                ] = str
            schema = vol.Schema(data_schema)
            if user_input is not None:
                schema = self.add_suggested_values_to_schema(schema, user_input)
            return self.async_show_form(
                step_id="init", data_schema=schema, errors=errors
            )

        user_input.pop(PORTAL, None)
        if user_input.get("access_token"):
            user_input["access_token_date_updated"] = datetime.now().strftime(
                "%Y-%m-%dT%H:%M:%S"
            )
        else:
            user_input["access_token"] = self._config_entry.options.get(
                "access_token", ""
            )
            user_input["access_token_date_updated"] = self._config_entry.options.get(
                "access_token_date_updated", ""
            )
        return self.async_create_entry(title="", data=user_input)

    async def async_step_mitid_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect the portal when switching from manual tokens to MitID."""
        errors = {}
        if user_input is not None:
            try:
                self._mitid_options[PORTAL] = portal_url(user_input[PORTAL])
            except ValueError:
                errors["base"] = "invalid_portal"
            else:
                return self.async_create_entry(title="", data=self._mitid_options)
        return self.async_show_form(
            step_id="mitid_settings",
            data_schema=vol.Schema({vol.Required(PORTAL): str}),
            errors=errors,
        )


class CannotConnect(HomeAssistantError):
    """Error to indicate we cannot connect."""


class InvalidAuth(HomeAssistantError):
    """Error to indicate there is invalid auth."""
