"""Test the agent loop with scripted replies and real SQLite checkpoints.
Verify that tool results and lead details survive a new graph and connection.
"""

import json
from pathlib import Path

import aiosqlite
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from pydantic import Field
import pytest

from app.agent.graph import build_graph
from app.config import Settings
from app.store.db import get_lead, initialize


class ScriptedModel(GenericFakeChatModel):
    history: list[list] = Field(default_factory=list)

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.history.append(messages)
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


def call_tool(name, args):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": name}])


@pytest.mark.asyncio
async def test_agent_tools_and_restart(tmp_path, caplog):
    settings = Settings(_env_file=None, business_name="Sample Realty")
    listings = json.loads(Path("data/listings.json").read_text(encoding="utf-8"))
    model = ScriptedModel(messages=iter([
        call_tool("search_listings", {"location": "NORTH GARDEN", "bhk": 2, "max_budget_lakh": 65}),
        call_tool("update_lead", {"intent": "Probable", "budget": "65 lakh", "name": "Sam",
                                  "preferred_location": "North Garden", "timeline": "4 months"}),
        call_tool("handoff_to_sales", {"summary": "Local test summary", "reason": "Qualified",
                                       "needs_human": False}),
        AIMessage(content="Fictional Fern Court has a 2 BHK from 63 lakh. When would you like to move?"),
    ]))
    config = {"configurable": {"thread_id": "test-phone"}}
    query = "I'm Sam. I'm looking for a 2 BHK in North Garden for up to 65 lakh in four months."
    checkpoint_path = str(tmp_path / "checkpoints.sqlite")
    async with (
        aiosqlite.connect(tmp_path / "app.sqlite", isolation_level=None) as db,
        AsyncSqliteSaver.from_conn_string(checkpoint_path) as saver,
    ):
        await initialize(db)
        graph = build_graph(settings, db, saver, listings, model)
        with caplog.at_level("INFO", logger="app.agent.tools"):
            result = await graph.ainvoke(
                {"phone": "test-phone", "messages": [HumanMessage(content=query)],
                 "intent": "Unknown", "customer_name": None, "handed_off": False},
                config,
            )
        tools = [message for message in result["messages"] if isinstance(message, ToolMessage)]
        assert [message.tool_call_id for message in tools] == [
            "search_listings", "update_lead", "handoff_to_sales",
        ]
        listing = json.loads(tools[0].text)
        assert listing["project_name"] == "Fictional Fern Court"
        unit, = listing["units"]
        assert (unit["bhk"], unit["price_min_lakh"]) == (2, 63)
        assert result["customer_name"] == "Sam"
        assert result["intent"] == "Probable"
        assert result["budget"] == "65 lakh"
        assert not result["handed_off"]
        lead = await get_lead(db, "test-phone")
        assert (lead["name"], lead["intent"], lead["timeline"]) == ("Sam", "Probable", "4 months")
        assert lead["last_alerted_intent"] is None
        assert "Sales handoff requested" in caplog.text
        assert "Local test summary" not in caplog.text
        assert "Sample Realty" in model.history[0][0].text

    restarted_model = ScriptedModel(messages=iter([
        call_tool("update_lead", {"purpose": "Own use"}),
        AIMessage(content="Your budget is 65 lakh."),
    ]))
    async with (
        aiosqlite.connect(tmp_path / "app.sqlite", isolation_level=None) as db,
        AsyncSqliteSaver.from_conn_string(checkpoint_path) as saver,
    ):
        await initialize(db)
        graph = build_graph(settings, db, saver, listings, restarted_model)
        result = await graph.ainvoke(
            {"messages": [HumanMessage(content="For my own use. What was my budget?")]}, config
        )
        assert result["messages"][-1].text == "Your budget is 65 lakh."
        assert query in [message.text for message in restarted_model.history[0]]
        assert result["purpose"] == "Own use"
        assert result["budget"] == "65 lakh"
        lead = await get_lead(db, "test-phone")
        assert (lead["purpose"], lead["budget"]) == ("Own use", "65 lakh")
