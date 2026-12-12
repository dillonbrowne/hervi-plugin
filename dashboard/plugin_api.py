"""The Hervi plugin's dashboard routes: `POST /api/plugins/hervi/push/{status,register,unregister,challenge,attest,renew}`.

FastAPI glue only. Hermes imports this file on its own (`dashboard/manifest.json`'s `api`): in the dashboard for the
launch profile, and in a profile's plugin host child for the other profiles, where the plugin's `register()` never
runs. So it loads the plugin folder as a private package (a name of its own, never `hermes_plugins.hervi`) and hands
every request to `routes.serve`: the body, read only up to the route's limit (`routes.body_limit`), and the request, for the
dashboard's sensitive-route admission (`bridge.route_admitted`). Everything else lives in `routes.py`.

The routes take ids only in the body, so no path Hermes logs carries one. A plugin host keeps the router it loaded:
restart `hermes serve` after `hermes plugins update`.
"""

import hashlib
import importlib.util
import sys
import threading
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

PLUGIN_DIR = Path(__file__).resolve().parents[1]
#: The private package's name: one per plugin folder, apart from the copy Hermes loads as hermes_plugins.hervi.
PACKAGE = "_hervi_push_routes_" + hashlib.sha256(str(PLUGIN_DIR).encode("utf-8")).hexdigest()[:12]

router = APIRouter()
_lock = threading.Lock()


def load_package() -> Any:
    """The plugin folder as the private package `PACKAGE`, imported once."""
    module = sys.modules.get(PACKAGE)
    if module is not None:
        return module
    with _lock:
        module = sys.modules.get(PACKAGE)
        if module is not None:
            return module
        spec = importlib.util.spec_from_file_location(PACKAGE, PLUGIN_DIR / "__init__.py",
                                                      submodule_search_locations=[str(PLUGIN_DIR)])
        if spec is None or spec.loader is None:
            raise ImportError("the Hervi plugin folder can't be loaded")
        module = importlib.util.module_from_spec(spec)
        module.__package__ = PACKAGE
        module.__path__ = [str(PLUGIN_DIR)]
        sys.modules[PACKAGE] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            for name in [name for name in sys.modules if name == PACKAGE or name.startswith(PACKAGE + ".")]:
                del sys.modules[name]
            raise
        return module


async def read_body(request: Request, limit: int) -> Optional[bytes]:
    """The request body, or None when it's over `limit` bytes (it stops reading there)."""
    declared = request.headers.get("content-length", "")
    if declared.strip().isdigit() and int(declared) > limit:
        return None
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


async def serve(request: Request, route: str) -> JSONResponse:
    try:
        package = await run_in_threadpool(load_package)
        limit = package.routes.body_limit(route)
    except Exception:
        return JSONResponse({"detail": "unavailable"}, status_code=500)
    body = await read_body(request, limit)
    status, payload = await run_in_threadpool(package.routes.serve, route, body, request)
    return JSONResponse(payload, status_code=status)


@router.post("/push/status")
async def push_status(request: Request) -> JSONResponse:
    return await serve(request, "status")


@router.post("/push/register")
async def push_register(request: Request) -> JSONResponse:
    return await serve(request, "register")


@router.post("/push/unregister")
async def push_unregister(request: Request) -> JSONResponse:
    return await serve(request, "unregister")


@router.post("/push/challenge")
async def push_challenge(request: Request) -> JSONResponse:
    return await serve(request, "challenge")


@router.post("/push/attest")
async def push_attest(request: Request) -> JSONResponse:
    return await serve(request, "attest")


@router.post("/push/renew")
async def push_renew(request: Request) -> JSONResponse:
    return await serve(request, "renew")
