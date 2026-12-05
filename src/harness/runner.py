import json
import logging
import random
import time
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import httpx

from harness import log
from harness.attachments import Image
from harness.config import LLMConfig
from harness.prompts import SYSTEM_PROMPT, tools_prompt
from harness.sessions import Session
from harness.tools import ToolRegistry, default_registry

MAX_LIVE_IMAGES = 4  # images kept attached across turns; ~2k tokens each
SERVER_SEARCH_ITEMS = {"web_search_call", "openrouter:web_search"}
# Transient failures worth another try, as long as nothing has streamed yet
RETRY_STATUS = {408, 429, 500, 502, 503, 504}
MAX_ATTEMPTS = 4
MAX_RETRY_DELAY = 30.0  # seconds; a longer Retry-After means "not now", so we give up instead


class LLMError(Exception):
    pass


class _Transient(LLMError):
    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


@dataclass
class Text:
    text: str


@dataclass
class ToolUse:  # a tool is starting (client tool) or has just run (server-side search)
    name: str
    detail: str


@dataclass
class ToolEnd:  # a client tool finished
    name: str
    seconds: float
    chars: int
    ok: bool
    display: str | None = None
    permission: str | None = None


@dataclass
class Retry:  # a model call failed before any output; it is tried again after `delay` seconds
    attempt: int  # the attempt that failed, 1-based
    delay: float
    reason: str


@dataclass
class _Final:  # internal: the completed response, last event of _stream
    response: dict


class LLMRunner:
    """Multi-turn streaming chat with tools, over one session.

    `chat()` yields Text / ToolUse / ToolEnd events as they happen. A turn can span several
    model calls (model -> tool -> model ...). It is saved only once the whole turn completes,
    so an interrupted or failed turn leaves the session unchanged.

    Extension points: override `_stream` to change provider; add tools through the registry.
    """

    def __init__(
        self,
        config: LLMConfig,
        session: Session,
        system_prompt: str = SYSTEM_PROMPT,
        tools: ToolRegistry | None = None,
        max_steps: int = 20,
        http: httpx.Client | None = None,
    ):
        self.config = config
        self.session = session
        self.system_prompt = system_prompt
        self.tools = default_registry() if tools is None else tools
        self.max_steps = max_steps
        self.last_stats: dict | None = None
        self._sleep = time.sleep  # tests replace it
        self._http = http or httpx.Client(
            base_url=config.base_url,
            timeout=config.timeout,
            headers={"Authorization": f"Bearer {config.api_key}", "X-Title": "ai-harness"},
        )

    def chat(self, user_message: str, images: Sequence[Image] = ()) -> Iterator[Text | ToolUse | ToolEnd | Retry]:
        """One user message -> model calls and tool calls until the model answers.

        `images` are saved as paths on the user message and re-read from disk on every call. Only
        the MAX_LIVE_IMAGES most recent stay attached; older ones fall back to the typed text.

        Normally the turn is saved when it completes, and a failed or interrupted turn leaves the
        session untouched. The exception is a turn in which tools already ran: their effects are
        real, so the steps that completed are saved (see `stopped` in the stats) and the model
        remembers what it did.
        """
        self.last_stats = None
        user = {"role": "user", "content": user_message}
        if images:
            user["images"] = [{"name": i.name, "path": str(i.path)} for i in images]
        turn = [user]  # everything this turn adds to the session
        safe = 1  # turn[:safe] ends right after a complete step: no call without its output
        stats = {"model": None, "steps": 0, "searches": [], "tools": [],
                 "usage": {"input_tokens": 0, "cached_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0,
                           "cost": 0.0}}
        start = time.perf_counter()
        first_token: float | None = None
        log.bind(session_id=self.session.id, turn_id=uuid.uuid4().hex[:12])
        log.event("turn_start", model=self.config.model, history_items=len(self.session.items), images=len(images))

        def save_partial(reason: str) -> None:
            if safe > 1:
                stats["stopped"] = reason
                stats["timing"] = {"ttft": first_token, "total": time.perf_counter() - start}
                self.session.append_turn(turn[:safe], stats)
                self.last_stats = stats

        try:
            for step in range(1, self.max_steps + 1):
                response = None
                items = _wire([*self.session.items, *turn])
                log.event("request", step=step, input_items=len(items))
                t_call = time.perf_counter()
                for event in self._stream(self._instructions(), items):
                    if isinstance(event, _Final):
                        response = event.response
                        continue
                    if isinstance(event, Text) and first_token is None:
                        first_token = time.perf_counter() - start
                    yield event
                output = response["output"]
                _tally(stats, response)
                log.event("response", step=step, response_id=response.get("id"), model=response.get("model"),
                          usage=response.get("usage"), seconds=round(time.perf_counter() - t_call, 3))
                turn += [kept for item in output if (kept := _persistable(item))]

                calls = [item for item in output if item["type"] == "function_call"]
                if not calls:
                    if not _text_of(output):
                        raise LLMError("model returned an empty reply")
                    break
                for call in calls:
                    yield ToolUse(call["name"], call["arguments"])
                    t0 = time.perf_counter()
                    result = self.tools.run(call["name"], call["arguments"])
                    seconds = time.perf_counter() - t0
                    yield ToolEnd(call["name"], seconds, len(result.output), result.ok, result.display,
                                  result.permission)
                    record = {"name": call["name"], "seconds": round(seconds, 3), "ok": result.ok,
                              "permission": result.permission, "error": None if result.ok else result.output[:300]}
                    stats["tools"].append(record)
                    log.event("tool_end", step=step, chars=len(result.output), **record)
                    turn.append({"type": "function_call_output", "call_id": call["call_id"], "output": result.output})
                safe = len(turn)
            else:
                save_partial("max_steps")
                log.event("turn_stopped", level=logging.WARNING, reason="max_steps", steps=stats["steps"])
                yield Text(f"\n[stopped: reached the limit of {self.max_steps} steps]")
                return
        except BaseException as e:  # LLMError, Ctrl-C, or the consumer closing the generator
            save_partial(type(e).__name__)
            log.event("turn_failed", level=logging.ERROR if isinstance(e, LLMError) else logging.WARNING,
                      reason=type(e).__name__, error=str(e), steps=stats["steps"], saved_partial=safe > 1)
            raise

        stats["timing"] = {"ttft": first_token, "total": time.perf_counter() - start}
        self.session.append_turn(turn, stats)
        self.last_stats = stats
        log.event("turn_end", steps=stats["steps"], usage=stats["usage"], timing=stats["timing"],
                  tools=len(stats["tools"]), searches=len(stats["searches"]))

    def _instructions(self) -> str:
        # Without the date the model writes stale queries ("... 2025 ..."). It changes once a day,
        # so it only breaks the provider's prompt cache at midnight.
        tools = tools_prompt(self.tools)
        prompt = f"{self.system_prompt}\n\n{tools}" if tools else self.system_prompt
        return f"{prompt}\nToday's date: {date.today().isoformat()}."

    def _stream(self, instructions: str, items: list[dict]) -> Iterator[Text | ToolUse | Retry | _Final]:
        """One model call, retried on transient failures (network, 408/429/5xx) with exponential
        backoff and jitter, honoring Retry-After. Only while nothing has been yielded: a retry
        after visible output would duplicate text or a paid search."""
        for attempt in range(1, MAX_ATTEMPTS + 1):
            started = False
            try:
                for event in self._call(instructions, items):
                    started = True
                    yield event
                return
            except _Transient as e:
                too_long = e.retry_after is not None and e.retry_after > MAX_RETRY_DELAY
                if started or attempt == MAX_ATTEMPTS or too_long:
                    tries = f" (after {attempt} attempts)" if attempt > 1 else ""
                    raise LLMError(f"{e}{tries}") from e
                delay = e.retry_after if e.retry_after is not None else random.uniform(0.5, 1.0) * 2 ** (attempt - 1)
                log.event("retry", level=logging.WARNING, attempt=attempt, delay=round(delay, 2), error=str(e))
                yield Retry(attempt, delay, str(e))
                self._sleep(delay)

    def _call(self, instructions: str, items: list[dict]) -> Iterator[Text | ToolUse | _Final]:
        """One request over OpenRouter's Responses API (stateless: full history every call)."""
        c = self.config
        payload: dict = {"model": c.model, "instructions": instructions, "input": items, "stream": True}
        if specs := self.tools.specs():
            payload["tools"] = specs
        if c.max_tokens:
            payload["max_output_tokens"] = c.max_tokens
        if c.temperature is not None:
            payload["temperature"] = c.temperature
        if c.reasoning_effort:
            payload["reasoning"] = {"effort": c.reasoning_effort}

        try:
            with self._http.stream("POST", "/responses", json=payload) as r:
                if r.status_code >= 400:
                    r.read()
                    message = f"HTTP {r.status_code}: {r.text[:500]}"
                    if r.status_code in RETRY_STATUS:
                        raise _Transient(message, _retry_after(r.headers.get("retry-after")))
                    raise LLMError(message)
                for line in r.iter_lines():
                    if not line.startswith("data: "):  # skip blank lines and keepalive comments
                        continue
                    if line == "data: [DONE]":
                        break
                    event = json.loads(line[6:])
                    kind = event.get("type")
                    if kind == "response.output_text.delta":
                        yield Text(event["delta"])
                    elif kind == "response.output_item.done" and event["item"]["type"] in SERVER_SEARCH_ITEMS:
                        yield ToolUse("web_search", (event["item"].get("action") or {}).get("query", ""))
                    elif kind == "response.completed":
                        yield _Final(event["response"])
                        return
                    elif kind in ("response.failed", "response.incomplete", "error"):
                        raise LLMError(f"{kind}: {_reason(event)}")
        except httpx.TransportError as e:  # connect/read timeouts, dropped connections
            raise _Transient(f"network error: {e!r}") from e
        except httpx.HTTPError as e:
            raise LLMError(f"network error: {e!r}") from e
        raise _Transient("stream ended before the response completed")


def _retry_after(value: str | None) -> float | None:
    """Retry-After in seconds. The HTTP-date form is rare from APIs and falls back to backoff."""
    try:
        return max(0.0, float(value)) if value else None
    except ValueError:
        return None


def _wire(items: list[dict], budget: int = MAX_LIVE_IMAGES) -> list[dict]:
    """History as the API takes it: the newest `budget` images attached, the rest left as the typed
    text. The session's `images` field is ours, so it never goes over the wire."""
    wire = []
    for item in reversed(items):
        if "images" in item:
            keep = item["images"][-budget:] if budget else []
            budget -= len(keep)
            item = _attach(item, keep)
        wire.append(item)
    return wire[::-1]


def _attach(item: dict, refs: list[dict]) -> dict:
    """Text first (OpenRouter's advice), then each image under a label so several can be told apart."""
    plain = {k: v for k, v in item.items() if k != "images"}
    if not refs:
        return plain
    parts = [{"type": "input_text", "text": item["content"]}]
    for ref in refs:
        try:
            url = Image(ref["name"], Path(ref["path"])).data_url
        except OSError:  # moved or deleted since it was attached
            parts.append({"type": "input_text", "text": f"[image unavailable: {ref['name']}]"})
            continue
        parts += [{"type": "input_text", "text": f"[image: {ref['name']}]"}, {"type": "input_image", "image_url": url}]
    return {**plain, "content": parts}


def _persistable(item: dict) -> dict | None:
    """What to keep in history. Reasoning and function calls must come back verbatim; messages
    lose bulky citation annotations; server-side search items are dropped (the answer text and
    its links already carry what matters, and the queries are kept in the turn stats)."""
    kind = item["type"]
    if kind in ("function_call", "reasoning"):
        return item
    if kind == "message":
        parts = [
            {k: ([] if k in ("annotations", "logprobs") else v) for k, v in part.items()}
            for part in item["content"]
        ]
        return {**item, "content": parts}
    return None


def _tally(stats: dict, response: dict) -> None:
    stats["steps"] += 1
    stats["model"] = response.get("model") or stats["model"]
    u, total = response.get("usage") or {}, stats["usage"]
    total["input_tokens"] += u.get("input_tokens", 0)
    total["output_tokens"] += u.get("output_tokens", 0)
    total["cached_tokens"] += (u.get("input_tokens_details") or {}).get("cached_tokens", 0)
    total["reasoning_tokens"] += (u.get("output_tokens_details") or {}).get("reasoning_tokens", 0)
    total["cost"] += u.get("cost") or 0.0
    for item in response["output"]:
        if item["type"] in SERVER_SEARCH_ITEMS:
            action = item.get("action") or {}
            stats["searches"].append({"query": action.get("query"), "sources": [s["url"] for s in action.get("sources", [])]})


def _text_of(output: list[dict]) -> str:
    return "".join(
        part.get("text", "") for item in output if item["type"] == "message" for part in item["content"]
    )


def _reason(event: dict) -> str:
    response = event.get("response") or {}
    return str(response.get("error") or response.get("incomplete_details") or event.get("error") or event)
