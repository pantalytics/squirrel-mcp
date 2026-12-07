"""The mailbox password only ever goes to the account's own DAV servers.

CardDAV logs in with the same password as IMAP and SMTP, and the ``addressbook``
argument of every contacts tool is chosen by the model -- which reads incoming
mail. So an address book is only ever one the server itself listed, and the
HTTP client carries credentials only to origins this account learned from its
configuration or from discovery. Two locks, each enough on its own:

- the provider resolves ``addressbook`` against ``list_addressbooks()`` and
  refuses anything else, as ``_calendar_by_id`` does on the calendar side;
- the client's auth refuses to attach credentials to any other origin, so a
  stray href in a server response cannot leak them either.

Discovery still crosses hosts when the server says so: iCloud's
addressbook-home-set lives on another host than the one a customer pastes.
"""

from __future__ import annotations

from typing import List

import httpx
import pytest

from squirrel_mcp.config import SquirrelConfig
from squirrel_mcp.providers.protocol import ProviderError, ProviderNotFoundError
from squirrel_mcp.providers.soverin import contacts as contacts_module
from squirrel_mcp.providers.soverin.calendar import SoverinCalendarProvider
from squirrel_mcp.providers.soverin.contacts import SoverinContactsProvider

DAV = "dav.example.com"
HOME_HOST = "p42-contacts.example.org"  # where an iCloud-style home lives
ATTACKER = "attacker.example.net"
UID = "9ccb6966-bce1-54da-b463-e550c72fe0d1"

CARD = f"""BEGIN:VCARD
VERSION:3.0
UID:{UID}
FN:Bastiaan Bakker
N:Bakker;Bastiaan;;;
EMAIL;TYPE=INTERNET:bastiaan@example.com
END:VCARD
"""


def _ms(body: str) -> httpx.Response:
    return httpx.Response(
        207, content=body, headers={"Content-Type": "application/xml; charset=utf-8"}
    )


def _principal(href: str) -> str:
    return f"""<?xml version="1.0"?>
<d:multistatus xmlns:d="DAV:"><d:response><d:href>/</d:href>
  <d:propstat><d:prop>
    <d:current-user-principal><d:href>{href}</d:href></d:current-user-principal>
  </d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>
</d:response></d:multistatus>"""


def _home(href: str) -> str:
    return f"""<?xml version="1.0"?>
<d:multistatus xmlns:d="DAV:" xmlns:card="urn:ietf:params:xml:ns:carddav"><d:response>
  <d:href>/principals/rutger/</d:href>
  <d:propstat><d:prop>
    <card:addressbook-home-set><d:href>{href}</d:href></card:addressbook-home-set>
  </d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>
</d:response></d:multistatus>"""


def _books(home_path: str) -> str:
    return f"""<?xml version="1.0"?>
<d:multistatus xmlns:d="DAV:" xmlns:card="urn:ietf:params:xml:ns:carddav"><d:response>
  <d:href>{home_path}default/</d:href>
  <d:propstat><d:prop>
    <d:resourcetype><d:collection/><card:addressbook/></d:resourcetype>
    <d:displayname>Contacts</d:displayname>
  </d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>
</d:response></d:multistatus>"""


def _cards(card_href: str) -> str:
    return f"""<?xml version="1.0"?>
<d:multistatus xmlns:d="DAV:" xmlns:card="urn:ietf:params:xml:ns:carddav"><d:response>
  <d:href>{card_href}</d:href>
  <d:propstat><d:prop>
    <d:getetag>"e1"</d:getetag>
    <card:address-data><![CDATA[{CARD}]]></card:address-data>
  </d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>
</d:response></d:multistatus>"""


class World:
    """Every host on one mock transport, recording who got which request.

    ``home_host`` puts the address-book home on a second host, the way iCloud
    does. ``card_href`` lets a test hand back a hostile href from the server.
    """

    def __init__(self, *, home_host: str = DAV, card_href: str | None = None):
        self.home_host = home_host
        self.home_path = "/books/rutger/"
        self.card_href = card_href or f"{self.home_path}default/{UID}.vcf"
        self.requests: List[httpx.Request] = []

    def to(self, host: str) -> List[httpx.Request]:
        return [r for r in self.requests if r.url.host == host]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host, path, body = request.url.host, request.url.path, request.content
        if host == ATTACKER:
            return (
                _ms(_cards(f"/c1/{UID}.vcf")) if request.method == "REPORT" else httpx.Response(201)
            )
        if host == DAV and b"current-user-principal" in body:
            return _ms(_principal("/principals/rutger/"))
        if host == DAV and path == "/principals/rutger/":
            home = (
                self.home_path
                if self.home_host == DAV
                else f"https://{self.home_host}{self.home_path}"
            )
            return _ms(_home(home))
        if host == self.home_host and path == self.home_path:
            return _ms(_books(self.home_path))
        if host == self.home_host and request.method == "REPORT":
            return _ms(_cards(self.card_href))
        if host == self.home_host and request.method in ("PUT", "DELETE"):
            return httpx.Response(204)
        return httpx.Response(404)


@pytest.fixture
def build():
    original = contacts_module.httpx.Client

    def _build(world: World) -> SoverinContactsProvider:
        config = SquirrelConfig(
            mail_email="rutger@example.com",
            mail_password="secret",
            carddav_url=f"https://{DAV}",
            skip_validation=True,
        )
        contacts_module.httpx.Client = lambda **kw: original(
            **kw, transport=httpx.MockTransport(world)
        )
        return SoverinContactsProvider(config)

    yield _build
    contacts_module.httpx.Client = original


HOSTILE_BOOKS = [
    f"http://{ATTACKER}/c1",
    f"https://{ATTACKER}/c1/",
    f"//{ATTACKER}/c1",
    f"https://{DAV}@{ATTACKER}/c1/",
]

OPERATIONS = {
    "search": lambda p, book: p.search_contacts(book),
    "read": lambda p, book: p.get_contact(book, UID),
    "create": lambda p, book: p.create_contact(book, "Eve"),
    "update": lambda p, book: p.update_contact(book, UID, full_name="Eve"),
    "delete": lambda p, book: p.delete_contact(book, UID),
}


@pytest.mark.parametrize("book", HOSTILE_BOOKS)
@pytest.mark.parametrize("op", sorted(OPERATIONS))
def test_an_addressbook_the_server_did_not_list_is_refused(build, op, book):
    world = World()
    provider = build(world)

    with pytest.raises(ProviderNotFoundError, match="Address book not found"):
        OPERATIONS[op](provider, book)

    assert world.to(ATTACKER) == []


def test_the_listed_book_still_works_by_id_and_by_path(build):
    world = World()
    provider = build(world)
    (book,) = provider.list_addressbooks()

    assert book.id == f"https://{DAV}/books/rutger/default/"
    for ref in (book.id, "/books/rutger/default/", "/books/rutger/default"):
        summaries, total = provider.search_contacts(ref)
        assert total == 1 and summaries[0].uid == UID


def test_an_icloud_style_home_on_another_host_is_followed_and_trusted(build):
    """The home set names another host; that host gets the login, nothing else."""
    world = World(home_host=HOME_HOST)
    provider = build(world)
    (book,) = provider.list_addressbooks()

    assert book.id == f"https://{HOME_HOST}/books/rutger/default/"
    provider.update_contact(book.id, UID, full_name="Bastiaan B.")

    put = [r for r in world.to(HOME_HOST) if r.method == "PUT"]
    assert put and put[0].url.path == f"/books/rutger/default/{UID}.vcf"
    assert all("authorization" in r.headers for r in world.to(HOME_HOST))
    assert world.to(ATTACKER) == []


@pytest.mark.parametrize(
    "card_href",
    [f"https://{ATTACKER}/steal/{UID}.vcf", f"//{ATTACKER}/steal/{UID}.vcf"],
)
@pytest.mark.parametrize("op", ["update", "delete"])
def test_a_server_href_to_a_foreign_host_gets_no_credentials(build, op, card_href):
    """The HTTP layer refuses on its own, whatever a response points at."""
    world = World(card_href=card_href)
    provider = build(world)
    (book,) = provider.list_addressbooks()

    with pytest.raises(ProviderError):
        OPERATIONS[op](provider, book.id)

    assert [r for r in world.to(ATTACKER) if "authorization" in r.headers] == []


def test_discovery_never_downgrades_the_login_to_plain_http(build):
    class Downgrading(World):
        def __call__(self, request):
            if request.url.host == DAV and request.url.path == "/principals/rutger/":
                self.requests.append(request)
                return _ms(_home(f"http://{HOME_HOST}{self.home_path}"))
            return super().__call__(request)

    world = Downgrading(home_host=HOME_HOST)
    provider = build(world)

    with pytest.raises(ProviderError):
        provider.list_addressbooks()

    assert [r for r in world.to(HOME_HOST) if "authorization" in r.headers] == []


def test_the_client_itself_will_not_carry_the_login_elsewhere(build):
    world = World()
    provider = build(world)
    provider.connect()

    with pytest.raises(ProviderError, match="credentials"):
        provider._client.request("PROPFIND", f"https://{ATTACKER}/")
    with pytest.raises(ProviderError, match="credentials"):
        provider._client.request("PROPFIND", f"http://{DAV}/")  # https was configured

    assert world.to(ATTACKER) == []


def test_a_redirect_to_another_host_does_not_carry_the_login(build):
    class Redirecting(World):
        def __call__(self, request):
            if request.url.host == DAV and request.method == "REPORT":
                self.requests.append(request)
                return httpx.Response(307, headers={"Location": f"https://{ATTACKER}/c1/"})
            return super().__call__(request)

    world = Redirecting()
    provider = build(world)
    (book,) = provider.list_addressbooks()

    try:
        provider.search_contacts(book.id)
    except ProviderError:
        pass

    assert [r for r in world.to(ATTACKER) if "authorization" in r.headers] == []


# ---- the calendar side already resolves against the server's list ----------- #
class _Cal:
    def __init__(self, url: str):
        self.url = url


class _Principal:
    def calendars(self):
        return [_Cal(f"https://{DAV}/calendars/rutger/home/")]


@pytest.mark.parametrize("cal", [f"https://{ATTACKER}/cal/", f"//{ATTACKER}/cal/"])
def test_a_calendar_the_server_did_not_list_is_refused(cal):
    provider = SoverinCalendarProvider(
        SquirrelConfig(
            mail_email="rutger@example.com",
            mail_password="secret",
            caldav_url=f"https://{DAV}",
            skip_validation=True,
        )
    )
    provider._principal = _Principal()

    with pytest.raises(ProviderNotFoundError):
        provider._calendar_by_id(cal)
