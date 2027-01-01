"""Small client for the KNG "Mein Portal" (services.kaerntennetz.at).

The portal is an ASP.NET WebForms site. Login is done in two steps:
the e-mail address is posted to the portal, which redirects to a
Microsoft Entra sign-in page where the password is entered. After
signing in, the consumption page renders the quarter-hour values of
one day as SVG <title> elements, which are parsed here.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import date, datetime
from html import unescape
from html.parser import HTMLParser
import json
import logging
import re
from typing import Any
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import aiohttp

from .const import BASE_URL, TIMEZONE

_LOGGER = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/18.5 Mobile/15E148 Safari/604.1"
)
CONSUMPTION_PATH = "Verbrauch?typ=vergleich-zr"

TITLE_BLOCK_RE = re.compile(r"<title>(.*?)</title>", re.S | re.I)
POINT_RE = re.compile(
    r"(\d{1,2})\.(\d{1,2})\.(\d{4})\s+(\d{1,2}):(\d{2})\D*?(\d+(?:\.\d{3})*(?:,\d+)?)\s*kWh"
    r"(?:\D*?(\d+(?:\.\d{3})*(?:,\d+)?)\s*kW\b)?"
)
# One quarter hour: (hour, minute, kWh, kW or None)
Point = tuple[int, int, float, "float | None"]
# Kept for page_summary: counts entries that look like measured values
VALUE_RE = re.compile(r"\d\d\.\d\d\.\d{4} \d\d:\d\d")
SUMMARY_RE = re.compile(
    r"Max\s*</span>\s*<span>\s*[\d.,]+\s*kWh\s*(?:<small>\s*\(\s*([\d.,]+)\s*kW\s*\)\s*</small>)?"
    r".*?Verbrauch\s*</span>\s*<span>\s*([\d.,]+)\s*kWh",
    re.S,
)


def _num(text: str) -> float:
    return float(text.replace(".", "").replace(",", "."))


def _plain(block: str) -> str:
    """Text of a <title> element: entities decoded, tags removed, whitespace collapsed."""
    text = unescape(unescape(block))
    text = re.sub(r"<[^>]*>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


TITLE_RE = re.compile(r"<title>([^<]{0,120})</title>", re.S)


class KngError(Exception):
    """Generic error talking to the portal."""

    def __init__(self, step: str, detail: str = "") -> None:
        super().__init__(f"{step}: {detail}" if detail else step)
        self.step = step
        self.detail = detail


class KngAuthError(KngError):
    """Wrong e-mail or password."""


@dataclass
class Form:
    """A parsed HTML form."""

    action: str = ""
    method: str = "get"
    fields: dict[str, str] = field(default_factory=dict)
    options: dict[str, list[tuple[str, str]]] = field(default_factory=dict)


class _FormParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[tuple[dict[str, str], Form]] = []
        self._form: Form | None = None
        self._select: str | None = None
        self._select_first: str | None = None
        self._select_has_selected = False
        self._option: dict[str, str] | None = None
        self._option_text = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: (v or "") for k, v in attrs}
        if tag == "form":
            self._form = Form(action=a.get("action", ""), method=a.get("method", "get").lower())
            self.forms.append((a, self._form))
            return
        form = self._form
        if form is None:
            return
        if tag == "input":
            name = a.get("name")
            if not name:
                return
            typ = a.get("type", "text").lower()
            if typ in ("checkbox", "radio"):
                if "checked" in a:
                    form.fields[name] = a.get("value", "on")
            elif typ not in ("submit", "button", "image", "file"):
                form.fields[name] = a.get("value", "")
        elif tag == "textarea" and a.get("name"):
            form.fields[a["name"]] = ""
        elif tag == "select" and a.get("name"):
            self._select = a["name"]
            self._select_first = None
            self._select_has_selected = False
            form.options[self._select] = []
        elif tag == "option" and self._select:
            self._option = a
            self._option_text = ""

    def handle_data(self, data: str) -> None:
        if self._option is not None:
            self._option_text += data

    def handle_endtag(self, tag: str) -> None:
        form = self._form
        if tag == "option" and self._option is not None and self._select and form:
            value = self._option.get("value", self._option_text.strip())
            form.options[self._select].append((value, self._option_text.strip()))
            if self._select_first is None:
                self._select_first = value
            if "selected" in self._option:
                form.fields[self._select] = value
                self._select_has_selected = True
            self._option = None
        elif tag == "select" and self._select and form:
            if not self._select_has_selected and self._select_first is not None:
                form.fields[self._select] = self._select_first
            self._select = None
        elif tag == "form":
            self._form = None


def parse_forms(html: str) -> list[tuple[dict[str, str], Form]]:
    parser = _FormParser()
    parser.feed(html)
    return parser.forms


def find_form(html: str, form_id: str | None = None) -> Form | None:
    for attrs, form in parse_forms(html):
        if form_id is None or form_id in (attrs.get("id"), attrs.get("name")):
            return form
    return None


def page_title(html: str) -> str:
    m = TITLE_RE.search(html)
    return unescape(m.group(1)).strip() if m else "?"


def short_url(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.netloc}{parts.path}"


def parse_ms_config(html: str) -> dict[str, Any] | None:
    """Return the $Config object of a Microsoft sign-in page."""
    idx = html.find("$Config=")
    if idx < 0:
        return None
    try:
        cfg, _ = json.JSONDecoder().raw_decode(html[idx + len("$Config=") :])
    except ValueError:
        return None
    return cfg if isinstance(cfg, dict) else None


def parse_b2c_settings(html: str) -> dict[str, Any] | None:
    """Return the SETTINGS object of an Azure AD B2C page."""
    m = re.search(r"var SETTINGS\s*=\s*", html)
    if not m:
        return None
    try:
        cfg, _ = json.JSONDecoder().raw_decode(html[m.end() :])
    except ValueError:
        return None
    return cfg if isinstance(cfg, dict) else None


@dataclass
class Anlage:
    """One metering point in the portal."""

    index: str  # carousel id, e.g. "vk0"
    name: str  # address shown in the portal
    zaehlpunkt: str = ""
    selected: bool = False


class _AnlagenParser(HTMLParser):
    """Collect carousel entries: elements with id vkN and onclick selVK(...)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.entries: list[dict[str, Any]] = []
        self._cur: dict[str, Any] | None = None
        self._depth = 0
        self._small_depth: int | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: (v or "") for k, v in attrs}
        if self._cur is None:
            if re.fullmatch(r"vk\d+", a.get("id", "")) and "selVK" in a.get("onclick", ""):
                self._cur = {
                    "id": a["id"],
                    "selected": "selected" in a.get("class", "").split(),
                    "small": [],
                }
                self._depth = 1 if tag not in VOID_TAGS else 0
            return
        if tag in VOID_TAGS:
            if tag == "br" and self._small_depth is not None:
                self._cur["small"].append("\n")
            return
        self._depth += 1
        if "text-small" in a.get("class", "").split():
            self._small_depth = self._depth

    def handle_endtag(self, tag: str) -> None:
        if self._cur is None or tag in VOID_TAGS:
            return
        if self._small_depth is not None and self._depth == self._small_depth:
            self._small_depth = None
        self._depth -= 1
        if self._depth <= 0:
            self.entries.append(self._cur)
            self._cur = None

    def handle_data(self, data: str) -> None:
        if self._cur is not None and self._small_depth is not None:
            self._cur["small"].append(data)


VOID_TAGS = {"br", "img", "input", "meta", "link", "hr", "source", "wbr", "col", "area", "base"}


def parse_anlagen(html: str) -> list[Anlage]:
    parser = _AnlagenParser()
    parser.feed(html)
    result = []
    for entry in parser.entries:
        text = "".join(entry["small"])
        first = next((ln.strip() for ln in text.split("\n") if ln.strip()), "")
        name = re.sub(r"\s+", " ", first) or entry["id"]
        result.append(Anlage(index=entry["id"], name=name, selected=entry["selected"]))
    return result


def page_summary(html: str) -> str:
    """Non-personal description of a page, for error messages."""
    return (
        f"Seite '{page_title(html)}', {len(html)} Zeichen, "
        f"selVK={html.count('selVK')}, frmSM={'frmSM' in html}, "
        f"ddAnlagen={'ddAnlagen' in html}, Logout={'Logout.aspx' in html}, "
        f"Werte={len(VALUE_RE.findall(html))}"
    )


def parse_all_values(html: str) -> dict[date, list[Point]]:
    """Return {day: [(hour, minute, kWh, kW)]} for all days shown on the page."""
    result: dict[date, dict[tuple[int, int], tuple[float, float | None]]] = {}
    for block in TITLE_BLOCK_RE.findall(html):
        m = POINT_RE.search(_plain(block))
        if not m:
            continue
        dd, mm, yyyy, hh, mi, kwh, kw = m.groups()
        try:
            day = date(int(yyyy), int(mm), int(dd))
        except ValueError:
            continue
        result.setdefault(day, {})[(int(hh), int(mi))] = (_num(kwh), _num(kw) if kw else None)
    return {d: [(h, mi, v, p) for (h, mi), (v, p) in sorted(x.items())] for d, x in result.items()}


def parse_summaries(html: str) -> list[tuple[float | None, float]]:
    """Official [(peak kW, total kWh)] of the comparison slots, in page order (ZR1, ZR2)."""
    return [(_num(kw) if kw else None, _num(total)) for kw, total in SUMMARY_RE.findall(html)]


def parse_values(html: str, day: date) -> list[Point]:
    """Return [(hour, minute, kWh, kW)] for the given day."""
    return parse_all_values(html).get(day, [])


class KngClient:
    """Client for one portal account."""

    def __init__(self, session: aiohttp.ClientSession, email: str, password: str) -> None:
        self._session = session
        self._email = email
        self._password = password
        self._html = ""
        self._url = BASE_URL
        self.trace: list[str] = []
        self.last_page = ""

    # ---------------------------------------------------------------- http
    async def _request(self, method: str, url: str, step: str, **kwargs: Any) -> str:
        headers = kwargs.pop("headers", {})
        headers.setdefault("User-Agent", USER_AGENT)
        headers.setdefault("Accept-Language", "de-AT,de;q=0.9")
        try:
            async with self._session.request(
                method,
                url,
                headers=headers,
                allow_redirects=True,
                timeout=aiohttp.ClientTimeout(total=60),
                **kwargs,
            ) as resp:
                text = await resp.text(errors="replace")
                self._url = str(resp.url)
                self.trace.append(f"{step}: {resp.status} {short_url(self._url)}")
                _LOGGER.debug("%s -> %s %s", step, resp.status, self._url)
                if resp.status >= 400:
                    raise KngError(
                        step, f"HTTP {resp.status} bei {short_url(self._url)} ({page_title(text)})"
                    )
                self._html = text
                return text
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise KngError(step, f"Verbindungsfehler: {err}") from err

    async def _post_form(self, form: Form, data: dict[str, str], step: str) -> str:
        url = urljoin(self._url, unescape(form.action)) if form.action else self._url
        return await self._request("POST", url, step, data=data)

    # --------------------------------------------------------------- login
    @property
    def _logged_in(self) -> bool:
        host = urlsplit(self._url).netloc
        html = self._html
        return (
            host == urlsplit(BASE_URL).netloc
            and 'name="txtLogin"' not in html
            and re.search(r'href=["\']?Logout\.aspx', html) is not None
            and "/Login" not in urlsplit(self._url).path
        )

    async def login(self) -> None:
        self.trace = []
        await self._request("GET", BASE_URL, "Startseite")
        if self._logged_in:
            return
        form = find_form(self._html, "frmLogin")
        if form is None or "txtLogin" not in form.fields:
            raise KngError("Startseite", f"Anmeldeformular nicht gefunden: {page_summary(self._html)}")
        data = dict(form.fields)
        data["txtLogin"] = self._email
        data["__EVENTTARGET"] = "btLoginEntra"
        data["__EVENTARGUMENT"] = ""
        first_page = self._html
        await self._post_form(form, data, "E-Mail senden")
        await self._continue_portal_login(first_page)

        password_sent = False
        for step in range(12):
            if self._logged_in:
                return
            html = self._html
            cfg = parse_ms_config(html)
            if cfg is not None:
                password_sent = await self._handle_ms_page(cfg, password_sent, step)
                continue
            settings = parse_b2c_settings(html)
            if settings is not None:
                await self._handle_b2c_page(settings)
                password_sent = True
                continue
            if await self._auto_submit_form():
                continue
            if urlsplit(self._url).netloc == urlsplit(BASE_URL).netloc and 'name="txtLogin"' in html:
                raise KngError("Anmeldung", f"Wieder auf der KNG-Anmeldeseite: {self._login_diff('', html)[-300:]}")
            raise KngError(
                "Anmeldung",
                f"Unbekannte Seite {short_url(self._url)}: {page_summary(html)}",
            )
        raise KngError("Anmeldung", f"Zu viele Schritte, zuletzt {short_url(self._url)}")

    def _redact(self, text: str) -> str:
        text = text.replace(self._email, "<email>")
        text = re.sub(r"[\w.+-]+@[\w-]+\.[\w.]+", "<email>", text)
        return re.sub(r"\s+", " ", text)

    def _login_diff(self, before: str, after: str) -> str:
        """Describe what is new on the page after posting the e-mail."""
        old_scripts = set(re.findall(r"<script[^>]*>(.*?)</script>", before, re.S))
        new_scripts = [
            sc.strip()
            for sc in re.findall(r"<script[^>]*>(.*?)</script>", after, re.S)
            if sc not in old_scripts and sc.strip()
        ]
        texts = []
        for m in re.finditer(
            r'<(?:span|div|td|p)[^>]*(?:class="[^"]*(?:err|message|hinweis)[^"]*"|id="(?:divErr_[^"]*|tblMessage|lbl[^"]*)")[^>]*>(.*?)</(?:span|div|td|p)>',
            after,
            re.S | re.I,
        ):
            t = unescape(re.sub(r"<[^>]+>", " ", m.group(1))).strip()
            if t and t not in before:
                texts.append(t)
        parts = []
        if new_scripts:
            parts.append("Neue Skripte: " + " || ".join(self._redact(x)[:250] for x in new_scripts[:3]))
        if texts:
            parts.append("Texte: " + " | ".join(self._redact(t)[:150] for t in texts[:4]))
        parts.append(page_summary(after))
        return "; ".join(parts)

    async def _continue_portal_login(self, first_page: str) -> None:
        """After posting the e-mail the portal may redirect by script or need a challenge postback."""
        for attempt in range(3):
            html = self._html
            if urlsplit(self._url).netloc != urlsplit(BASE_URL).netloc or 'name="txtLogin"' not in html:
                return
            m = re.search(
                r"location(?:\.href)?\s*=\s*['\"]([^'\"]+)['\"]|location\.(?:replace|assign)\(\s*['\"]([^'\"]+)['\"]",
                html.replace(first_page, "") if attempt == 0 else html,
            )
            target = (m.group(1) or m.group(2)) if m else None
            if target and "Fehler.html" not in target:
                await self._request("GET", urljoin(self._url, unescape(target)), "Skript-Weiterleitung")
                continue
            form = find_form(html, "frmLogin")
            if form is not None and "btChallenge" in html and attempt < 2:
                data = dict(form.fields)
                data["txtLogin"] = self._email
                data["__EVENTTARGET"] = "btChallenge"
                data["__EVENTARGUMENT"] = ""
                self.trace.append("Portal: " + self._login_diff(first_page, html)[:300])
                await self._post_form(form, data, "Weiter zu Microsoft")
                continue
            break
        if urlsplit(self._url).netloc == urlsplit(BASE_URL).netloc and 'name="txtLogin"' in self._html:
            raise KngError("Anmeldung", "Portal leitet nicht zu Microsoft weiter: " + self._login_diff(first_page, self._html))

    async def _auto_submit_form(self) -> bool:
        """Submit the hidden form_post page that carries the sign-in result."""
        for attrs, form in parse_forms(self._html):
            keys = set(form.fields)
            if keys & {"code", "id_token", "SAMLResponse", "wresult"} or attrs.get("name") == "hiddenform":
                await self._post_form(form, dict(form.fields), "Rückgabe an Portal")
                return True
        return False

    async def _handle_ms_page(self, cfg: dict[str, Any], password_sent: bool, step: int) -> bool:
        pgid = str(cfg.get("pgid") or "")
        err_code = cfg.get("sErrorCode") or cfg.get("iErrorCode") or ""
        err_txt = cfg.get("sErrTxt") or ""
        self.trace.append(
            f"Microsoft-Seite {pgid or '?'} (Fehler {err_code or '-'}, Ziel {'ja' if cfg.get('urlPost') else 'nein'})"
        )
        if password_sent and pgid in ("ConvergedSignIn", "ConvergedSignInPassword", ""):
            if str(err_code) in ("50126", "50034", "50053", "50055", "50057") or err_txt:
                raise KngAuthError("Kennwort", f"Microsoft meldet: {err_txt or err_code}")
        if pgid in ("ConvergedError", "ConvergedTFA", "ConvergedProofUpRedirect"):
            raise KngError(
                "Microsoft",
                f"Seite {pgid} {err_code} {err_txt}".strip(),
            )
        url_post = cfg.get("urlPost")
        if not url_post:
            # Some pages only redirect via JavaScript.
            redirect = cfg.get("urlRedirect") or cfg.get("urlTenantedEndpointFormat")
            if redirect and step < 11:
                await self._request("GET", urljoin(self._url, redirect), "Microsoft Weiterleitung")
                return password_sent
            raise KngError("Microsoft", f"Seite {pgid or '?'} ohne Ziel ({page_title(self._html)})")
        url_post = urljoin(self._url, url_post)
        common = {
            "ctx": cfg.get("sCtx", ""),
            "flowToken": cfg.get("sFT", ""),
            "canary": cfg.get("canary", ""),
            "hpgrequestid": cfg.get("sessionId", ""),
            "i19": "1000",
        }
        if pgid == "KmsiInterrupt" or "kmsi" in url_post.lower():
            data = {**common, "LoginOptions": "1", "type": "28"}
            await self._request("POST", url_post, "Angemeldet bleiben", data=data)
            return password_sent
        if password_sent and not err_code and not err_txt and pgid not in (
            "ConvergedSignIn",
            "ConvergedSignInPassword",
        ):
            # An unknown interrupt page: try to continue it once.
            await self._request("POST", url_post, f"Microsoft {pgid}", data=common)
            return password_sent
        if password_sent:
            raise KngAuthError("Kennwort", f"Anmeldung abgelehnt ({pgid} {err_code})")
        data = {
            **common,
            "i13": "0",
            "login": self._email,
            "loginfmt": self._email,
            "type": "11",
            "LoginOptions": "3",
            "lrt": "",
            "lrtPartition": "",
            "hisRegion": "",
            "hisScaleUnit": "",
            "passwd": self._password,
            "ps": "2",
            "psRNGCDefaultType": "",
            "psRNGCEntropy": "",
            "psRNGCSLK": "",
            "PPSX": "",
            "NewUser": "1",
            "FoundMSAs": "",
            "fspost": "0",
            "i21": "0",
            "CookieDisclosure": "0",
            "IsFidoSupported": "0",
            "isSignupPost": "0",
            "DfpArtifact": "",
        }
        await self._request("POST", url_post, "Kennwort senden", data=data)
        return True

    async def _handle_b2c_page(self, settings: dict[str, Any]) -> None:
        hosts = settings.get("hosts", {})
        tenant = hosts.get("tenant", "")
        policy = hosts.get("policy", "")
        trans_id = settings.get("transId", "")
        csrf = settings.get("csrf", "")
        api = settings.get("api", "CombinedSigninAndSignup")
        parts = urlsplit(self._url)
        root = f"{parts.scheme}://{parts.netloc}{tenant}"
        headers = {"X-CSRF-TOKEN": csrf, "X-Requested-With": "XMLHttpRequest"}
        data = {
            "request_type": "RESPONSE",
            "signInName": self._email,
            "email": self._email,
            "logonIdentifier": self._email,
            "password": self._password,
        }
        text = await self._request(
            "POST",
            f"{root}/SelfAsserted?tx={trans_id}&p={policy}",
            "Kennwort senden",
            data=data,
            headers=headers,
        )
        try:
            status = json.loads(text)
        except ValueError:
            status = {}
        if str(status.get("status")) != "200":
            raise KngAuthError("Kennwort", f"Anmeldung abgelehnt: {status.get('message', text[:80])}")
        await self._request(
            "GET",
            f"{root}/api/{api}/confirmed?rememberMe=false&csrf_token={csrf}&tx={trans_id}&p={policy}",
            "Anmeldung bestätigen",
        )

    # ---------------------------------------------------------------- data
    async def open_consumption(self) -> list[Anlage]:
        await self._request("GET", urljoin(BASE_URL, CONSUMPTION_PATH), "Messwerte öffnen")
        if not self._logged_in:
            raise KngError("Messwerte öffnen", f"Nicht angemeldet: {page_summary(self._html)}")
        anlagen = parse_anlagen(self._html)
        if not anlagen and find_form(self._html, "frmSM") is not None:
            # No carousel: use the meter point that is shown.
            anlagen = [Anlage(index="", name="Strom", selected=True)]
        if not anlagen:
            raise KngError("Messwerte öffnen", f"Keine Anlagen erkannt: {page_summary(self._html)}")
        return anlagen

    async def _postback(self, target: str, changes: dict[str, str], step: str) -> None:
        form = find_form(self._html, "frmSM")
        if form is None:
            raise KngError(step, f"Formular nicht gefunden: {page_summary(self._html)}")
        data = dict(form.fields)
        data.update(changes)
        data["__EVENTTARGET"] = target
        data["__EVENTARGUMENT"] = ""
        await self._post_form(form, data, step)

    def _form(self) -> Form:
        form = find_form(self._html, "frmSM")
        if form is None:
            raise KngError("Messwerte", f"Formular nicht gefunden: {page_summary(self._html)}")
        return form

    async def select_anlage(self, anlage: Anlage) -> None:
        if "vergleich" not in (urlsplit(self._url).query or "") or (anlage.index and "selVK" not in self._html):
            # Pages after a postback have no plant list: open the page fresh.
            await self._request("GET", urljoin(BASE_URL, CONSUMPTION_PATH), "Messwerte öffnen")
        current = next((a for a in parse_anlagen(self._html) if a.selected), None)
        if anlage.index and (current is None or current.index != anlage.index):
            await self._postback(
                "btVKSelect", {"hfVKSelIndex": anlage.index}, f"Anlage {anlage.name} wählen"
            )
            if "Verbrauch" not in urlsplit(self._url).path:
                await self._request("GET", urljoin(BASE_URL, CONSUMPTION_PATH), "Messwerte öffnen")
        form = self._form()
        # Remember the meter point name.
        for value, text in form.options.get("ddAnlagen", []):
            if value == form.fields.get("ddAnlagen"):
                anlage.zaehlpunkt = value.split("|")[0]
        # Quarter-hour device, day period, original granularity.
        devices = form.options.get("ddDevices", [])
        qh = next((v for v, t in devices if "Viertelstunde" in t), None)
        if qh and form.fields.get("ddDevices") != qh:
            await self._postback("ddDevices", {"ddDevices": qh}, "Viertelstundenwerte wählen")
            form = self._form()
        if form.fields.get("ddPeriodCompare") != "Zeitraum: Tag":
            await self._postback(
                "ddPeriodCompare", {"ddPeriodCompare": "Zeitraum: Tag"}, "Zeitraum Tag wählen"
            )
            form = self._form()
        if form.fields.get("GRPpGranularity") != "rbGranularityOriginal":
            await self._postback(
                "rbGranularityOriginal",
                {"GRPpGranularity": "rbGranularityOriginal"},
                "¼-Stundenwerte wählen",
            )

    async def fetch_day(self, day: date) -> list[Point]:
        """Show the given day in the first comparison slot and parse it."""
        wanted = {
            "ddZR1Jahr": f"{day.year}",
            "ddZR1Monat": f"{day.month:02d}",
            "ddZR1Tag": f"{day.day:02d}",
        }
        for name in ("ddZR1Jahr", "ddZR1Monat", "ddZR1Tag"):
            form = self._form()
            if form.fields.get(name) == wanted[name]:
                continue
            values = [v for v, _ in form.options.get(name, [])]
            if wanted[name] not in values:
                raise KngError(f"Tag {day:%d.%m.%Y}", f"{name}={wanted[name]} nicht wählbar")
            changes = {name: wanted[name]}
            await self._postback(name, changes, f"Tag {day:%d.%m.%Y} wählen")
        self.last_page = self._html
        return parse_values(self._html, day)

    def official_day(self, day: date) -> tuple[float | None, float] | None:
        """Official (peak kW, total kWh) for a day shown in ZR1 or ZR2 of the last page."""
        form = find_form(self.last_page, "frmSM")
        sums = parse_summaries(self.last_page)
        if form is None or not sums:
            return None
        for i, slot in enumerate(("ZR1", "ZR2")):
            try:
                shown = date(
                    int(form.fields.get(f"dd{slot}Jahr", "0")),
                    int(form.fields.get(f"dd{slot}Monat", "0")),
                    int(form.fields.get(f"dd{slot}Tag", "0")),
                )
            except ValueError:
                continue
            if shown == day and i < len(sums):
                return sums[i]
        return None

    def page_info(self) -> str:
        """Non-personal description of the current measurement page."""
        form = find_form(self._html, "frmSM")
        days = sorted(parse_all_values(self._html))
        sel = ""
        if form is not None:
            sel = "ZR1={}.{}.{} ZR2={}.{}.{} Gerät={} Zeitraum={}".format(
                form.fields.get("ddZR1Tag"), form.fields.get("ddZR1Monat"), form.fields.get("ddZR1Jahr"),
                form.fields.get("ddZR2Tag"), form.fields.get("ddZR2Monat"), form.fields.get("ddZR2Jahr"),
                (form.fields.get("ddDevices") or "?").split("|")[5:6], form.fields.get("ddPeriodCompare"),
            )
        probe = ""
        m = re.search(r"<title>(?:(?!</title>).){0,10}\d\d(?:(?!</title>).){0,100}</title>", self._html, re.S)
        if m:
            probe = re.sub(r"\d", "9", m.group(0))
            probe = "; Muster: " + json.dumps(probe)[:160]
        return (
            f"{sel}{probe}; Tage mit Werten: {', '.join(f'{d:%d.%m.}' for d in days) or 'keine'}; "
            f"<title>={self._html.count('<title>')}, kWh={self._html.count('kWh')}, "
            f"svg={self._html.count('<svg')}; {page_summary(self._html)}"
        )


DETAIL_PATH = "Verbrauch?typ=detail"
CSV_LINE_RE = re.compile(
    r"^(\d\d)\.(\d\d)\.(\d{4}) (\d\d):(\d\d);[^;\n]*;[^;\n]*;[^;\n]*;[^;\n]*;[^;\n]*;[^;\n]*;"
    r"(\d+(?:,\d+)?);kWh",
    re.M,
)


def parse_csv(text: str) -> list[tuple[datetime, float]]:
    """Quarter hours of a portal download: [(start with time zone, kWh)].

    In October the hour 02:00-03:00 appears twice: first summer time, then winter time.
    """
    tz = ZoneInfo(TIMEZONE)
    result: list[tuple[datetime, float]] = []
    seen: set[tuple[int, ...]] = set()
    for dd, mm, yyyy, hh, mi, kwh in CSV_LINE_RE.findall(text):
        key = (int(yyyy), int(mm), int(dd), int(hh), int(mi))
        fold = 1 if key in seen else 0
        seen.add(key)
        start = datetime(*key, tzinfo=tz, fold=fold)
        result.append((start, _num(kwh)))
    return result


def _qh_device(form: Form, art: str = "QH") -> tuple[str, date] | None:
    """Quarter-hour ("QH") or daily ("D") device: (option value, first day with values)."""
    wort = "Viertelstunde" if art == "QH" else "Tageswerte"
    for value, text in form.options.get("ddDevices", []):
        parts = value.split("|")
        if wort in text or (len(parts) > 5 and parts[5] == art):
            try:
                return value, datetime.strptime(parts[1], "%Y%m%d").date()
            except (IndexError, ValueError):
                return value, date(2000, 1, 1)
    return None


class KngDetail:
    """Monthly downloads from the detail page ("Profil herunterladen")."""

    def __init__(self, client: KngClient) -> None:
        self.c = client

    async def select(self, anlage: Anlage) -> date | None:
        """Open the detail page for a plant; return the first day with quarter hours."""
        c = self.c
        await c._request("GET", urljoin(BASE_URL, DETAIL_PATH), "Detailseite öffnen")
        current = next((a for a in parse_anlagen(c._html) if a.selected), None)
        if anlage.index and (current is None or current.index != anlage.index):
            await c._postback("btVKSelect", {"hfVKSelIndex": anlage.index}, f"Detail {anlage.name} wählen")
            if "detail" not in (urlsplit(c._url).query or ""):
                await c._request("GET", urljoin(BASE_URL, DETAIL_PATH), "Detailseite öffnen")
        form = c._form()
        zp = next(
            (v.split("|")[0] for v, _ in form.options.get("ddAnlagen", []) if v == form.fields.get("ddAnlagen")),
            "",
        )
        if anlage.zaehlpunkt and zp and zp != anlage.zaehlpunkt:
            raise KngError(f"Detail {anlage.name}", "Falsche Anlage auf der Detailseite")
        dev = _qh_device(form)
        if dev is None:
            return None
        if form.fields.get("ddDevices") != dev[0]:
            await c._postback("ddDevices", {"ddDevices": dev[0]}, "Detail Viertelstundenwerte wählen")
            form = c._form()
        if form.fields.get("GRPpGranularity") != "rbGranularityOriginal":
            await c._postback(
                "rbGranularityOriginal", {"GRPpGranularity": "rbGranularityOriginal"}, "Detail ¼-Stundenwerte"
            )
        return dev[1]

    def daily_devices(self) -> list[tuple[str, date, date]]:
        """Daily-value devices (before the quarter hours): [(option value, first day, last day)]."""
        result = []
        for value, text in self.c._form().options.get("ddDevices", []):
            parts = value.split("|")
            if "Tageswerte" in text or (len(parts) > 5 and parts[5] == "D"):
                try:
                    result.append(
                        (
                            value,
                            datetime.strptime(parts[1], "%Y%m%d").date(),
                            datetime.strptime(parts[2], "%Y%m%d").date(),
                        )
                    )
                except (IndexError, ValueError):
                    continue
        return sorted(result, key=lambda d: d[1])

    async def use_device(self, value: str) -> None:
        if self.c._form().fields.get("ddDevices") != value:
            await self.c._postback("ddDevices", {"ddDevices": value}, "Detail Tageswerte wählen")

    async def month(self, year: int, month: int) -> list[tuple[datetime, float]] | None:
        """Download one month; None if the portal does not offer it."""
        c = self.c
        step = f"Monat {month:02d}.{year}"
        form = c._form()
        if form.fields.get("ddJahr") != str(year):
            if str(year) not in [v for v, _ in form.options.get("ddJahr", [])]:
                return None
            await c._postback("ddJahr", {"ddJahr": str(year)}, f"{step} Jahr wählen")
            form = c._form()
        mm = f"{month:02d}"
        if mm not in [v for v, _ in form.options.get("ddMonat", [])]:
            return None
        tage = [v for v, _ in form.options.get("ddTag", [])]
        if (
            form.fields.get("ddPeriod") != "Zeitraum: Monat"
            or form.fields.get("ddMonat") != mm
            or "-" not in form.fields.get("ddTag", "")
        ):
            await c._postback(
                "ddMonat",
                {"ddPeriod": "Zeitraum: Monat", "ddMonat": mm, "ddTag": tage[0] if tage else ""},
                f"{step} wählen",
            )
            form = c._form()
            if form.fields.get("ddMonat") != mm:
                raise KngError(step, f"Monat nicht gewählt: {c.page_info()}")
            if "-" not in form.fields.get("ddTag", ""):
                tage = [v for v, _ in form.options.get("ddTag", [])]
                await c._postback("ddTag", {"ddPeriod": "Zeitraum: Monat", "ddTag": tage[0]}, f"{step} ganzer Monat")
                form = c._form()
        data = dict(form.fields)
        data["__EVENTTARGET"] = "btDownload"
        data["__EVENTARGUMENT"] = ""
        url = urljoin(c._url, unescape(form.action)) if form.action else c._url
        try:
            async with c._session.post(
                url,
                data=data,
                headers={"User-Agent": USER_AGENT, "Accept-Language": "de-AT,de;q=0.9"},
                timeout=aiohttp.ClientTimeout(total=120),
            ) as resp:
                raw = await resp.read()
                ctype = resp.headers.get("Content-Type", "")
                c.trace.append(f"{step} herunterladen: {resp.status} {ctype[:40]} {len(raw)} Bytes")
                if resp.status >= 400:
                    raise KngError(step, f"HTTP {resp.status} beim Herunterladen")
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise KngError(step, f"Verbindungsfehler: {err}") from err
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("latin-1")
        if "<html" in text[:2000].lower() or "<form" in text[:5000].lower():
            # Not a file: maybe a message from the portal. Keep the page for the next steps.
            c._html = text
            raise KngError(step, f"Statt einer Datei kam eine Seite: {page_summary(text)}")
        werte = parse_csv(text)
        if not werte and text.strip() and not text.lstrip().startswith("Startdatum"):
            raise KngError(step, f"Datei nicht lesbar ({ctype[:40]}, {len(raw)} Bytes, Kopf: {text[:60]!r})")
        return werte
