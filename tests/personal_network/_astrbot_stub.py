"""Minimal AstrBot doubles so the service tests run without an AstrBot runtime.

The doubles are installed into :data:`sys.modules` only when a real ``astrbot``
distribution is unavailable, so the same tests exercise the genuine framework on a
host that has AstrBot installed.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any


class _TestLogger:
    def __getattr__(self, _name):
        return lambda *args, **kwargs: None


class TextPart:
    """Stand-in for ``astrbot.core.agent.message.TextPart``."""

    def __init__(self, text: str = "", **kwargs: Any):
        self.text = text
        self.type = "text"
        self.__dict__.update(kwargs)

    def mark_as_temp(self) -> TextPart:
        self.temporary = True
        return self


class PluginUploadFile:
    """Stand-in for ``astrbot.api.web.PluginUploadFile``."""

    def __init__(self, data: bytes = b"", content_length: int | None = None):
        self._data = data
        self.content_length = len(data) if content_length is None else content_length

    async def read(self, size: int = -1) -> bytes:
        return self._data if size < 0 else self._data[:size]


class RequestStub:
    """Mutable stand-in for the active Page request."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> RequestStub:
        self.method = "GET"
        self.query: dict[str, Any] = {}
        self.json_body: Any = {}
        self.files_map: dict[str, Any] = {}
        return self

    async def json(self, default: Any = None) -> Any:
        return self.json_body if self.json_body is not None else default

    async def files(self) -> dict[str, Any]:
        return self.files_map


def json_response(data: Any, **kwargs: Any) -> Any:
    return data


def error_response(message: str, status_code: int = 500, **kwargs: Any) -> dict[str, Any]:
    return {"error": message, "status_code": status_code}


def file_response(path: Any, **kwargs: Any) -> dict[str, Any]:
    return {"path": str(path), **kwargs}


class Plain:
    """Stand-in for ``astrbot.api.message_components.Plain``."""

    def __init__(self, text: str = "", **kwargs: Any):
        self.text = text
        self.type = "plain"
        self.__dict__.update(kwargs)


class Image:
    """Stand-in for ``astrbot.api.message_components.Image``."""

    def __init__(self, file: str = "", **kwargs: Any):
        self.file = file
        self.type = "image"
        self.__dict__.update(kwargs)

    @classmethod
    def fromFileSystem(cls, path: Any) -> Image:
        return cls(file=str(path))


def _real_astrbot_available() -> bool:
    """Return whether a genuine AstrBot distribution is importable.

    ``find_spec`` raises when another test module has already installed a bare
    ``ModuleType`` named ``astrbot`` (such a stub has no ``__spec__``), so a
    missing spec is treated as "already stubbed" rather than as an error.
    """

    try:
        return importlib.util.find_spec("astrbot") is not None
    except (ImportError, ValueError):
        return False


def install() -> None:
    """Install AstrBot doubles when the real runtime is not importable.

    Idempotent and additive: existing modules are reused and only missing
    attributes are filled in. Recreating them would replace ``web.request``,
    and ``PersonalNetworkService`` holds that object by value, so a second
    install from another test module would silently break it.
    """

    if _real_astrbot_available():
        return

    def module(name: str) -> ModuleType:
        existing = sys.modules.get(name)
        if existing is None:
            existing = ModuleType(name)
            sys.modules[name] = existing
        return existing

    astrbot = module("astrbot")
    if not hasattr(astrbot, "logger"):
        astrbot.logger = _TestLogger()
    api = module("astrbot.api")
    api.__path__ = []
    api.logger = astrbot.logger
    if not hasattr(api, "AstrBotConfig"):
        api.AstrBotConfig = dict
    if not hasattr(api, "FunctionTool"):
        api.FunctionTool = type("FunctionTool", (), {})
    if not hasattr(api, "ToolSet"):
        api.ToolSet = type("ToolSet", (), {})
    agents = module("astrbot.api.agents")
    agents.TextPart = TextPart
    if not hasattr(agents, "ToolSet"):
        agents.ToolSet = api.ToolSet
    if not hasattr(agents, "FunctionTool"):
        agents.FunctionTool = api.FunctionTool
    if not hasattr(agents, "AssistantMessageSegment"):
        agents.AssistantMessageSegment = type(
            "AssistantMessageSegment", (), {"__init__": lambda self, content=None: setattr(self, "content", content)}
        )
    if not hasattr(agents, "UserMessageSegment"):
        agents.UserMessageSegment = type(
            "UserMessageSegment", (), {"__init__": lambda self, content=None: setattr(self, "content", content)}
        )
    event_mod = module("astrbot.api.event")
    if not hasattr(event_mod, "AstrMessageEvent"):
        event_mod.AstrMessageEvent = object
    if not hasattr(event_mod, "MessageChain"):
        event_mod.MessageChain = list
    event_filter = module("astrbot.api.event.filter")
    if not hasattr(event_filter, "EventMessageType"):
        event_filter.EventMessageType = type(
            "EventMessageType", (), {"GROUP_MESSAGE": 1, "PRIVATE_MESSAGE": 2}
        )
    if not hasattr(event_mod, "filter"):
        event_mod.filter = event_filter
    platform_mod = module("astrbot.api.platform")
    if not hasattr(platform_mod, "MessageType"):
        platform_mod.MessageType = type(
            "MessageType", (), {"GROUP_MESSAGE": 1, "FRIEND_MESSAGE": 2}
        )
    if not hasattr(platform_mod, "MessageSession"):
        platform_mod.MessageSession = type(
            "MessageSession", (), {"from_str": staticmethod(lambda s: s)}
        )
    provider_mod = module("astrbot.api.provider")
    if not hasattr(provider_mod, "ProviderRequest"):
        provider_mod.ProviderRequest = object
    if not hasattr(provider_mod, "LLMResponse"):
        provider_mod.LLMResponse = type("LLMResponse", (), {})
    star_mod = module("astrbot.api.star")
    if not hasattr(star_mod, "Context"):
        star_mod.Context = object
    if not hasattr(star_mod, "Star"):
        star_mod.Star = type("Star", (), {})
    if not hasattr(star_mod, "StarTools"):
        star_mod.StarTools = type(
            "StarTools",
            (),
            {"get_data_dir": staticmethod(lambda *a, **k: Path("."))},
        )
    web = module("astrbot.api.web")
    web.PluginUploadFile = PluginUploadFile
    web.json_response = json_response
    web.error_response = error_response
    web.file_response = file_response
    if not isinstance(getattr(web, "request", None), RequestStub):
        web.request = RequestStub()
    components = module("astrbot.api.message_components")
    components.Plain = Plain
    components.Image = Image
    if not hasattr(components, "Record"):
        components.Record = type("Record", (), {})
    if not hasattr(components, "Reply"):
        components.Reply = type("Reply", (), {})
    if not hasattr(components, "At"):
        components.At = type("At", (), {})
    core = module("astrbot.core")
    core.__path__ = []
    agent = module("astrbot.core.agent")
    agent.__path__ = []
    handoff = module("astrbot.core.agent.handoff")
    if not hasattr(handoff, "HandoffTool"):
        handoff.HandoffTool = type("HandoffTool", (), {})
    agent_tool = module("astrbot.core.agent.tool")
    if not hasattr(agent_tool, "FunctionTool"):
        agent_tool.FunctionTool = api.FunctionTool
    if not hasattr(agent_tool, "ToolSet"):
        agent_tool.ToolSet = api.ToolSet
    message = module("astrbot.core.agent.message")
    message.TextPart = TextPart
    utils = module("astrbot.core.utils")
    utils.__path__ = []
    astrbot_path_mod = module("astrbot.core.utils.astrbot_path")
    if not hasattr(astrbot_path_mod, "get_astrbot_config_path"):
        astrbot_path_mod.get_astrbot_config_path = lambda: str(Path("."))
    session_lock_mod = module("astrbot.core.utils.session_lock")
    if not hasattr(session_lock_mod, "session_lock_manager"):
        class _DummyLock:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        session_lock_mod.session_lock_manager = type(
            "SessionLockManager", (), {"acquire_lock": lambda self, *a, **k: _DummyLock()}
        )()
    core_star = module("astrbot.core.star")
    core_star.__path__ = []
    core_filter = module("astrbot.core.star.filter")
    core_filter.__path__ = []
    core_cmd = module("astrbot.core.star.filter.command")
    if not hasattr(core_cmd, "CommandFilter"):
        core_cmd.CommandFilter = type("CommandFilter", (), {})
    if not hasattr(core_cmd, "GreedyStr"):
        core_cmd.GreedyStr = str
    core_cmd_grp = module("astrbot.core.star.filter.command_group")
    if not hasattr(core_cmd_grp, "CommandGroupFilter"):
        core_cmd_grp.CommandGroupFilter = type("CommandGroupFilter", (), {})
    core_regex = module("astrbot.core.star.filter.regex")
    if not hasattr(core_regex, "RegexFilter"):
        core_regex.RegexFilter = type("RegexFilter", (), {})
    api.agents = agents
    api.web = web
    api.message_components = components
    core.agent = agent
    core.utils = utils
    core.star = core_star
    utils.astrbot_path = astrbot_path_mod
    utils.session_lock = session_lock_mod
    core_star.filter = core_filter
    core_filter.command = core_cmd
    core_filter.command_group = core_cmd_grp
    core_filter.regex = core_regex
    agent.handoff = handoff
    agent.tool = agent_tool
    agent.message = message
    astrbot.api = api
    astrbot.core = core


def reset_request() -> RequestStub:
    """Reset and return the shared request double.

    The service imports ``request`` by value, so the existing object is mutated in
    place instead of being replaced.
    """
    return sys.modules["astrbot.api.web"].request.reset()
