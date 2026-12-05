"""Lightweight MCP server exposing xAI Grok Live Search, X Search, and code reasoning."""

from __future__ import annotations

import logging
import os
import re
import sys
from typing import Any, Literal

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from mcp.server.mcpserver import MCPServer
from openai import (
    APIConnectionError,
    APIError,
    APITimeoutError,
    AsyncOpenAI,
    AuthenticationError,
    RateLimitError,
)

# MCP STDIO transport uses stdout for JSON-RPC frames; all logs must go to stderr.
logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("grok-live-mcp")

DEFAULT_BASE_URL = "https://api.x.ai/v1"
DEFAULT_SEARCH_MODEL = os.environ.get("XAI_DEFAULT_MODEL", "grok-4.3")
DEFAULT_REASONING_MODEL = os.environ.get("XAI_REASONING_MODEL", "grok-4.7")
DEFAULT_TIMEOUT = float(os.environ.get("XAI_TIMEOUT_SECONDS", "120"))

DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")

mcp = MCPServer("grok-live-mcp")

_client: AsyncOpenAI | None = None


def get_client() -> AsyncOpenAI:
    """Return a lazily initialized AsyncOpenAI client configured for xAI."""
    global _client
    api_key = os.environ.get("XAI_API_KEY", "").strip()
    if not api_key:
        raise ValueError(
            "XAI_API_KEY is not set. Export XAI_API_KEY in your environment or .env file (get a key at https://console.x.ai/)."
        )
    if _client is None:
        _client = AsyncOpenAI(
            api_key=api_key,
            base_url=os.environ.get("XAI_BASE_URL", DEFAULT_BASE_URL),
            timeout=DEFAULT_TIMEOUT,
        )
    return _client


def _validate_date(value: str | None, field_name: str) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if not DATE_PATTERN.match(cleaned):
        raise ValueError(f"{field_name} must use YYYY-MM-DD format (got {value!r}).")
    return cleaned


def _normalize_handles(handles: list[str] | None, field_name: str) -> list[str] | None:
    if not handles:
        return None
    cleaned = [h.strip().lstrip("@") for h in handles if h and h.strip().lstrip("@")]
    if len(cleaned) > 20:
        raise ValueError(f"{field_name} supports at most 20 handles (got {len(cleaned)}).")
    return cleaned or None


def _normalize_domains(domains: list[str] | None, field_name: str) -> list[str] | None:
    if not domains:
        return None
    cleaned = [d.strip().lower() for d in domains if d and d.strip()]
    if len(cleaned) > 5:
        raise ValueError(f"{field_name} supports at most 5 domains (got {len(cleaned)}).")
    return cleaned or None


def _extract_citations(response: Any) -> list[tuple[str, str]]:
    """Extract deduplicated (title, url) citations from a Responses API object."""
    citations: list[tuple[str, str]] = []
    seen_urls: set[str] = set()

    def _add(url: str | None, title: str | None = None) -> None:
        if not url or url in seen_urls:
            return
        seen_urls.add(url)
        citations.append(((title or url).strip(), url.strip()))

    # Handle top-level citations if returned by xAI.
    top_citations = getattr(response, "citations", None)
    if isinstance(top_citations, list):
        for item in top_citations:
            if isinstance(item, str):
                _add(item)
            elif isinstance(item, dict):
                _add(item.get("url"), item.get("title"))
            else:
                _add(getattr(item, "url", None), getattr(item, "title", None))

    # Handle standard Responses API output -> message -> content -> annotations.
    output_items = getattr(response, "output", None) or []
    for item in output_items:
        contents = getattr(item, "content", None) or []
        for block in contents:
            annotations = getattr(block, "annotations", None) or []
            for ann in annotations:
                ann_url = getattr(ann, "url", None) if not isinstance(ann, dict) else ann.get("url")
                ann_title = getattr(ann, "title", None) if not isinstance(ann, dict) else ann.get("title")
                _add(ann_url, ann_title)

    return citations


def _format_response(response: Any) -> str:
    """Format Responses API output text along with deduplicated citation links."""
    text = (getattr(response, "output_text", None) or "").strip()
    if not text:
        # Fallback: inspect output message blocks manually.
        parts: list[str] = []
        for item in getattr(response, "output", None) or []:
            for block in getattr(item, "content", None) or []:
                block_text = getattr(block, "text", None)
                if block_text:
                    parts.append(block_text)
        text = "\n".join(parts).strip()

    if not text:
        return "No response generated."

    citations = _extract_citations(response)
    if not citations:
        return text

    source_lines = "\n".join(f"- [{title}]({url})" for title, url in citations)
    return f"{text}\n\nSources:\n{source_lines}"


async def _run_response(
    *,
    model: str,
    system_prompt: str,
    user_prompt: str,
    tools: list[dict[str, Any]],
    temperature: float | None = None,
) -> str:
    """Execute a request against xAI's /v1/responses endpoint with structured error handling."""
    try:
        client = get_client()
        kwargs: dict[str, Any] = {
            "model": model,
            "input": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "tools": tools,
        }
        if temperature is not None:
            kwargs["temperature"] = temperature

        response = await client.responses.create(**kwargs)
        return _format_response(response)
    except ValueError as exc:
        return f"Configuration/Parameter Error: {exc}"
    except AuthenticationError:
        return "Authentication Error: Invalid XAI_API_KEY. Verify your key at https://console.x.ai/."
    except RateLimitError:
        return "Rate Limit Error: xAI API rate limit exceeded. Please retry shortly."
    except APITimeoutError:
        return f"Timeout Error: xAI API request exceeded {DEFAULT_TIMEOUT:.0f}s."
    except APIConnectionError as exc:
        return f"Connection Error: Could not reach xAI API ({exc})."
    except APIError as exc:
        logger.exception("xAI API error")
        return f"xAI API Error ({getattr(exc, 'status_code', 'unknown')}): {exc}"


@mcp.tool()
async def ask_grok_realtime(
    query: str,
    search_mode: Literal["both", "web", "x"] = "both",
    model: str | None = None,
    allowed_domains: list[str] | None = None,
    excluded_domains: list[str] | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
) -> str:
    """Query Grok with real-time Web Search and/or X Search via xAI's Responses API.

    Args:
        query: Question or research prompt requiring up-to-date information.
        search_mode: Which live search tools to enable ("both", "web", or "x").
        model: Optional xAI model ID (defaults to XAI_DEFAULT_MODEL / grok-4.3).
        allowed_domains: Restrict web search to at most 5 domains (mutually exclusive with excluded_domains).
        excluded_domains: Exclude up to 5 domains from web search.
        from_date: Optional X search start date in YYYY-MM-DD format (UTC).
        to_date: Optional X search end date in YYYY-MM-DD format (UTC, exclusive).
    """
    if not query or not query.strip():
        return "Configuration/Parameter Error: query cannot be empty."

    try:
        allowed_dom = _normalize_domains(allowed_domains, "allowed_domains")
        excluded_dom = _normalize_domains(excluded_domains, "excluded_domains")
        if allowed_dom and excluded_dom:
            raise ValueError("allowed_domains and excluded_domains cannot be used together.")
        start_date = _validate_date(from_date, "from_date")
        end_date = _validate_date(to_date, "to_date")
    except ValueError as exc:
        return f"Configuration/Parameter Error: {exc}"

    tools: list[dict[str, Any]] = []
    if search_mode in ("both", "web"):
        web_tool: dict[str, Any] = {"type": "web_search"}
        if allowed_dom:
            web_tool["allowed_domains"] = allowed_dom
        if excluded_dom:
            web_tool["excluded_domains"] = excluded_dom
        tools.append(web_tool)

    if search_mode in ("both", "x"):
        x_tool: dict[str, Any] = {"type": "x_search"}
        if start_date:
            x_tool["from_date"] = start_date
        if end_date:
            x_tool["to_date"] = end_date
        tools.append(x_tool)

    return await _run_response(
        model=model or DEFAULT_SEARCH_MODEL,
        system_prompt=(
            "You are a precise technical research assistant. Use the enabled live search tools "
            "to verify current facts, cite concrete dates/timestamps, and link key sources."
        ),
        user_prompt=query.strip(),
        tools=tools,
        temperature=0.2,
    )


@mcp.tool()
async def search_x_posts(
    query: str,
    model: str | None = None,
    allowed_x_handles: list[str] | None = None,
    excluded_x_handles: list[str] | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    enable_image_understanding: bool = False,
    enable_video_understanding: bool = False,
) -> str:
    """Search real-time public posts, threads, and sentiment on X (Twitter) via Grok.

    Args:
        query: Topic, keywords, or question to investigate on X.
        model: Optional xAI model ID (defaults to XAI_DEFAULT_MODEL / grok-4.3).
        allowed_x_handles: Only search posts from these X handles (max 20, with or without '@').
        excluded_x_handles: Ignore posts from these X handles (max 20, mutually exclusive with allowed_x_handles).
        from_date: Start date in YYYY-MM-DD format (00:00 UTC).
        to_date: End date in YYYY-MM-DD format (exclusive, 00:00 UTC).
        enable_image_understanding: Allow Grok to inspect images attached to X posts.
        enable_video_understanding: Allow Grok to inspect videos attached to X posts.
    """
    if not query or not query.strip():
        return "Configuration/Parameter Error: query cannot be empty."

    try:
        allowed_h = _normalize_handles(allowed_x_handles, "allowed_x_handles")
        excluded_h = _normalize_handles(excluded_x_handles, "excluded_x_handles")
        if allowed_h and excluded_h:
            raise ValueError("allowed_x_handles and excluded_x_handles cannot be used together.")
        start_date = _validate_date(from_date, "from_date")
        end_date = _validate_date(to_date, "to_date")
    except ValueError as exc:
        return f"Configuration/Parameter Error: {exc}"

    x_tool: dict[str, Any] = {"type": "x_search"}
    if allowed_h:
        x_tool["allowed_x_handles"] = allowed_h
    if excluded_h:
        x_tool["excluded_x_handles"] = excluded_h
    if start_date:
        x_tool["from_date"] = start_date
    if end_date:
        x_tool["to_date"] = end_date
    if enable_image_understanding:
        x_tool["enable_image_understanding"] = True
    if enable_video_understanding:
        x_tool["enable_video_understanding"] = True

    return await _run_response(
        model=model or DEFAULT_SEARCH_MODEL,
        system_prompt=(
            "You are a real-time X (Twitter) intelligence analyst. Summarize relevant posts, "
            "attribute viewpoints to specific handles and timestamps, and separate verified announcements from rumors."
        ),
        user_prompt=query.strip(),
        tools=[x_tool],
        temperature=0.2,
    )


@mcp.tool()
async def grok_code_reasoning(
    prompt: str,
    model: str | None = None,
    enable_code_interpreter: bool = True,
    enable_web_search: bool = False,
) -> str:
    """Use Grok's frontier reasoning model for debugging, architecture review, or quantitative analysis.

    Args:
        prompt: Code snippet, bug report, math/data problem, or architecture question.
        model: Optional xAI model ID (defaults to XAI_REASONING_MODEL / grok-4.7).
        enable_code_interpreter: Allow Grok to execute Python on xAI's server-side sandbox to verify calculations.
        enable_web_search: Also enable live web search (e.g., to verify latest library APIs or CVEs).
    """
    if not prompt or not prompt.strip():
        return "Configuration/Parameter Error: prompt cannot be empty."

    tools: list[dict[str, Any]] = []
    if enable_code_interpreter:
        tools.append({"type": "code_interpreter"})
    if enable_web_search:
        tools.append({"type": "web_search"})

    return await _run_response(
        model=model or DEFAULT_REASONING_MODEL,
        system_prompt=(
            "You are a staff software engineer and quantitative problem solver. Provide clear, "
            "verified solutions, surface edge cases, and use code execution when numerical verification helps."
        ),
        user_prompt=prompt.strip(),
        tools=tools,
    )


def main() -> None:
    """Run the MCP server over STDIO transport."""
    logger.info(
        "Starting grok-live-mcp (search_model=%s, reasoning_model=%s)",
        DEFAULT_SEARCH_MODEL,
        DEFAULT_REASONING_MODEL,
    )
    mcp.run()


if __name__ == "__main__":
    main()
