import inspect
from glob import glob
from importlib import util
from os import path
from typing import Optional

from fastapi import APIRouter, Request, Response

from core_common import core_process_request, core_prepare_response, E

# Every .py file below this folder is executed once to collect what it offers:
#   routers   the file's `router`, for url_slash 1 (pyeamu mounts them and builds services.get from them)
#   api_routers   those of them that are the web api of a game (api.py): not for everybody, see pyeamu's WebGuard
#   handlers  the file's public coroutines by lower-case name, for url_slash 0 (see forward_slashless)
# The files run as anonymous modules, NOT as `modules.<game>.<file>`: a `from modules.x.y import z`
# elsewhere therefore imports a second copy of that file. State that two files share has to live in
# a module that is only ever reached through such an import (see modules/reflec/state.py).
routers = []
api_routers = []
handlers = {}

for module_path in glob(path.join(path.dirname(__file__), "**/*.py"), recursive=True):
    if path.basename(module_path) == "__init__.py":
        continue

    spec = util.spec_from_file_location("", module_path)
    module = util.module_from_spec(spec)
    spec.loader.exec_module(module)

    if getattr(module, "router", None) is not None:
        routers.append(module.router)
        if path.basename(module_path) == "api.py":
            api_routers.append(module.router)

    if path.basename(module_path) == "api.py":
        continue  # web api of a game, never requested by a cabinet
    for name, obj in vars(module).items():
        # only what the file defines itself: a coroutine it imported belongs to another copy
        if name.startswith("_") or not inspect.iscoroutinefunction(obj) or obj.__module__ != module.__name__:
            continue
        previous = handlers.get(name.lower())
        if previous is not None:
            print(f"url_slash 0: handler {name} of {inspect.getsourcefile(previous)} is replaced by {module_path}")
        handlers[name.lower()] = obj


# With url_slash 0 a game posts everything to /fwdr?model=..&f=<module>.<method> and the handler is
# found by name. Most handlers are simply called <module>_<method>. The games below differ, each
# entry turns (module, method) into (handler name, arguments passed before the request):
def _ddr(module, method):
    # only DDR's eventlog modules share their name with other games
    return (f"ddr_{module}_{method}", ()) if module.startswith("eventlo") else None


def _sdvx(module, method):
    # game.sv6_common is game_sv6_common (modules/sdvx/exceedgear.py, nabla.py = sv7) and needs no rule;
    # only the eventlog module shares its name with other games
    return (f"sdvx_{module}_{method}", ()) if module == "eventlog" else None


def _drs(module, method):
    name = f"drs_{module}_{method}".lower()
    if name in handlers:
        return name, ()
    # game.get_playdata_1p -> drs_game_get_playdata("1p", request): the method ends with the player's side
    method, _, player = method.rpartition("_")
    name = f"drs_{module}_{method}".lower()
    if name in handlers and next(iter(inspect.signature(handlers[name]).parameters), None) == "player":
        return name, (player,)
    return None


def _gitadora(module, method):
    if module == "lobby":
        return f"gitadora_{module}_{method}", ()
    # bh_gametop.get -> gitadora_gametop_get("bh", request): the module carries the cabinet type
    parts = module.split("_")
    return f"gitadora_{parts[-1]}_{method}", (parts[0],)


GAME_HANDLER_NAMES = {
    "MDX": _ddr,
    "REC": _drs,
    "KFC": _sdvx,
    "M32": _gitadora,
    "PIX": lambda module, method: (f"museca_{module}_{method}", ()),
}


def find_handler(game_code, module, method):
    """The handler for <module>.<method> of a game and the arguments that go before the request, or None."""
    candidates = [(f"{module}_{method}", ())]
    if game_code in GAME_HANDLER_NAMES:
        candidates.append(GAME_HANDLER_NAMES[game_code](module, method))
    for candidate in candidates:
        if candidate is not None and candidate[0].lower() in handlers:
            return handlers[candidate[0].lower()], candidate[1]
    return None


router = APIRouter(tags=["slashless_forwarder"])


@router.post("/fwdr")
async def forward_slashless(
    request: Request,
    model: Optional[str] = None,
    f: Optional[str] = None,
    module: Optional[str] = None,
    method: Optional[str] = None,
):
    if f is not None:
        module, _, method = f.partition(".")
    game_code = (model or "").split(":")[0]

    found = find_handler(game_code, module or "", method or "")
    if found is None:
        print(f"url_slash 0: no handler for {module}.{method} ({game_code or 'no model'}). Try URL Slash 1 (On) if this game is supported.")
        return Response(status_code=404)
    handler, arguments = found
    return await handler(*arguments, request)


# With url_slash 1 a request goes to the first route registered for its path, whatever the game:
# the model_whitelist of a router only decides what services.get tells a game. eventlog.write is the
# one request several games send to the same path (/local2/<model>/eventlog/write), and their answers
# differ. So each game registers it for paths that start with its own model code
# ("/KFC{gameinfo}/eventlog/write"), and everything else arrives here: a path that does not name the
# game is passed on by the model in the request, a game without an answer of its own gets a plain one.
@router.post("/local/{gameinfo}/eventlog/write")
@router.post("/local2/{gameinfo}/eventlog/write")
async def eventlog_write_by_model(request: Request):
    request_info = await core_process_request(request)
    if not request_info:
        return Response(status_code=400)

    found = find_handler(request_info["model"], "eventlog", "write")
    if found is not None:
        handler, arguments = found
        return await handler(*arguments, request)

    response = E.response(
        E.eventlog(
            E.gamesession(9999999, __type="s64"),
            E.logsendflg(0, __type="s32"),
            E.logerrlevel(0, __type="s32"),
            E.evtidnosendflg(0, __type="s32"),
        )
    )

    response_body, response_headers = await core_prepare_response(request, response)
    return Response(content=response_body, headers=response_headers)


routers.append(router)
