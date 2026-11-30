"""Serve the health check, admin API and authenticated Gupshup webhook.
Open the databases, agent, outbound client and message pipeline for the app lifespan.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
import asyncio
import hmac
import json
import logging
from pathlib import Path

import aiosqlite
from fastapi import FastAPI, HTTPException, Request, Response
import httpx
from langchain_core.language_models import BaseChatModel
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from app.admin import router as admin_router
from app.agent.alerts import OwnerAlerts
from app.agent.graph import build_graph
from app.config import Settings
from app.gupshup.inbound import parse_inbound
from app.gupshup.outbound import GupshupClient
from app.pipeline.debounce import Debouncer
from app.pipeline.handler import MessageHandler
from app.store.db import claim_message, initialize

logger = logging.getLogger(__name__)


class RedactQueryString(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Uvicorn supplies the request target as the third access-log argument.
        if isinstance(record.args, tuple) and len(record.args) == 5:
            client, method, target, version, status = record.args
            record.args = (client, method, target.partition("?")[0], version, status)
        return True


def create_app(settings: Settings | None = None, *, model: BaseChatModel | None = None) -> FastAPI:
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
                AsyncSqliteSaver.from_conn_string(str(config.data_dir / "checkpoints.sqlite")) as saver,
                httpx.AsyncClient(timeout=10.0) as http,
            ):
                await initialize(db)
                # The catalog is versioned in the repo. DATA_DIR controls runtime storage.
                catalog = Path("data/listings.json")
                listings = json.loads(await asyncio.to_thread(catalog.read_text, encoding="utf-8"))
                outbound = GupshupClient(config, http)
                alerts = OwnerAlerts(db, outbound, listings)
                graph = build_graph(config, db, saver, listings, alerts, model)
                app.state.settings = config
                app.state.db = db
                handler = MessageHandler(config, db, outbound, graph)
                debouncer = Debouncer(
                    handler.handle_batch, config.debounce_seconds, config.max_debounce_seconds
                )
                app.state.debouncer = debouncer
                alert_worker = asyncio.create_task(alerts.run(debouncer.lock_for))
                try:
                    yield
                finally:
                    try:
                        await debouncer.close()
                    finally:
                        alert_worker.cancel()
                        with suppress(asyncio.CancelledError):
                            await alert_worker
        finally:
            access_logger.removeFilter(redact_query)

    app = FastAPI(lifespan=lifespan)
    app.include_router(admin_router)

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
    async def receive_webhook(request: Request) -> Response:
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
        state = request.app.state
        try:
            if await claim_message(state.db, message.id):
                state.debouncer.enqueue(message)
        except aiosqlite.Error as error:
            logger.error("Unable to claim webhook message (%s)", type(error).__name__)
        return Response(status_code=200)

    return app


app = create_app()
