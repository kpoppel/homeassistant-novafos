"""Address and measurement-point selection tests."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.novafos.config_flow import ConfigFlow, OptionsFlowHandler
from custom_components.novafos.const import MANUAL, METHOD, MITID, PORTAL
from custom_components.novafos.mitid.home_assistant import Session
from custom_components.novafos.mitid_login import MITID_LOGIN, create_mitid_login
from custom_components.novafos.pynovafos.novafos import HTTPFailed, LoginFailed
from homeassistant.data_entry_flow import AbortFlow


@pytest.mark.parametrize(
    ("portal_input", "expected_portal"),
    [
        ({}, "https://minforsyning-2.kmd.dk/?plant=378&utility=0"),
        (
            {PORTAL: "https://minforsyning-2.kmd.dk/?plant=0642"},
            "https://minforsyning-2.kmd.dk/?plant=642&utility=0",
        ),
    ],
)
async def test_mitid_options_save_in_one_step(portal_input, expected_portal):
    portal = "https://minforsyning-2.kmd.dk/?plant=378&utility=0"
    flow = OptionsFlowHandler(
        SimpleNamespace(options={METHOD: MITID, PORTAL: portal}, data={})
    )

    form = await flow.async_step_init()
    assert form["data_schema"]({})[PORTAL] == portal
    result = await flow.async_step_init(
        {METHOD: MITID, "use_external_statistics": False, **portal_input}
    )
    assert result["type"] == "create_entry"
    assert result["data"] == {
        METHOD: MITID,
        PORTAL: expected_portal,
        "use_external_statistics": False,
    }


async def test_mitid_options_reject_invalid_portal_in_place():
    flow = OptionsFlowHandler(
        SimpleNamespace(
            options={
                METHOD: MITID,
                PORTAL: "https://minforsyning-2.kmd.dk/?plant=378&utility=0",
            },
            data={},
        )
    )
    result = await flow.async_step_init(
        {METHOD: MITID, PORTAL: "invalid", "use_external_statistics": False}
    )
    assert result["step_id"] == "init"
    assert result["errors"] == {"base": "invalid_portal"}


@pytest.fixture
def flow(mocker):
    api = mocker.patch("custom_components.novafos.config_flow.Novafos").return_value
    api.get_customers.return_value = [
        {"Id": 11, "Number": 101, "StreetAddress": "First Street 1"},
        {"Id": 22, "Number": 202, "StreetAddress": "Second Street 2"},
    ]
    api.get_meters.return_value = [
        {"type": "water", "MeasurementPointId": 1001},
        {"type": "heating", "MeasurementPointId": 1002},
    ]

    async def execute(function, *args):
        return function(*args)

    instance = ConfigFlow()
    instance.hass = SimpleNamespace(
        config=SimpleNamespace(time_zone="Europe/Copenhagen"),
        async_add_executor_job=execute,
        async_create_background_task=lambda coroutine, name: asyncio.create_task(
            coroutine, name=name
        ),
    )
    instance.async_show_form = Mock(
        side_effect=lambda **kwargs: {"type": "form", **kwargs}
    )
    instance.async_create_entry = Mock(
        side_effect=lambda **kwargs: {"type": "create_entry", **kwargs}
    )
    instance.async_show_progress = Mock(
        side_effect=lambda **kwargs: {"type": "progress", **kwargs}
    )
    instance.async_show_progress_done = Mock(
        side_effect=lambda **kwargs: {"type": "progress_done", **kwargs}
    )
    instance.async_set_unique_id = AsyncMock()
    instance._abort_if_unique_id_configured = Mock()
    instance.data = {"name": "Novafos"}
    instance.options = {}
    return instance, api


@pytest.mark.asyncio
async def test_initial_setup_defaults_to_mitid(flow):
    instance, _api = flow
    result = await instance.async_step_user()
    defaults = result["data_schema"]({})
    assert defaults["use_external_statistics"] is True
    assert defaults.pop(METHOD) == MITID
    assert (await instance.async_step_user(defaults))["step_id"] == "mitid_municipality"


@pytest.mark.asyncio
async def test_address_then_metering(flow):
    instance, api = flow
    result = await instance.async_step_manual_token_flow({"access_token": "token"})
    assert result["step_id"] == "address"
    result = await instance.async_step_address({"customer_id": "22"})
    api.get_meters.assert_called_once_with("22")
    assert result["step_id"] == "metering"
    result = await instance.async_step_metering({"measurement_point_id": "1002"})
    assert result["type"] == "create_entry"
    assert result["data"]["customer_id"] == "22"
    assert result["data"]["measurement_point_id"] == "1002"
    assert result["data"]["meter_type"] == "heating"
    assert result["options"]["access_token"] == "token"
    instance.async_set_unique_id.assert_awaited_once_with("22_1002")


@pytest.mark.asyncio
async def test_single_address_is_automatically_selected(flow):
    instance, api = flow
    api.get_customers.return_value = api.get_customers.return_value[:1]
    result = await instance.async_step_manual_token_flow({"access_token": "token"})
    assert result["step_id"] == "metering"
    assert instance.data["customer_id"] == "11"
    api.get_meters.assert_called_once_with("11")


@pytest.mark.asyncio
async def test_single_address_and_meter_are_automatically_selected(flow):
    instance, api = flow
    api.get_customers.return_value = api.get_customers.return_value[:1]
    api.get_meters.return_value = api.get_meters.return_value[:1]
    result = await instance.async_step_manual_token_flow({"access_token": "token"})
    assert result["type"] == "create_entry"
    assert result["data"]["measurement_point_id"] == "1001"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "message"),
    [(LoginFailed(), "invalid_auth"), (HTTPFailed(), "cannot_connect")],
)
async def test_token_errors_allow_retry(flow, error, message):
    instance, api = flow
    api.get_customers.side_effect = error
    result = await instance.async_step_manual_token_flow({"access_token": "token"})
    assert result["step_id"] == "manual_token_flow"
    assert result["errors"] == {"base": message}


@pytest.mark.asyncio
async def test_no_addresses(flow):
    instance, api = flow
    api.get_customers.return_value = []
    result = await instance.async_step_manual_token_flow({"access_token": "token"})
    assert result["errors"] == {"base": "no_addresses"}


@pytest.mark.asyncio
async def test_no_meters_allows_another_address(flow):
    instance, api = flow
    await instance.async_step_manual_token_flow({"access_token": "token"})
    api.get_meters.return_value = []
    result = await instance.async_step_address({"customer_id": "22"})
    assert result["step_id"] == "address"
    assert result["errors"] == {"base": "no_meters"}


@pytest.mark.asyncio
async def test_duplicate_meter_aborts_instead_of_creating_entry(flow):
    instance, api = flow
    await instance.async_step_manual_token_flow({"access_token": "token"})
    await instance.async_step_address({"customer_id": "22"})
    instance._abort_if_unique_id_configured.side_effect = AbortFlow(
        "already_configured"
    )
    with pytest.raises(AbortFlow):
        await instance.async_step_metering({"measurement_point_id": "1002"})
    instance.async_create_entry.assert_not_called()


@pytest.mark.asyncio
async def test_four_entries_with_same_name_have_distinct_identities(flow):
    instance, api = flow
    identities = set()
    for customer_id in ("11", "22"):
        for point_id in ("1001", "1002"):
            result = await instance.async_step_user({"name": "Novafos", METHOD: MANUAL})
            assert result["step_id"] == "manual_token_flow"
            await instance.async_step_manual_token_flow({"access_token": "token"})
            await instance.async_step_address({"customer_id": customer_id})
            await instance.async_step_metering({"measurement_point_id": point_id})
            identities.add(instance.async_set_unique_id.call_args.args[0])
    assert len(identities) == 4


@pytest.mark.asyncio
async def test_token_expiring_during_meter_discovery_allows_retry(flow):
    instance, api = flow
    await instance.async_step_manual_token_flow({"access_token": "token"})
    api.get_meters.side_effect = LoginFailed()
    result = await instance.async_step_address({"customer_id": "22"})
    assert result["step_id"] == "manual_token_flow"
    assert result["errors"] == {"base": "invalid_auth"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("selection", "plant", "utility"),
    [
        ("alleroed", 642, 0),
        ("furesoe", 378, 0),
        ("gladsaxe", 676, 0),
        ("fredensborg", 62, 0),
        ("silkeborg_forsyning", 179, 1),
        ("vandmiljoe_randers", 646, 3),
    ],
)
async def test_mitid_setup_uses_one_token_without_saving_it(
    flow, mocker, selection, plant, utility
):
    instance, api = flow
    login = create_mitid_login(instance.hass)
    instance.hass.data = {MITID_LOGIN: login}
    mocker.patch(
        "custom_components.novafos.config_flow.async_setup_component",
        return_value=True,
    )
    mocker.patch.object(login, "start", return_value="test-session")
    session = Session()
    login.sessions["test-session"] = session
    result = await instance.async_step_user({"name": "Novafos", METHOD: MITID})
    assert result["step_id"] == "mitid_municipality"
    portal_choice = result["data_schema"]({"municipality": selection})
    result = await instance.async_step_mitid_municipality(portal_choice)
    assert result["step_id"] == "mitid_start"
    portal = f"https://minforsyning-2.kmd.dk/?plant={plant}&utility={utility}"
    credentials = result["data_schema"]({"mitid_username": "example-user"})
    assert PORTAL not in credentials
    result = await instance.async_step_mitid_start(credentials)
    login.start.assert_called_once_with(portal, "example-user")
    assert result["progress_action"] == "mitid_starting"
    session.update({"status": "otp", "code": "001234"})
    await result["progress_task"]
    result = await instance.async_step_mitid_wait()
    assert result["progress_action"] == "mitid_otp"
    assert result["description_placeholders"] == {"code": "001234"}
    session.token = "one-shot-token"
    session.update({"status": "done"})
    await result["progress_task"]
    assert (await instance.async_step_mitid_wait())["next_step_id"] == "mitid_result"
    assert (await instance.async_step_mitid_result())["step_id"] == "address"
    await instance.async_step_address({"customer_id": "11"})
    result = await instance.async_step_metering({"measurement_point_id": "1002"})
    assert result["options"] == {METHOD: MITID, PORTAL: portal}
    assert "mitid_username" not in result["data"]
    assert login.take_initial_token("11_1002") == "one-shot-token"
    assert login.take_initial_token("11_1002") is None
    api.get_customers.assert_called_once_with("one-shot-token")
    api.get_meters.assert_called_once_with("11", "one-shot-token")


@pytest.mark.asyncio
async def test_mitid_manual_portal_fallback_preserves_url_validation(flow, mocker):
    instance, _api = flow
    session = Session()
    login = create_mitid_login(instance.hass)
    login.sessions["test-session"] = session
    mocker.patch.object(login, "start", return_value="test-session")
    instance.hass.data = {MITID_LOGIN: login}
    mocker.patch(
        "custom_components.novafos.config_flow.async_setup_component",
        return_value=True,
    )
    result = await instance.async_step_user({"name": "Novafos", METHOD: MITID})
    result = await instance.async_step_mitid_municipality(
        result["data_schema"]({"municipality": "manual_portal"})
    )
    result = await instance.async_step_mitid_start(
        result["data_schema"]({PORTAL: "https://example.com", "mitid_username": "user"})
    )
    assert result["errors"] == {"base": "invalid_portal"}
    login.start.assert_not_called()
    result = await instance.async_step_mitid_start(
        result["data_schema"](
            {
                PORTAL: "https://minforsyning-2.kmd.dk/?plant=123&utility=4",
                "mitid_username": "user",
            }
        )
    )
    assert result["step_id"] == "mitid_wait"
    login.start.assert_called_once_with(
        "https://minforsyning-2.kmd.dk/?plant=123&utility=4", "user"
    )
    session.update({"status": "error"})
    await result["progress_task"]
    assert (await instance.async_step_mitid_wait())["next_step_id"] == "mitid_result"
    result = await instance.async_step_mitid_result()
    assert result["step_id"] == "mitid_start"
    assert result["errors"] == {"base": "mitid_failed"}
