"""Temporary, value-free diagnostics for NemLog-in profile selection."""

from __future__ import annotations

import argparse
import base64
import binascii
import getpass
import json
import logging
import re
import warnings
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree

if TYPE_CHECKING:
    from bs4 import BeautifulSoup, Tag

LOGGER = logging.getLogger(__name__)
_NEMLOGIN_HOSTS = {"nemlog-in.mitid.dk", "login.nemlog-in.dk"}
_INPUT_TYPES = {"hidden", "radio", "checkbox", "submit", "button", "text", "image"}
_PERSONAL = re.compile(
    r"\b(privat(?:person)?|personlig|private|personal|citizen)\b", re.I
)
_BUSINESS = re.compile(
    r"\b(erhverv|virksomhed|medarbejder|business|company|employee)\b", re.I
)
_DELEGATED = re.compile(r"\b(fuldmagt|poa|power of attorney)\b", re.I)
_SAML = "{urn:oasis:names:tc:SAML:2.0:assertion}"
_SAML_RESPONSE = "{urn:oasis:names:tc:SAML:2.0:protocol}Response"
_CVR_ATTRIBUTE = "dk:gov:saml:attribute:CvrNumberIdentifier"
_MAX_ENCODED_LENGTH = 262_144


def is_profile_picker(url: str) -> bool:
    """Recognize the NemLog-in chooser rather than a substring in a query."""
    parts = urlsplit(url)
    return (
        parts.scheme == "https"
        and parts.hostname in _NEMLOGIN_HOSTS
        and "loginoption" in parts.path.lower().split("/")
    )


def _label_hints(text: str) -> list[str]:
    patterns = (
        ("personal", _PERSONAL),
        ("business", _BUSINESS),
        ("delegated", _DELEGATED),
    )
    return [hint for hint, pattern in patterns if pattern.search(text)]


def _control_shape(
    control: Tag, labels: dict[str, str], field_groups: dict[str, int]
) -> dict[str, object]:
    tag = control.name
    kind = str(control.get("type", "submit" if tag == "button" else "text")).lower()
    kind = kind if kind in _INPUT_TYPES else "other"
    name = str(control.get("name") or "")
    shape: dict[str, object] = {"kind": kind if tag in {"input", "button"} else tag}
    if name:
        shape["field"] = field_groups.setdefault(name, len(field_groups) + 1)
    if kind == "hidden" and tag == "input":
        shape["antiforgery"] = name == "__RequestVerificationToken"
        return shape
    label = control.find_parent("label")
    text = " ".join(
        (
            control.get_text(" ", strip=True),
            labels.get(str(control.get("id") or ""), ""),
            label.get_text(" ", strip=True) if label is not None else "",
            str(control.get("aria-label") or ""),
            str(control.get("value") or "") if kind in {"submit", "button"} else "",
        )
    )
    shape["hints"] = _label_hints(text)
    if control.has_attr("disabled"):
        shape["disabled"] = True
    if control.has_attr("checked") or control.has_attr("selected"):
        shape["preselected"] = True
    return shape


def picker_shape(url: str, soup: BeautifulSoup) -> dict[str, object]:
    """Summarize markup without copying page text, field names, IDs or values."""
    labels = {
        str(label["for"]): label.get_text(" ", strip=True)
        for label in soup.find_all("label", attrs={"for": True})
    }
    forms = []
    for form in soup.find_all("form", limit=9):
        if len(forms) == 8:
            break
        method = str(form.get("method") or "get").lower()
        try:
            action = urlsplit(urljoin(url, str(form.get("action") or "")))
            if is_profile_picker(action.geturl()):
                target = "picker"
            elif action.scheme == "https" and action.hostname in _NEMLOGIN_HOSTS:
                target = "other_nemlogin"
            else:
                target = "other"
        except ValueError:
            target = "invalid"
        controls = form.find_all(
            ["input", "button", "select", "option", "textarea"], limit=25
        )
        groups: dict[str, int] = {}
        forms.append(
            {
                "method": method if method in {"get", "post"} else "other",
                "target": target,
                "controls": [
                    _control_shape(control, labels, groups) for control in controls[:24]
                ],
                "controls_truncated": len(controls) > 24,
            }
        )
    hinted_links = [
        hints
        for link in soup.find_all("a", href=True)
        if (hints := _label_hints(link.get_text(" ", strip=True)))
    ]
    return {"forms": forms, "hinted_links": hinted_links[:8]}


class _NoDoctype(ElementTree.TreeBuilder):
    def doctype(self, *_: str | None) -> None:
        raise ValueError("DOCTYPE not supported")


def saml_cvr_status(value: object) -> str:
    """Check a SAMLResponse for CVR attribute presence, without returning any values."""
    if value is None:
        return "not_received"
    if not isinstance(value, str) or not 0 < len(value) <= _MAX_ENCODED_LENGTH:
        return "invalid"
    try:
        decoded = base64.b64decode(value, validate=True)
        root = ElementTree.fromstring(
            decoded, parser=ElementTree.XMLParser(target=_NoDoctype())
        )
    except (ValueError, binascii.Error, LookupError, ElementTree.ParseError):
        return "invalid"
    if root.tag != _SAML_RESPONSE:
        return "invalid"
    assertions = root.findall(f"{_SAML}Assertion")
    if any(
        attribute.get("Name") in {_CVR_ATTRIBUTE, f"urn:{_CVR_ATTRIBUTE}"}
        for assertion in assertions
        for attribute in assertion.findall(
            f"{_SAML}AttributeStatement/{_SAML}Attribute"
        )
    ):
        return "present"
    if root.find(f"{_SAML}EncryptedAssertion") is not None or any(
        assertion.find(f"{_SAML}AttributeStatement/{_SAML}EncryptedAttribute")
        is not None
        for assertion in assertions
    ):
        return "encrypted"
    return "absent" if assertions else "no_assertion"


def oidc_cvr_status(value: object) -> str:
    """Check an ID token for the cvr claim; do not use this as token validation."""
    if value is None:
        return "not_received"
    if not isinstance(value, str) or not 0 < len(value) <= _MAX_ENCODED_LENGTH:
        return "invalid"
    parts = value.split(".")
    if len(parts) == 5 and all(parts):
        return "encrypted"
    if len(parts) != 3 or not all(parts):
        return "invalid"
    payload = parts[1]
    try:
        decoded = base64.b64decode(
            payload + "=" * (-len(payload) % 4), altchars=b"-_", validate=True
        )
        claims = json.loads(decoded)
    except (ValueError, binascii.Error, RecursionError):
        return "invalid"
    if not isinstance(claims, dict):
        return "invalid"
    return "present" if "cvr" in claims else "absent"


def _main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("saml", "oidc"))
    kind = parser.parse_args().kind
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            value = getpass.getpass(
                f"Paste the {kind} value locally (hidden): "
            ).strip()
    except (getpass.GetPassWarning, EOFError, KeyboardInterrupt):
        parser.exit(1, "\nA local terminal with hidden input is required.\n")
    status = saml_cvr_status(value) if kind == "saml" else oidc_cvr_status(value)
    print(f"MitID profile diagnostics: {kind}_cvr={status}")
    return int(status == "invalid")


if __name__ == "__main__":
    raise SystemExit(_main())
