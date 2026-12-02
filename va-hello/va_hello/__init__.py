"""va-hello: el «hola mundo» de los plugins de Video Assistant.

Instalable como cualquier plugin de terceros (igual que Music Assistant):

    pip install ./examples/va-hello
    pip install git+https://github.com/alguien/va-hello.git

Demuestra el contrato entero: proveedor con config propia, router y hook de
arranque. Ver docs/plugins.md.
"""
from fastapi import APIRouter

__version__ = "0.1.0"

_api = None


class HelloProvider:
    id = "hello"
    title = "Saludos"

    async def search(self, query: str, limit: int) -> list[dict]:
        saludo = (_api.config().get("saludo") if _api else "") or "Hola"
        return [{
            "ref": f"hello:{query}",
            "title": f"{saludo}, {query}!",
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
    api.on_startup(_arranque)


async def _arranque() -> None:
    # si esto reventase, el plugin quedaría "degraded" y VA arrancaría igual
    import logging
    logging.getLogger("va.hello").info("va-hello en marcha")
