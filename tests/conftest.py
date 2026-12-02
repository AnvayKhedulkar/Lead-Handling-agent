"""Provide offline chat models for the webhook and agent tests.
Keep the existing pipeline assertions independent of model behavior.
"""

from pathlib import Path

from langchain_core.language_models import SimpleChatModel
import pytest


@pytest.fixture
def fictional_inventory_dir():
    return Path(__file__).parent / "fixtures" / "inventory"


class EchoModel(SimpleChatModel):
    @property
    def _llm_type(self) -> str:
        return "test-echo"

    def bind_tools(self, tools, **kwargs):
        return self

    def _call(self, messages, stop=None, run_manager=None, **kwargs) -> str:
        return messages[-1].text
