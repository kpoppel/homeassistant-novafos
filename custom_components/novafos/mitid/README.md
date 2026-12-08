# Reusing the MitID code

The [MitID approval loop](__init__.py) depends only on the Python standard library.
It takes a provider authenticator, an executor, and a challenge callback. The included `KMDMitIDAuthenticator`
supports the MitID app on KMD Min Forsyning 2 only and needs `beautifulsoup4`, `pycryptodome`, and `qrcode`.
For another provider, implement `AppAuthenticator` with that provider's supported sign-in flow. Raise
`ApprovalFailed` with a `FailureReason` for known approval failures; provider responses are not sent to the UI.

To reuse the Home Assistant pieces, copy the MitID package into your integration
and use your own domain. Keep the [upstream notices and licenses](NOTICE).

- **Backend:** Create a [MitIDLogin](home_assistant.py) with your blocking
  `start_auth(portal, username)` factory, `list_entries()` (entry IDs to labels), `entry_portal(entry_id)`
  (`None` for ineligible entries), and async `sync(entry_id, portal, token)`. The sync callback must check
  that the approved account can access the selected entry and must not persist the token. See the
  [Novafos adapter](../mitid_login.py) for static files and API registration.
- **Dashboard:** Serve the [shared JavaScript module](mitid_ui.js) and
  call `registerMitIDCard` from [a small wrapper](../mitid_card.js) with the same domain as the backend.
  The wrapper sets the card name, entry label, and
  optional status text. Use `custom:<domain>-mitid-card` with optional `title` and `config_entry_id`.
  QR challenges use the same signed animated image as onboarding.
- **Onboarding:** In your config flow, validate the provider selection, call `start(portal, username)` without
  an entry ID, and return `show_progress(flow, session_id, refresh_token_id)` from the wait step. Pass the
  initiating request's refresh token ID so the helper can sign the admin-only QR image URL. Copy the
  `mitid_starting`, `mitid_qr`, `mitid_otp`, and `mitid_verified` progress translations from the
  [Novafos strings](../strings.json). The result step can consume the token with
  `take_setup_token`; cancel the session on flow removal. Entry discovery and creation remain integration-specific.
