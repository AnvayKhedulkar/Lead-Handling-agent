"""Serve the health check and authenticated Gupshup webhook.
Open a shared SQLite connection and outbound HTTP client for the app lifespan.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import hmac
import logging

import aiosqlite
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, Response
import httpx

from app.config import Settings
from app.gupshup.formatting import to_whatsapp
from app.gupshup.inbound import parse_inbound
from app.gupshup.outbound import GupshupClient
from app.store.db import claim_message, initialize

logger = logging.getLogger(__name__)


class RedactQueryString(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Uvicorn supplies the request target as the third access-log argument.
        if isinstance(record.args, tuple) and len(record.args) == 5:
            client, method, target, version, status = record.args
            record.args = (client, method, target.partition("?")[0], version, status)
        return True


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        config = settings if settings is not None else Settings()
        logging.basicConfig(level=config.log_level.upper())
        access_logger = logging.getLogger("uvicorn.access")
        redact_query = RedactQueryString()
        access_logger.addFilter(redact_query)
        try:
            config.data_dir.mkdir(parents=True, exist_ok=True)
            async with (
                aiosqlite.connect(config.data_dir / "app.sqlite", isolation_level=None) as db,
                httpx.AsyncClient(timeout=10.0) as http,
            ):
                await initialize(db)
                app.state.settings = config
                app.state.db = db
                app.state.outbound = GupshupClient(config, http)
                yield
        finally:
            access_logger.removeFilter(redact_query)

    app = FastAPI(lifespan=lifespan)

    def verify_token(request: Request) -> None:
        expected = request.app.state.settings.webhook_token.get_secret_value()
        provided = request.query_params.get("token", "")
        if not expected or not hmac.compare_digest(expected.encode(), provided.encode()):
            raise HTTPException(status_code=403, detail="Invalid webhook token")

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/webhook/gupshup")
    async def validate_webhook(request: Request) -> Response:
        verify_token(request)
        return Response(status_code=200)

    @app.post("/webhook/gupshup")
    async def receive_webhook(request: Request, background_tasks: BackgroundTasks) -> Response:
        verify_token(request)
        try:
            message = parse_inbound(await request.json())
        except ValueError:
            # The body may contain customer data, so only log the parse failure.
            logger.warning("Ignoring unparseable Gupshup webhook body")
            return Response(status_code=200)

        if message is None:
            logger.info("Ignoring non-message Gupshup event")
            return Response(status_code=200)
        if not await claim_message(request.app.state.db, message.id):
            return Response(status_code=200)

        reply = message.text
        if reply is None:
            reply = "I can only respond to text messages for now."
        background_tasks.add_task(deliver_echo, request.app.state.outbound, message.sender.phone, reply)
        return Response(status_code=200)

    return app


async def deliver_echo(outbound: GupshupClient, phone: str, text: str) -> None:
    try:
        await outbound.send_text(phone, to_whatsapp(text))
    except (httpx.HTTPError, OSError) as error:
        logger.error("WhatsApp delivery failed (%s)", type(error).__name__)


app = create_app()
