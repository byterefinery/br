"""Shared terminal rendering for the agent and the harness.

The console, the role/content styles and the blank-line state that keeps role
blocks separated by a single blank line. Both the agent's loop output
(thinking, assistant, tool calls, tool results) and the harness's user
prompting print through these helpers so the two layers' output stays
consistent.
"""

import json
import re
from typing import Any

from rich.console import Console
from rich.markup import escape

from tool import Tool, function_to_json_schema

console = Console()

ROLE_STYLES: dict[str, str] = {
    "system": "yellow",
    "user": "bold blue",
    "assistant": "bold cyan",
    "tool": "green",
}

TOOL_CALL_STYLE = "green"

THINKING_STYLE = "violet"

TOOL_CONTENT_STYLE = "bright_black"

GRAY_STYLE = "grey54"

# A string value longer than this many characters — or carrying a newline (the
# display never breaks lines) — is truncated for display: its first
# `MAX_STRING_LENGTH` characters, JSON-escaped, with `...` appended inside the
# quotes, followed by the full character count — `"This is long string..." 50,000 chars`.
MAX_STRING_LENGTH = 40

STRUCTURAL_BLOCK_STYLES: dict[str, str] = {
    "file": "#ADD8E6",
    "skills": "#FFB347",
    "skill": "#FFB347",
}

_STRUCTURAL_TAG_RE = re.compile(r"</?(file|skills|skill|arguments)\b[^<>]*>")


class _ConsoleState:
    """Tracks printed output so role blocks are separated by one blank line."""

    def __init__(self) -> None:
        self.started = False
        self.line_open = False

    def reset(self) -> None:
        self.started = False
        self.line_open = False

    def role_start(self) -> None:
        """Print the vertical delimiter (one blank line) before a new role block."""
        if self.started:
            if self.line_open:
                console.print()

            console.print()

        self.started = True
        self.line_open = False

    def fragment(self) -> None:
        """Mark that text was printed without a trailing newline."""
        self.started = True
        self.line_open = True

    def line_ended(self) -> None:
        """Mark that a newline was printed (line terminated)."""
        self.started = True
        self.line_open = False

    def end_section(self) -> None:
        """Print one blank line after a finished block so the next section is
        separated; the following role block then starts without an extra
        blank line of its own."""
        console.print()
        self.started = False
        self.line_open = False


console_state = _ConsoleState()


def render_content(content: Any) -> str:
    """Convert message content to displayable text.

    Binary content parts (e.g. images) are shown as placeholder tags such as
    ``<image>`` instead of their raw data.
    """
    if content is None:
        return ""

    if isinstance(content, bytes):
        return "<binary>"

    if isinstance(content, str):
        return content

    if isinstance(content, list):
        parts: list[str] = []

        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, bytes):
                parts.append("<binary>")
            elif isinstance(part, dict):
                part_type = str(part.get("type", ""))

                if part_type == "text":
                    parts.append(str(part.get("text", "")))
                elif part_type in ("image_url", "image", "input_image"):
                    parts.append("<image>")
                elif part_type in ("input_audio", "audio"):
                    parts.append("<audio>")
                else:
                    parts.append(f"<{part_type or 'unknown'}>")
            else:
                parts.append(str(part))

        return "\n".join(parts)

    return str(content)


def _colorize_structural_blocks(content: str) -> str:
    """Build rich markup for content with structural blocks colored.

    Whole ``<file>...</file>`` blocks (tags plus inner text) are light blue;
    ``<skills>...</skills>`` and ``<skill>...</skill>`` blocks are light orange.
    A parent block's color encapsulates everything inside it: the outermost
    open block wins, so a ``<file>`` inside a ``<skill>`` is colored like the
    skill, and a ``<skill>`` inside ``<skills>`` takes the skills color.
    Exception: the content of ``<arguments>`` is printed in the default text
    color (the tags themselves keep the parent color). All other content stays
    as-is.
    """
    parts: list[str] = []
    pos = 0
    stack: list[str] = []
    in_arguments = False

    def style_of(name: str | None) -> str | None:
        return STRUCTURAL_BLOCK_STYLES.get(name) if name is not None else None

    def emit(text: str, style: str | None) -> None:
        if style is None or not text:
            parts.append(escape(text))
        else:
            parts.append(f"[{style}]{escape(text)}[/]")

    for match in _STRUCTURAL_TAG_RE.finditer(content):
        name = match.group(1)
        tag = match.group(0)
        outer_style = style_of(stack[0]) if stack else None
        emit(content[pos : match.start()], None if in_arguments else outer_style)

        if name == "arguments":
            emit(tag, outer_style)
            in_arguments = not tag.startswith("</")
        elif tag.startswith("</"):
            emit(tag, outer_style)
            if name in stack:
                while stack and stack[-1] != name:
                    stack.pop()

                stack.pop()
        else:
            stack.append(name)
            emit(tag, style_of(stack[0]))

        pos = match.end()

    emit(content[pos:], None if in_arguments else (style_of(stack[0]) if stack else None))
    return "".join(parts)


def _render_tool_schema_lines(schema: dict[str, Any]) -> list[str]:
    """Render an OpenAI tool schema dict as tree lines."""
    function = schema.get("function")

    if not isinstance(function, dict):
        function = schema

    name = str(function.get("name", ""))
    description = str(function.get("description") or "")
    lines = [f"{name}: {description}" if description else name]
    parameters = function.get("parameters")

    if not isinstance(parameters, dict):
        return lines

    properties = parameters.get("properties")

    if not isinstance(properties, dict):
        properties = {}

    required = set(parameters.get("required") or [])

    for param_name, prop in properties.items():
        if not isinstance(prop, dict):
            continue

        type_ = str(prop.get("type", "?"))
        param_description = str(prop.get("description") or "")

        if param_name in required:
            param_label = str(param_name)
        else:
            param_label = f"{param_name}?"

        if param_description:
            lines.append(f"  {param_label}: {type_} - {param_description}")
        else:
            lines.append(f"  {param_label}: {type_}")

    return lines


def _render_tool(tool: Any) -> list[str]:
    """Render a tool (Tool, function or OpenAI tool schema dict) as tree lines."""
    if isinstance(tool, Tool):
        return _render_tool_schema_lines(tool.schema)

    if callable(tool):
        return _render_tool_schema_lines(function_to_json_schema(tool))

    if isinstance(tool, dict):
        return _render_tool_schema_lines(tool)

    return [str(tool)]


async def print_message(message: dict[str, Any], style: str | None = None) -> None:
    """Print a fully-formed message (system, user input, tool result, ...).

    The role name is printed colored via rich on its own line; the content is
    printed raw, exactly as stored (newlines included), starting on the line
    after the role. A message carrying `reasoning_content` (an assistant
    message) prints a `thinking:` block (violet) before the role block, like
    the agent's streamed output. Tool results are printed in dark gray; other
    content keeps its raw look, with structural blocks (tags plus inner text)
    colored: ``<file>...</file>`` light blue, ``<skills>...</skills>`` and
    ``<skill>...</skill>`` light orange. If `style` is given, the role label
    and the content are both printed in that style instead.
    """
    role = str(message.get("role", "?"))
    content = render_content(message.get("content"))
    reasoning = message.get("reasoning_content")

    if reasoning:
        console_state.role_start()
        console.print(f"[{THINKING_STYLE}]thinking:[/]")
        console.print(f"[{THINKING_STYLE}]{escape(str(reasoning))}[/]", highlight=False)

    console_state.role_start()
    console.print(f"[{style or ROLE_STYLES.get(role, 'white')}]{role}:[/]")

    if role == "tool":
        console.print(f"[{TOOL_CONTENT_STYLE}]{escape(content)}[/]", highlight=False)
    elif style is not None:
        console.print(f"[{style}]{escape(content)}[/]", highlight=False)
    else:
        console.print(_colorize_structural_blocks(content), highlight=False)


async def print_statement(text: str, line: int | None = None, indent: str = "") -> None:
    """Print one program statement as a single line: the statement's first
    line (what it does) followed by its 1-based line number in the program.
    `indent` prefixes the printed line (the interpreter indents the
    intermediate evaluation steps beneath the statement they belong to)."""
    first = text.splitlines()[0].strip() if text.strip() else ""
    location = f" (line {line})" if line is not None else ""
    console.print(f"[{TOOL_CONTENT_STYLE}]{escape(indent + first + location)}[/]", highlight=False)
    console_state.line_ended()


def is_truncated_string(value: str) -> bool:
    """True when a string value is displayed truncated: longer than
    `MAX_STRING_LENGTH` characters or carrying a newline — the display never
    breaks lines."""
    return len(value) > MAX_STRING_LENGTH or "\n" in value or "\r" in value


def render_string(value: str) -> str:
    """Render a string value for display. A string displayed truncated
    (`is_truncated_string`) becomes a single line: its first `MAX_STRING_LENGTH`
    characters, JSON-escaped (so newlines and quotes stay on the line), `...`
    appended inside the quotes, followed by the full character count —
    `"This is long string..." 50,000 chars`. A string that is neither long nor
    multi-line is JSON-serialized as it is."""
    if is_truncated_string(value):
        prefix = json.dumps(value[:MAX_STRING_LENGTH], ensure_ascii=False, default=str)[1:-1]
        return f'"{prefix}..." {len(value):,} chars'

    return json.dumps(value, ensure_ascii=False, default=str)


async def print_binding(key: str, value: Any, line: int | None = None, indent: str = "") -> None:
    """Print a data binding produced by a program data statement, as
    `key = value (line N)` with the value JSON-serialized (numbers look like
    numbers, strings like strings); a string value displayed truncated
    (`is_truncated_string` — long or multi-line) is rendered by `render_string`.
    `indent` prefixes the printed line."""
    location = f" (line {line})" if line is not None else ""
    rendered = render_string(value) if isinstance(value, str) else json.dumps(value, default=str)
    console.print(f"[{TOOL_CONTENT_STYLE}]{escape(indent + f'{key} = {rendered}' + location)}[/]", highlight=False)
    console_state.line_ended()


async def print_do(key: str, value: Any, line: int | None = None, indent: str = "") -> None:
    """Print a do output produced by a program do statement: `key = value (line N)`
    with the value JSON-serialized — the same one-line format as `print_binding`,
    since a do output is stored in the data stack as `__do_N` and printed like
    any other binding (a do output may be any value — a call's result need not
    be a string); a string value displayed truncated (`is_truncated_string`
    — long or multi-line) is rendered by `render_string`. `indent` prefixes the
    printed line."""
    location = f" (line {line})" if line is not None else ""
    rendered = render_string(value) if isinstance(value, str) else json.dumps(value, default=str)
    console.print(f"[{TOOL_CONTENT_STYLE}]{escape(indent + f'{key} = {rendered}' + location)}[/]", highlight=False)
    console_state.line_ended()


async def print_tools(tools: list[Any]) -> None:
    """Print a tools tree (label plus one section per tool) styled like tool content."""
    console_state.role_start()
    console.print(f"[{TOOL_CONTENT_STYLE}]tools:[/]")

    for tool in tools:
        for line in _render_tool(tool):
            console.print(f"[{TOOL_CONTENT_STYLE}]{escape(line)}[/]")
