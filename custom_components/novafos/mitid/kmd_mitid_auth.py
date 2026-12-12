"""MitID app authentication for KMD Min Forsyning 2."""

from __future__ import annotations

import base64
import binascii
import hashlib
import html as html_mod
import http.cookiejar
import io
import json
import logging
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

import qrcode
import qrcode.image.svg
from bs4 import BeautifulSoup

from . import ApprovalFailed, FailureReason
from .mitid_browserclient.BrowserClient import BrowserClient

_LOGGER = logging.getLogger(__name__)


def redact_url(url: str) -> str:
    """Keep URL queries and fragments out of logs."""
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.hostname}{parsed.path}"


IDENTITY_BASE = "https://easy-energy-identity.kmd.dk"
NEMLOGIN_URL = "https://nemlog-in.mitid.dk/login/mitid"
# Shared Min Forsyning 2 (minforsyning-2.kmd.dk) OIDC client, published in the
# public SPA bundle. Tenants are selected with utility=PPPPUUU (plant+utility).
_PORTAL_HOST = "minforsyning-2.kmd.dk"
_CLIENT_ID = "1DA5CFAF-F67F-4DA1-A1A6-513A7768F994"
_REDIRECT_URI = f"https://{_PORTAL_HOST}/login"

MAX_FORM_HOPS = 8

_INTERACTIVE_TEXT_RE = re.compile(
    r"opret\s+(bruger|konto)|registrer|register|vilk[aå]r|terms of (use|service)|"
    r"associate your|confirm your (account|email)|accepter vilk[aå]r|"
    r"create (an? |a new )?account|første gang",
    re.I,
)


def _portal_tenant(value: str) -> tuple[int, int]:
    parsed = urlparse(value.strip())
    query = parse_qs(parsed.query, keep_blank_values=True)
    plant = query.get("plant", [])
    utility = query.get("utility", ["0"])
    if (
        parsed.scheme != "https"
        or parsed.netloc != _PORTAL_HOST
        or parsed.path not in ("", "/")
        or parsed.params
        or len(plant) != 1
        or len(utility) != 1
        or not re.fullmatch(r"[0-9]{1,4}", plant[0])
        or not re.fullmatch(r"[0-9]{1,3}", utility[0])
    ):
        raise ValueError("Expected a Min Forsyning 2 URL with plant and utility")
    return int(plant[0]), int(utility[0])


def portal_url(value: str) -> str:
    """Validate and canonicalize the public Min Forsyning 2 tenant URL."""
    plant, utility = _portal_tenant(value)
    return f"https://{_PORTAL_HOST}/?plant={plant}&utility={utility}"


def _form_action_url(form: Any, current_url: str) -> str:
    """Resolve a form action, treating a missing or empty action as the current URL."""
    action = html_mod.unescape(str(form.get("action") or "")).strip()
    return urljoin(current_url, action).replace(":443/", "/")


def _form_payload(form: Any) -> dict[str, str]:
    """Collect input values plus a single default submit button (ASP.NET provider buttons)."""
    payload: dict[str, str] = {}
    for inp in form.find_all("input"):
        name = inp.get("name")
        if not name:
            continue
        typ = (inp.get("type") or "text").lower()
        if typ in ("submit", "button", "image", "reset"):
            continue
        if typ in ("checkbox", "radio") and not inp.has_attr("checked"):
            continue
        payload[name] = inp.get("value") or ""
    submits: list[tuple[str, str]] = []
    for el in form.find_all(["input", "button"]):
        name = el.get("name")
        typ = (el.get("type") or ("submit" if el.name == "button" else "")).lower()
        if name and typ == "submit":
            submits.append((name, el.get("value") or ""))
    if not submits:
        return payload
    chosen = None
    for name, val in submits:
        low = f"{name} {val}".lower()
        if "cancel" in low or "annuller" in low:
            continue
        chosen = (name, val)
        break
    if chosen is None:
        chosen = submits[0]
    payload[chosen[0]] = chosen[1]
    return payload


_PRIVATE_OPTION_RE = re.compile(
    r"\b(privat(?:person)?|personlig|private|personal|citizen|borger)\b", re.I
)
_NON_PRIVATE_OPTION_RE = re.compile(
    r"erhverv|virksomhed|medarbejder|ledelsesrepr|fuldmagt|\bcvr\b|business|"
    r"company|employee|organi[sz]ation|power of attorney|representative",
    re.I,
)


def _login_option_score(text: str) -> int:
    """2 = clearly private, 1 = unknown, 0 = clearly business/delegated."""
    if _NON_PRIVATE_OPTION_RE.search(text):
        return 0
    if _PRIVATE_OPTION_RE.search(text):
        return 2
    return 1


def _pick_index(labels: list[tuple[str, str]]) -> int:
    """Prefer the private profile; otherwise NemLog-in's first (default) option.

    Each label is (visible text, extra data); the visible text decides, and the
    extra data (option JSON, value) can only promote a neutral option to private,
    since the private option's JSON may still carry empty CVR/company keys.
    """
    scores = []
    for text, extra in labels:
        score = _login_option_score(text)
        if score == 1 and _PRIVATE_OPTION_RE.search(extra):
            score = 2
        scores.append(score)
    best = max(scores)
    return scores.index(best)


def _login_option_request(
    soup: Any, url: str, get_cookie: Any = None
) -> tuple[str, dict[str, str], int, int]:
    """Build the NemLog-in /loginoption submission for the private identity.

    NemLog-in shows one ``<a class="list-link" data-loginoptions="{json}">`` per
    identity (private person, business, power of attorney) and a hidden form;
    the browser posts the form with ``ChosenOptionJson`` set to the chosen JSON.
    A radio-button variant is handled as a fallback.

    Returns (action_url, payload, chosen_index, option_count).
    """
    form = soup.find("form")
    if form is None:
        raise ApprovalFailed(FailureReason.PORTAL_SETUP_REQUIRED)
    payload: dict[str, str] = {}
    for inp in form.find_all("input"):
        name = inp.get("name")
        typ = (inp.get("type") or "text").lower()
        if not name or typ in ("submit", "button", "image", "reset", "radio"):
            continue
        payload[name] = inp.get("value") or ""

    links = soup.select("a[data-loginoptions]")
    if links:
        labels = [
            (link.get_text(" ", strip=True), str(link["data-loginoptions"]))
            for link in links
        ]
        idx = _pick_index(labels)
        payload["ChosenOptionJson"] = str(links[idx]["data-loginoptions"])
        count = len(links)
    else:
        radios = [r for r in form.find_all("input", {"type": "radio"}) if r.get("name")]
        if not radios:
            raise ApprovalFailed(FailureReason.PORTAL_SETUP_REQUIRED)
        labels = []
        for radio in radios:
            label = (
                soup.find("label", attrs={"for": radio.get("id")})
                if radio.get("id")
                else None
            )
            if label is None:
                label = radio.find_parent("label")
            text = " ".join(
                (
                    label.get_text(" ", strip=True) if label is not None else "",
                    str(radio.get("aria-label") or ""),
                )
            )
            labels.append((text, str(radio.get("value") or "")))
        idx = _pick_index(labels)
        payload[str(radios[idx]["name"])] = str(radios[idx].get("value") or "")
        count = len(radios)

    # NemLog-in's page script refreshes these from cookies before submitting.
    if get_cookie is not None:
        for field, cookie in (
            ("SessionStorageActiveSessionUuid", "SessionUuid"),
            ("SessionStorageActiveChallenge", "Challenge"),
        ):
            value = get_cookie(cookie, "")
            if isinstance(value, str) and value:
                payload[field] = value
    return _form_action_url(form, url), payload, idx, count


def _is_identity_chooser(url: str, html: str | None) -> bool:
    """NemLog-in's /loginoption chooser, not the SAML form served from it."""
    if "/loginoption" not in (url or ""):
        return False
    soup = BeautifulSoup(html or "", "html.parser")
    return soup.find("input", {"name": "SAMLResponse"}) is None


def _is_auto_post_form(form: Any) -> bool:
    """True when the form has no fields a human would have to fill in."""
    for inp in form.find_all("input"):
        typ = (inp.get("type") or "text").lower()
        if typ in {"text", "email", "password", "tel", "number", "search", "url"}:
            return False
        if typ in {"checkbox", "radio"}:
            return False
    if form.find("select") is not None or form.find("textarea") is not None:
        return False
    return True


def _is_external_provider_form(form: Any) -> bool:
    """The ASP.NET Identity 'choose external provider' form (start of login, not a callback)."""
    if (form.get("id") or "") == "external-account":
        return True
    names = {
        el.get("name") for el in form.find_all(["input", "button"]) if el.get("name")
    }
    if (
        "provider" in names
        and "SAMLResponse" not in names
        and "MitIDAuthCode" not in names
    ):
        return True
    return False


def _is_interactive_account_page(url: str, form: Any, html: str) -> bool:
    """First-time / register / terms page after MitID, which we must not auto-submit."""
    path = urlparse(url).path.lower()
    visible = " ".join(BeautifulSoup(html or "", "html.parser").stripped_strings)
    looks_new = bool(
        _INTERACTIVE_TEXT_RE.search(visible) or _INTERACTIVE_TEXT_RE.search(html or "")
    )
    has_email = False
    if form:
        has_email = bool(
            form.find("input", {"type": "email"})
            or form.find(
                "input", attrs={"name": re.compile(r"email|Input\.Email", re.I)}
            )
            or form.find(
                "input", attrs={"type": re.compile(r"^(text|password)$", re.I)}
            )
        )
    if "externallogin" in path and form and not _is_auto_post_form(form):
        return True
    if looks_new and (has_email or "externallogin" in path or "register" in path):
        return True
    return False


def oidc_code_missing_error(url: str, html: str) -> ApprovalFailed:
    """Classify failed callbacks without returning provider text."""
    path = urlparse(url).path.lower()
    soup = BeautifulSoup(html or "", "html.parser")
    form = soup.find("form")
    reason = FailureReason.APPROVAL_FAILED
    if form and (
        _is_interactive_account_page(url, form, html)
        or ("externallogin" in path and _is_external_provider_form(form))
        or ("externallogin" in path and not _is_auto_post_form(form))
    ):
        reason = FailureReason.PORTAL_SETUP_REQUIRED
    _LOGGER.error(
        "OIDC authorization code not returned (last url=%s)",
        redact_url(url)[:300],
    )
    return ApprovalFailed(reason)


def _qr_to_svg(qr_obj: qrcode.QRCode) -> str:
    """Render a QR code as a crisp pixel-sized SVG with an opaque white background.

    ``shape-rendering="crispEdges"`` avoids hairline gaps between modules,
    pixel dimensions avoid ``mm``-unit scaling quirks, and the white ``<rect>``
    keeps the quiet zone readable even on dark-mode dashboards.
    """
    img = qr_obj.make_image(image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    img.save(buf)
    svg = buf.getvalue().decode("utf-8")
    size = (qr_obj.modules_count + 2 * qr_obj.border) * 10
    svg = re.sub(r'width="[^"]*"', f'width="{size}"', svg, count=1)
    svg = re.sub(r'height="[^"]*"', f'height="{size}"', svg, count=1)
    if "shape-rendering" not in svg:
        svg = svg.replace("<svg ", '<svg shape-rendering="crispEdges" ', 1)
    if '<rect width="100%"' not in svg:
        svg = re.sub(
            r"(<svg\b[^>]*>)",
            r'\1<rect width="100%" height="100%" fill="#ffffff"/>',
            svg,
            count=1,
        )
    return svg


class _CaptureCodeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Strip explicit :443/ from redirects and capture OIDC authorization code."""

    def __init__(self) -> None:
        super().__init__()
        self.oidc_code: str | None = None
        self.callback_url: str | None = None
        self.state: str | None = None

    def capture(self, url: str) -> bool:
        parsed = urlparse(url)
        if (
            not self.callback_url
            or parsed._replace(query="", fragment="").geturl() != self.callback_url
        ):
            return False
        params = parse_qs(parsed.query)
        if "code" not in params:
            return False
        if params.get("state") != [self.state] or len(params["code"]) != 1:
            raise RuntimeError("Invalid KMD authorization response")
        self.oidc_code = params["code"][0]
        return True

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        clean_url = newurl.replace(":443/", "/")
        if self.capture(clean_url):
            return None
        if self.callback_url:
            _check_auth_url(clean_url)
        return super().redirect_request(req, fp, code, msg, headers, clean_url)


def _check_auth_url(url: str) -> None:
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.port not in (None, 443)
        or (
            host
            not in {
                "easy-energy-identity.kmd.dk",
                "identity.kmd.dk",
                "idpproxy.identity.kmd.dk",
                "login.nemlog-in.dk",
                "mitid.dk",
            }
            and not host.endswith(".mitid.dk")
        )
    ):
        raise RuntimeError("Unexpected KMD or MitID authentication host")


class _Resp:
    """Minimal requests.Response-compatible wrapper for BrowserClient."""

    def __init__(
        self, status_code: int, content: bytes, url: str, headers: dict[str, str]
    ) -> None:
        self.status_code = status_code
        self.content = content
        self.text = content.decode("utf-8", errors="replace")
        self.url = url
        self.headers = headers

    def json(self) -> Any:
        return json.loads(self.text)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code} from authentication provider")


def _is_timeout_error(err: BaseException) -> bool:
    """Return True when ``err`` represents a socket/SSL/urllib read or connect timeout."""
    if isinstance(err, TimeoutError):
        return True
    if isinstance(err, urllib.error.URLError):
        reason = err.reason
        if isinstance(reason, BaseException) and _is_timeout_error(reason):
            return True
        if "timed out" in str(reason).lower():
            return True
    return isinstance(err, OSError) and "timed out" in str(err).lower()


class UrllibSession:
    """Standard-library HTTP session compatible with BrowserClient."""

    _DEFAULT_HEADERS: list[tuple[str, str]] = [
        (
            "User-Agent",
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        ),
        ("Accept-Language", "da,en-US;q=0.9,en;q=0.8"),
    ]

    def __init__(
        self,
        *,
        redirect_handler: _CaptureCodeRedirectHandler | None = None,
        default_timeout: int = 25,
    ) -> None:
        self.cj = http.cookiejar.CookieJar()
        self.redirect_handler = (
            redirect_handler
            if redirect_handler is not None
            else _CaptureCodeRedirectHandler()
        )
        self.default_timeout = default_timeout
        self._opener: urllib.request.OpenerDirector | None = None

    @property
    def opener(self) -> urllib.request.OpenerDirector:
        """Lazily construct the urllib opener (avoids blocking SSL cert loading on event loop)."""
        if self._opener is None:
            op = urllib.request.build_opener(
                urllib.request.HTTPCookieProcessor(self.cj),
                self.redirect_handler,
            )
            op.addheaders = list(self._DEFAULT_HEADERS)
            self._opener = op
        return self._opener

    @opener.setter
    def opener(self, value: urllib.request.OpenerDirector | None) -> None:
        self._opener = value

    def get_cookie(self, name: str, default: str = "") -> str:
        for c in self.cj:
            if c.name == name:
                return str(c.value)
        return default

    def _req(
        self,
        method: str,
        url: str,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | bytes | str | None = None,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
        timeout: int = 25,
    ) -> _Resp:
        target = url
        if self.redirect_handler.callback_url:
            _check_auth_url(url)
        if params:
            sep = "&" if "?" in target else "?"
            target = f"{target}{sep}{urllib.parse.urlencode(params)}"
        hdrs = dict(headers or {})
        body: bytes | None = None
        if json_body is not None:
            body = json.dumps(json_body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
            hdrs.setdefault("Accept", "application/json, text/plain, */*")
        elif isinstance(data, dict):
            body = urllib.parse.urlencode(data).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
        elif isinstance(data, str):
            body = data.encode("utf-8")
        elif isinstance(data, bytes):
            body = data
        elif method in ("POST", "PUT") and body is None:
            body = b""
            hdrs.setdefault("Content-Length", "0")

        req = urllib.request.Request(target, data=body, method=method, headers=hdrs)
        try:
            with self.opener.open(req, timeout=timeout) as r:
                return _Resp(r.status, r.read(), r.geturl(), dict(r.headers))
        except urllib.error.HTTPError as e:
            return _Resp(e.code, e.read(), e.geturl(), dict(e.headers))

    def get(self, url: str, **kw: Any) -> _Resp:
        return self._req(
            "GET",
            url,
            params=kw.get("params"),
            headers=kw.get("headers"),
            timeout=kw.get("timeout", self.default_timeout),
        )

    def post(self, url: str, **kw: Any) -> _Resp:
        return self._req(
            "POST",
            url,
            params=kw.get("params"),
            data=kw.get("data"),
            json_body=kw.get("json"),
            headers=kw.get("headers"),
            timeout=kw.get("timeout", self.default_timeout),
        )

    def put(self, url: str, **kw: Any) -> _Resp:
        return self._req(
            "PUT",
            url,
            params=kw.get("params"),
            data=kw.get("data"),
            json_body=kw.get("json"),
            headers=kw.get("headers"),
            timeout=kw.get("timeout", self.default_timeout),
        )


class KMDMitIDAuthenticator:
    """Sign in to Min Forsyning 2 through NemLog-in and the MitID app."""

    def __init__(self, timeout: int = 25) -> None:
        self.timeout = timeout
        self.session = UrllibSession(default_timeout=timeout)
        self.mitid_client: BrowserClient | None = None
        self._verification_token: str = ""
        self._code_verifier: str = ""

    def start_session(self, portal_url: str, mitid_username: str) -> None:
        """Start OIDC PKCE + NemLog-in + MitID APP session (blocking, run in executor)."""
        plant, utility = _portal_tenant(portal_url)
        utility_code = f"{plant:04d}{utility:03d}"
        _LOGGER.info("Starting Min Forsyning 2 OIDC for utility %s", utility_code)

        self._code_verifier = (
            base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
        )
        challenge = (
            base64.urlsafe_b64encode(
                hashlib.sha256(self._code_verifier.encode()).digest()
            )
            .decode()
            .rstrip("=")
        )
        state = secrets.token_hex(16)
        self.session.redirect_handler.callback_url = _REDIRECT_URI
        self.session.redirect_handler.state = state
        params = {
            "client_id": _CLIENT_ID,
            "redirect_uri": _REDIRECT_URI,
            "response_type": "code",
            "scope": "openid profile pluginapi_int",
            "nonce": secrets.token_hex(16),
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "utility": utility_code,
            "login_type": "mf",
            "post_logout_redirect_uri": _REDIRECT_URI,
            "app": str(uuid.uuid4()),
        }
        r1 = self.session.get(
            f"{IDENTITY_BASE}/oidc/authorize", params=params, timeout=self.timeout
        )
        r1.raise_for_status()
        # Some tenants redirect to NemLog-in without an intermediate provider form.
        if urlparse(r1.url).hostname == "nemlog-in.mitid.dk":
            r2 = r1
        else:
            soup1 = BeautifulSoup(r1.text, "html.parser")
            form1 = soup1.find("form", {"id": "external-account"}) or soup1.find("form")
            if not form1:
                raise RuntimeError("KMD identity ExternalLogin form not found")

            action1 = _form_action_url(form1, r1.url)
            rvt1_el = form1.find("input", {"name": "__RequestVerificationToken"})
            prov_el = form1.find("button", {"name": "provider"}) or form1.find(
                "input", {"name": "provider"}
            )
            form_data1 = _form_payload(form1)
            if "provider" not in form_data1:
                form_data1["provider"] = (
                    prov_el.get("value") if prov_el else None
                ) or "NemLogIn"
            if rvt1_el and rvt1_el.get("value"):
                form_data1["__RequestVerificationToken"] = rvt1_el.get("value", "")
            r2 = self.session.post(action1, data=form_data1, timeout=self.timeout)
            r2.raise_for_status()

        soup2 = BeautifulSoup(r2.text, "html.parser")
        rvt2_el = soup2.find("input", {"name": "__RequestVerificationToken"})
        if not rvt2_el or not rvt2_el.get("value"):
            raise RuntimeError("NemLog-in RequestVerificationToken not found")
        self._verification_token = str(rvt2_el["value"])

        init_headers = {
            "Accept": "*/*",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Origin": "https://nemlog-in.mitid.dk",
            "Referer": NEMLOGIN_URL,
            "X-Requested-With": "XMLHttpRequest",
        }
        r_init = self.session.post(
            f"{NEMLOGIN_URL}/initialize",
            headers=init_headers,
            data={"__RequestVerificationToken": self._verification_token},
            timeout=self.timeout,
        )
        r_init.raise_for_status()
        init_json = r_init.json()
        if isinstance(init_json, str):
            init_json = json.loads(init_json)
        aux_b64 = init_json.get("Aux")
        if not aux_b64:
            raise RuntimeError("MitID Aux missing from NemLog-in initialize response")
        aux = json.loads(base64.b64decode(aux_b64).decode())
        client_hash = binascii.hexlify(
            base64.b64decode(aux["coreClient"]["checksum"])
        ).decode("ascii")
        auth_session_id = aux["parameters"]["authenticationSessionId"]

        self.mitid_client = BrowserClient(client_hash, auth_session_id, self.session)
        authenticators = (
            self.mitid_client.identify_as_user_and_get_available_authenticators(
                mitid_username.strip()
            )
        )
        if "APP" not in authenticators:
            raise ApprovalFailed
        self.mitid_client.start_app_authentication()

    def poll_once(self) -> dict[str, Any]:
        """Poll MitID APP status once (blocking, run in executor)."""
        if not self.mitid_client:
            raise RuntimeError("MitID session not started")
        try:
            res = self.mitid_client.poll_app_authentication_status()
        except Exception as err:
            if _is_timeout_error(err):
                _LOGGER.debug("MitID long-poll read timeout; continuing poll loop")
                return {"status": "waiting", "message": "Waiting for response..."}
            raise
        if res.get("status") == "qr_ready":
            qrs = self.mitid_client.get_current_qr_codes()
            if qrs and all(qrs):
                # MitID's animated QR is two frames (p=1 / p=2) that each carry
                # half of the channel binding. The MitID app must see BOTH, so
                # deliver both and let the card alternate them every second,
                # independent of how long MitID's long-poll takes to answer.
                frames = [_qr_to_svg(qr) for qr in qrs]
                res["qr_frames"] = frames
        return res

    def finalize_and_exchange_token(self) -> str:
        """Complete MitID SRP, submit SAML/OIDC forms, and exchange OIDC code for JWT."""
        if not self.mitid_client:
            raise RuntimeError("MitID session not started")
        _LOGGER.info("Post-MitID: completing APP SRP authentication")
        self.mitid_client.complete_app_authentication()
        _LOGGER.info("Post-MitID: finalizing authentication for authorization code")
        auth_code = (
            self.mitid_client.finalize_authentication_and_get_authorization_code()
        )

        params = {
            "__RequestVerificationToken": self._verification_token,
            "NewCulture": "",
            "MitIDUseConfirmed": "True",
            "MitIDAuthCode": auth_code,
            "MitIDAuthenticationCancelled": "",
            "MitIDCoreClientError": "",
            "SessionStorageActiveSessionUuid": self.session.get_cookie(
                "SessionUuid", ""
            ),
            "SessionStorageActiveChallenge": self.session.get_cookie("Challenge", ""),
        }
        _LOGGER.info("Post-MitID: posting completion to NemLog-in")
        r_comp = self.session.post(NEMLOGIN_URL, data=params, timeout=self.timeout)
        r_comp.raise_for_status()
        _LOGGER.debug(
            "Post-MitID: NemLog-in response status=%s url=%s",
            r_comp.status_code,
            redact_url(r_comp.url)[:160],
        )

        # Multi-hop <form> submission loop (NemLog-in -> idpproxy -> identity.kmd.dk -> easy-energy-identity)
        cur = r_comp
        chooser_submitted = False
        for hop in range(MAX_FORM_HOPS + 1):
            if _is_identity_chooser(cur.url, cur.text):
                # Several identities on one MitID: answer NemLog-in's chooser
                # once. Seeing it again means the choice was rejected.
                if chooser_submitted or hop == MAX_FORM_HOPS:
                    raise ApprovalFailed(FailureReason.PORTAL_SETUP_REQUIRED)
                chooser_submitted = True
                action_url, payload, idx, count = _login_option_request(
                    BeautifulSoup(cur.text, "html.parser"),
                    cur.url,
                    self.session.get_cookie,
                )
                _LOGGER.info(
                    "Post-MitID: NemLog-in identity chooser, selecting option %d of %d",
                    idx + 1,
                    count,
                )
                cur = self.session.post(
                    action_url,
                    data=payload,
                    headers={"Referer": cur.url},
                    timeout=self.timeout,
                )
                _LOGGER.debug(
                    "Post-MitID: identity chooser -> %s (status=%s)",
                    redact_url(cur.url)[:160],
                    cur.status_code,
                )
                if (
                    not self.session.redirect_handler.oidc_code
                    and cur.status_code >= 400
                ):
                    cur.raise_for_status()
                continue
            if hop == MAX_FORM_HOPS or self.session.redirect_handler.oidc_code:
                break
            if self.session.redirect_handler.capture(cur.url):
                break
            soup = BeautifulSoup(cur.text, "html.parser")
            form = soup.find("form")
            if not form:
                break
            if _is_interactive_account_page(cur.url, form, cur.text):
                raise oidc_code_missing_error(cur.url, cur.text)
            # Do not restart login by re-posting the ExternalLogin provider form.
            if _is_external_provider_form(form) and "SAMLResponse" not in _form_payload(
                form
            ):
                raise oidc_code_missing_error(cur.url, cur.text)
            if not _is_auto_post_form(form):
                raise oidc_code_missing_error(cur.url, cur.text)
            action_url = _form_action_url(form, cur.url)
            payload = _form_payload(form)
            cur = self.session.post(action_url, data=payload, timeout=self.timeout)
            _LOGGER.debug(
                "Post-MitID form hop %d -> %s (status=%s)",
                hop + 1,
                redact_url(action_url)[:160],
                cur.status_code,
            )
            if not self.session.redirect_handler.oidc_code and cur.status_code >= 400:
                cur.raise_for_status()

        oidc_code = self.session.redirect_handler.oidc_code
        if not oidc_code:
            raise oidc_code_missing_error(cur.url, getattr(cur, "text", "") or "")

        tok_resp = self.session.post(
            f"{IDENTITY_BASE}/oidc/token",
            data={
                "grant_type": "authorization_code",
                "client_id": _CLIENT_ID,
                "code_verifier": self._code_verifier,
                "code": oidc_code,
                "redirect_uri": _REDIRECT_URI,
            },
            timeout=self.timeout,
        )
        tok_resp.raise_for_status()
        tok_data = tok_resp.json()
        access_token = tok_data.get("access_token")
        if not access_token:
            raise RuntimeError("No access_token in OIDC token response")
        return str(access_token)
