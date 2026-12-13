"""Run plugin regressions against a KiraAI checkout and an isolated database."""

import importlib.util
import sys
from datetime import timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
CORE_ROOT = PLUGIN_ROOT.parents[2]
sys.path.insert(0, str(CORE_ROOT))
spec = importlib.util.spec_from_file_location(
    "phone_call_under_test",
    PLUGIN_ROOT / "__init__.py",
    submodule_search_locations=[str(PLUGIN_ROOT)],
)
package = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = package
spec.loader.exec_module(package)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def plugin(tmp_path):
    from phone_call_under_test.main import PhoneCallPlugin

    from core.chat.message_history import MessageHistoryService
    from core.chat.session_manager import SessionManager
    from core.db.db_mgr import DatabaseManager
    from core.db.service import DatabaseService
    from core.plugin import PluginAgentExecutor
    from core.provider import LLMModelClient, LLMResponse, TTSModelClient

    database = DatabaseManager(
        f"sqlite+aiosqlite:///{(tmp_path / 'calls.db').as_posix()}"
    )
    await database.init()
    db = DatabaseService(database)
    await db.init_tables()
    sessions = SessionManager(db, {"bot_config": {"bot": {"max_memory_length": 100}}})
    session = await sessions.get_session("test:dm:user", ensure_session=True)
    model = SimpleNamespace(
        model=SimpleNamespace(
            provider_name="fixture", model_name="fixture", model_id="fixture"
        ),
        chat=AsyncMock(return_value=LLMResponse("A brief spoken reply")),
    )
    capability = SimpleNamespace(is_allowed=Mock(return_value=True))
    adapter = SimpleNamespace(get_capability=lambda _: capability)
    ctx = SimpleNamespace(
        session_mgr=sessions,
        message_history=MessageHistoryService(db, sessions),
        get_timezone=lambda: timezone.utc,
        persona_mgr=SimpleNamespace(
            get_persona=AsyncMock(
                return_value=SimpleNamespace(content="Fixture persona")
            )
        ),
        get_default_llm_client=Mock(return_value=model),
        create_agent_executor=PluginAgentExecutor,
        adapter_mgr=SimpleNamespace(get_adapter=Mock(return_value=adapter)),
        provider_mgr=SimpleNamespace(
            get_default_stt=lambda: model, get_default_tts=lambda: model
        ),
        publish_notice=AsyncMock(),
    )
    instance = PhoneCallPlugin(ctx, {})
    instance.test_session = session
    model.text_to_speech = AsyncMock()
    model.chat_stream = LLMModelClient.chat_stream.__get__(model)
    model.text_to_speech_stream = TTSModelClient.text_to_speech_stream.__get__(model)
    instance.test_model = model
    yield instance
    await instance.terminate()
    await database.dispose()


@pytest.fixture
def call(plugin):
    from phone_call_under_test.call import CallSession

    call = CallSession(plugin, plugin.test_session, "admin")
    plugin.calls[call.id] = call
    return call
