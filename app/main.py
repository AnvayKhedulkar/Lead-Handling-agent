"""Serve the health check, admin API and authenticated Meta webhook.
Open the databases, agent, outbound client and message pipeline for the app lifespan.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
import asyncio
import hmac
import json
import logging

import aiosqlite
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles
import httpx
from langchain_core.language_models import BaseChatModel
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from app.admin import router as admin_router
from app.agent.alerts import OwnerAlerts
from app.agent.graph import build_graph
from app.config import Settings
from app.inventory.source import ExcelSource, InventorySource, InventoryStatus, JsonSource
from app.pipeline.debounce import Debouncer
from app.pipeline.handler import MessageHandler
from app.store.db import claim_message, initialize
from app.whatsapp.inbound import parse_inbound, webhook_signature
from app.whatsapp.outbound import BROCHURE_URL_PATH, WhatsAppClient, is_brochure_filename

logger = logging.getLogger(__name__)


class RedactQueryString(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Uvicorn supplies the request target as the third access-log argument.
        if isinstance(record.args, tuple) and len(record.args) == 5:
            client, method, target, version, status = record.args
            record.args = (client, method, target.partition("?")[0], version, status)
        return True


class BrochureFiles(StaticFiles):
    async def get_response(self, path: str, scope):
        if not is_brochure_filename(path):
            raise HTTPException(status_code=404)
        return await super().get_response(path, scope)


def create_app(settings: Settings | None = None, *, model: BaseChatModel | None = None) -> FastAPI:
    config = settings if settings is not None else Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        logging.basicConfig(level=config.log_level.upper())
        access_logger = logging.getLogger("uvicorn.access")
        redact_query = RedactQueryString()
        access_logger.addFilter(redact_query)
        try:
            excel = ExcelSource(config.inventory_excel_path) if config.inventory_source == "excel" else None
            source: InventorySource = excel or JsonSource(config.inventory_dir or config.data_dir)
            initial_inventory = await source.load()
            inventory = excel.current if excel else initial_inventory
            app.state.excel_inventory = excel
            app.state.initial_inventory_status = InventoryStatus.for_inventory(initial_inventory, [])
            await asyncio.to_thread(config.brochures_dir.mkdir, parents=True, exist_ok=True)
            async with (
                aiosqlite.connect(config.data_dir / "app.sqlite", isolation_level=None) as db,
                AsyncSqliteSaver.from_conn_string(str(config.data_dir / "checkpoints.sqlite")) as saver,
                httpx.AsyncClient(timeout=10.0) as http,
            ):
                await initialize(db)
                outbound = WhatsAppClient(config, http)
                alerts = OwnerAlerts(db, outbound, inventory)
                graph = build_graph(config, db, saver, inventory, alerts, model)
                app.state.settings = config
                app.state.db = db
                handler = MessageHandler(config, db, outbound, graph)
                debouncer = Debouncer(
                    handler.handle_batch, config.debounce_seconds, config.max_debounce_seconds
                )
                app.state.debouncer = debouncer
                alert_worker = asyncio.create_task(alerts.run(debouncer.lock_for))
                inventory_worker = asyncio.create_task(excel.watch()) if excel else None
                try:
                    yield
                finally:
                    try:
                        await debouncer.close()
                    finally:
                        alert_worker.cancel()
                        if inventory_worker:
                            inventory_worker.cancel()
                            with suppress(asyncio.CancelledError):
                                await inventory_worker
                        with suppress(asyncio.CancelledError):
                            await alert_worker
        finally:
            access_logger.removeFilter(redact_query)

    app = FastAPI(lifespan=lifespan)
    app.include_router(admin_router)
    app.mount(BROCHURE_URL_PATH, BrochureFiles(directory=config.brochures_dir, check_dir=False))

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/webhook")
    async def validate_webhook(request: Request) -> Response:
        query = request.query_params
        expected = config.meta_verify_token.get_secret_value()
        provided = query.get("hub.verify_token", "")
        challenge = query.get("hub.challenge")
        if (
            query.get("hub.mode") != "subscribe" or challenge is None or not expected
            or not hmac.compare_digest(expected.encode(), provided.encode())
        ):
            raise HTTPException(status_code=403, detail="Invalid webhook verification")
        return PlainTextResponse(challenge)

    @app.post("/webhook")
    async def receive_webhook(request: Request) -> Response:
        body = await request.body()
        secret = config.meta_app_secret.get_secret_value()
        if secret or not config.dry_run:
            provided = request.headers.get("X-Hub-Signature-256", "")
            if not secret or not hmac.compare_digest(
                webhook_signature(body, secret).encode(), provided.encode()
            ):
                raise HTTPException(status_code=403, detail="Invalid webhook signature")
        try:
            messages = parse_inbound(json.loads(body))
        except ValueError:
            # The body may contain customer data, so only log the parse failure.
            logger.warning("Ignoring unparseable Meta webhook body")
            return Response(status_code=200)

        state = request.app.state
        for message in messages:
            try:
                if await claim_message(state.db, message.id):
                    state.debouncer.enqueue(message)
            except aiosqlite.Error as error:
                logger.error("Unable to claim webhook message (%s)", type(error).__name__)
        return Response(status_code=200)

    return app


app = create_app()
