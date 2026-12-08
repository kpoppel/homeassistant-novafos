"""MitID session and one-shot synchronization behavior."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from xml.etree import ElementTree

import pytest
from homeassistant.components.config.config_entries import (
    ConfigManagerFlowIndexView,
    ConfigManagerFlowResourceView,
)
from homeassistant.components.http.auth import async_sign_path
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.setup import async_setup_component

from custom_components.novafos.const import DOMAIN, METHOD, MITID, PORTAL
from custom_components.novafos.coordinator import NovafosUpdateCoordinator
from custom_components.novafos.mitid import ApprovalFailed, FailureReason, approve
from custom_components.novafos.mitid.home_assistant import MitIDLogin, Session
from custom_components.novafos.mitid.kmd_mitid_auth import (
    _CaptureCodeRedirectHandler,
    _check_auth_url,
    KMDMitIDAuthenticator,
    oidc_code_missing_error,
    portal_url,
)
from custom_components.novafos.mitid.mitid_browserclient import BrowserClient
from custom_components.novafos.mitid_login import (
    MITID_LOGIN,
    _sync_entries,
    async_register_mitid,
)

PORTAL_URL = "https://minforsyning-2.kmd.dk/?plant=378&utility=0"


async def execute(function, *args):
    return function(*args)


async def test_approval_publishes_qr_and_otp_but_not_token():
    frames = ["first", "second"]
    auth = Mock()
    auth.poll_once.side_effect = [
        {"status": "qr_ready", "qr_frames": frames},
        {"status": "otp_ready", "otp_code": "1234"},
        {"status": "completed"},
    ]
    auth.finalize_and_exchange_token.return_value = "temporary-token"
    updates = []
    assert await approve(lambda: auth, execute, updates.append) == "temporary-token"
    assert updates == [
        {"status": "qr", "frames": frames},
        {"status": "otp", "code": "1234"},
        {"status": "verified"},
    ]


async def test_declined_approval_does_not_exchange_a_token():
    auth = Mock()
    auth.poll_once.return_value = {"status": "error"}
    with pytest.raises(ApprovalFailed):
        await approve(lambda: auth, execute, Mock())
    auth.finalize_and_exchange_token.assert_not_called()


async def test_cancelled_approval_does_not_exchange_a_token():
    auth = Mock()
    auth.poll_once.return_value = {"status": "completed"}
    cancellation = Mock(side_effect=[False, True])
    with pytest.raises(asyncio.CancelledError):
        await approve(lambda: auth, execute, Mock(), cancelled=cancellation)
    auth.finalize_and_exchange_token.assert_not_called()


async def test_live_challenge_websocket_requires_admin(
    hass, hass_ws_client, hass_read_only_access_token
):
    admin = await hass_ws_client(hass)
    reader = await hass_ws_client(hass, access_token=hass_read_only_access_token)
    await async_register_mitid(hass)
    hass.data[MITID_LOGIN].sessions["fixture"] = Session(
        snapshot={"status": "otp", "code": "1234"}, token="not-for-the-frontend"
    )
    status_request = {
        "id": 1,
        "type": "novafos/mitid",
        "action": "status",
        "session": "fixture",
    }
    await admin.send_json(status_request)
    assert (await admin.receive_json())["result"] == {"status": "otp", "code": "1234"}
    await reader.send_json(status_request)
    assert (await reader.receive_json())["error"]["code"] == "unauthorized"


async def test_another_integration_can_register_and_sync_alongside_novafos(
    hass, hass_ws_client
):
    admin = await hass_ws_client(hass)
    await async_register_mitid(hass)
    auth = Mock()
    auth.poll_once.return_value = {"status": "completed"}
    auth.finalize_and_exchange_token.return_value = "one-shot-token"
    start_auth = Mock(return_value=auth)
    sync = AsyncMock()
    login = MitIDLogin(
        hass,
        "example",
        start_auth=start_auth,
        list_entries=lambda: {"account": "Example account"},
        entry_portal={"account": "provider-tenant"}.get,
        sync=sync,
    )
    login.async_register()

    async def command(domain, action, **fields):
        await admin.send_json_auto_id(
            {"type": f"{domain}/mitid", "action": action, **fields}
        )
        return await admin.receive_json()

    assert (await command("example", "list"))["result"] == {
        "account": "Example account"
    }
    assert (await command("novafos", "list"))["result"] == {}
    result = await command("example", "start", entry_id="missing", username="user")
    assert result["error"]["code"] == "not_found"
    key = (await command("example", "start", entry_id="account", username="user"))[
        "result"
    ]
    session = login.sessions[key]
    assert session.task is not None
    try:
        await session.task
        start_auth.assert_called_once_with("provider-tenant", "user")
        sync.assert_awaited_once_with("account", "provider-tenant", "one-shot-token")
        assert (await command("example", "status", session=key))["result"] == {
            "status": "done"
        }
        assert (await command("novafos", "status", session=key))["result"] == {
            "status": "expired"
        }
    finally:
        if session.cleanup:
            session.cleanup.cancel()


async def test_inline_qr_requires_signed_admin_access_and_expires_with_challenge(
    hass,
    hass_client_no_auth,
    hass_client,
    hass_ws_client,
    hass_read_only_access_token,
    enable_custom_integrations,
    mocker,
):
    assert await async_setup_component(hass, "websocket_api", {})
    mocker.patch(
        "custom_components.novafos.config_flow.async_setup_component",
        return_value=True,
    )
    await async_register_mitid(hass)
    hass.http.register_view(ConfigManagerFlowIndexView(hass.config_entries.flow))
    hass.http.register_view(ConfigManagerFlowResourceView(hass.config_entries.flow))
    start_qr = asyncio.Event()
    qr_published = asyncio.Event()
    approved = asyncio.Event()

    async def approve_in_app(start, run, publish, **kwargs):
        await start_qr.wait()
        publish(
            {
                "status": "qr",
                "frames": [
                    f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 2 2">'
                    f'<rect width="1" height="1" x="{index}"/></svg>'
                    for index in range(2)
                ],
            }
        )
        qr_published.set()
        await approved.wait()
        return "temporary-token"

    mocker.patch(
        "custom_components.novafos.mitid.home_assistant.approve",
        side_effect=approve_in_app,
    )
    api = mocker.patch("custom_components.novafos.config_flow.Novafos").return_value
    api.get_customers.return_value = [{"Id": 11}, {"Id": 22}]

    client = await hass_client_no_auth()
    module = await client.get("/novafos_static/mitid.js")
    assert module.status == 200
    shared_module = await client.get("/novafos_static/mitid-ui.js")
    assert shared_module.status == 200
    admin = await hass_client()
    index = "/api/config/config_entries/flow"
    initial = await (await admin.post(index, json={"handler": DOMAIN})).json()
    flow_url = f"{index}/{initial['flow_id']}"
    await admin.post(flow_url, json={METHOD: MITID})
    await admin.post(flow_url, json={"municipality": "furesoe"})
    started = await (
        await admin.post(flow_url, json={"mitid_username": "example"})
    ).json()
    assert started["type"] == "progress"
    assert started["progress_action"] == "mitid_starting"
    start_qr.set()
    await asyncio.wait_for(qr_published.wait(), 2)
    await hass.async_block_till_done()
    step = await (await admin.get(flow_url)).json()
    assert step["progress_action"] == "mitid_qr"
    url = step["description_placeholders"]["image_url"]
    path = url.split("?", 1)[0]
    assert path.startswith("/api/novafos/mitid/qr/")

    assert (await client.get(path)).status == 401
    refresh_token = hass.auth.async_validate_access_token(hass_read_only_access_token)
    assert refresh_token is not None
    reader_url = async_sign_path(
        hass, path, timedelta(minutes=1), refresh_token_id=refresh_token.id
    )
    assert (await client.get(reader_url)).status == 403
    response = await client.get(url)
    assert response.status == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.content_type == "image/svg+xml"
    image = ElementTree.fromstring(await response.read())
    assert [frame.get("values") for frame in image.findall(".//{*}animate")] == [
        "visible;hidden",
        "hidden;visible",
    ]

    login = hass.data[MITID_LOGIN]
    key, session = next(iter(login.sessions.items()))
    dashboard = await hass_ws_client(hass)
    await dashboard.send_json_auto_id(
        {"type": "novafos/mitid", "action": "status", "session": key}
    )
    challenge = (await dashboard.receive_json())["result"]
    assert set(challenge) == {"status", "image_url"}
    assert challenge["status"] == "qr"
    assert challenge["image_url"].split("?", 1)[0] == path
    dashboard_image = await client.get(challenge["image_url"])
    assert dashboard_image.status == 200
    assert await dashboard_image.read() == await response.read()

    approved.set()
    assert session.task is not None
    await session.task
    await hass.async_block_till_done()
    step = await (await admin.get(flow_url)).json()
    assert step["step_id"] == "address"
    assert (await client.get(url)).status == 404
    assert (await client.get(challenge["image_url"])).status == 404
    hass.config_entries.flow.async_abort(initial["flow_id"])
    assert session.token is None
    assert session.cleanup is not None
    session.cleanup.cancel()


@pytest.mark.parametrize("authenticated", [True, False])
async def test_coordinator_discards_one_shot_token(authenticated):
    api = Mock()
    api.authenticate_using_access_token.return_value = authenticated
    coordinator = SimpleNamespace(
        api=api,
        hass=SimpleNamespace(async_add_executor_job=execute),
        entry=SimpleNamespace(options={METHOD: MITID}, data={}),
        _sync_lock=asyncio.Lock(),
        _insert_statistics=AsyncMock(),
        _insert_external_hourly_statistics=AsyncMock(),
        async_set_updated_data=Mock(),
    )

    async def update(*args, **kwargs):
        return await NovafosUpdateCoordinator._async_update_with_token(
            coordinator, *args, **kwargs
        )

    coordinator._async_update_with_token = update
    if authenticated:
        await NovafosUpdateCoordinator.async_sync_with_token(
            coordinator, "temporary-token"
        )
    else:
        with pytest.raises(UpdateFailed):
            await NovafosUpdateCoordinator.async_sync_with_token(
                coordinator, "temporary-token"
            )
    assert coordinator.async_set_updated_data.call_count == int(authenticated)
    assert coordinator._insert_statistics.await_count == int(authenticated)
    api.clear_access_token.assert_called_once()


async def test_one_login_syncs_accessible_mitid_meters_only(mocker):
    entries = [
        SimpleNamespace(entry_id=key, data={"customer_id": customer}, options=options)
        for key, customer, options in [
            ("main", "11", {METHOD: MITID, PORTAL: PORTAL_URL}),
            ("second", "22", {METHOD: MITID, PORTAL: PORTAL_URL}),
            ("unrelated", "33", {METHOD: MITID, PORTAL: PORTAL_URL}),
            ("manual", "11", {}),
        ]
    ]
    runtimes = {
        entry.entry_id: {
            "coordinator": SimpleNamespace(async_sync_with_token=AsyncMock())
        }
        for entry in entries
    }
    hass = SimpleNamespace(
        config=SimpleNamespace(time_zone="Europe/Copenhagen"),
        config_entries=SimpleNamespace(async_entries=lambda _: entries),
        async_add_executor_job=execute,
        data={DOMAIN: runtimes},
    )
    api = mocker.patch("custom_components.novafos.mitid_login.Novafos").return_value
    api.get_customers.return_value = [{"Id": 11}, {"Id": 22}]
    await _sync_entries(hass, "main", PORTAL_URL, "temporary-token")
    for key in ("main", "second"):
        runtimes[key]["coordinator"].async_sync_with_token.assert_awaited_once_with(
            "temporary-token"
        )
    for key in ("unrelated", "manual"):
        runtimes[key]["coordinator"].async_sync_with_token.assert_not_awaited()
    api.clear_access_token.assert_called_once()


def test_portal_is_canonical_and_rejects_untrusted_or_ambiguous_urls():
    assert portal_url("https://minforsyning-2.kmd.dk/?plant=0378") == PORTAL_URL
    with pytest.raises(ValueError):
        portal_url("https://minforsyning-2.kmd.dk.example.org/?plant=378")
    with pytest.raises(ValueError):
        portal_url(f"{PORTAL_URL}&plant=1")


def test_provider_uses_min_forsyning_directly_and_does_not_discover_other_portals():
    auth = KMDMitIDAuthenticator()
    auth.session.get = Mock(side_effect=ApprovalFailed)
    with pytest.raises(ValueError):
        auth.start_session("https://another-utility.example/?plant=378", "user")
    auth.session.get.assert_not_called()

    with pytest.raises(ApprovalFailed):
        auth.start_session("https://minforsyning-2.kmd.dk/?plant=378&utility=4", "user")
    request = auth.session.get.call_args
    assert request.args == ("https://easy-energy-identity.kmd.dk/oidc/authorize",)
    assert request.kwargs["params"]["utility"] == "0378004"
    assert request.kwargs["params"]["login_type"] == "mf"


def test_provider_classifies_unknown_user_without_response_details():
    session = Mock()
    session.get.return_value.status_code = 200
    session.get.return_value.json.return_value = {
        "brokerSecurityContext": "context",
        "serviceProviderName": "Novafos",
        "referenceTextHeader": "",
        "referenceTextBody": "",
    }
    session.put.return_value.status_code = 400
    session.put.return_value.json.return_value = {
        "errorCode": "control.identity_not_found",
        "detail": "private provider details",
    }
    client = BrowserClient("client", "session", session)
    with pytest.raises(ApprovalFailed) as err:
        client.identify_as_user_and_get_available_authenticators("example")
    assert err.value.reason is FailureReason.USER_NOT_FOUND
    assert str(err.value) == FailureReason.USER_NOT_FOUND


@pytest.mark.parametrize("sync_fails", [False, True])
async def test_session_publishes_safe_failure_reason(hass, sync_fails):
    auth = Mock()
    auth.poll_once.return_value = {"status": "completed"}
    auth.finalize_and_exchange_token.return_value = "temporary-token"
    start = Mock(return_value=auth)
    sync = AsyncMock(side_effect=HomeAssistantError("private provider details"))
    if sync_fails:
        reason = FailureReason.SYNC_FAILED
    else:
        reason = FailureReason.PORTAL_SETUP_REQUIRED
        start.side_effect = oidc_code_missing_error(
            "https://identity.kmd.dk/Identity/Account/Register",
            '<form><h1>Create an account</h1><input type="email"></form>',
        )
        assert start.side_effect.reason == reason
    login = MitIDLogin(
        hass,
        DOMAIN,
        start_auth=start,
        list_entries=dict,
        entry_portal=lambda _: PORTAL_URL,
        sync=sync,
    )
    session = login.sessions[login.start(PORTAL_URL, "user", "meter")]
    assert session.task is not None
    await session.task
    try:
        assert session.snapshot == {"status": "error", "reason": reason.value}
        assert session.token is None
    finally:
        if session.cleanup:
            session.cleanup.cancel()


def test_oidc_code_must_match_the_callback_and_state():
    handler = _CaptureCodeRedirectHandler()
    handler.callback_url = "https://minforsyning-2.kmd.dk/login"
    handler.state = "expected"
    assert not handler.capture("https://example.org/login?state=expected&code=test")
    with pytest.raises(RuntimeError):
        handler.capture(f"{handler.callback_url}?state=wrong&code=test")
    assert handler.capture(f"{handler.callback_url}?state=expected&code=test")
    assert handler.oidc_code == "test"


def test_nemlogin_broker_is_allowed_only_over_https_on_its_real_host():
    _check_auth_url("https://login.nemlog-in.dk/")
    with pytest.raises(RuntimeError):
        _check_auth_url("http://login.nemlog-in.dk/")
    with pytest.raises(RuntimeError):
        _check_auth_url("https://login.nemlog-in.dk.example.org/")
