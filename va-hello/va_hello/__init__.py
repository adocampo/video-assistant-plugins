"""va-hello: the "hello world" of Video Assistant plugins.

Installable like any third-party plugin (same as Music Assistant):

    pip install ./examples/va-hello
    pip install git+https://github.com/someone/va-hello.git

Demonstrates the whole contract: a provider with its own config, a router and
a startup hook. See docs/plugins.md.
"""
from fastapi import APIRouter

__version__ = "0.1.0"

_api = None


class HelloProvider:
    id = "hello"
    title = "Greetings"

    async def search(self, query: str, limit: int) -> list[dict]:
        greeting = (_api.config().get("greeting") if _api else "") or "Hello"
        return [{
            "ref": f"hello:{query}",
            "title": f"{greeting}, {query}!",
            "poster": None,
        }][:limit]

    async def resolve(self, ref: str) -> dict:
        return {"url": f"say:{ref.split(':', 1)[1]}"}


router = APIRouter(prefix="/api/x-hello", tags=["va-hello"])


@router.get("/ping")
def ping():
    return {"pong": True, "plugin": "va-hello",
            "config": _api.config() if _api else {}}


def register(api) -> None:
    global _api
    _api = api
    api.add_provider(HelloProvider())
    api.add_router(router)
    api.on_startup(_startup)


async def _startup() -> None:
    # if this blew up, the plugin would be "degraded" and VA would start anyway
    import logging
    logging.getLogger("va.hello").info("va-hello running")
