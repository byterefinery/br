"""Module parser: `.m` text compiled to structural s-expressions by the extraction LLM.

A module is text whose first non-blank, non-comment line is `/module`. The
parser compiles it to an s-expression — a JSON-serializable object (a Python
list) — where every statement is a node. Unlike `module.py` (which keeps each
statement's payload verbatim as one string and lets the models read free-form
text), this parser asks the extraction LLM to turn each statement into a
*structural* s-expression: operators become calls to the operator
functions the interpreter binds (`['+', 'a', 'b']`, `['<', 'n', 10]`,
`['not', 'done']`),
arrays become `['array', ...]`, string literals are wrapped as `['/val', ...]`
while bare strings stay variable/symbol references, free-form reasoning is the
`['/do', ...]` node, and function signatures keep their parameter types and
`->` return annotation.

The text is split into statements and fed to the extraction LLM one statement
at a time, and the nodes are assembled into the module tree — there is no
separate scanning pass and no intermediate statement representation. A
statement is a single line, continued across lines by a trailing `\\` (continued
lines are joined with `\\n`); blank lines are skipped; a line starting with `#`
is a comment node `['#', text]`; openers (`/while`, `/if`, `/for`, `/function`)
are closed by a standalone `/end` and their bodies are nested recursively (the
`end` lines vanish — the nesting *is* the structure). Parsing is stateless —
there is no data stack at parse time — but every statement is parsed with the
whole source code as context (marked as the input source, the statement to
parse marked separately), so the model can tell what the statement's names
refer to — a function an earlier statement defined or implemented, for
instance — and decides whether an expression is deterministic (a structured
s-expression) or free-form (a `/do` node). Openers return only their header
node; the body is attached as it is parsed.

The whole module is one node: `['/module', <name>, [stmt, ...], ['/debug',
<path>, 'line 1']]` — `<name>` is the dotted module name the source path
compiles to (`demos/demo1/12_write_game.m` -> `demos.demo1.12_write_game`;
`null` for a bare string), the statements are the body, and the trailing debug
carries the source path (`null` for a bare string) and the line the `/module`
header was found on.

Every statement and comment node ends with an optional debug node —
`['/debug', 'line 8']`, or `['/debug', 'lines 4-6']` when the statement spans
several lines (a `\\` continuation) — recording the source lines it came from.
Debug nodes are never executed; they exist only for debugging.

The extraction LLM is configured by `EXTRACTION_OPENAI_BASE_URL` /
`EXTRACTION_OPENAI_API_KEY` / `EXTRACTION_OPENAI_MODEL` /
`EXTRACTION_OPENAI_SETTINGS`, each falling back to the corresponding
`OPENAI_*` variable (the same scheme as `models.ExtractionClient`); its
settings are sent as extra request-body fields and its session id as the
`x-session-affinity` header. Every completion uses JSON Schema Output with a
recursive node schema, so the reply is constrained to a JSON s-expression.
"""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any
from uuid import uuid4

import openai
from dotenv import load_dotenv
from openai import AsyncOpenAI
from openai.types.chat.completion_create_params import ResponseFormat

from models import json_value, parse_settings

# An s-expression node: a JSON-serializable list (a statement) or a primitive.
Node = list[Any]

# Statement keywords that open a body, closed by a standalone `/end`.
_OPENERS = frozenset({"/while", "/if", "/for", "/function"})

# Statement keywords that stand alone (no body).
_BARE_KEYWORDS = frozenset({"/break", "/continue"})

# How many times a rate-limited (429) or transient completion is retried before
# giving up, with exponential backoff. Parsing is strictly sequential (one
# statement at a time) so the stable session id keeps every call on the same
# server with the model hot-loaded; the retry only absorbs transient throttling.
_PARSE_MAX_ATTEMPTS = 8


class ModuleError(Exception):
    """Raised when a module is invalid or cannot be parsed."""


def _first_token(text: str) -> str:
    """The first whitespace-delimited token of `text` (the statement keyword)."""
    parts = text.split(None, 1)

    return parts[0] if parts else ""


def _line_ref(first: int, last: int) -> str:
    """The source-line reference a debug node carries: `line N` for a
    one-line statement, `lines A-B` when it spans several lines."""
    return f"line {first}" if first == last else f"lines {first}-{last}"


def _module_name(path: str) -> str:
    """The dotted module name a source path compiles to:
    `demos/demo1/12_write_game.m` -> `demos.demo1.12_write_game`."""
    return Path(path).with_suffix("").as_posix().replace("/", ".")


def _read_statement(lines: list[str], index: int) -> tuple[str, int]:
    """Read one statement starting at line `index`, honouring `\\` continuations.

    A line ending with `\\` continues onto the next line; the backslash is
    dropped and the lines are joined with `\\n`. Returns the statement text and
    the index of the first line after the statement.
    """
    parts: list[str] = []
    line = index + 1

    while True:
        raw = lines[index].rstrip()

        if raw.endswith("\\"):
            parts.append(raw[:-1].rstrip())
            index += 1

            if index >= len(lines):
                raise ModuleError(f"line {line}: statement ends with '\\' but has no continuation line")

            continue

        parts.append(raw)
        index += 1

        break

    return "\n".join(parts), index


def _validate(keyword: str, line: int, node: Any) -> Node:
    """Check a model-produced node: it must be a non-empty list headed by the
    statement's keyword. Returns the node."""
    if not isinstance(node, list) or not node or not isinstance(node[0], str):
        raise ModuleError(f"line {line}: model returned a non-node for {keyword!r}: {node!r}")

    if node[0] != keyword:
        raise ModuleError(f"line {line}: model returned keyword {node[0]!r}, expected {keyword!r}")

    return node


async def _parse_statement(client: ParserClient, text: str, line: int, source: str | None = None) -> Node:
    """Build the node of one statement: `/break` and `/continue` carry no
    expression — their node is just the keyword, built directly instead of
    spending a model call — and every other statement goes to the model, with
    the whole source (`source`) accompanying it as context."""
    keyword = _first_token(text)

    if keyword in _BARE_KEYWORDS:
        return [keyword]

    return _validate(keyword, line, await client.parse_statement(text, source))


async def _parse_block(client: ParserClient, lines: list[str], index: int, in_body: bool, source: str | None = None) -> tuple[list[Node], int]:
    """Parse statements from line `index` into nodes until EOF (top level) or a
    `/end`, returning the nodes and the index to resume from.

    This is the whole parse — there is no separate scanning pass and no
    intermediate statement representation. Statements are split from the text
    (blank lines skipped, a line starting with `#` is a comment node, a trailing
    `\\` continues a statement) and each is turned into its node by
    `_parse_statement` as it is reached; openers (`/while`, `/if`, `/for`,
    `/function`) recurse to build their body until a standalone `/end`, which is
    consumed and otherwise vanishes (the nesting *is* the structure). At the top
    level a stray `/end` and an unterminated block are errors; inside a body the
    scan stops *at* the `/end` line (not consumed) and a missing `/end` is an
    error. Every statement node ends with a `['/debug', <line-ref>]` node
    recording its source lines (the `/end` line and the body are not part of
    the statement's own lines).
    """
    nodes: list[Node] = []

    while index < len(lines):
        stripped = lines[index].strip()

        if not stripped:
            index += 1
            continue

        if stripped.startswith("#"):
            nodes.append(["#", stripped[1:].strip(), ["/debug", _line_ref(index + 1, index + 1)]])
            index += 1
            continue

        if _first_token(stripped) == "/end":
            if not in_body:
                raise ModuleError(f"line {index + 1}: stray '/end' (no matching opener)")

            if stripped != "/end":
                raise ModuleError(f"line {index + 1}: '/end' must stand alone: {stripped!r}")

            return nodes, index

        start = index
        text, index = _read_statement(lines, start)
        keyword = _first_token(text)

        if not keyword.startswith("/"):
            raise ModuleError(f"line {start + 1}: statement must start with '/': {stripped!r}")

        node = await _parse_statement(client, text, start + 1, source)
        stmt_end = index

        if keyword in _OPENERS:
            body, end_index = await _parse_block(client, lines, index, in_body=True, source=source)
            node.append(body)
            index = end_index + 1

        node.append(["/debug", _line_ref(start + 1, stmt_end)])
        nodes.append(node)

    if in_body:
        raise ModuleError("block is missing its closing '/end'")

    return nodes, index


async def parse(text: str, *, path: str | None = None, client: ParserClient | None = None) -> Node:
    """Parse module `text` into its s-expression: `['/module', <name>, [stmt, ...],
    ['/debug', <path>, 'line 1']`.

    The first non-blank, non-comment line must be `/module`. The module node
    records the dotted module name `<name>` the source path compiles to; the
    trailing debug node carries `path` itself (both `None` for a bare string)
    and the line the `/module` header was found on. An
    existing `client` may be passed to reuse one session; otherwise one is
    created from the environment. Raises `ModuleError` on any invalid shape.
    """
    load_dotenv()
    lines = text.splitlines()
    header: int | None = None

    for i, line in enumerate(lines):
        stripped = line.strip()

        if stripped and not stripped.startswith("#"):
            header = i
            break

    if header is None:
        raise ModuleError("empty module")

    if _first_token(lines[header].strip()) != "/module":
        raise ModuleError(f"line {header + 1}: first line must be '/module', got {lines[header].strip()!r}")

    client = client if client is not None else ParserClient()
    statements, _ = await _parse_block(client, lines, header + 1, in_body=False, source=text)

    if not statements:
        raise ModuleError("module has no statements")

    return ["/module", _module_name(path) if path is not None else None, statements, ["/debug", path, _line_ref(header + 1, header + 1)]]


async def parse_file(path: str | Path, *, client: ParserClient | None = None) -> Node:
    """Parse the module in the file at `path` (the file path is recorded in the
    module node). See `parse`."""
    load_dotenv()
    file = Path(path)

    return await parse(file.read_text(encoding="utf-8"), path=str(path), client=client)


_PARSER_SYSTEM = """You parse statements of an agent module into s-expressions (sexprs).

An s-expression node is a JSON value: either a primitive (string, number, boolean, null) or a list [head, ...items]. You are given the whole input source code (the module the statement comes from, clearly marked, for context) and ONE statement of it (clearly marked, its text keyword first) — return the s-expression node of that statement. The source context tells you what the statement's names refer to: a function an earlier statement defined or implemented, a variable an earlier statement bound, and so on.

Rules:
- The node's first element is the statement's keyword (e.g. "/let", "/while").
- Operators are calls to the operator functions bound in the interpreter — the same call form as every function ([FUNC, [args...], [kwargs...]?], see below), with the operator symbol as the head, concisely: ["+", [a, b]], ["-", [a, b]], ["*", [a, b]], ["/", [a, b]], ["//", [a, b]], ["%", [a, b]], ["**", [a, b]] (power); comparison ["==", [a, b]], ["!=", [a, b]], ["<", [a, b]], ["<=", [a, b]], [">", [a, b]], [">=", [a, b]] — equality compares any values: "game is not null" is ["!=", ["game", null]]; unary negation ["-", [a]] (one argument), "not" (also written "!") as ["not", [a]]. Each operand is itself a full expression (another call, a variable, a literal, an array, ...). Never write the long "/python-call" + dunder form for an operator — the short operator call is what you want.
  Precedence and left-associativity still apply: "n % 2 == 0" is ["==", [["%", ["n", 2]], 0]]; "x + y + n" is ["+", [["+", ["x", "y"]], "n"]].
- "and" and "or" short-circuit — they are not the bitwise dunders: ["and", [a, b]] and ["or", [a, b]]; write && / || as and / or. "not" binds tighter than "and", and "and" tighter than "or": "a and not b" is ["and", ["a", ["not", ["b"]]]].
- Integers, floats, booleans and null are written bare (0, 2.5, true, null). A string literal MUST be wrapped: ["/val", "text"]; a bare string is a variable/symbol reference, never a string value.
- An array literal [a, b] is ["array", "a", "b"]; an empty array [] is ["array"].
- "/do" is the universal reasoning node for free-form (natural-language) text that is not a deterministic expression: ["/do", "<the text verbatim>"].
- A free-form "/let" (natural language, no "="): if it names a target variable, ["/let", "<var>", ["/do", "<the rest>"]]; if it names none, ["/let", null, ["/do", "<the text>"]].
- A deterministic "/let" like "i = 0" is ["/let", "<var>", <value-expr>].
- A function call is [FUNC, [args...], [kwargs...]?] regardless of surface form: FUNC is the function name (a bare string) — or a nested call for a chained call; [args...] is the positional arguments, an array (empty [] when there are none); [kwargs...] is the optional keyword arguments — an array of [name, value] pairs, each naming a parameter of the function. Space "add 2 3" -> ["add", [2, 3]]; paren "f(x, y)" -> ["f", ["x", "y"]]; keyword "sub b = 30" and "f(x, b = 3)" -> ["sub", [], [["b", 30]]] and ["f", ["x"], [["b", 3]]]; chained "f(x)(x)" -> [["f", ["x"]], ["x"]]; zero arguments "greet()" -> ["greet", []]. A space-separated call takes the expression that follows its name as its argument: "fact n - 1" is ["fact", [["-", ["n", 1]]]] — the argument is the expression "n - 1". An argument that is itself a function name stays a bare symbol.
- "/while" and "/if" conditions: a deterministic condition is its operator call (["<", ["n", 10]]); a free-form condition is ["/decide", "<text>"] (the decider model judges it — never use "/do" for a condition).
- "/for" header "vars in iterable" is ["/for", <vars>, <iterable-expr>]; <vars> is a bare symbol, or a list of symbols when the loop unpacks items.
- "/function" signature is ["/function", "<name>", <args>, <kwargs>, <return_type>]: <args> is the positional parameters — a bare symbol ("x") when untyped, ["<name>", "<type>"] when typed (or ["<name>", "<type>", <default>] with a default) — present only when the function takes positional parameters; <kwargs> is the keyword parameters with defaults — ["<name>", "<default>"] or ["<name>", "<type>", <default>] — present only when the signature has them, and then <args> must be present (empty [] when the function takes no positional parameters); <return_type> is the type symbol after "->" or null when the signature has no "->".
- "/return" is ["/return", <value-expr>]. "/do" is ["/do", "<text>"]. "/break" and "/continue" are ["/break"] and ["/continue"].
- Do NOT include a body: for "/while", "/if", "/for", "/function" return only the header node; the parser attaches the body.
- Keep variable/symbol names as bare strings exactly as written.

Examples:
"/let i = 0" -> {"node": ["/let", "i", 0]}
"/let evens = evens + [n]" -> {"node": ["/let", "evens", ["+", ["evens", ["array", "n"]]]]}
"/let s = \"hi\"" -> {"node": ["/let", "s", ["/val", "hi"]]}
"/while n < 10" -> {"node": ["/while", ["<", ["n", 10]]]}
"/if n % 2 == 0" -> {"node": ["/if", ["==", [["%", ["n", 2]], 0]]]}
"/if n > 0 and not done" -> {"node": ["/if", ["and", [">", ["n", 0]], ["not", ["done"]]]]}
"/let r = 2 ** 3 + -1" -> {"node": ["/let", "r", ["+", [["**", [2, 3]], ["-", [1]]]]]}
"/while game is not implemented" -> {"node": ["/while", ["/decide", "game is not implemented"]]}
"/if the server is up" -> {"node": ["/if", ["/decide", "the server is up"]]}
"/for a, b in [[1, 2], [3, 4]]" -> {"node": ["/for", ["a", "b"], ["array", ["array", 1, 2], ["array", 3, 4]]]}
"/function add a b" -> {"node": ["/function", "add", ["a", "b"], null]}
"/function f (x: int) -> int" -> {"node": ["/function", "f", [["x", "int"]], "int"]}
"/function apply_twice (f: function, x: int) -> function" -> {"node": ["/function", "apply_twice", [["f", "function"], ["x", "int"]], "function"]}
"/function add (a, b: int = 10) -> int" -> {"node": ["/function", "add", ["a"], [["b", "int", 10]], "int"]}
"/function greet" -> {"node": ["/function", "greet", null]}
"/let once = f(x)(x)" -> {"node": ["/let", "once", [["f", ["x"]], ["x"]]]}
"/let sub = fact n - 1" -> {"node": ["/let", "sub", ["fact", [["-", ["n", 1]]]]]}
"/let r3 = sub b = 30" -> {"node": ["/let", "r3", ["sub", [], [["b", 30]]]]}
"/let what is final i, j and k and store them in r0" -> {"node": ["/let", "r0", ["/do", "what is final i, j and k"]]}
"/let sleep 60 seconds" -> {"node": ["/let", null, ["/do", "sleep 60 seconds"]]}
"/do what is r0" -> {"node": ["/do", "what is r0"]}
"/return sum" -> {"node": ["/return", "sum"]}
"/break" -> {"node": ["/break"]}

Return a single JSON object: {"node": <the s-expression node>}."""

# A recursive JSON Schema for one s-expression node: a primitive or an array of
# nodes. The reply is constrained to {"node": <node>}.
_NODE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"node": {"$ref": "#/$defs/node"}},
    "required": ["node"],
    "$defs": {
        "node": {
            "anyOf": [
                {"type": "string"},
                {"type": "number"},
                {"type": "boolean"},
                {"type": "null"},
                {"type": "array", "items": {"$ref": "#/$defs/node"}},
            ],
        },
    },
}

_PARSER_RESPONSE_FORMAT: ResponseFormat = {
    "type": "json_schema",
    "json_schema": {
        "name": "sexpr_node",
        "schema": _NODE_SCHEMA,
    },
}


class ParserClient:
    """The extraction LLM that turns one module statement into an s-expression.

    Configured like `models.ExtractionClient` (the `EXTRACTION_OPENAI_*`
    variables, falling back to `OPENAI_*`); its settings are sent as extra
    request-body fields and its session id as the `x-session-affinity` header.
    Every call runs one chat completion with JSON Schema Output (no tools) —
    the whole source code and the statement to parse — and returns the
    statement's s-expression node.
    """

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        session_id: str | None = None,
        settings: dict[str, Any] | None = None,
    ) -> None:
        """Create the client from explicit values or the environment."""
        load_dotenv()
        self.client = AsyncOpenAI(
            base_url=base_url or os.getenv("EXTRACTION_OPENAI_BASE_URL") or os.getenv("OPENAI_BASE_URL", ""),
            api_key=api_key or os.getenv("EXTRACTION_OPENAI_API_KEY") or os.getenv("OPENAI_API_KEY", ""),
        )
        self.model = model or os.getenv("EXTRACTION_OPENAI_MODEL") or os.getenv("OPENAI_MODEL", "Qwen/Qwen3.8-27B")
        self.session_id = session_id or str(uuid4())
        self.settings = settings if settings is not None else parse_settings(os.getenv("EXTRACTION_OPENAI_SETTINGS")) or parse_settings(os.getenv("OPENAI_SETTINGS"))

    async def parse_statement(self, statement: str, source: str | None = None) -> Node:
        """Parse one statement's text into its s-expression node.

        `source` — the whole module the statement comes from — accompanies the
        statement as context (clearly marked as the input source, the statement
        to parse marked separately), so the model can tell what the statement's
        names refer to — a function an earlier statement defined or
        implemented, for instance. Rate-limited (429) and transient
        (connection / 5xx) failures are retried with exponential backoff; any
        other API error is raised immediately.
        """
        delay = 1.0
        response: Any = None
        content = statement

        if source is not None:
            content = f"Input source code (the whole module, as context):\n<source>\n{source}\n</source>\n\nCurrent statement to parse (in the context of the source above):\n<statement>\n{statement}\n</statement>"

        for attempt in range(_PARSE_MAX_ATTEMPTS):
            try:
                response = await self.client.chat.completions.create(
                    model=self.model,
                    messages=[
                        {"role": "system", "content": _PARSER_SYSTEM},
                        {"role": "user", "content": content},
                    ],
                    response_format=_PARSER_RESPONSE_FORMAT,
                    extra_body=self.settings,
                    extra_headers={"x-session-affinity": self.session_id},
                )
                break
            except (openai.RateLimitError, openai.InternalServerError, openai.APIConnectionError) as exc:
                if attempt == _PARSE_MAX_ATTEMPTS - 1:
                    raise ModuleError(f"parser call failed after {_PARSE_MAX_ATTEMPTS} attempts: {exc}") from exc

                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)
            except openai.APIError as exc:
                raise ModuleError(str(exc)) from exc

        if response is None:
            raise ModuleError("parser returned no completion")

        choices = getattr(response, "choices", None)

        if not choices:
            raise ModuleError(f"parser endpoint returned no completion: {str(response)[:200]!r}")

        content = (choices[0].message.content or "").strip()

        if content.startswith("```"):
            content = content.split("\n", 1)[-1].removesuffix("```").strip()

        try:
            result = json.loads(content)
        except json.JSONDecodeError as exc:
            raise ModuleError(f"parser returned invalid JSON: {exc}") from exc

        if not isinstance(result, dict) or "node" not in result:
            raise ModuleError(f"parser returned no 'node': {content!r}")

        return json_value(result["node"])


def _is_statement(node: Any) -> bool:
    """True when `node` is a statement node (its head is a `/keyword`)."""
    return isinstance(node, list) and bool(node) and isinstance(node[0], str) and node[0].startswith("/")


def _is_comment(node: Any) -> bool:
    """True when `node` is a comment node (`["#", text]`)."""
    return isinstance(node, list) and bool(node) and node[0] == "#"


def _is_body(node: Any) -> bool:
    """True when `node` is a statement body: a non-empty list whose every element
    is a statement or a comment."""
    return isinstance(node, list) and bool(node) and all(_is_statement(element) or _is_comment(element) for element in node)


def _is_debug(node: Any) -> bool:
    """True when `node` is a debug node (`['/debug', <line-ref>]` on
    statements; `['/debug', <path>, <line-ref>]` on the module node)."""
    return isinstance(node, list) and 2 <= len(node) <= 3 and node[0] == "/debug"


def _inline(node: Any) -> str:
    """Render `node` as a single line (no newlines), whatever its length."""
    if not isinstance(node, list):
        return json.dumps(node, ensure_ascii=False)
    return "[" + ", ".join(_inline(item) for item in node) + "]"


def _format_body(body: list[Any], ind: int) -> str:
    """Render a statement body as a block: `[`, one indented statement per line,
    `]`. `ind` is the indent of the line the body's `[` sits on."""
    items = "".join(" " * (ind + 2) + format_sexml(item, ind + 2) + ",\n" for item in body)
    return "[\n" + items + " " * ind + "]"


def format_sexml(node: Any, ind: int = 0) -> str:
    """Render an s-expression node compactly for display.

    Statement bodies are rendered as blocks (one statement per line); a statement
    that carries a body keeps its header on one line with the body indented
    beneath it; every other node (a statement without a body, an expression, a
    primitive) is rendered inline. `ind` is the indent of the line the node
    starts on — the returned string's first line is not indented (the caller
    places it), continuation lines are.
    """
    if not isinstance(node, list):
        return json.dumps(node, ensure_ascii=False)

    if _is_body(node):
        return _format_body(node, ind)

    # A statement that carries a body: the body is the last element — or the
    # second-to-last when a trailing debug node follows it.
    body_at = len(node) - 1
    tail = ""

    if _is_debug(node[-1]) and len(node) >= 3 and _is_body(node[-2]):
        body_at = len(node) - 2
        tail = ", " + _inline(node[-1])

    if _is_statement(node) and body_at >= 2 and _is_body(node[body_at]):
        header = "[" + ", ".join(_inline(item) for item in node[:body_at]) + ", "
        return header + _format_body(node[body_at], ind) + tail + "]"

    return _inline(node)


async def _amain(argv: list[str]) -> int:
    """CLI entry: parse the given module file and print its s-expression."""
    cli = argparse.ArgumentParser(description="Parse a .m module file into s-expressions.")
    cli.add_argument("-f", "--file", metavar="FILE", required=True, help="module file (.m) to parse")
    cli.add_argument("-sid", "--session-id", metavar="ID", default="parse", help="session id sent as the extraction LLM's x-session-affinity header (default: 'parse'); a stable id keeps the server-side model hot-loaded across runs")
    args = cli.parse_args(argv)
    client = ParserClient(session_id=args.session_id)
    node = await parse_file(args.file, client=client)
    print(format_sexml(node))
    return 0


def main() -> None:
    """Run the CLI (parse the files given on the command line)."""
    raise SystemExit(asyncio.run(_amain(sys.argv[1:])))


if __name__ == "__main__":
    main()
