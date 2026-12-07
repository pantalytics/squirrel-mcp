"""Contacts (CardDAV) backend: raw CardDAV over httpx + ``vobject`` for vCards.

There is no dominant modern CardDAV client library, so this speaks CardDAV
directly (PROPFIND to list books, addressbook-query REPORT to read cards, PUT/
DELETE to write) and leans on ``vobject`` for vCard parsing/serialising. Only this
module knows CardDAV; it returns the neutral dataclasses from ``providers.protocol``.

The configured ``carddav_url`` is a starting point, not a path: ``_discover``
walks RFC 6764's current-user-principal → addressbook-home-set hops, so the bare
host name a provider publishes, a discovery root and the home collection itself
all lead to the same books.

The login is the mailbox password, so a tool's ``addressbook`` must be one the
server listed (``_book_url``) and the auth only goes to trusted origins (``dav_auth``).
"""

from __future__ import annotations

import uuid
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import urljoin, urlparse

import httpx
import vobject

from ...config import SquirrelConfig
from ...logging_config import get_logger
from ..protocol import (
    AddressBookInfo,
    ContactAddress,
    ContactDetail,
    ContactSummary,
    ProviderAuthError,
    ProviderError,
    ProviderNotFoundError,
)
from .dav_auth import Origin, OriginBoundAuth, origin_of

logger = get_logger(__name__)

NS = {"d": "DAV:", "card": "urn:ietf:params:xml:ns:carddav"}

_PROPFIND_BOOKS = """<?xml version="1.0" encoding="utf-8"?>
<d:propfind xmlns:d="DAV:" xmlns:card="urn:ietf:params:xml:ns:carddav">
  <d:prop><d:resourcetype/><d:displayname/></d:prop>
</d:propfind>"""

_REPORT_CARDS = """<?xml version="1.0" encoding="utf-8"?>
<card:addressbook-query xmlns:d="DAV:" xmlns:card="urn:ietf:params:xml:ns:carddav">
  <d:prop><d:getetag/><card:address-data/></d:prop>
</card:addressbook-query>"""

_PROPFIND_PRINCIPAL = """<?xml version="1.0" encoding="utf-8"?>
<d:propfind xmlns:d="DAV:">
  <d:prop><d:current-user-principal/></d:prop>
</d:propfind>"""

_PROPFIND_HOME = """<?xml version="1.0" encoding="utf-8"?>
<d:propfind xmlns:d="DAV:" xmlns:card="urn:ietf:params:xml:ns:carddav">
  <d:prop><card:addressbook-home-set/></d:prop>
</d:propfind>"""

# The layout this backend assumed before it could discover one: SabreDAV-style
# servers keep address books under /addressbooks/ off the DAV root.
_LEGACY_BOOKS_PATH = "/addressbooks/"


class SoverinContactsProvider:
    """ContactsProvider backed by CardDAV (Soverin / any RFC 6352 server)."""

    def __init__(self, config: SquirrelConfig):
        self._base = config.carddav_url.rstrip("/")
        self._origin = f"{urlparse(self._base).scheme}://{urlparse(self._base).netloc}"
        self._books_url: Optional[str] = None  # filled by discovery on connect
        self._books: Dict[str, str] = {}  # id without trailing "/" -> id, as listed
        # Login goes only here: the configured origin plus what discovery names.
        self._trusted: Set[Origin] = {origin_of(self._base)}
        self._auth = OriginBoundAuth(config.login_username, config.mail_password, self._trusted)
        self._verify = config.tls_verify
        self._client: Optional[httpx.Client] = None

    @property
    def is_authenticated(self) -> bool:
        return self._client is not None

    def connect(self) -> None:
        self._client = httpx.Client(
            auth=self._auth, verify=self._verify, timeout=30, follow_redirects=True
        )
        # Discovery doubles as the credential check: its first PROPFIND is what
        # turns a wrong password into a 401.
        try:
            self._books_url = self._discover()
        except httpx.RequestError as e:
            raise ProviderError(f"Cannot reach CardDAV server: {e}") from e

    # ---- discovery ------------------------------------------------------- #
    def _discover(self) -> str:
        """Find the collection holding this account's address books.

        CardDAV fixes no paths, so the URL a customer pastes is one of three
        things depending on who published it: the bare host (iCloud), a
        discovery root (mailbox.org), or the address-book home itself
        (Fastmail). RFC 6764's two hops turn all three into the same answer --
        ask a URL for its ``current-user-principal``, then ask that principal
        for its ``addressbook-home-set``.

        This is what lets a provider catalog prefill a CardDAV URL at all.
        Without it every entry would have to spell out a home collection that
        most providers do not publish and no customer can guess, which is why
        the entries that skipped CardDAV skipped it.
        """
        for start in self._starting_points():
            principal = self._prop_href(
                self._probe(start, _PROPFIND_PRINCIPAL), "d:current-user-principal"
            )
            if not principal:
                continue
            principal_url = self._learn(self._abs(principal, start))
            home = self._prop_href(
                self._probe(principal_url, _PROPFIND_HOME),
                "card:addressbook-home-set",
            )
            if home:
                return self._learn(self._abs(home, principal_url))

        # Servers that answer neither property: the pre-discovery convention
        # first, then the URL as given -- which is already right whenever the
        # customer pasted the home collection itself.
        for fallback in (self._base + _LEGACY_BOOKS_PATH, self._base + "/"):
            if self._probe(fallback, _PROPFIND_BOOKS) is not None:
                logger.debug("CardDAV discovery fell back to %s", fallback)
                return fallback
        raise ProviderError(f"No CardDAV address books found under {self._base}")

    def _starting_points(self) -> List[str]:
        """Where to begin discovery: the URL as given, then RFC 6764's paths.

        A customer who pastes a deep link gets discovery from there; one who
        pastes only a host name gets the well-known redirect the standard
        reserves for exactly that case.
        """
        candidates = [
            self._base + "/",
            f"{self._origin}/.well-known/carddav",
            f"{self._origin}/",
        ]
        return list(dict.fromkeys(candidates))

    def _probe(self, url: str, body: str) -> Optional[ET.Element]:
        """PROPFIND that answers "not here" instead of raising.

        Discovery walks URLs that are allowed to be wrong, so a 404 or a 405 is
        information. A 401 is not: bad credentials are the answer, and moving
        on to the next URL would only turn a clear login failure into a
        confusing "no address books found".
        """
        self.authenticate()
        r = self._client.request(
            "PROPFIND", url,
            headers={"Depth": "0", "Content-Type": "application/xml; charset=utf-8"},
            content=body,
        )
        if r.status_code == 401:
            raise ProviderAuthError("CardDAV login failed (401)")
        if r.status_code != 207:
            return None
        try:
            return ET.fromstring(r.content)
        except ET.ParseError:
            return None

    @staticmethod
    def _prop_href(root: Optional[ET.Element], prop: str) -> str:
        if root is None:
            return ""
        return (root.findtext(f".//{prop}/d:href", default="", namespaces=NS) or "").strip()

    def authenticate(self) -> None:
        if self._client is None:
            self.connect()

    def disconnect(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def _abs(self, href: str, base: Optional[str] = None) -> str:
        """Resolve an href the way WebDAV does: against the URL it came from."""
        return urljoin(base or self._origin + "/", href)

    def _learn(self, url: str) -> str:
        """Trust the origin of a URL a trusted server handed us during discovery.

        Never a downgrade: an https account does not start sending its login
        in the clear because a response said http.
        """
        if not (url.startswith("http://") and self._base.startswith("https://")):
            self._trusted.add(origin_of(url))
        return url

    def _book_url(self, addressbook: str) -> str:
        """The book's URL if the server listed it, else refuse (cf. ``_calendar_by_id``)."""
        self.authenticate()
        ref = self._abs(addressbook, self._books_url).rstrip("/")
        if ref not in self._books:
            self.list_addressbooks()
        if ref not in self._books:
            raise ProviderNotFoundError(f"Address book not found: {addressbook}")
        return self._books[ref]

    def _propfind(self, url: str, depth: int) -> ET.Element:
        self.authenticate()
        r = self._client.request(
            "PROPFIND", url,
            headers={"Depth": str(depth), "Content-Type": "application/xml; charset=utf-8"},
            content=_PROPFIND_BOOKS,
        )
        if r.status_code == 401:
            raise ProviderAuthError("CardDAV login failed (401)")
        if r.status_code == 404:
            raise ProviderNotFoundError(f"Not found: {url}")
        if r.status_code != 207:
            raise ProviderError(f"PROPFIND {url} returned HTTP {r.status_code}")
        return ET.fromstring(r.content)

    def _report_cards(self, book_url: str) -> List[Tuple[str, str, str]]:
        """Return [(href, vcard_text, etag)] for every card in an address book.

        The ETag rides along so a write can send it back as ``If-Match``: an
        update is read-modify-write on the whole card, and without it the
        write would silently overwrite whatever another client saved between
        our read and our PUT.
        """
        self.authenticate()
        r = self._client.request(
            "REPORT", book_url,
            headers={"Depth": "1", "Content-Type": "application/xml; charset=utf-8"},
            content=_REPORT_CARDS,
        )
        if r.status_code == 401:
            raise ProviderAuthError("CardDAV login failed (401)")
        if r.status_code not in (207, 200):
            raise ProviderError(f"REPORT {book_url} returned HTTP {r.status_code}")
        root = ET.fromstring(r.content)
        out = []
        for resp in root.findall("d:response", NS):
            href = resp.findtext("d:href", default="", namespaces=NS)
            data = resp.findtext(".//card:address-data", default="", namespaces=NS)
            etag = (resp.findtext(".//d:getetag", default="", namespaces=NS) or "").strip()
            if href and data and href.lower().endswith(".vcf"):
                out.append((self._abs(href, book_url), data, etag))
        return out

    # ---- reads ----------------------------------------------------------- #
    def list_addressbooks(self) -> List[AddressBookInfo]:
        self.authenticate()  # discovery is what fills _books_url
        root = self._propfind(self._books_url, depth=1)
        books = []
        for resp in root.findall("d:response", NS):
            if resp.find(".//card:addressbook", NS) is None:
                continue
            href = resp.findtext("d:href", default="", namespaces=NS)
            name = resp.findtext(".//d:displayname", default="", namespaces=NS)
            book_id = self._abs(href, self._books_url)
            books.append(AddressBookInfo(id=book_id, name=name or "(unnamed)"))
        self._books = {b.id.rstrip("/"): b.id for b in books}  # all a tool may name
        return books

    def search_contacts(
        self,
        addressbook: str,
        *,
        query: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Tuple[List[ContactSummary], int]:
        cards = self._report_cards(self._book_url(addressbook))
        summaries = []
        for _href, text, _etag in cards:
            try:
                summaries.append(self._to_summary(text, addressbook))
            except Exception:  # noqa: BLE001 - skip unparseable cards
                continue
        if query:
            q = query.lower()
            summaries = [
                c for c in summaries
                if q in c.full_name.lower()
                or any(q in e.lower() for e in c.emails)
                or (c.organization and q in c.organization.lower())
            ]
        summaries.sort(key=lambda c: c.full_name.lower())
        total = len(summaries)
        return summaries[offset : offset + limit], total

    def get_contact(self, addressbook: str, uid: str) -> ContactDetail:
        _, text, _ = self._find_card(addressbook, uid)
        card = vobject.readOne(text)
        return self._to_detail(card, addressbook)

    # ---- writes ---------------------------------------------------------- #
    def create_contact(
        self,
        addressbook: str,
        full_name: str,
        *,
        emails: Optional[List[str]] = None,
        phones: Optional[List[str]] = None,
        organization: Optional[str] = None,
        addresses: Optional[List[ContactAddress]] = None,
    ) -> str:
        uid = str(uuid.uuid4())
        card = vobject.vCard()
        card.add("uid").value = uid
        card.add("fn").value = full_name
        n = card.add("n")
        parts = full_name.split(" ", 1)
        n.value = vobject.vcard.Name(
            family=parts[1] if len(parts) > 1 else "", given=parts[0]
        )
        for em in emails or []:
            e = card.add("email")
            e.value = em
            e.type_param = "INTERNET"
        for ph in phones or []:
            card.add("tel").value = ph
        if organization:
            card.add("org").value = [organization]
        if addresses:
            self._write_addresses(card, addresses)

        href = urljoin(self._book_url(addressbook).rstrip("/") + "/", f"{uid}.vcf")
        r = self._client.put(
            href,
            content=card.serialize(),
            headers={"Content-Type": "text/vcard; charset=utf-8", "If-None-Match": "*"},
        )
        if r.status_code not in (200, 201, 204):
            raise ProviderError(f"Create contact failed: HTTP {r.status_code}")
        return uid

    def update_contact(
        self,
        addressbook: str,
        uid: str,
        *,
        full_name: Optional[str] = None,
        emails: Optional[List[str]] = None,
        phones: Optional[List[str]] = None,
        organization: Optional[str] = None,
        addresses: Optional[List[ContactAddress]] = None,
    ) -> str:
        href, text, etag = self._find_card(addressbook, uid)
        card = vobject.readOne(text)
        if full_name is not None:
            card.fn.value = full_name
        if emails is not None:
            for e in list(card.contents.get("email", [])):
                card.remove(e)
            for em in emails:
                e = card.add("email")
                e.value = em
                e.type_param = "INTERNET"
        if phones is not None:
            for t in list(card.contents.get("tel", [])):
                card.remove(t)
            for ph in phones:
                card.add("tel").value = ph
        if organization is not None:
            if hasattr(card, "org"):
                card.org.value = [organization]
            else:
                card.add("org").value = [organization]
        if addresses is not None:
            self._write_addresses(card, addresses)
        self.authenticate()
        r = self._client.put(
            href,
            content=card.serialize(),
            headers={"Content-Type": "text/vcard; charset=utf-8", **self._if_match(etag)},
        )
        if r.status_code == 412:
            raise ProviderError(
                f"Contact {uid} changed on the server since it was read; read it again and retry"
            )
        if r.status_code not in (200, 201, 204):
            raise ProviderError(f"Update contact failed: HTTP {r.status_code}")
        return uid

    def delete_contact(self, addressbook: str, uid: str) -> None:
        href, _, etag = self._find_card(addressbook, uid)
        self.authenticate()
        r = self._client.delete(href, headers=self._if_match(etag))
        if r.status_code == 412:
            raise ProviderError(
                f"Contact {uid} changed on the server since it was read; read it again and retry"
            )
        if r.status_code not in (200, 204):
            raise ProviderError(f"Delete contact failed: HTTP {r.status_code}")

    # ---- helpers --------------------------------------------------------- #
    def _find_card(self, addressbook: str, uid: str) -> Tuple[str, str, str]:
        for href, text, etag in self._report_cards(self._book_url(addressbook)):
            try:
                card = vobject.readOne(text)
            except Exception:  # noqa: BLE001
                continue
            if getattr(getattr(card, "uid", None), "value", None) == uid:
                return href, text, etag
        raise ProviderNotFoundError(f"Contact {uid} not found in {addressbook}")

    @classmethod
    def _to_summary(cls, text: str, addressbook: str) -> ContactSummary:
        card = vobject.readOne(text)
        return ContactSummary(
            uid=getattr(getattr(card, "uid", None), "value", "") or "",
            addressbook=addressbook,
            full_name=getattr(getattr(card, "fn", None), "value", "") or "",
            emails=[e.value for e in card.contents.get("email", [])],
            phones=[t.value for t in card.contents.get("tel", [])],
            organization=cls._org(card),
        )

    @classmethod
    def _to_detail(cls, card, addressbook: str) -> ContactDetail:
        return ContactDetail(
            uid=getattr(getattr(card, "uid", None), "value", "") or "",
            addressbook=addressbook,
            full_name=getattr(getattr(card, "fn", None), "value", "") or "",
            emails=[e.value for e in card.contents.get("email", [])],
            phones=[t.value for t in card.contents.get("tel", [])],
            organization=cls._org(card),
            title=getattr(getattr(card, "title", None), "value", None),
            note=getattr(getattr(card, "note", None), "value", None),
            addresses=cls._addresses(card),
        )

    @staticmethod
    def _if_match(etag: str) -> dict:
        """``If-Match`` for a write, when the REPORT handed us an ETag at all."""
        return {"If-Match": etag} if etag else {}

    # ---- addresses ------------------------------------------------------- #
    # vCard's ADR is seven ``;``-separated components in a fixed order:
    # po_box;extended;street;city;region;postal_code;country. ``vobject``
    # does the escaping (``;`` ``,`` ``\`` and newlines) in both directions;
    # what this layer adds is the params, which differ per vCard version and
    # are written in the dialect the card already speaks so a 3.0 card stays
    # 3.0 and a 4.0 card stays 4.0.

    @classmethod
    def _addresses(cls, card) -> List[ContactAddress]:
        out = []
        for adr in card.contents.get("adr", []):
            v = adr.value
            types = [t.lower() for t in adr.params.get("TYPE", [])]
            pref = adr.params.get("PREF", [])
            out.append(ContactAddress(
                type="work" if "work" in types else "home",
                street=cls._component(v.street),
                extended=cls._component(v.extended),
                po_box=cls._component(v.box),
                city=cls._component(v.city),
                region=cls._component(v.region),
                postal_code=cls._component(v.code),
                country=cls._component(v.country),
                # 3.0 spells it TYPE=PREF; 4.0 PREF=1 (lower is more preferred).
                preferred="pref" in types or pref == ["1"],
            ))
        return out

    @staticmethod
    def _component(value) -> str:
        # A component holding an unescaped ``,`` parses as a list.
        if isinstance(value, list):
            return ", ".join(str(v) for v in value if v)
        return str(value or "")

    @classmethod
    def _write_addresses(cls, card, addresses: List[ContactAddress]) -> None:
        """Replace every ADR (and the 3.0 LABELs that describe them)."""
        for a in list(card.contents.get("adr", [])):
            card.remove(a)
        # A LABEL is a client's own rendering of an ADR; one left behind would
        # describe an address that no longer exists.
        for lab in list(card.contents.get("label", [])):
            card.remove(lab)
        v4 = getattr(getattr(card, "version", None), "value", "3.0") == "4.0"
        for a in addresses:
            adr = card.add("adr")
            adr.value = vobject.vcard.Address(
                box=a.po_box, extended=a.extended, street=a.street, city=a.city,
                region=a.region, code=a.postal_code, country=a.country,
            )
            kind = a.type if a.type in ("home", "work") else "home"
            if v4:
                adr.params["TYPE"] = [kind]
                if a.preferred:
                    adr.params["PREF"] = ["1"]
            else:
                adr.params["TYPE"] = [kind.upper()] + (["PREF"] if a.preferred else [])

    @staticmethod
    def _org(card) -> Optional[str]:
        org = getattr(card, "org", None)
        if org is None:
            return None
        val = org.value
        if isinstance(val, list):
            return ", ".join(str(v) for v in val if v)
        return str(val)
