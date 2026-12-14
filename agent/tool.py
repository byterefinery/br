"""Local tools for the agent: read, write, edit, bash.

Tools are async Python functions wrapped in `Tool` (see the `@tool`
decorator); their `Annotated` type hints double as OpenAI function-schema
descriptions. This module also holds the supporting machinery: output truncation, image preparation, exact/fuzzy
text replacement, bash execution and OpenAI JSON-schema conversion.
"""

import asyncio
import base64
import bisect
import inspect
import itertools
import json
import math
import os
import re
import signal
import tempfile
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from io import BytesIO
from typing import (
    Annotated,
    Any,
    TypedDict,
    Union,
    get_args,
    get_origin,
    get_type_hints,
    is_typeddict,
)

from PIL import Image

__all__ = [
    "TOOLS",
    "Tool",
    "bash",
    "edit",
    "function_to_json_schema",
    "read",
    "tool",
    "write",
]
# Truncation limits, mimicking pi: whichever is hit first wins.
DEFAULT_MAX_LINES = 2000
DEFAULT_MAX_BYTES = 50 * 1024  # 50KB

# Image limits, mimicking pi: max inline dimensions and base64 payload size.
IMAGE_MAX_WIDTH = 2000
IMAGE_MAX_HEIGHT = 2000
IMAGE_MAX_B64_BYTES = int(4.5 * 1024 * 1024)
_INLINE_IMAGE_MIMES = {"image/png", "image/jpeg", "image/gif", "image/webp"}


class Tool:
    """An async tool function the agent can call, with its OpenAI schema.

    The schema is derived from the function's signature and docstring on
    first access (`schema`); `name` and `description` come from it. A `Tool`
    is awaitable: `await tool(**arguments)` runs the wrapped function.
    """

    def __init__(self, fn: Callable[..., Awaitable[Any]]) -> None:
        self.fn = fn
        self._schema: dict[str, Any] | None = None

    @property
    def schema(self) -> dict[str, Any]:
        """OpenAI `function` tool schema, built from `fn` on first access."""
        if self._schema is None:
            self._schema = function_to_json_schema(self.fn)

        return self._schema

    @property
    def name(self) -> str:
        return str(self.schema["function"]["name"])

    @property
    def description(self) -> str:
        return str(self.schema["function"].get("description") or "")

    async def __call__(self, **kwargs: Any) -> Any:
        return await self.fn(**kwargs)


def tool(fn: Callable[..., Awaitable[Any]]) -> Tool:
    """Decorator: wrap an async function as a `Tool` usable by the agent."""
    return Tool(fn)


@dataclass
class TruncationResult:
    """Result of head/tail truncation (port of pi's truncate.ts)."""

    content: str
    truncated: bool
    truncated_by: str | None  # "lines" | "bytes" | None
    total_lines: int
    total_bytes: int
    output_lines: int
    output_bytes: int
    last_line_partial: bool = False
    first_line_exceeds_limit: bool = False
    max_lines: int = DEFAULT_MAX_LINES
    max_bytes: int = DEFAULT_MAX_BYTES


@dataclass
class TextReplacement:
    """Replacement of `length` characters at `index` with `new_text`."""

    index: int
    length: int
    new_text: str


def format_size(size: int) -> str:
    """Format a byte count as a human-readable size (512B, 1.0KB, 50.0KB)."""
    if size < 1024:
        return f"{size}B"

    if size < 1024 * 1024:
        return f"{size / 1024:.1f}KB"

    return f"{size / (1024 * 1024):.1f}MB"


def _split_lines_for_counting(content: str) -> list[str]:
    """Lines as counted by pi: split on newlines, dropping a trailing empty line."""
    if not content:
        return []

    lines = content.split("\n")

    if content.endswith("\n"):
        lines.pop()

    return lines


def truncate_head(content: str, max_lines: int = DEFAULT_MAX_LINES, max_bytes: int = DEFAULT_MAX_BYTES) -> TruncationResult:
    """Truncate from the head (keep the first lines/bytes). Never partial lines.

    If the first line alone exceeds the byte limit, returns empty content with
    first_line_exceeds_limit set.
    """
    total_bytes = len(content.encode("utf-8"))
    lines = _split_lines_for_counting(content)
    total_lines = len(lines)

    if total_lines <= max_lines and total_bytes <= max_bytes:
        return TruncationResult(content, False, None, total_lines, total_bytes, total_lines, total_bytes)

    if lines and len(lines[0].encode("utf-8")) > max_bytes:
        return TruncationResult(
            "",
            True,
            "bytes",
            total_lines,
            total_bytes,
            0,
            0,
            first_line_exceeds_limit=True,
            max_lines=max_lines,
            max_bytes=max_bytes,
        )

    selected: list[str] = []
    output_bytes = 0
    truncated_by = "lines"

    for i, line in enumerate(lines):
        if i >= max_lines:
            break

        line_bytes = len(line.encode("utf-8")) + (1 if i > 0 else 0)  # +1 for newline

        if output_bytes + line_bytes > max_bytes:
            truncated_by = "bytes"
            break

        selected.append(line)
        output_bytes += line_bytes

    if len(selected) >= max_lines and output_bytes <= max_bytes:
        truncated_by = "lines"

    output = "\n".join(selected)

    return TruncationResult(
        output,
        True,
        truncated_by,
        total_lines,
        total_bytes,
        len(selected),
        len(output.encode("utf-8")),
        max_lines=max_lines,
        max_bytes=max_bytes,
    )


def _truncate_bytes_from_end(text: str, max_bytes: int) -> str:
    """Keep the last max_bytes of text, on a UTF-8 character boundary."""
    data = text.encode("utf-8")

    if len(data) <= max_bytes:
        return text

    start = len(data) - max_bytes

    while start < len(data) and (data[start] & 0xC0) == 0x80:
        start += 1

    return data[start:].decode("utf-8", errors="replace")


def _is_blank(line: str) -> bool:
    return line.strip() == ""


def truncate_tail(
    content: str,
    max_lines: int = DEFAULT_MAX_LINES,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> TruncationResult:
    """Truncate from the tail (keep the last lines/bytes).

    Unlike head truncation, the first kept line may be partial when a single
    line exceeds the byte limit (so the output is not just blank lines).
    """
    total_bytes = len(content.encode("utf-8"))
    lines = _split_lines_for_counting(content)
    total_lines = len(lines)

    if total_lines <= max_lines and total_bytes <= max_bytes:
        return TruncationResult(content, False, None, total_lines, total_bytes, total_lines, total_bytes)

    selected: list[str] = []
    output_bytes = 0
    truncated_by = "lines"
    last_line_partial = False

    for i in range(len(lines) - 1, -1, -1):
        if len(selected) >= max_lines:
            break

        line = lines[i]

        line_bytes = len(line.encode("utf-8")) + (1 if selected else 0)  # +1 for newline

        if output_bytes + line_bytes > max_bytes:
            truncated_by = "bytes"
            remaining = max_bytes - output_bytes - (1 if selected else 0)

            if not selected or (not _is_blank(line) and all(_is_blank(l) for l in selected) and remaining > 0):
                partial = _truncate_bytes_from_end(line, remaining)
                selected.insert(0, partial)

                output_bytes += line_bytes - len(line.encode("utf-8")) + len(partial.encode("utf-8"))

                last_line_partial = True

            break

        selected.insert(0, line)
        output_bytes += line_bytes

    if len(selected) >= max_lines and output_bytes <= max_bytes:
        truncated_by = "lines"

    output = "\n".join(selected)

    return TruncationResult(
        output,
        True,
        truncated_by,
        total_lines,
        total_bytes,
        len(selected),
        len(output.encode("utf-8")),
        last_line_partial=last_line_partial,
        max_lines=max_lines,
        max_bytes=max_bytes,
    )


def _detect_image_mime(data: bytes) -> str | None:
    """Detect a supported image mime type from magic bytes; None for non-images."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"

    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"

    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"

    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"

    if data.startswith(b"BM"):
        return "image/bmp"

    return None


def _b64_length(size: int) -> int:
    """Length of the base64 encoding of `size` bytes."""
    return (size + 2) // 3 * 4


def _image_content_parts(note: str, mime: str, data: bytes) -> list[dict[str, Any]]:
    """OpenAI content parts for an image: a text note plus the image attachment."""
    return [
        {"type": "text", "text": note},
        {
            "type": "image_url",
            "image_url": {"url": f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"},
        },
    ]


def _read_image_parts(path: str, data: bytes, mime: str) -> list[dict[str, Any]]:
    """Prepare an image file for the model.

    Inline images within the limits pass through as they are; everything else
    is resized/converted with Pillow. Raises ValueError with a pi-style message
    when the image cannot be prepared.
    """
    try:
        with Image.open(BytesIO(data)) as img:
            width, height = img.size
            within_size = width <= IMAGE_MAX_WIDTH and height <= IMAGE_MAX_HEIGHT

            if mime in _INLINE_IMAGE_MIMES and within_size and _b64_length(len(data)) <= IMAGE_MAX_B64_BYTES:
                return _image_content_parts(f"Read image file [{mime}]", mime, data)

            img.load()
            resized = not within_size

            if resized:
                img.thumbnail((IMAGE_MAX_WIDTH, IMAGE_MAX_HEIGHT), Image.Resampling.LANCZOS)

            new_width, new_height = img.size

            has_alpha = img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info)

            buffer = BytesIO()

            if has_alpha:
                out_mime = "image/png"
                img.save(buffer, format="PNG")
            else:
                out_mime = "image/jpeg"
                img.convert("RGB").save(buffer, format="JPEG", quality=85)

            out_data = buffer.getvalue()
    except Exception as exc:
        raise ValueError(f"{path} is an image ({mime}) that cannot be prepared for the model: {exc}") from exc

    if _b64_length(len(out_data)) > IMAGE_MAX_B64_BYTES:
        raise ValueError(f"{path} is an image ({mime}) of {format_size(len(out_data))}, too large to send")

    note = f"Read image file [{out_mime}]"

    if resized:
        note += f"\nResized image to {new_width}x{new_height}."

    return _image_content_parts(note, out_mime, out_data)


@tool
async def read(
    path: Annotated[str, "Path to the file to read (relative or absolute)"],
    offset: Annotated[float | None, "Line number to start reading from (1-indexed)"] = None,
    limit: Annotated[float | None, "Maximum number of lines to read"] = None,
) -> str | list[dict[str, Any]]:
    """Read the contents of a file. Supports text files and images (jpg, png, gif, webp, bmp). Images are sent as attachments. For text files, output is truncated to 2000 lines or 50KB (whichever is hit first). Use offset/limit for large files. When you need the full file, continue with offset until complete."""

    def _read() -> bytes:
        with open(path, "rb") as f:
            return f.read()

    data = await asyncio.to_thread(_read)
    mime = _detect_image_mime(data[:16])

    if mime is not None:
        return _read_image_parts(path, data, mime)

    text = data.decode("utf-8-sig", errors="replace")
    lines = text.split("\n")
    total_lines = len(lines)
    start_line = max(0, int(offset) - 1) if offset is not None else 0
    start_display = start_line + 1

    if start_line >= total_lines:
        raise ValueError(f"Offset {offset} is beyond end of file ({total_lines} lines total)")

    if limit is None:
        selected = lines[start_line:]
        user_limited: int | None = None
    else:
        end_line = min(start_line + int(limit), total_lines)
        selected = lines[start_line:end_line]
        user_limited = end_line - start_line

    truncation = truncate_head("\n".join(selected))

    if truncation.first_line_exceeds_limit:
        first_line_size = len(lines[start_line].encode("utf-8"))

        return f"[Line {start_display} is {format_size(first_line_size)}, exceeds {format_size(DEFAULT_MAX_BYTES)} limit. Use bash: sed -n '{start_display}p' {path} | head -c {DEFAULT_MAX_BYTES}]"

    output = truncation.content

    if truncation.truncated:
        end_display = start_display + truncation.output_lines - 1
        next_offset = end_display + 1

        if truncation.truncated_by == "lines":
            notice = f"Showing lines {start_display}-{end_display} of {total_lines}. Use offset={next_offset} to continue."
        else:
            notice = f"Showing lines {start_display}-{end_display} of {total_lines} ({format_size(DEFAULT_MAX_BYTES)} limit). Use offset={next_offset} to continue."

        output += f"\n\n[{notice}]"
    elif user_limited is not None and start_line + user_limited < total_lines:
        remaining = total_lines - (start_line + user_limited)
        next_offset = start_line + user_limited + 1
        output += f"\n\n[{remaining} more lines in file. Use offset={next_offset} to continue.]"

    return output


@tool
async def write(
    path: Annotated[str, "Path to the file to write (relative or absolute)"],
    content: Annotated[str, "Content to write to the file"],
) -> str:
    """Write content to a file. Creates the file if it doesn't exist, overwrites if it does. Automatically creates parent directories."""

    def _write() -> None:
        parent = os.path.dirname(path)

        if parent:
            os.makedirs(parent, exist_ok=True)

        with open(path, "w", encoding="utf-8") as f:
            f.write(content)

    await asyncio.to_thread(_write)
    return f"Successfully wrote to {path}"


class ReplaceEdit(TypedDict):
    """One targeted replacement: the exact old text and its replacement text."""

    oldText: Annotated[str, "Exact text for one targeted replacement. It must be unique in the original file and must not overlap with any other edits[].oldText in the same call."]
    newText: Annotated[str, "Replacement text for this targeted edit."]


def _normalize_to_lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _normalize_for_fuzzy_match(text: str) -> str:
    """Normalize for fuzzy matching (pi): NFKC, trailing whitespace, smart
    quotes/dashes and special spaces to their ASCII equivalents."""
    text = unicodedata.normalize("NFKC", text)
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    text = re.sub("[\u2018\u2019\u201a\u201b]", "'", text)
    text = re.sub("[\u201c\u201d\u201e\u201f]", '"', text)
    text = re.sub("[\u2010\u2011\u2012\u2013\u2014\u2015\u2212]", "-", text)
    text = re.sub("[\u00a0\u2002-\u200a\u202f\u205f\u3000]", " ", text)
    return text


def _fuzzy_find_text(content: str, old_text: str) -> tuple[bool, int, int, bool]:
    """Find old_text in content: exact first, then in fuzzy-normalized space.

    Returns (found, index, match_length, used_fuzzy); index and length are in
    the space that matched (original or fuzzy-normalized).
    """
    index = content.find(old_text)

    if index != -1:
        return True, index, len(old_text), False

    fuzzy_old = _normalize_for_fuzzy_match(old_text)
    index = _normalize_for_fuzzy_match(content).find(fuzzy_old)

    if index == -1:
        return False, -1, 0, False

    return True, index, len(fuzzy_old), True


def _count_occurrences(content: str, old_text: str) -> int:
    """Count old_text occurrences in fuzzy-normalized space (pi semantics)."""
    fuzzy_old = _normalize_for_fuzzy_match(old_text)

    if not fuzzy_old:
        return 0

    return len(_normalize_for_fuzzy_match(content).split(fuzzy_old)) - 1


def _line_spans(content: str) -> list[tuple[int, int]]:
    """(start, end) offset spans of lines with endings: [^\\n]*\\n | [^\\n]+."""
    spans: list[tuple[int, int]] = []
    offset = 0

    for line in re.findall(r"[^\n]*\n|[^\n]+", content):
        spans.append((offset, offset + len(line)))
        offset += len(line)

    return spans


def _replacement_line_range(lines: list[tuple[int, int]], start: int, end: int) -> tuple[int, int]:
    """(first line, line after the last) touched by the range, 0-based."""
    start_line = -1

    for i, (line_start, line_end) in enumerate(lines):
        if line_start <= start < line_end:
            start_line = i
            break

    if start_line == -1:
        raise ValueError("Replacement range is outside the base content.")

    end_line = start_line

    while end_line < len(lines) and lines[end_line][1] < end:
        end_line += 1

    if end_line >= len(lines):
        raise ValueError("Replacement range is outside the base content.")

    return start_line, end_line + 1


def _widen_replacements_to_lines(
    original_content: str,
    base_content: str,
    matched: list[tuple[int, int, int, str]],
) -> list[TextReplacement]:
    """Widen fuzzy-space replacements to whole lines of original_content.

    Touched line groups are rewritten from base_content with the replacements
    applied; all other lines keep their original bytes.
    """
    original_lines = _line_spans(original_content)
    base_lines = _line_spans(base_content)

    if len(original_lines) != len(base_lines):
        raise ValueError("Cannot preserve unchanged lines because the base content has a different line count.")

    groups: list[list] = []

    for _edit_index, index, length, new_text in matched:
        start_line, end_line = _replacement_line_range(base_lines, index, index + length)

        if groups and start_line < groups[-1][1]:
            groups[-1][1] = max(groups[-1][1], end_line)
            groups[-1][2].append((index, length, new_text))
        else:
            groups.append([start_line, end_line, [(index, length, new_text)]])

    replacements: list[TextReplacement] = []

    for group in groups:
        group_start = base_lines[group[0]][0]
        group_end = base_lines[group[1] - 1][1]
        original_start = original_lines[group[0]][0]
        original_end = original_lines[group[1] - 1][1]
        group_text = base_content[group_start:group_end]

        for index, length, new_text in sorted(group[2], key=lambda r: r[0], reverse=True):
            pos = index - group_start
            group_text = group_text[:pos] + new_text + group_text[pos + length :]

        replacements.append(
            TextReplacement(
                index=original_start,
                length=original_end - original_start,
                new_text=group_text,
            )
        )

    return replacements


def _apply_replacements(content: str, replacements: list[TextReplacement]) -> str:
    """Apply replacements (in `content`'s space) in reverse index order."""
    result = content

    for rep in sorted(replacements, key=lambda r: r.index, reverse=True):
        result = result[: rep.index] + rep.new_text + result[rep.index + rep.length :]

    return result


def _apply_edits_to_normalized_content(
    normalized_content: str,
    edits: list[tuple[str, str]],
    path: str,
) -> tuple[str, str, list[TextReplacement]]:
    """Apply one or more exact-text replacements to LF-normalized content (pi).

    All edits are matched against the same original content, exact first with a
    fuzzy fallback; each oldText must be unique; overlapping edits are rejected.
    Returns (base_content, new_content, replacements in base_content space).
    """
    normalized_edits = [(_normalize_to_lf(old), _normalize_to_lf(new)) for old, new in edits]

    total = len(normalized_edits)

    for i, (old, _new) in enumerate(normalized_edits):
        if not old:
            if total == 1:
                raise ValueError(f"oldText must not be empty in {path}.")

            raise ValueError(f"edits[{i}].oldText must not be empty in {path}.")

    initial = [_fuzzy_find_text(normalized_content, old) for old, _new in normalized_edits]

    used_fuzzy = any(match[3] for match in initial)
    base = _normalize_for_fuzzy_match(normalized_content) if used_fuzzy else normalized_content

    matched: list[tuple[int, int, int, str]] = []  # (edit_index, index, length, new_text)

    for i, ((old, new), match) in enumerate(zip(normalized_edits, initial)):
        found, index, length, _used = _fuzzy_find_text(base, old)

        if not found:
            if total == 1:
                raise ValueError(f"Could not find the exact text in {path}. The old text must match exactly including all whitespace and newlines.")
            raise ValueError(f"Could not find edits[{i}] in {path}. The oldText must match exactly including all whitespace and newlines.")

        occurrences = _count_occurrences(base, old)

        if occurrences > 1:
            if total == 1:
                raise ValueError(f"Found {occurrences} occurrences of the text in {path}. The text must be unique. Please provide more context to make it unique.")

            raise ValueError(f"Found {occurrences} occurrences of edits[{i}] in {path}. Each oldText must be unique. Please provide more context to make it unique.")

        matched.append((i, index, length, new))

    matched.sort(key=lambda m: m[1])

    for prev, current in itertools.pairwise(matched):
        if prev[1] + prev[2] > current[1]:
            raise ValueError(f"edits[{prev[0]}] and edits[{current[0]}] overlap in {path}. Merge them into one edit or target disjoint regions.")

    if used_fuzzy:
        replacements = _widen_replacements_to_lines(normalized_content, base, matched)
    else:
        replacements = [TextReplacement(index=index, length=length, new_text=new) for _i, index, length, new in matched]

    new_content = _apply_replacements(normalized_content, replacements)

    if normalized_content == new_content:
        if total == 1:
            raise ValueError(f"No changes made to {path}. The replacement produced identical content. This might indicate an issue with special characters or the text not existing as expected.")

        raise ValueError(f"No changes made to {path}. The replacements produced identical content.")

    return normalized_content, new_content, replacements


def _apply_replacements_to_original(
    original: str,
    replacements: list[TextReplacement],
) -> str:
    """Splice replacements (matched in LF-normalized space) into the original
    text, so untouched regions keep their original bytes and line endings."""
    crlf_positions = [m.start() for m in re.finditer("\r\n", original)]
    norm_positions = [p - n for n, p in enumerate(crlf_positions)]

    def to_original(offset: int) -> int:
        return offset + bisect.bisect_left(norm_positions, offset)

    def line_ending_at(content: str, offset: int) -> str:
        line_feed = content.find("\n", offset)

        if line_feed == -1:
            line_feed = content.rfind("\n", 0, offset + 1)

        if line_feed == -1:
            return "\r" if "\r" in content else "\n"

        return "\r\n" if line_feed > 0 and content[line_feed - 1] == "\r" else "\n"

    parts: list[str] = []
    ends_with_cr = False

    def push(part: str) -> None:
        nonlocal ends_with_cr

        if not part:
            return

        if ends_with_cr and part[0] == "\n":
            parts.append("\n")

        parts.append(part)
        ends_with_cr = part.endswith("\r")

    position = 0

    for rep in sorted(replacements, key=lambda r: r.index):
        start = to_original(rep.index)
        push(original[position:start])
        ending = line_ending_at(original, start)
        push(rep.new_text if ending == "\n" else rep.new_text.replace("\n", ending))
        position = to_original(rep.index + rep.length)

    push(original[position:])
    return "".join(parts)


def _prepare_edit_arguments(args: dict[str, Any]) -> dict[str, Any]:
    """Repair shapes models commonly send (pi's prepareEditArguments): `edits`
    as a JSON string or a single edit object, and a top-level oldText/newText."""
    args = dict(args)
    edits = args.get("edits")

    if isinstance(edits, str):
        try:
            parsed: Any = json.loads(edits)
        except json.JSONDecodeError:
            parsed = None

        if isinstance(parsed, list):
            args["edits"] = parsed
        elif isinstance(parsed, dict) and isinstance(parsed.get("oldText"), str) and isinstance(parsed.get("newText"), str):
            args["edits"] = [parsed]
    elif isinstance(edits, dict) and isinstance(edits.get("oldText"), str) and isinstance(edits.get("newText"), str):
        args["edits"] = [edits]

    if isinstance(args.get("oldText"), str) and isinstance(args.get("newText"), str):
        existing = args.get("edits")
        merged = list(existing) if isinstance(existing, list) else []
        merged.append({"oldText": args["oldText"], "newText": args["newText"]})
        del args["oldText"]
        del args["newText"]
        args["edits"] = merged

    return args


@tool
async def edit(
    path: Annotated[str, "Path to the file to edit (relative or absolute)"],
    edits: Annotated[list[ReplaceEdit], "One or more targeted replacements. Each edit is matched against the original file, not incrementally. Do not include overlapping or nested edits. If two changes touch the same block or nearby lines, merge them into one edit instead."],
    **kwargs: Any,
) -> str:
    """Edit a single file using exact text replacement. Every edits[].oldText must match a unique, non-overlapping region of the original file. If two changes affect the same block or nearby lines, merge them into one edit instead of emitting overlapping edits. Do not include large unchanged regions just to connect distant changes."""
    args = _prepare_edit_arguments({"edits": edits, **kwargs})
    raw_edits = args.get("edits")

    if not isinstance(raw_edits, list) or not raw_edits:
        raise ValueError("Edit tool input is invalid. edits must contain at least one replacement.")

    pairs: list[tuple[str, str]] = []

    for item in raw_edits:
        old = item.get("oldText") if isinstance(item, dict) else None
        new = item.get("newText") if isinstance(item, dict) else None
        pairs.append((old if isinstance(old, str) else "", new if isinstance(new, str) else ""))

    def _do_edit() -> None:
        with open(path, "rb") as f:
            data = f.read()

        text = data.decode("utf-8", errors="replace")
        bom = ""

        if text.startswith("\ufeff"):
            bom = "\ufeff"
            text = text[1:]

        normalized = _normalize_to_lf(text)
        _base, new_content, replacements = _apply_edits_to_normalized_content(normalized, pairs, path)

        final = bom + (new_content if text == normalized else _apply_replacements_to_original(text, replacements))

        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(final)

    await asyncio.to_thread(_do_edit)
    return f"Successfully replaced {len(pairs)} block(s) in {path}."


def _format_bash_output(output: str) -> str:
    """Truncate bash output from the tail; spill the full output to a temp file."""

    if not output:
        return ""

    truncation = truncate_tail(output)
    text = truncation.content

    if truncation.truncated:
        fd, full_path = tempfile.mkstemp(prefix="pi_bash_", suffix=".txt")

        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(output)

        start_line = truncation.total_lines - truncation.output_lines + 1
        end_line = truncation.total_lines

        if truncation.last_line_partial:
            partial_size = len(_split_lines_for_counting(output)[start_line - 1].encode("utf-8"))

            notice = f"Showing last {format_size(truncation.output_bytes)} of line {start_line} (line is {format_size(partial_size)})."
        elif truncation.truncated_by == "lines":
            notice = f"Showing lines {start_line}-{end_line} of {truncation.total_lines}."
        else:
            notice = f"Showing lines {start_line}-{end_line} of {truncation.total_lines} ({format_size(DEFAULT_MAX_BYTES)} limit)."

        text += f"\n\n[{notice} Full output: {full_path}]"

    return text


@tool
async def bash(
    command: Annotated[str, "Shell command to execute"],
    timeout: Annotated[float | None, "Timeout in seconds (optional, no default timeout)"] = None,
) -> str:
    """Execute a bash command in the current working directory. Returns stdout and stderr. Output is truncated to last 2000 lines or 50KB (whichever is hit first). If truncated, full output is saved to a temp file. Optionally provide a timeout in seconds."""
    if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
        raise ValueError("Invalid timeout: must be a finite number of seconds")

    proc = await asyncio.create_subprocess_exec(
        "bash",
        "-c",
        command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )

    if proc.stdout is None or proc.stderr is None:
        raise RuntimeError("bash: unable to capture stdout/stderr")

    chunks: list[bytes] = []

    async def pump(stream: asyncio.StreamReader) -> None:
        while True:
            chunk = await stream.read(65536)

            if not chunk:
                return

            chunks.append(chunk)

    timed_out = False
    pump_task = asyncio.gather(pump(proc.stdout), pump(proc.stderr))

    try:
        if timeout is None:
            await pump_task
        else:
            await asyncio.wait_for(pump_task, timeout)
    except TimeoutError:
        timed_out = True

        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except ProcessLookupError, PermissionError, OSError:
            proc.kill()
        await proc.wait()
    else:
        await proc.wait()

    output = b"".join(chunks).decode("utf-8", errors="replace")
    formatted = _format_bash_output(output)

    if timed_out:
        timeout_display = int(timeout) if isinstance(timeout, float) and timeout.is_integer() else timeout

        status = f"Command timed out after {timeout_display} seconds"
        return f"{formatted}\n\n{status}" if formatted else status

    exit_code = proc.returncode

    if exit_code is None:
        status = "Command terminated without an exit code"
    elif exit_code < 0:
        exit_code = 128 + abs(exit_code)
        status = f"Command exited with code {exit_code}"
    elif exit_code != 0:
        status = f"Command exited with code {exit_code}"
    else:
        status = None

    text = formatted or "(no output)"
    return f"{text}\n\n{status}" if status is not None else text


TOOLS: list[Tool] = [
    read,
    write,
    edit,
    bash,
]


_PY_TO_JSON_TYPE: dict[type, str] = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
}


def tool_name(func: Callable[..., Awaitable[str]]) -> str:
    """Return the name used to register a tool function with the LLM."""
    return str(getattr(func, "__name__", "tool"))


def _split_annotated(annotation: Any) -> tuple[Any, str]:
    """Split an annotation into (base_type, description).

    The description is a string entry of an `Annotated` alias, e.g.
    `Annotated[str, "The file path."]`; bare annotations have no description.
    """
    if get_origin(annotation) is Annotated:
        base_type, *metadata = get_args(annotation)
        return base_type, next((m for m in metadata if isinstance(m, str)), "")

    return annotation, ""


def _json_type(py_type: Any) -> dict[str, Any]:
    """Map a Python type to an OpenAI JSON schema type.

    Handles primitives, list[T] (with items), dict (bare object), TypedDict
    (object with per-field properties) and X | None (the non-None member).
    """
    origin = get_origin(py_type)

    if origin is list:
        args = get_args(py_type)
        schema: dict[str, Any] = {"type": "array"}

        if args:
            items = _json_type(args[0])

            if items:
                schema["items"] = items

        return schema

    if origin is Union:
        members = [a for a in get_args(py_type) if a is not type(None)]

        if len(members) == 1:
            return _json_type(members[0])

        return {}

    if is_typeddict(py_type):
        properties: dict[str, Any] = {}

        for name, annotation in get_type_hints(py_type).items():
            base_type, description = _split_annotated(annotation)
            prop = _json_type(base_type)

            if description:
                prop["description"] = description

            properties[name] = prop

        return {
            "type": "object",
            "properties": properties,
            "required": sorted(properties),
        }

    if origin is dict:
        return {"type": "object"}

    for py, json_type in _PY_TO_JSON_TYPE.items():
        if py_type is py:
            return {"type": json_type}

    return {}


def function_to_json_schema(func: Any) -> dict[str, Any]:
    """Convert an async tool function to an OpenAI `function` tool schema.

    The function description comes from its docstring; parameter types and
    descriptions come from the signature's `Annotated` type hints. Async tool
    functions are treated as sync functions.
    """
    signature = inspect.signature(func)
    properties: dict[str, Any] = {}
    required: list[str] = []

    for name, param in signature.parameters.items():
        if param.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue

        if param.annotation is inspect.Parameter.empty:
            raise TypeError(f"tool {tool_name(func)}: parameter {name!r} has no type annotation")

        py_type, description = _split_annotated(param.annotation)
        prop: dict[str, Any] = _json_type(py_type)

        if description:
            prop["description"] = description

        properties[name] = prop

        if param.default is inspect.Parameter.empty:
            required.append(name)

    return {
        "type": "function",
        "function": {
            "name": tool_name(func),
            "description": inspect.getdoc(func) or "",
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
            },
        },
    }
