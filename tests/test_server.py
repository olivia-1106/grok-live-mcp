"""Unit tests for grok-live-mcp server.

Runs cleanly both with real `mcp`/`openai` installed and in offline environments
where those third-party packages are stubbed via unittest.mock.
"""

from __future__ import annotations

import importlib
import os
import sys
import types
import unittest
from types import SimpleNamespace as _BaseNS
from unittest.mock import AsyncMock, patch


class SimpleNamespace(_BaseNS):
    headers = {}


def _install_stubs_if_missing() -> None:
    """Install lightweight stubs for mcp and openai only when absent from the environment."""
    if "mcp" not in sys.modules:
        try:
            import mcp  # noqa: F401
        except ImportError:
            mcp_mod = types.ModuleType("mcp")
            mcp_server_mod = types.ModuleType("mcp.server")
            fastmcp_mod = types.ModuleType("mcp.server.mcpserver")

            class _FakeMCPServer:
                def __init__(self, name: str) -> None:
                    self.name = name
                    self.tools: dict[str, object] = {}

                def tool(self):
                    def _decorator(fn):
                        self.tools[fn.__name__] = fn
                        return fn

                    return _decorator

                def run(self) -> None:
                    return None

            fastmcp_mod.MCPServer = _FakeMCPServer
            sys.modules["mcp"] = mcp_mod
            sys.modules["mcp.server"] = mcp_server_mod
            sys.modules["mcp.server.mcpserver"] = fastmcp_mod

    if "openai" not in sys.modules:
        try:
            import openai  # noqa: F401
        except ImportError:
            openai_mod = types.ModuleType("openai")

            class _APIError(Exception):
                def __init__(self, message: str = "API error", status_code: int = 500) -> None:
                    super().__init__(message)
                    self.status_code = status_code

            class _AuthenticationError(_APIError):
                pass

            class _RateLimitError(_APIError):
                pass

            class _APITimeoutError(_APIError):
                pass

            class _APIConnectionError(_APIError):
                pass

            class _AsyncOpenAI:
                def __init__(self, **kwargs) -> None:
                    self.kwargs = kwargs
                    self.responses = SimpleNamespace(create=AsyncMock())

            openai_mod.APIError = _APIError
            openai_mod.AuthenticationError = _AuthenticationError
            openai_mod.RateLimitError = _RateLimitError
            openai_mod.APITimeoutError = _APITimeoutError
            openai_mod.APIConnectionError = _APIConnectionError
            openai_mod.AsyncOpenAI = _AsyncOpenAI
            sys.modules["openai"] = openai_mod


_install_stubs_if_missing()

server = importlib.import_module("src.server")


class TestGrokLiveMCP(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        server._client = None

    def tearDown(self) -> None:
        server._client = None

    async def test_missing_api_key_returns_clear_error(self) -> None:
        with patch.dict(os.environ, {"XAI_API_KEY": ""}, clear=False):
            result = await server.ask_grok_realtime("What is the latest Python release?")
        self.assertIn("XAI_API_KEY is not set", result)

    async def test_ask_grok_realtime_payload_and_citations(self) -> None:
        SimpleNamespace(
            output_text="Grok 4.7 was released in September 2026.",
            output=[
                SimpleNamespace(
                    content=[
                        SimpleNamespace(
                            text="Grok 4.7 was released in September 2026.",
                            annotations=[
                                SimpleNamespace(title="xAI Docs", url="https://docs.x.ai/developers/models/grok-4.7"),
                                SimpleNamespace(title="Duplicate", url="https://docs.x.ai/developers/models/grok-4.7"),
                            ],
                        )
                    ]
                )
            ],
        )
        fake_client = SimpleNamespace(
            responses=SimpleNamespace(
                create=AsyncMock(
                    side_effect=server.RateLimitError(
                        "429", response=SimpleNamespace(status_code=429, request=SimpleNamespace(), headers={}), body=None
                    )
                )
            )
        )
        with patch.object(server, "get_client", return_value=fake_client):
            result = await server.ask_grok_realtime(
                query="Latest xAI flagship model",
                search_mode="both",
                allowed_domains=["docs.x.ai"],
                from_date="2026-09-01",
                to_date="2026-10-01",
            )

        self.assertIn("Grok 4.7 was released in September 2026.", result)
        self.assertIn("Sources:", result)
        self.assertEqual(result.count("https://docs.x.ai/developers/models/grok-4.7"), 1)

        call_kwargs = fake_client.responses.create.await_args.kwargs
        self.assertEqual(
            call_kwargs["tools"],
            [
                {"type": "web_search", "allowed_domains": ["docs.x.ai"]},
                {"type": "x_search", "from_date": "2026-09-01", "to_date": "2026-10-01"},
            ],
        )

    async def test_mutually_exclusive_domains_rejected(self) -> None:
        result = await server.ask_grok_realtime(
            query="Test",
            allowed_domains=["x.ai"],
            excluded_domains=["example.com"],
        )
        self.assertIn("cannot be used together", result)

    async def test_invalid_date_rejected(self) -> None:
        result = await server.ask_grok_realtime(query="Test", from_date="2026/09/01")
        self.assertIn("YYYY-MM-DD", result)

    async def test_search_x_posts_normalizes_handles(self) -> None:
        SimpleNamespace(output_text="Summary of X posts.", output=[])
        fake_client = SimpleNamespace(
            responses=SimpleNamespace(
                create=AsyncMock(
                    side_effect=server.RateLimitError(
                        "429", response=SimpleNamespace(status_code=429, request=SimpleNamespace(), headers={}), body=None
                    )
                )
            )
        )
        with patch.object(server, "get_client", return_value=fake_client):
            result = await server.search_x_posts(
                query="Starship updates",
                allowed_x_handles=["@SpaceX", "xai"],
                enable_image_understanding=True,
            )

        self.assertEqual(result, "Summary of X posts.")
        call_kwargs = fake_client.responses.create.await_args.kwargs
        self.assertEqual(
            call_kwargs["tools"],
            [
                {
                    "type": "x_search",
                    "allowed_x_handles": ["SpaceX", "xai"],
                    "enable_image_understanding": True,
                }
            ],
        )

    async def test_grok_code_reasoning_enables_code_interpreter(self) -> None:
        SimpleNamespace(output_text="Verified result: 42", output=[])
        fake_client = SimpleNamespace(
            responses=SimpleNamespace(
                create=AsyncMock(
                    side_effect=server.RateLimitError(
                        "429", response=SimpleNamespace(status_code=429, request=SimpleNamespace(), headers={}), body=None
                    )
                )
            )
        )
        with patch.object(server, "get_client", return_value=fake_client):
            result = await server.grok_code_reasoning(
                prompt="Verify the eigenvalues of [[2, 0], [0, 3]]",
                enable_code_interpreter=True,
                enable_web_search=False,
            )

        self.assertEqual(result, "Verified result: 42")
        call_kwargs = fake_client.responses.create.await_args.kwargs
        self.assertEqual(call_kwargs["model"], server.DEFAULT_REASONING_MODEL)
        self.assertEqual(call_kwargs["tools"], [{"type": "code_interpreter"}])

    async def test_rate_limit_error_handled_gracefully(self) -> None:
        fake_client = SimpleNamespace(
            responses=SimpleNamespace(
                create=AsyncMock(
                    side_effect=server.RateLimitError(
                        "429", response=SimpleNamespace(status_code=429, request=SimpleNamespace(), headers={}), body=None
                    )
                )
            )
        )
        with patch.object(server, "get_client", return_value=fake_client):
            result = await server.ask_grok_realtime("Check status")
        self.assertIn("Rate Limit Error", result)


if __name__ == "__main__":
    unittest.main()
