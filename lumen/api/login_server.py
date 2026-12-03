"""Minimal public web server: health + the one-time site-login form ONLY.

Used instead of the bare health server when ASSISTANT_ENABLED=1 and the full B2B API
is off (ENABLE_API=0), so the B2B surface stays unexposed while the login link works.
"""
from __future__ import annotations

import logging

from aiohttp import web

from lumen.api.routes import site_login

logger = logging.getLogger("lumen.login_server")


@web.middleware
async def _site_login_access_log(request: web.Request, handler):
    """Access log for the two /v1/site-login routes only; the token is cut to 6 chars."""
    status = 500
    try:
        resp = await handler(request)
        status = resp.status
        return resp
    except web.HTTPException as exc:
        status = exc.status
        raise
    finally:
        path = request.path
        if path.startswith("/v1/site-login/"):
            tok = path[len("/v1/site-login/"):]
            logger.info("site_login: access %s /v1/site-login/%s... %s", request.method, tok[:6], status)


def create_login_app() -> web.Application:
    app = web.Application(client_max_size=16 * 1024, middlewares=[_site_login_access_log])

    async def ok(_request: web.Request) -> web.Response:
        return web.Response(text="ok")

    app.router.add_get("/", ok)
    app.router.add_get("/health", ok)
    app.router.add_get("/v1/site-login/{token}", site_login.show_form)
    app.router.add_post("/v1/site-login/{token}", site_login.submit_form)
    return app


def serve_forever(port: int) -> None:
    """Blocking; run in a daemon thread."""
    import asyncio

    async def _run() -> None:
        runner = web.AppRunner(create_login_app(), access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", port).start()
        logger.info("login server listening on %s", port)
        while True:
            await asyncio.sleep(3600)

    asyncio.run(_run())
