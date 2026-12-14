"""The agent: a local tool-calling loop that talks to an LLM.

Uses the `openai` Python package (chat completions, SSE streaming, token by
token) to talk to an OpenAI-compatible endpoint. The `Agent` class owns the
client, the tools it was given and the conversation history, and runs the
tool-calling loop in `run`: stream the LLM's response, execute the requested
tool calls locally, feed the results back and repeat until a response arrives
without tool calls.

The agent maintains two parallel conversations: `original_conversation`
holds the original messages (exactly what the user typed — the precise
history), and `conversation` holds the version sent to the LLM. When an
`Expander` (the pattern map) was given, each user message is expanded exactly
once, at insertion time, into `conversation`; it is never expanded again on
later LLM requests.

Everything above the loop — configuration, tool selection, skills, the system
message, user input — belongs to the harness (`harness.py`), which passes its
choices to the agent and calls `run` per turn. The agent just follows what the
harness passes it.
"""

import asyncio
import contextlib
import json
import logging
import os
import select
import sys
from copy import deepcopy
from types import TracebackType
from typing import Any, Self
from uuid import uuid4

try:
    import termios
    import tty
except ImportError:  # non-POSIX platform: ESC watching unavailable
    termios = None
    tty = None

import openai
from openai import AsyncOpenAI
from openai.types.chat import ChatCompletionMessageParam
from rich.markup import escape

from expand import Expander
from tool import Tool
from ui import GRAY_STYLE, THINKING_STYLE, TOOL_CALL_STYLE, TOOL_CONTENT_STYLE, console, console_state, print_message

logger = logging.getLogger("agent")


class AgentError(RuntimeError):
    """Raised when the agent loop fails to complete."""


class _EscapeWatcher:
    """Watches stdin for an ESC keypress while active.

    Puts the terminal in raw mode so a bare ESC keypress (``\\x1b``) is
    delivered immediately (no ENTER needed) and sets `interrupted`; other
    keystrokes are swallowed. `start`/`stop` are idempotent; `stop` restores
    the terminal settings and drains any keys buffered while active. On
    non-tty stdin or non-POSIX platforms the watcher is a no-op (ESC support
    is simply unavailable).
    """

    def __init__(self) -> None:
        self.interrupted = asyncio.Event()
        self._fd: int | None = None
        self._termios_state: Any | None = None

    @property
    def active(self) -> bool:
        return self._fd is not None

    def start(self) -> None:
        """Begin watching for ESC; no-op if already active or unsupported."""
        if self.active or not sys.stdin.isatty() or termios is None or tty is None:
            return

        self.interrupted.clear()
        fd = sys.stdin.fileno()
        self._termios_state = termios.tcgetattr(fd)
        tty.setraw(fd)
        # setraw also disables output post-processing (OPOST), which would
        # break newline handling of all terminal output; re-enable it so only
        # the input side is raw.
        attrs = termios.tcgetattr(fd)
        attrs[1] = attrs[1] | termios.OPOST
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        self._fd = fd
        asyncio.get_running_loop().add_reader(fd, self._on_readable)

    def _on_readable(self) -> None:
        """Read available keystrokes; set `interrupted` when ESC arrives."""
        if self._fd is None:
            return

        try:
            data = os.read(self._fd, 4096)
        except OSError:
            return

        if b"\x1b" in data:
            self.interrupted.set()

    def stop(self) -> None:
        """Stop watching, restore the terminal settings, drain buffered keys."""
        if self._fd is None:
            return

        fd = self._fd
        self._fd = None
        asyncio.get_running_loop().remove_reader(fd)

        if self._termios_state is not None and termios is not None:
            termios.tcsetattr(fd, termios.TCSANOW, self._termios_state)
            self._termios_state = None

        while select.select([fd], [], [], 0.0)[0]:
            try:
                if not os.read(fd, 4096):
                    break
            except OSError:
                break


class Agent:
    """A local tool-calling agent that talks to an OpenAI-compatible LLM.

    Owns the OpenAI client, the tools passed to it, the conversation history
    and the terminal rendering/interruption state of the loop in `run`. A
    single `Agent` runs many turns: `run` appends the messages passed by the
    harness (typically one user message) to the conversation and runs the tool
    loop until a final answer, so the harness — a CLI session or a program —
    drives the conversation by calling `run` per turn. The agent never prompts
    for input itself; when `run` returns, control is back in the harness.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        tools: list[Tool],
        session_id: str | None = None,
        system_message: str | None = None,
        expander: Expander | None = None,
        settings: dict[str, Any] | None = None,
    ) -> None:
        """Create the agent; `session_id` defaults to a random UUID (with a warning).

        `tools` are the local tools the agent may call (their schemas are sent
        to the LLM). `system_message`, when given, is prepended to the
        conversation once, if the conversation has no system message; a
        caller-provided system message is left untouched. `expander`, when
        given, is the pattern map applied to each user message exactly once,
        at insertion time; the original conversation keeps the unexpanded
        messages and the expanded conversation keeps the expanded ones.
        `settings`, when given, are sampling and thinking controls (see
        `models.parse_settings`) sent as extra request-body fields on every
        completion.
        """
        self.client = AsyncOpenAI(base_url=base_url, api_key=api_key)
        self.model = model
        self.settings: dict[str, Any] | None = dict(settings) if settings else None

        if session_id is None:
            session_id = str(uuid4())
            console.print(f"[yellow]warning:[/yellow] no session_id passed; a random UUID was generated {session_id!r}. Passing a stable session_id is highly advised.")

        self.session_id = session_id
        self.system_message = system_message
        self.expander = expander
        self.tools = tools
        self.tool_schemas: list[Any] = [tool.schema for tool in tools]
        self.tool_by_name: dict[str, Tool] = {tool.name: tool for tool in tools}
        self.original_conversation: list[Any] = []
        self.conversation: list[Any] = []
        self.escape_watcher = _EscapeWatcher()

    async def close(self) -> None:
        """Close the underlying OpenAI client."""
        await self.client.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: type[BaseException] | None, exc_value: BaseException | None, exc_traceback: TracebackType | None) -> None:
        await self.close()

    async def _add_message(self, message: dict[str, Any]) -> None:
        """Append a message to the original and the expanded conversations.

        The original conversation receives the message as-is (the precise
        history — exactly what the user typed); the expanded conversation
        receives the expanded version when the message is a user message and an
        expander is configured. Expansion happens exactly once, here at
        insertion time — never again on later LLM requests. When expansion
        changed the text, the expanded message is echoed in gray (the original
        is the one the harness prints); unexpanded messages are not echoed.
        Non-user messages are appended to both conversations as the same object
        (no extra copy).
        """
        self.original_conversation.append(message)

        if self.expander is not None and isinstance(message, dict) and message.get("role") == "user":
            expanded = await self.expander.expand_message(message)
            self.conversation.append(expanded)

            if expanded != message:
                await print_message(expanded, style=GRAY_STYLE)
        else:
            self.conversation.append(message)

    async def add_message(self, message: dict[str, Any]) -> None:
        """Append a message to both conversations without running the tool loop.

        Records a message (e.g. a module turn) without triggering a completion:
        the original conversation receives it as-is and the expanded conversation
        receives the expanded version when it is a user message and an expander is
        configured — the same insertion behaviour as `run`, minus the loop.
        """
        await self._add_message(message)

    async def run(self, new_messages: list[Any] | None = None) -> list[Any]:
        """Run the tool-calling loop until the LLM produces a final answer.

        `new_messages` (typically a single user message from the harness) are
        appended to the conversation before the loop starts; when omitted the
        loop continues the existing conversation. The conversation must end
        with a user message.

        Two parallel conversations are maintained. `self.original_conversation`
        holds the original messages — exactly what the user typed — is
        returned, and is kept as the precise history. `self.conversation`
        holds the version sent to the LLM, in which each user message was
        expanded
        exactly once, at insertion time. Non-user messages are shared between
        the two (the same object, no extra copy).

        When `system_message` was passed to the constructor and the
        conversation contains no system message, it is prepended.

        Talks to the LLM with chat completions in streaming mode (SSE, token
        by token), prints the thinking/assistant/tool-call progress, executes
        any requested tool calls locally, feeds the results back as tool
        messages and repeats until a response arrives without tool calls.
        While a response is being generated or a tool call is running, pressing
        ESC interrupts the turn: a generating response is stopped and the
        partial message generated so far is kept in context (incomplete tool
        calls are recorded as interrupted tool results), a running tool is
        cancelled and recorded in the history as an interrupted tool result.
        The conversation so far is then returned; the harness appends the next
        user message and calls `run` again.
        """
        if new_messages:
            for message in new_messages:
                await self._add_message(deepcopy(message))

        conversation = self.original_conversation

        if not self._last_message_is_user(conversation):
            raise AgentError("conversation must end with a user message; append one before calling run")

        if self.system_message is not None and not any(isinstance(m, dict) and m.get("role") == "system" for m in conversation):
            system_message = {"role": "system", "content": self.system_message}
            conversation.insert(0, system_message)
            self.conversation.insert(0, system_message)

        extra_headers = {"x-session-affinity": self.session_id}
        escape_watcher = self.escape_watcher

        try:
            while True:
                content_parts: list[str] = []
                reasoning_parts: list[str] = []
                tool_calls: dict[int, dict[str, Any]] = {}
                tool_call_printed: dict[int, bool] = {}
                tool_call_args_printed: dict[int, bool] = {}
                thinking_started = False
                assistant_started = False

                stream = await self.client.chat.completions.create(
                    model=self.model,
                    messages=self.conversation,
                    tools=self.tool_schemas,
                    stream=True,
                    extra_body=self.settings,
                    extra_headers=extra_headers,
                )

                # The task is created and awaited within this same loop iteration,
                # so capturing the per-iteration values as defaults (B023-safe) is
                # exactly what is wanted.
                async def _consume_stream(
                    stream=stream,
                    content_parts=content_parts,
                    reasoning_parts=reasoning_parts,
                    tool_calls=tool_calls,
                    tool_call_printed=tool_call_printed,
                    tool_call_args_printed=tool_call_args_printed,
                ) -> None:
                    nonlocal thinking_started, assistant_started

                    async for chunk in stream:
                        if not chunk.choices:
                            continue

                        delta = chunk.choices[0].delta

                        reasoning = getattr(delta, "reasoning_content", None) or getattr(delta, "thinking", None)

                        if reasoning:
                            if not thinking_started:
                                console_state.role_start()
                                console.print(f"[{THINKING_STYLE}]thinking:[/]")
                                thinking_started = True
                            reasoning_parts.append(reasoning)
                            console.print(f"[{THINKING_STYLE}]{escape(reasoning)}[/]", end="")
                            console_state.fragment()

                        if delta.content:
                            if not assistant_started:
                                console_state.role_start()
                                console.print("[bold cyan]assistant:[/]")
                                assistant_started = True

                            content_parts.append(delta.content)
                            print(delta.content, end="", flush=True)
                            console_state.fragment()

                        for delta_tc in delta.tool_calls or []:
                            entry = tool_calls.setdefault(
                                delta_tc.index,
                                {
                                    "id": "",
                                    "type": "function",
                                    "function": {"name": "", "arguments": ""},
                                },
                            )

                            if delta_tc.id:
                                entry["id"] = delta_tc.id

                            if delta_tc.function is None:
                                continue

                            name_token = delta_tc.function.name or ""
                            args_token = delta_tc.function.arguments or ""

                            if not name_token and not args_token:
                                continue

                            if not tool_call_printed.get(delta_tc.index, False):
                                console_state.role_start()
                                console.print(f"[{TOOL_CALL_STYLE}]tool_call:[/]")
                                tool_call_printed[delta_tc.index] = True

                            entry["function"]["name"] += name_token
                            entry["function"]["arguments"] += args_token

                            if name_token:
                                console.print(f"[{TOOL_CONTENT_STYLE}]{escape(name_token)}[/]", end="", highlight=False)
                                console_state.fragment()

                            if args_token:
                                if not tool_call_args_printed.get(delta_tc.index, False):
                                    console.print()
                                    console_state.line_ended()
                                    tool_call_args_printed[delta_tc.index] = True

                                console.print(f"[{TOOL_CONTENT_STYLE}]{escape(args_token)}[/]", end="", highlight=False)
                                console_state.fragment()

                    if thinking_started or assistant_started or any(tool_call_printed.values()):
                        console.print()
                        console_state.line_ended()

                escape_watcher.start()
                stream_task = asyncio.create_task(_consume_stream())
                esc_task = asyncio.create_task(escape_watcher.interrupted.wait())

                try:
                    done, _pending = await asyncio.wait({stream_task, esc_task}, return_when=asyncio.FIRST_COMPLETED)
                except BaseException:
                    esc_task.cancel()
                    escape_watcher.stop()
                    raise

                if not esc_task.done():
                    esc_task.cancel()

                if esc_task in done and not stream_task.done():
                    # ESC during generation: stop the stream; whatever was
                    # generated so far is kept in context (appended below), with
                    # incomplete tool calls recorded as interrupted.
                    with contextlib.suppress(Exception):
                        await stream.aclose()

                    stream_task.cancel()

                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await stream_task

                    escape_watcher.stop()

                    if thinking_started or assistant_started or any(tool_call_printed.values()):
                        console.print()
                        console_state.line_ended()

                    ordered_tool_calls = [tool_calls[i] for i in sorted(tool_calls)]

                    if content_parts or reasoning_parts or tool_calls:
                        partial_message: dict[str, Any] = {
                            "role": "assistant",
                            "content": "".join(content_parts) or None,
                        }

                        if reasoning_parts:
                            partial_message["reasoning_content"] = "".join(reasoning_parts)

                        if ordered_tool_calls:
                            partial_message["tool_calls"] = ordered_tool_calls

                        await self._add_message(partial_message)

                        for tool_call in ordered_tool_calls:
                            # The stream was cut off mid tool call, so its
                            # arguments may be incomplete; record the interruption
                            # as the tool result so the history stays valid.
                            tool_message: dict[str, Any] = {
                                "role": "tool",
                                "tool_call_id": tool_call["id"],
                                "content": f"error: tool {tool_call['function']['name']!r} interrupted by user (ESC); arguments may be incomplete",
                            }
                            await self._add_message(tool_message)
                            await print_message(tool_message)

                    console.print("[yellow]interrupted:[/yellow] generation stopped")
                    return conversation

                await stream_task

                ordered_tool_calls = [tool_calls[i] for i in sorted(tool_calls)]

                if not content_parts and not reasoning_parts and not tool_calls:
                    # An empty completion is not a real assistant turn; do not
                    # append it (stacked empty assistant messages corrupt the
                    # history and are rejected by the endpoint).
                    console.print("[yellow]warning:[/yellow] LLM returned an empty response; no tokens, no tool calls")
                    escape_watcher.stop()
                    return conversation

                assistant_message: dict[str, Any] = {
                    "role": "assistant",
                    "content": "".join(content_parts) or None,
                }

                if reasoning_parts:
                    assistant_message["reasoning_content"] = "".join(reasoning_parts)

                if ordered_tool_calls:
                    assistant_message["tool_calls"] = ordered_tool_calls

                await self._add_message(assistant_message)

                if not ordered_tool_calls:
                    escape_watcher.stop()
                    return conversation

                for tool_call in ordered_tool_calls:
                    name = tool_call["function"]["name"]
                    raw_arguments = tool_call["function"]["arguments"]
                    tool = self.tool_by_name.get(name)

                    if tool is None:
                        result = f"error: unknown tool {name!r}"
                    else:
                        try:
                            arguments = json.loads(raw_arguments) if raw_arguments else {}
                        except json.JSONDecodeError as exc:
                            result = f"error: invalid JSON arguments for {name!r}: {exc}"
                        else:
                            tool_task = asyncio.create_task(tool(**arguments))
                            tool_esc_task = asyncio.create_task(escape_watcher.interrupted.wait())

                            try:
                                done, _pending = await asyncio.wait({tool_task, tool_esc_task}, return_when=asyncio.FIRST_COMPLETED)
                            except BaseException:
                                tool_esc_task.cancel()
                                tool_task.cancel()
                                raise

                            if not tool_esc_task.done():
                                tool_esc_task.cancel()

                            if tool_task in done:
                                try:
                                    result = await tool_task
                                except Exception as exc:
                                    logger.exception("tool %r failed", name)
                                    result = f"error: tool {name!r} failed: {exc}"
                            else:
                                # ESC while the tool was running: cancel it.
                                tool_task.cancel()

                                with contextlib.suppress(asyncio.CancelledError, Exception):
                                    await tool_task

                                result = f"error: tool {name!r} interrupted by user (ESC)"

                    # A list result is OpenAI content parts (e.g. image attachments);
                    # pass it through so the model receives the parts as-is.
                    tool_message: dict[str, Any] = {
                        "role": "tool",
                        "tool_call_id": tool_call["id"],
                        "content": result if isinstance(result, list) else str(result),
                    }

                    await self._add_message(tool_message)
                    await print_message(tool_message)

                if escape_watcher.interrupted.is_set():
                    # ESC was pressed during this tool round; the results above
                    # mark the cancelled calls. Return to the harness without
                    # running another LLM turn (the history is complete and
                    # valid).
                    escape_watcher.stop()
                    console.print("[yellow]interrupted:[/yellow] tool call(s) interrupted")
                    return conversation
        except openai.APIError as exc:
            logger.exception("LLM request failed")
            raise AgentError(str(exc)) from exc
        finally:
            escape_watcher.stop()

    async def complete(self, messages: list[ChatCompletionMessageParam], tools: list[Any] | None = None) -> str:
        """Run one chat completion (streamed, tokens aggregated) on the agent's client.

        Used by module mode: `/do` statements. By default the request carries the agent's tools and the
        session header — the same shape the tool loop sends, which this endpoint
        only answers (non-streamed requests come back empty). Pass `tools` to
        override them; an empty list offers no tools, so the reply must come
        back as content (a do statement cannot fall back to a tool call).
        Returns the response content ("" when the model returned none); raises
        `AgentError` on API failures.
        """
        try:
            stream = await self.client.chat.completions.create(
                model=self.model,
                messages=messages,
                tools=self.tool_schemas if tools is None else tools,
                stream=True,
                extra_body=self.settings,
                extra_headers={"x-session-affinity": self.session_id},
            )
            content_parts: list[str] = []

            async for chunk in stream:
                if chunk.choices and chunk.choices[0].delta.content:
                    content_parts.append(chunk.choices[0].delta.content)
        except openai.APIError as exc:
            logger.exception("LLM request failed")
            raise AgentError(str(exc)) from exc

        return "".join(content_parts)

    def _last_message_is_user(self, messages: list[Any]) -> bool:
        """Return True when the last message is a user message dict."""
        last = messages[-1] if messages else None
        return isinstance(last, dict) and last.get("role") == "user"
