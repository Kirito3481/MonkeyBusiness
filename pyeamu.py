from urllib.parse import urlparse, urlsplit, urlunparse, urlencode

import uvicorn

import ipaddress
import json
from os import name, path
from typing import Optional

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.responses import PlainTextResponse, RedirectResponse

import config
import modules
import utils.card as conv

from core_common import core_process_request, core_prepare_response, E
from core_database import get_db

import socket


# Open db.sqlite3 now rather than on the first request: a db.json from before SQLite is imported here.
get_db()


def urlpathjoin(parts, sep="/"):
    return sep + sep.join([x.lstrip(sep) for x in parts])


loopback = "127.0.0.1"

server_addresses = []
for host in ("localhost", config.ip, socket.gethostname()):
    server_addresses.append(f"{host}:{config.port}")

server_services_urls = []
for server_address in server_addresses:
    server_services_urls.append(
        urlunparse(("http", server_address, "/core", None, None, None))
    )

settings = {}
for s in (
    "ip",
    "port",
    "response_compression",
    "verbose_log",
    "arcade",
    "paseli",
    "maintenance_mode",
):
    settings[s] = getattr(config, s)

# ---- who may use the web interface
# /webui and the web api of the games (modules/*/api.py) show and change every player's card number and PIN, and no
# cabinet ever asks for them. They are for this computer itself and for the addresses of config.web_allowed, and
# only for pages that this server has handed out: another site, open in the browser of somebody who may use them,
# gets no answer to read and cannot have anything changed.
WEB_PATHS = ("/webui", *(router.prefix for router in modules.api_routers))


def _networks(entries):
    networks = []
    for entry in entries:
        try:
            networks.append(ipaddress.ip_network(str(entry).strip(), strict=False))
        except ValueError:
            print(f"config.web_allowed: {entry!r} is neither an address nor a network and is left out")
    return networks


WEB_ALLOWED = _networks(getattr(config, "web_allowed", []))

# What this server is called: its pages come from one of these names, and a request is for it only if it asks for
# one of them or for a plain address (a name that somebody else has given to the server's address is none: DNS
# rebinding). The addresses that connections arrive at are added as they come; a name of its own choice is listed
# in config.web_names.
OWN_NAMES = {"localhost", str(config.ip), socket.gethostname().lower(), f"{socket.gethostname().lower()}.local"}
OWN_NAMES.update(str(name).strip().lower() for name in getattr(config, "web_names", []))

_refused = set()  # who has been told so in the log already


def _address(text):
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return None
    return getattr(address, "ipv4_mapped", None) or address


def _is_own_name(name):
    if not name:
        return False
    address = _address(name)
    return name in OWN_NAMES or (address is not None and (address.is_loopback or str(address) in OWN_NAMES))


def is_own_page(origin):
    """Whether an Origin header names a page of this computer."""
    try:
        return _is_own_name(urlsplit(origin).hostname)
    except ValueError:
        return False


def _header(scope, name):
    return next((value.decode("latin-1") for key, value in scope["headers"] if key == name), None)


def web_refusal(scope):
    """Why a request for the web interface is not answered, or None if it is."""
    client, server = scope.get("client"), scope.get("server")
    address = _address(client[0]) if client else None
    # A connection from the address that it has arrived at comes from this computer.
    own = _address(server[0]) if server else None
    if address is None or not (address.is_loopback or address == own or any(address in network for network in WEB_ALLOWED)):
        who = client[0] if client else "an unknown address"
        if who not in _refused and len(_refused) < 100:
            _refused.add(who)
            print(f"web interface: {who} is not let in (web_allowed in config.py)")
        return (
            f"The web interface of this server is not open to {who}.\n"
            "Add this address to web_allowed in config.py and start the server again.\n"
        )
    host = _header(scope, b"host")
    if host is not None:
        try:
            name = urlsplit(f"//{host}").hostname
        except ValueError:
            name = None
        if not name or not (_is_own_name(name) or _address(name) is not None):
            return (
                f"The web interface of this server is not answered under the name {host[:100]}.\n"
                "Open it with the address of the server, or add the name to web_names in config.py and start the server again.\n"
            )
    origin = _header(scope, b"origin")
    # A page that was opened under the very name that is asked for now is the server's own: the name has passed.
    if origin is not None and not is_own_page(origin) and (host is None or origin.partition("://")[2].lower() != host.lower()):
        return f"The web interface of this server does not answer the page {origin[:100]}.\n"
    return None


class WebGuard:
    """Keeps the web interface to those who may use it (web_refusal). The requests of the games pass as they are."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            server = scope.get("server")
            if server and _address(server[0]) is not None:
                OWN_NAMES.add(str(_address(server[0])))
            if any(scope["path"] == p or scope["path"].startswith(p + "/") for p in WEB_PATHS):
                refusal = web_refusal(scope)
                if refusal is not None:
                    await PlainTextResponse(refusal, status_code=403)(scope, receive, send)
                    return
        await self.app(scope, receive, send)


class OwnPagesCORS(CORSMiddleware):
    """Lets the pages of this computer read the answers, under whichever of its names they have been opened, and no
    other site."""

    def is_allowed_origin(self, origin):
        return is_own_page(origin)


app = FastAPI()
for router in modules.routers:
    app.include_router(router)

# The middleware added last comes first: what WebGuard answers gets its CORS headers too.
app.add_middleware(WebGuard)
app.add_middleware(
    OwnPagesCORS,
    allow_origins=[],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


if path.exists("webui"):
    webui = True
    with open(path.join("webui", "monkey.json"), "w") as f:
        json.dump(settings, f, indent=2)
    app.mount("/webui", StaticFiles(directory="webui", html=True), name="webui")
else:
    webui = False

    @app.get("/webui")
    async def redirect_to_config():
        return RedirectResponse(url="/config")


# Enable ANSI escape sequences
if name == "nt":
    import ctypes

    kernel32 = ctypes.windll.kernel32
    kernel32.SetConsoleMode(kernel32.GetStdHandle(-11), 7)


if __name__ == "__main__":
    print(
        """
 █▄ ▄█ █▀█ █▄ █ █▄▀ ▀██ ▀▄▀
 █ ▀ █ █▄█ █ ▀█ █ █ ▄▄█  █

 ██▄ █ █ ▄▀▀ ▄█ █▄ █ ▀██ ▀█▀
 █▄█ ▀▄█ ▄██  █ █ ▀█ ▄▄█ █▄▄
"""
    )
    print()
    print("\033[1mGame Config\033[0m:")
    for server_services_url in server_services_urls:
        print(f"<services>\033[92m{server_services_url}\033[0m</services>")
    print("<!-- url_slash \033[92m0\033[0m or \033[92m1\033[0m -->")
    print()
    print("\033[1mWeb Interface\033[0m:")
    if webui:
        for server_address in server_addresses:
            print(f"http://{server_address}/webui/")
        others = ", ".join(str(network) for network in WEB_ALLOWED)
        print(f"open to this computer{' and ' + others if others else ' only'} (web_allowed in config.py)")
    else:
        print("/webui missing")
        print("download it here: https://github.com/drmext/BounceTrippy/releases")
    print()
    print("\033[1mSource Repository\033[0m:")
    print("https://github.com/drmext/MonkeyBusiness")
    print()
    uvicorn.run(
        "pyeamu:app",
        host="0.0.0.0",
        port=config.port,
        reload=getattr(config, "reload", True),
        timeout_keep_alive=getattr(config, "keep_alive", 300),
    )


@app.post("/core")
@app.post("/core/{gameinfo}/services/get")
async def services_get(
    request: Request,
    model: Optional[str] = None,
    f: Optional[str] = None,
    module: Optional[str] = None,
    method: Optional[str] = None,
):
    request_info = await core_process_request(request)

    # The address the client reached us at. A client that names the port in its Host header
    # (everything except the games' own HTTP stack does) must not get the port a second time:
    # "http://host:8000:8000/fwdr" is not a valid URL.
    request_address = urlparse(str(request.url)).netloc
    if ":" not in request_address.rsplit("]", 1)[-1]:  # no port given ("]" ends an IPv6 literal)
        request_address = f"{request_address}:{config.port}"

    services = {}

    for service in modules.routers:
        # A game is only told about the routers meant for it. These lists used to be read from
        # `services` (the result dict) instead of `service` (the router), which left them empty:
        # every game got every name, and with url_slash 1 a name led to whichever router happened
        # to carry that tag first rather than to the game's own router.
        model_blacklist = getattr(service, "model_blacklist", None) or []
        model_whitelist = getattr(service, "model_whitelist", None) or []

        if request_info["model"] in model_blacklist:
            continue

        if model_whitelist and request_info["model"] not in model_whitelist:
            continue

        # `a and b or c` is `(a and b) or c`: without the parentheses a router that has no
        # tags reached `service.tags[0]` and raised IndexError.
        if service.tags and (
            service.tags[0].startswith("api_")
            or service.tags[0] == "slashless_forwarder"
        ):
            continue

        if f == "services.get" or (module == "services" and method == "get"):
            # url_slash 0
            pre = "/fwdr"
        else:
            # url_slash 1
            pre = service.prefix
        # The tags are the e-amusement service names the game registers the router's modules on
        # (the second argument of XEmdwapa000036 / the CXrpcModule constructors in the game dll),
        # so they decide whether the game can send those requests at all. A router that serves
        # versions using different names lists them all (SDVX: "local2", NABLA "local").
        for tag in service.tags or [service.prefix]:
            k = tag.strip("/")
            if k and k not in services:  # a router with neither tag nor prefix has no name to offer
                services[k] = urlunparse(("http", request_address, pre, None, None, None))

    keepalive_params = {
        "pa": loopback,  # Router address
        "ia": loopback,  # Router address
        "ga": loopback,  # Center address
        "ma": loopback,  # Center address
        "t1": 15,  # At least 15 sec
        "t2": 120,  # At least 120 sec
    }
    services["keepalive"] = urlunparse(
        (
            "http",
            loopback,
            "/keepalive",
            None,
            urlencode(keepalive_params),
            None,
        )
    )
    services["ntp"] = urlunparse(("ntp", "pool.ntp.org", "/", None, None, None))

    response = E.response(
        E.services(
            expire=10800,
            mode="operation",
            product_domain=1,
            *[E.item(name=k, url=services[k]) for k in services],
        )
    )

    response_body, response_headers = await core_prepare_response(request, response)
    return Response(content=response_body, headers=response_headers)


@app.get("/")
async def redirect_to_webui():
    return RedirectResponse(url="/webui")


@app.get("/config")
async def get_config():
    return settings


@app.get("/conv/{card}")
async def card_conv(card: str):
    card = card.upper()
    lookalike = {
        "I": "1",
        "O": "0",
        "Q": "0",
        "V": "U",
    }
    for k, v in lookalike.items():
        card = card.replace(k, v)
    if card.startswith("E004") or card.startswith("012E"):
        card = "".join([c for c in card if c in "0123456789ABCDEF"])
        uid = card
        kid = conv.to_konami_id(card)
    else:
        card = "".join([c for c in card if c in conv.valid_characters])
        uid = conv.to_uid(card)
        kid = card
    return {"uid": uid, "konami_id": kid}
