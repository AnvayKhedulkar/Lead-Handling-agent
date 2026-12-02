"""Build the agent and tool loop with per-phone SQLite checkpoints.
Let model failures propagate to the message handler's apology path.
"""

import aiosqlite
from langchain_core.language_models import BaseChatModel
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.prebuilt import ToolNode, tools_condition

from app.agent.alerts import OwnerAlerts
from app.agent.prompts import qualification_prompt
from app.agent.state import LeadState
from app.agent.tools import build_tools
from app.config import Settings
from app.inventory.source import InventoryView


def build_graph(
    config: Settings,
    db: aiosqlite.Connection,
    checkpointer: AsyncSqliteSaver,
    inventory: InventoryView,
    alerts: OwnerAlerts,
    model: BaseChatModel | None = None,
) -> CompiledStateGraph:
    tools = build_tools(db, inventory, alerts)
    if model is None and config.openrouter_api_key.get_secret_value():
        model = ChatOpenAI(
            base_url=config.llm_base_url,
            api_key=config.openrouter_api_key,
            model=config.llm_model,
            temperature=0.3,
            max_retries=0,
            timeout=30,
        )
    # Apply lead updates in successive model turns so writes have a defined order.
    bound_model = model.bind_tools(tools, parallel_tool_calls=False) if model else None
    system = qualification_prompt(config.business_name, config.owner_name)

    async def agent(state: LeadState) -> dict:
        if bound_model is None:
            raise RuntimeError("OPENROUTER_API_KEY is required for agent replies")
        reply = await bound_model.ainvoke([system, *state["messages"]])
        return {"messages": [reply]}

    def after_tools(state: LeadState) -> str:
        return END if state.get("handed_off") else "agent"

    graph = StateGraph(LeadState)
    graph.add_node("agent", agent)
    graph.add_node("tools", ToolNode(tools))
    graph.add_edge(START, "agent")
    graph.add_conditional_edges("agent", tools_condition)
    graph.add_conditional_edges("tools", after_tools, [END, "agent"])
    return graph.compile(checkpointer=checkpointer)
