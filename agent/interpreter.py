"""interpreter.py — run parsed modules: structural s-expressions evaluated against a data stack.

`parser.py` compiles `.m` module text into structural s-expressions (the grammar
is documented in `SYNTAX.md`, the parser in `PARSER.md`); this module runs them.
The interpreter walks the module tree recursively — the nesting *is* the control
flow (no program counter, no `end` matching; `break`/`continue`/`return` unwind
through the recursion as signals) — with two execution modes:

- **Deterministic execution** — expressions the grammar makes structural are
  evaluated in pure Python, with no model calls and exact results: literals,
  `["array", ...]` literals, `["/val", s]` string literals, operator calls
  (`["+", ["a", "b"]]` — every binary operator, plus `not`/`!`, is bound as a
  global function whose body is a `/python` node; the infix shorthand
  `["+", "a", "b"]` is normalized to the call form; logical `and`/`or` are
  bound as functions too, their call form short-circuiting in the
  evaluator), `/python` (arbitrary Python code run
  against the data stack — its declared names are passed from the state into
  the Python context and bound at the top of the executed source
  (`name = vars()['name']`, so the checkers see them defined while a name that
  was never passed still raises its NameError) and the result is the code's
  `__res`), `/python-call`
  (calling a Python function by dotted path — `["/python-call",
  "operator.__add__", ["a", "b"]]` — its arguments are always passed as
  `*args` and `[[name, expr], ...]` keyword pairs as `**kwargs`), `range`,
  function calls — a call is `[FUNC, [args...], [kwargs...]?]`, the positional
  arguments as an array and the optional keyword arguments as a list of
  `[name, value]` pairs (`sub b = 30` -> `["sub", [], [["b", 30]]]`),
  including chained calls `f(x)(x)` — and bare-symbol
  references. Functions are first-class
  values: a definition inside a function body captures the defining call's
  scopes (a closure) and a call re-pushes the captured scopes below the
  parameter scope.
- **Model execution** — anything free-form goes to a model, and every model
  call passes the module's current state (every variable and its value). Each
  node type is bound to exactly one model: `/do` (free-form text — `do`
  statements and the `/do` value of a free-form `/let` alike) goes to the
  **main model** (`MainClient`), which first classifies what the text wants
  — one structured call returns its intent (`text`, `call` or `implement`)
  with what carries it out: the answer for free-form text, the call node for
  a call to a function the data stack holds, or the function name, language
  and target for an implementation ask — and a complex ask may come back
  broken into `statements`, s-expression statements executed in order (each
  re-classified on its own, depth-bounded); a `/do` text that is a pure
  space-separated call to a function the data stack already holds — `webfetch
  https://byterefinery.com` — is carried out as the call it spells
  (`["webfetch", [["/val", "https://byterefinery.com"]]]`) without a model
  call; an `implement` ask is answered either with a `/function` definition
  node — evaluated and bound like a `/function` statement's, its `/python`
  code ruff/ty-checked first and its drifted shapes repaired — or, when the
  text names a programming language, with plain code for that language
  stored as a string value under the target variable (the function's name
  when none is stated); only a `/do` statement — one on its own line —
  stores its output as `__do_N`, a `/do` value inside another statement does
  not: the enclosing statement binds it),
  and `/decide` (a free-form `/while`/`/if` condition, e.g.
  `["/decide", "game is not implemented"]`) goes to the
  **decision model** (`models.DecisionClient`, system one — a `Noul`
  true/false decision, falling back to the main model when its input is too
  large). The **extraction LLM** (`models.ExtractionClient`,
  system two — a JSON value) is the fallback for an expression that names
  something unknown; deterministic expressions never call a model.

Every s-expression prints as it is visited, forming a tree. The module node
prints when the run starts (prefixed with the source line its `/debug` node
records — `1: ["/module", ...]`); statements print one level beneath the
block they belong to — module-level statements beneath the module node, a
loop's, branch's or function's body beneath it — each prefixed with the
source lines its `/debug` node records (`6: ["/let", ...]`, or `5-7: [...]`
for a multi-line statement). An expression node prints its entry line — its
inline form — when it is visited, then its children's lines, then a result
line (`-> result`) when its evaluation finishes; bare symbols and literals
are leaves that print a single line (`name = value` for a symbol, like the
binding that holds it; the value itself for a literal). Entry lines thus
read outermost-in and result lines innermost-out. Bindings and `/do` outputs
print one level beneath the statement they belong to.

A run's time is split and printed at the end: the parse time, the execution
time, and — under the execution time — the **interpretation time** (the
deterministic s-expression work, the execution time not spent in model calls)
plus each model's cumulative call time (**extraction model time**,
**decision model time**, **main model time**).

The parser ends every statement node with an optional debug node
(`["/debug", "line 8"]` or `["/debug", "lines 4-6"]`) recording the source
lines the statement came from; the interpreter strips these before executing a
statement — debug nodes are never executed.

The data stack is a list of scopes (dicts of variable name -> value): the
global scope plus one scope per function frame — a `/while` or `/for` body
opens no scope of its own, so loop variables survive the loop, like in Python.
Values are raw JSON (numbers, strings, booleans, null, arrays, objects) or
`FunctionValue`s; for the models they are shown as they are — primitives are passed
through verbatim and functions as their `["/function", ...]` definition node (the
format `models._NODE_FORMAT_NOTE` explains). A binding
updates the innermost scope that already holds the name within the current
call frame (so loop bodies rebind the variables they increment and function
bodies stay local), else it creates the name in the innermost scope.

The whole run is bounded by a wall-clock limit (`-t`, default 120 seconds):
parsing and execution alike are stopped cleanly at the limit, which is what
makes the long-running programs (`demos/demo1/12_write_game.m`,
`demos/demo1/16_implement_function.m`) safe to run. The CLI mirrors `parser.py`:

```
uv run interpreter.py -f demos/demo1/00_loop_if_array_even.m -sid test -t 120
```

Exit codes: `0` finished, `1` stopped (module, model or interpreter error),
`2` time limit reached, `130` interrupted (Ctrl-C).
"""

import argparse
import asyncio
import importlib
import json
import operator
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass, field
from typing import Any, TypeVar
from uuid import uuid4

import openai
from dotenv import load_dotenv
from openai import AsyncOpenAI
from openai.types.chat.completion_create_params import ResponseFormat
from rich.markup import escape

from models import _NODE_FORMAT_NOTE, DEFAULT_MODEL, DecisionClient, DecisionInputTooLarge, ExtractionClient, ModelError, parse_settings
from parser import ModuleError, ParserClient, format_sexml, parse_file
from ui import TOOL_CONTENT_STYLE, console, print_binding, print_do, print_statement, render_string

# An s-expression node (as produced by `parser.py`): a JSON-serializable list
# or a primitive.
Node = list[Any]

# The binary operators evaluated deterministically.
_OPS = frozenset({"+", "-", "*", "/", "//", "%", "**", "==", "!=", "<", "<=", ">", ">=", "and", "or"})

# The binary operators evaluated deterministically: each is bound as a
# function in the global scope whose body is a `/python` node — the
# `python_code` calls the matching dunder of Python's `operator` module
# (`"+"` -> `operator.__add__(a, b)`). The call's evaluated arguments bind
# the `/python` names (`a`, `b`) in the call's scope and the Python context
# reads them from the data stack; `operator` itself decides which operands
# fit (its errors surface as `InterpreterError`). `and`/`or` are absent on
# purpose — they are short-circuiting logical operators, not bitwise ones,
# and are handled in `_eval_core_node`.
_BINOPS: dict[str, str] = {"+": "__add__", "-": "__sub__", "*": "__mul__", "/": "__truediv__", "//": "__floordiv__", "%": "__mod__", "**": "__pow__", "==": "__eq__", "!=": "__ne__", "<": "__lt__", "<=": "__le__", ">": "__gt__", ">=": "__ge__"}

# The unary operators bound the same way, with the single `/python` name `a`
# (`not`/`!` run `operator.__not__(a)`). The unary minus is not bound here —
# `-` is already the binary subtraction — so its one-argument form runs the
# `/python` code `__res = operator.__neg__(a)` directly in `_eval_core_node`.
# `and`/`or` are in neither table: `operator.__and__`/`__or__` are bitwise
# and non-short-circuiting. They are bound as functions with plain Python
# bodies instead (`_builtin_functions`), and their call form `["and", x, y]`
# still evaluates the right operand lazily in `_eval_core_node` — it may be
# a `/do` (a model call) or raise, so it must not run when the left operand
# already decides the result.
_UNOPS: dict[str, str] = {"not": "__not__", "!": "__not__"}

# The built-in operator function names: a `/do` text never spells a call to
# one — an operator name in free-form text is reasoning, not a call
# (operators in expressions are structural already) — so `_call_from_text`
# matches only the functions a module defines or implements itself.
_BUILTIN_OPERATOR_NAMES = frozenset(_OPS) | frozenset(_UNOPS)

# The statement heads `_exec_block` executes. Every other node is a value
# expression — including the `/`-headed `/python` and `/val` — and a function
# body's trailing bare expression is its result (`_repair_body`).
_STATEMENT_HEADS = frozenset({"/let", "/while", "/if", "/for", "/function", "/return", "/break", "/continue", "/do", "#"})

# The ruff rules a `/python` snippet is checked with: undefined names — the
# findings that mean the code cannot run (syntax errors ruff always reports).
# Hygiene rules (unused imports, import ordering, blind excepts) are
# deliberately left out: exec'd snippets trip them harmlessly, and ty covers
# the type-level findings.
_CHECK_SELECT = "E9,F821"

# How long one ruff/ty check of a /python snippet may take before it counts
# as a problem.
_CHECK_TIMEOUT = 30.0

# Recursion limit: a call stack deeper than this many nested calls is stopped
# (there is no tail-call optimization — every nested call keeps its frame).
_MAX_CALL_DEPTH = 1000

# Backstop for loops whose state keeps changing (the wall-clock limit is the
# primary guard against infinite runs).
_MAX_STATEMENT_EXECUTIONS = 100_000

# The default wall-clock limit for a run (`-t`).
_DEFAULT_TIME_LIMIT = 120.0

# Intermediate evaluation steps — expression traces, bindings and `/do`
# outputs — print one level beneath the statement they belong to; statements
# themselves print at their nesting depth (`_TRACE_INDENT` per level — the
# module node and module-level statements at column 0, a function body's
# statements one level deeper per call).
_TRACE_INDENT = "    "

# Type variable for the retried model calls (`MainClient._create_with_retry`).
_T = TypeVar("_T")

# How many times a rate-limited (429) or transient (connection / 5xx) main LLM
# completion is retried before giving up, with exponential backoff — the same
# policy as `parser._PARSE_MAX_ATTEMPTS`.
_MAIN_MAX_ATTEMPTS = 8

# The instruction the decision model gets with a free-form condition.
_DECIDE_INSTRUCTIONS = "Evaluate the expression as a boolean expression: substitute each variable with its value from the data stack, compute the expression, and decide whether the result is true or false. Free-form text is judged as stated."

# The instruction the main model gets when it decides a `/decide` condition as a
# fallback for a decision model input that is too large.
_DECIDE_FALLBACK_INSTRUCTION = "Decide whether the expression is true or false: substitute each variable with its value from the data stack, compute the expression, and judge free-form text as stated."

# The structured reply schema of a main-model decision: a single `decision`
# boolean, so a decision never has to be parsed out of free text.
_DECIDE_RESPONSE_FORMAT: ResponseFormat = {
    "type": "json_schema",
    "json_schema": {
        "name": "decision",
        "schema": {
            "type": "object",
            "properties": {"decision": {"type": "boolean", "description": "true when the expression holds, false otherwise"}},
            "required": ["decision"],
        },
    },
}

# The instruction the extraction LLM gets when it evaluates free-form text.
_EVALUATE_INSTRUCTION = "The text is an expression or free-form statement of the module: work it out against the data stack and report its value."

# When a `/do` text asks to implement a function, the main model is told the
# answer must carry the implementation as an s-expression `/function`
# definition node satisfying the stated requirements — the interpreter picks
# the definition up wherever the answer places it and evaluates it (binds
# the definition) — or, when the text names a programming language, with
# plain code for that language as a string. The s-expression is the default
# whenever no language is stated; how the rest of the `/do` answer is shaped
# is not dictated.
_IMPLEMENT_INSTRUCTION = 'When the text asks to implement a function ("implement <requirements, definition or declaration> function"), the answer must carry the implementation as an s-expression "/function" definition node satisfying the stated requirements — the function\'s name, parameters, types and return type as given — in the interpreter\'s format: ["/function", <name>, <args>, <kwargs>, <return_type>, <body>], where <name> is the function name as a string, <args> is the positional parameters (a bare name string when untyped, [name, type] when typed, [name, type, default] with a default) or null when there are none, <kwargs> is the keyword parameters (each [name, default] or [name, type, default]) or null when there are none, <return_type> is a string or null, and <body> is the array of the function\'s statements as s-expressions. Inside the body a bare name is a bare string, a call is ["name", [args...]] — every call, operator call alike, is [head, [args...]] with the arguments in an array, so arithmetic and comparison are ["+", [a, b]], ["-", [a, b]] and ["<=", [a, b]], and a one-operand "-" is ["-", [a]] — and the statements are ["/let", "x", expr], ["/if", cond, [stmts...]], ["/while", cond, [stmts...]], ["/for", "i", ["range", [n]], [stmts...]], ["/return", expr]. Example: ["/function", "fibonacci", ["n"], null, "int", [["/if", ["<=", ["n", 1]], [["/return", "n"]]], ["/return", ["+", [["fibonacci", [["-", ["n", 1]]]], [["fibonacci", [["-", ["n", 2]]]]]]]]]]. The node must be valid JSON — every string a single JSON string literal: the `/python` code is one string with newlines escaped as \n, never split into adjacent string literals (a Python-style multi-line string); prose or a code fence around the node is fine, but the node itself must parse as JSON. The `/python` code must be self-contained: import every module it uses — only the parameter names and the `operator` module are provided, and a name the code uses without importing or binding it is rejected. When the text names a programming language ("implement <X> function in <language>"), implement the function in that language only and return the code as a plain string — not as an s-expression. The s-expression implementation is the default whenever no language is stated.'

# How deep `/do` decomposition may nest: a complex ask broken into
# statements may itself carry `/do` statements that classify and decompose
# again; past this depth a `/do` is carried out directly instead of being
# decomposed further — the guard against a decomposition that never
# simplifies.
_MAX_DO_DEPTH = 3

# A recursive JSON Schema for one s-expression node (the shape the extraction
# LLM is constrained to in `parser.py`): a primitive or an array of nodes.
_NODE_SCHEMA_DEF: dict[str, Any] = {
    "anyOf": [
        {"type": "string"},
        {"type": "number"},
        {"type": "boolean"},
        {"type": "null"},
        {"type": "array", "items": {"$ref": "#/$defs/node"}},
    ],
}

# The structured reply schema of the `/do` intent classification: what a
# `/do` text wants (`text` / `call` / `implement`) with the answer, the call
# node, the function name, the language, the target and the statement
# decomposition that carry it out — the classification never has to be
# parsed out of free text.
_DO_INTENT_RESPONSE_FORMAT: ResponseFormat = {
    "type": "json_schema",
    "json_schema": {
        "name": "do_intent",
        "schema": {
            "type": "object",
            "properties": {
                "intent": {"type": "string", "enum": ["text", "call", "implement"], "description": "what the /do text wants: free-form text, a call to a function the data stack holds, or an implementation ask"},
                "name": {"anyOf": [{"type": "string"}, {"type": "null"}], "description": "for implement: the function name the text asks for, else null"},
                "language": {"anyOf": [{"type": "string"}, {"type": "null"}], "description": 'for implement: the programming language the text names (e.g. "python"), or null for the interpreter\'s own s-expression'},
                "target": {"anyOf": [{"type": "string"}, {"type": "null"}], "description": "the variable the text says to store the result in (a call's value or the implementation code), else null"},
                "answer": {"anyOf": [{"type": "string"}, {"type": "null"}], "description": "for text: the answer to the free-form text, else null"},
                "call": {"anyOf": [{"type": "null"}, {"$ref": "#/$defs/node"}], "description": "for call: the call node [name, [args...], [kwargs...]?] to evaluate, else null"},
                "statements": {"anyOf": [{"type": "null"}, {"type": "array", "items": {"$ref": "#/$defs/node"}}], "description": "when the text asks for several things: the s-expression statements carrying the whole ask out in order, each strictly simpler than the text, else null"},
            },
            "required": ["intent", "name", "language", "target", "answer", "call", "statements"],
            "$defs": {"node": _NODE_SCHEMA_DEF},
        },
    },
}

# The instruction the main model gets when classifying what a `/do` text
# wants: the three intents, the decomposition rule, and the fields each
# intent fills.
_DO_INTENT_INSTRUCTION = """Classify what the \"do\" statement below wants to do, in one structured reply. The \"do\" text, the interpreter's s-expression format and the module's current data stack (every variable and its value; functions as their [\"/function\", ...] definition nodes) follow.

Classify the text into exactly one intent:
- \"text\" — free-form reasoning, a question, a discussion, or an instruction that neither calls nor asks to implement a function: answer it in \"answer\" (your answer becomes the statement's result).
- \"call\" — the text asks to carry out a function the data stack already holds, however it is worded (\"webfetch <url>\", \"call sleep for 10 seconds\", \"fetch the news from <url> and summarize it\"): put the exact call node to evaluate in \"call\" — [name, [args...]], the optional third [kwargs...] slot only when the function takes keyword parameters (never null) — each argument one element of the args array: a string literal argument is the single element [\"/val\", \"text\"] (never the two strings \"/val\" and the text side by side), numbers and booleans bare, variables as bare strings, arrays [\"array\", ...]. The callee must be a function the data stack holds; the arguments come from the text and the data stack.
- \"implement\" — the text asks to implement, create, write, define or code a function (\"implement webfetch function\", \"make a function that sleeps\"): set \"name\" to the function name it asks for; set \"language\" to the programming language the text explicitly names (\"python\", \"javascript\", ... in lowercase) or null when it names none — null is the default and means the interpreter's own s-expression; set \"target\" to the variable the text explicitly says to store the implementation in, or null. Never invent a language or a target the text does not state.

Decomposition — when the text asks for several things at once (\"implement X and Y\", \"implement X, then call it with <args> and store the result in r0\"), you may also return \"statements\": the s-expression statements that carry the whole ask out in order — [\"/function\", ...] definition nodes, [\"/let\", var, expr], [\"/do\", text] — each strictly simpler than the text. The interpreter executes the statements in order instead of the text itself; a \"/do\" statement among them is classified again. Use \"statements\" only when the ask genuinely breaks into steps; otherwise null.

Rules: fill \"answer\" only for \"text\", \"call\" only for \"call\", and \"name\"/\"language\"/\"target\" only for \"implement\" — every other field null. A text that merely mentions a function without asking to carry it out or implement it, or mentions implementing a plan, is \"text\"."""

# Sentinel: a name no scope holds (a variable may legitimately be bound to null).
_NO_VALUE = object()


class InterpreterError(Exception):
    """Raised when a module cannot be executed."""


class InterpreterTimeout(Exception):
    """Raised when a run exceeds its wall-clock limit."""


class _NeedsModel(Exception):
    """Internal: evaluating this node requires a model call (a `/do` node or a
    name that is neither a variable nor a function)."""


@dataclass
class Param:
    """One parameter of a `/function` signature: its name, an optional type
    annotation and an optional default value. `has_default` marks a parameter
    that carries one — a default may legitimately be null, so its presence is
    tracked separately from the value. The default is a raw value or a parsed
    s-expression node (the extraction model writes a string default as a
    `["/val", ...]` node); `_resolve_default` evaluates a node default when a
    call needs it."""

    name: str
    type: str | None = None
    default: Any = None
    has_default: bool = False


@dataclass
class FunctionValue:
    """A function value in the data stack: a parsed `/function` definition.

    `name`/`args`/`kwargs`/`return_type`/`body` are the definition node's
    elements (the parser made them structural — no model call is needed to
    define a function): `args` are the positional parameters and `kwargs` the
    keyword parameters — each a `Param` with its name, type and default (a
    node default is evaluated at call time — `_resolve_default`). `captured`
    are snapshot
    copies of the defining call's data scopes at definition time (empty for a
    top-level definition): a function defined inside a function body is a
    closure — its call re-pushes the captured scopes below the parameter
    scope. The built-in operator functions are defined the same way — a
    `/python` body (`_python_function`) — so calling one runs its Python code
    like any other body. Functions are first-class values: a definition can be
    returned, passed as a call argument, kept in the data stack (bound by a
    `/let`) and called through the variable holding it.
    """

    name: str
    args: tuple[Param, ...]
    kwargs: tuple[Param, ...]
    return_type: str | None
    body: list[Node]
    captured: tuple[dict[str, Any], ...] = field(default_factory=tuple)


@dataclass
class DoIntent:
    """What a `/do` text wants, as the main model's classification
    (`MainClient.classify`): `intent` is `"text"`, `"call"` or `"implement"`;
    `"answer"` carries the free-form answer for `"text"`, `"call"` the call
    node to evaluate, and `"implement"` the function `"name"`, the
    `"language"` the text names (None for the interpreter's s-expression)
    and the `"target"` variable to store the result in. `"statements"` is
    the decomposition of a complex ask — the s-expression statements that
    carry it out in order (each re-classified on its own), empty when the
    ask is not decomposed."""

    intent: str
    name: str | None = None
    language: str | None = None
    target: str | None = None
    answer: str | None = None
    call: Node | None = None
    statements: list[Node] = field(default_factory=list)


class _Break(Exception):
    """Flow signal: leave the innermost enclosing loop."""


class _Continue(Exception):
    """Flow signal: skip to the next iteration of the innermost enclosing loop."""


class _Return(Exception):
    """Flow signal: return a value from the enclosing function call."""

    def __init__(self, value: Any) -> None:
        super().__init__()
        self.value = value


def _format_duration(seconds: float) -> str:
    """Render a duration in seconds with the most fitting unit: `ns`, `us`,
    `ms` or `s`."""
    if seconds >= 1:
        return f"{seconds:.2f}s"

    if seconds >= 1e-3:
        return f"{seconds * 1e3:.2f}ms"

    if seconds >= 1e-6:
        return f"{seconds * 1e6:.2f}us"

    return f"{seconds * 1e9:.2f}ns"


def _is_body(node: Any) -> bool:
    """True when `node` is a statement body: a non-empty list whose every element
    is a statement or a comment."""
    return isinstance(node, list) and bool(node) and all(isinstance(item, list) and bool(item) and isinstance(item[0], str) and (item[0].startswith("/") or item[0] == "#") for item in node)


def _is_debug(node: Any) -> bool:
    """True when `node` is a debug node (`["/debug", <line-ref>]` on
    statements; `["/debug", <path>, <line-ref>]` on the module node)."""
    return isinstance(node, list) and 2 <= len(node) <= 3 and node[0] == "/debug"


def _strip_debug(node: list[Any]) -> list[Any]:
    """A statement node without its trailing `/debug` node. Debug nodes are
    optional and are never executed — they only record the source lines a
    statement came from."""
    return node[:-1] if _is_debug(node[-1]) else node


def _debug_ref(node: list[Any]) -> str | None:
    """The source-line reference of a node's trailing `/debug` node as a trace
    prefix (`"line 8"` -> `"8"`, `"lines 4-6"` -> `"4-6"`), or `None` when the
    node carries no debug node with a line reference. The line reference is
    the debug node's last element — a statement's debug node is
    `["/debug", <line-ref>]`, the module node's is
    `["/debug", <path>, <line-ref>]`."""
    tail = node[-1]

    if not _is_debug(tail):
        return None

    ref = tail[-1]

    if isinstance(ref, str) and ref.startswith(("line ", "lines ")):
        return ref.removeprefix("line ").removeprefix("lines ")

    return None


def _inline(node: Any) -> str:
    """Render `node` as a single line (JSON-ish), whatever its length."""
    if not isinstance(node, list):
        return json.dumps(node, ensure_ascii=False, default=str)
    return "[" + ", ".join(_inline(item) for item in node) + "]"


def _render_args(node: list[Any]) -> list[str]:
    """The rendered positional argument expressions of a call node
    `[FUNC, [args...], [kwargs...]?]`."""
    args = node[1] if len(node) > 1 and isinstance(node[1], list) else []

    return [_render(item) for item in args]


def _render(node: Any) -> str:
    """Render `node` as readable text for the models: free-form text verbatim,
    deterministic expressions in infix form (`["<", ["n", 10]]` -> `n < 10`)."""
    if not isinstance(node, list):
        return json.dumps(node, ensure_ascii=False, default=str)

    if not node or not isinstance(node[0], str):
        return _inline(node)

    head = node[0]

    if head in ("/do", "/decide"):
        return str(node[1]) if len(node) >= 2 else head

    if head == "/val":
        return json.dumps(node[1], ensure_ascii=False) if len(node) == 2 else _inline(node)

    if head == "array":
        return "[" + ", ".join(_render(item) for item in node[1:]) + "]"

    args = _render_args(node)

    if head in ("not", "!"):
        return f"(not {args[0] if args else '?'})"

    if head in _OPS:
        if head == "-" and len(args) == 1:
            return f"(-{args[0]})"

        left = args[0] if args else "?"
        right = args[1] if len(args) > 1 else "?"
        return f"({left} {head} {right})"

    if head == "range":
        return "range(" + ", ".join(args) + ")"

    if head.startswith("/"):
        return _inline(node)

    # A call: [FUNC, [args...], [kwargs...]?] — the keyword pairs render as
    # `name=value` alongside the positional arguments.
    parts = list(args)

    if len(node) == 3 and isinstance(node[2], list):
        for pair in node[2]:
            if isinstance(pair, list) and len(pair) == 2:
                parts.append(f"{_render(pair[0])}={_render(pair[1])}")

    rendered = ", ".join(parts)

    if not isinstance(head, str):
        return f"({_inline(head)})({rendered})"

    return f"{head}({rendered})"


def _contains_do(node: Any) -> bool:
    """True when `node` carries a `/do` node anywhere (free-form)."""
    if not isinstance(node, list):
        return False

    if node and node[0] == "/do":
        return True

    return any(_contains_do(item) for item in node)


def _contains_decide(node: Any) -> bool:
    """True when `node` carries a `/decide` node anywhere (a free-form
    `/while`/`/if` condition)."""
    if not isinstance(node, list):
        return False

    if node and node[0] == "/decide":
        return True

    return any(_contains_decide(item) for item in node)


def _is_number(value: Any) -> bool:
    """True for the numbers arithmetic accepts (bools are ints, but excluded —
    a boolean is not a number here)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _python_function(name: str, params: tuple[str, ...], python_code: str) -> FunctionValue:
    """A function value whose body runs `python_code` through a `/python`
    node: the call's evaluated arguments bind the `/python` names (the same
    as `params`, each an untyped positional parameter) in the call's scope,
    the Python context reads them from the data stack, and the function
    returns whatever the code leaves in `__res` (None when it leaves none)."""
    return FunctionValue(name=name, args=tuple(Param(name=param) for param in params), kwargs=(), return_type=None, body=[["/return", ["/python", list(params), python_code]]])


def _builtin_functions() -> dict[str, FunctionValue]:
    """The built-in operator functions visible in the global scope: one
    `FunctionValue` per binary operator (`params` `("a", "b")`) and per unary
    operator (`params` `("a",)`), each defined as a `/python` body calling the
    matching dunder of Python's `operator` module (`"+"` ->
    `operator.__add__(a, b)`, `"not"` -> `operator.__not__(a)`), plus
    `and`/`or` with plain Python bodies (`bool(a) and bool(b)`) —
    `operator.__and__`/`__or__` are bitwise and never short-circuit. The
    operator module itself decides which operands fit — its errors surface as
    `InterpreterError`."""
    binary = {op: _python_function(op, ("a", "b"), f"__res = operator.{dunder}(a, b)") for op, dunder in _BINOPS.items()}
    unary = {name: _python_function(name, ("a",), f"__res = operator.{dunder}(a)") for name, dunder in _UNOPS.items()}
    logical = {"and": _python_function("and", ("a", "b"), "__res = bool(a) and bool(b)"), "or": _python_function("or", ("a", "b"), "__res = bool(a) or bool(b)")}

    return binary | unary | logical


def _run_python_code(python_code: str, env: dict[str, Any]) -> Any:
    """Run `python_code` in `env` — used as both the globals and the locals
    of `exec` — and return the `__res` variable the code left there (None
    when it set no `__res`). The code's own errors (for operands or names it
    cannot work with) surface as `InterpreterError`."""
    try:
        exec(compile(python_code, "<interpreter:/python>", "exec"), env, env)  # noqa: S102 — running Python code is the /python FFI's purpose
    except Exception as exc:
        raise InterpreterError(f"/python failed: {exc}") from exc

    return env.get("__res")


def _resolve_python_path(path: str) -> Any:
    """Resolve a dotted Python path — `operator.__add__` — to the object it
    names: the leading segment is imported as a module, the rest are walked as
    attributes. `/python-call` runs arbitrary Python like `/python` does, so no
    module is held back; an unimportable or missing path surfaces as
    `InterpreterError`."""
    parts = [part for part in path.split(".") if part]

    if not parts:
        raise InterpreterError(f"/python-call: empty path: {path!r}")

    try:
        obj: Any = importlib.import_module(parts[0])
    except ImportError as exc:
        raise InterpreterError(f"/python-call: cannot import '{parts[0]}': {exc}") from exc

    for attr in parts[1:]:
        try:
            obj = getattr(obj, attr)
        except AttributeError as exc:
            raise InterpreterError(f"/python-call: '{path}' has no attribute '{attr}'") from exc

    return obj


def _parse_param(entry: Any, *, keyword: bool = False) -> Param:
    """One parameter of a `/function` signature: a bare symbol (`"a"`), or a
    pair.

    A pair is `[<name>]`, `[<name>, <type>]` (a type is a string) or
    `[<name>, <type>, <default>]`; a keyword parameter's pair is `[<name>,
    <default>]` or `[<name>, <type>, <default>]` — its last element is always
    its default value, so a keyword parameter is never type-only. A pair's
    second element that is not a string is a default value, not a type."""
    if isinstance(entry, str):
        name = entry.strip()

        if not name:
            raise InterpreterError(f"invalid function parameter: {entry!r}")

        return Param(name=name)

    if not isinstance(entry, list) or not entry or not isinstance(entry[0], str) or not entry[0].strip():
        raise InterpreterError(f"invalid function parameter: {entry!r}")

    name = entry[0].strip()

    if len(entry) == 1:
        return Param(name=name)

    if len(entry) == 2:
        if keyword or not isinstance(entry[1], str):
            return Param(name=name, default=entry[1], has_default=True)

        return Param(name=name, type=entry[1])

    if len(entry) == 3:
        if not isinstance(entry[1], str):
            raise InterpreterError(f"invalid parameter type: {entry[1]!r}")

        return Param(name=name, type=entry[1], default=entry[2], has_default=True)

    raise InterpreterError(f"invalid function parameter: {entry!r}")


def _as_params(value: Any, *, keyword: bool) -> tuple[Param, ...]:
    """The parameters a `/function` signature's args or kwargs slot holds.

    Parsing always goes through the extraction model, whose output varies:
    the slot is `null` or absent when the function takes no such parameters,
    a bare symbol for a single untyped one, an array of parameters — or, for
    a single parameter written as its pair (`[<name>, <type>, <default>]` /
    `[<name>, <default>]`), the pair itself."""
    if value is None:
        return ()

    if isinstance(value, str):
        return (_parse_param(value),)

    if not isinstance(value, list):
        raise InterpreterError(f"invalid function parameters: {value!r}")

    if not value:
        return ()

    if all(isinstance(item, list) for item in value):
        return tuple(_parse_param(item, keyword=keyword) for item in value)

    if all(isinstance(item, str) for item in value):
        # An array of bare parameter names.
        return tuple(_parse_param(item) for item in value)

    # A single parameter written as its pair.
    if isinstance(value[0], str):
        return (_parse_param(value, keyword=keyword),)

    raise InterpreterError(f"invalid function parameters: {value!r}")


def _call_parts(node: list[Any]) -> tuple[list[Any], list[tuple[str, Any]]]:
    """The parts of a call node `[FUNC, [args...], [kwargs...]?]`: the
    positional argument expressions and the `(name, value-expression)` keyword
    pairs."""
    if len(node) not in (2, 3) or not isinstance(node[1], list):
        raise InterpreterError(f"malformed call: {node!r} — a call is [FUNC, [args...], [kwargs...]?]")

    kwargs: list[tuple[str, Any]] = []

    # An omitted kwargs slot is no keyword arguments — a model answer that
    # writes the slot as null (the shape drift the intent classification
    # falls into) is read the way it was meant.
    if len(node) == 3 and node[2] is not None:
        if not isinstance(node[2], list):
            raise InterpreterError(f"malformed call: {node!r} — a call is [FUNC, [args...], [kwargs...]?]")

        for pair in node[2]:
            if not isinstance(pair, list) or len(pair) != 2 or not isinstance(pair[0], str) or not pair[0].strip():
                raise InterpreterError(f"malformed keyword pair: {pair!r}")

            kwargs.append((pair[0].strip(), pair[1]))

    return node[1], kwargs


def _split_signature(node: list[Any]) -> tuple[str, tuple[Param, ...], tuple[Param, ...], str | None, list[Any]]:
    """Split a `/function` node into `(name, args, kwargs, return_type, body)`.

    The node shapes (the body is always the last element):

    - `["/function", <name>, <return_type>, <body>]` — no parameters;
    - `["/function", <name>, <args>, <return_type>, <body>]` — positional
      parameters only;
    - `["/function", <name>, <args>, <kwargs>, <return_type>, <body>]` —
      with keyword parameters (each carrying its default).

    The slots go through the extraction model, whose output varies (`_as_params`):
    a slot is `null` or absent when the function takes no such parameters, a
    bare symbol for a single untyped one, or an array of parameters — or, for
    a single parameter written as its pair, the pair itself. A keyword-only
    signature may write an empty `args` array (`[]`)."""
    if len(node) not in (4, 5, 6) or not isinstance(node[1], str) or not node[1].strip():
        raise InterpreterError(f"malformed /function: {node!r}")

    if not isinstance(node[-1], list):
        raise InterpreterError(f"malformed /function: {node!r}")

    return_type = node[-2]

    if return_type is not None and not isinstance(return_type, str):
        raise InterpreterError(f"malformed /function return type: {return_type!r}")

    middle = node[2:-2]

    if len(middle) > 2:
        raise InterpreterError(f"malformed /function: {node!r}")

    args = _as_params(middle[0] if middle else None, keyword=False)
    kwargs = _as_params(middle[1] if len(middle) == 2 else None, keyword=True)

    return node[1].strip(), args, kwargs, return_type if isinstance(return_type, str) and return_type.strip() else None, node[-1]


def _normalize_function_node(node: Node) -> Node:
    """A model-written `/function` definition node with its common shape
    drifts repaired — the interpreter takes the definition as it is written,
    so a definition missing an optional slot is read the way it was meant:

    - a body written as a JSON string (`"[\"/return\", 1]"`) is parsed;
    - a missing return type (`[\"/function\", <name>, <args>, <body>]`) takes
      a `null` return type;
    - the barest form (`[\"/function\", <name>, <body>]`) takes `null` args
      and return type.

    A node already in a canonical shape (the shapes `_split_signature`
    accepts) comes back unchanged."""
    node = list(node)

    if node and isinstance(node[-1], str):
        text = node[-1].strip()

        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                parsed = None

            if isinstance(parsed, list):
                node[-1] = parsed

    if len(node) == 4 and isinstance(node[2], list) and isinstance(node[3], list):
        node.insert(3, None)

    if len(node) == 3 and isinstance(node[2], list):
        node = [node[0], node[1], None, None, node[2]]

    return node


def _is_bare_expression(node: Any) -> bool:
    """True when `node` is a bare value expression: a non-empty list whose
    head is not a statement keyword. A call, an operator call, an array and
    the `/`-headed value nodes (`/python`, `/val`) are bare expressions; a
    `/let`, `/do`, `/if` … head is a statement."""
    return isinstance(node, list) and bool(node) and isinstance(node[0], str) and node[0] not in _STATEMENT_HEADS


def _repair_body(body: list[Any]) -> list[Any]:
    """A function body whose last statement is a bare value expression — a
    forgotten `/return` wrapper, as in a model answer's body that is just
    `["/python", ...]` — has the expression wrapped in a `/return`: the
    trailing expression of a body is its result. Statements, comments and
    bodies that already end in a statement are left as they are."""
    if body and _is_bare_expression(body[-1]):
        return [*body[:-1], ["/return", body[-1]]]

    return body


def _tool_path(name: str) -> str | None:
    """The path of the `name` executable (ruff / ty) — on PATH or in the
    virtual environment this interpreter runs in — or `None` when the tool is
    not present. A check runs with whichever of the two tools is installed,
    and is skipped entirely when neither is."""
    found = shutil.which(name)

    if found:
        return found

    candidate = os.path.join(os.path.dirname(sys.executable), name)

    return candidate if os.path.isfile(candidate) else None


def _check_source(names: Sequence[Any], code: str) -> str:
    """The module a `/python` snippet is checked as: the `operator` import the
    runtime context provides, then the same variable bindings the executed
    source carries on top (`name = vars()['name']` — defined, and `Any` through
    `vars()`, so the checkers do not second-guess the values the data stack
    provides), then the snippet's code. A name the code uses that is not among
    them stays undefined — its NameError is visible here as it would be at a
    call."""
    lines = ["import operator", ""]
    lines.extend(f"{name} = vars()[{name!r}]" for name in names)
    lines.extend(["", code])

    return "\n".join(lines) + "\n"


def _summarize_output(output: str, path: str) -> str:
    """The first lines of a checking tool's output joined into one truncated
    line — what the warning carries; the snippet's temp path is replaced with
    its file name."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    text = " | ".join(lines[:2]).replace(path, os.path.basename(path))

    return text[:200] + ("..." if len(text) > 200 else "")


def _check_python_node(names: Sequence[Any], code: str) -> list[str]:
    """Run ruff and ty over one `/python` snippet's code — whichever of the
    two is present — checked as the complete module `_check_source` builds, and
    return what they report, each problem prefixed with its tool; empty when
    the code passes both or neither tool is installed."""
    ruff = _tool_path("ruff")
    ty = _tool_path("ty")

    if ruff is None and ty is None:
        return []

    for name in names:
        if not isinstance(name, str) or not name.strip().isidentifier():
            return [f"/python declares a name that is not an identifier: {name!r}"]

    problems: list[str] = []
    directory = tempfile.mkdtemp(prefix="pycheck_")

    try:
        path = os.path.join(directory, "snippet.py")

        with open(path, "w", encoding="utf-8") as file:
            file.write(_check_source(names, code))

        if ruff is not None:
            result = subprocess.run([ruff, "check", "--isolated", "--select", _CHECK_SELECT, "--output-format", "concise", path], check=False, capture_output=True, text=True, timeout=_CHECK_TIMEOUT)

            if result.returncode != 0:
                problems.append("ruff: " + _summarize_output(result.stdout + result.stderr, path))

        if ty is not None:
            result = subprocess.run([ty, "check", path], check=False, capture_output=True, text=True, timeout=_CHECK_TIMEOUT)

            if result.returncode != 0:
                problems.append("ty: " + _summarize_output(result.stdout + result.stderr, path))
    except subprocess.TimeoutExpired:
        problems.append(f"the check exceeded {_CHECK_TIMEOUT:g}s")
    except OSError as exc:
        problems.append(f"the check could not run: {exc}")
    finally:
        shutil.rmtree(directory, ignore_errors=True)

    return problems


def _definition_python_problems(node: Any) -> list[str]:
    """The problems ruff and ty report over every `/python` snippet a
    definition node carries, wherever it nests — empty when the snippets all
    pass (or no checking tool is present)."""
    problems: list[str] = []

    if isinstance(node, list):
        if len(node) == 3 and node[0] == "/python" and isinstance(node[1], list) and isinstance(node[2], str):
            problems.extend(_check_python_node(node[1], node[2]))

        for item in node:
            problems.extend(_definition_python_problems(item))

    return problems


def _unclosed_brackets(text: str) -> int:
    """The number of `[` brackets a string-aware scan of `text` leaves open —
    brackets inside JSON strings (the `/python` code of a definition, whose
    `\\"` escapes are honoured) do not count."""
    depth = 0
    in_string = False
    escaped = False

    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1

    return max(depth, 0)


def _string_end(text: str, start: int) -> int:
    """The index of the closing quote of the JSON string literal starting at
    `start` (which must be a `"`), or `len(text)` when the string is
    unterminated; `\\"` escapes are honoured."""
    i = start + 1
    n = len(text)

    while i < n:
        if text[i] == "\\":
            i += 2
            continue

        if text[i] == '"':
            return i

        i += 1

    return n


def _merge_adjacent_strings(text: str) -> str:
    """`text` with Python-style adjacent JSON string literals joined by
    concatenation — `"import time\\n" "time.sleep(seconds)"` becomes
    `"import time\\ntime.sleep(seconds)"`.

    A long `/python` code string is the shape drift the implementation model
    falls into most: it writes the code as several string chunks — valid
    Python, invalid JSON — and no decoder accepts the result. Two string
    literals separated only by whitespace (no comma) are unambiguous in
    position — only invalid JSON puts them there — and the merge is the
    identity on valid JSON, so the repair is safe to apply to a definition
    candidate that failed to parse."""
    out: list[str] = []
    i = 0
    n = len(text)

    while i < n:
        if text[i] != '"':
            out.append(text[i])
            i += 1
            continue

        end = _string_end(text, i)

        if end == n:
            out.append(text[i:])
            break

        contents = text[i + 1 : end]
        k = end + 1
        merged = False

        while k < n:
            probe = k

            while probe < n and text[probe].isspace():
                probe += 1

            if probe >= n or text[probe] != '"':
                break

            stop = _string_end(text, probe)

            if stop == n:
                break

            contents += text[probe + 1 : stop]
            k = stop + 1
            merged = True

        out.append('"' + contents + '"')
        i = k if merged else end + 1

    return "".join(out)


def _repaired_definition(value: str, index: int) -> Node | None:
    """The JSON a failed definition candidate at `index` carries once its
    shape drifts are repaired, or `None` when the candidate is not a
    definition headed `["/function"`, or the repairs still leave it
    unparseable.

    A long `/python` body makes the model careless with the JSON around it —
    the code gets written as adjacent string literals (valid Python, invalid
    JSON) and the closing `]` of the definition gets dropped more than once.
    The candidate's region — up to the code fence closing it, or the end of
    the text — is scanned for adjacent strings (`_merge_adjacent_strings`)
    and for unclosed brackets (`_unclosed_brackets`), and the repairs are
    applied in turn; a retry only succeeds when the result is valid JSON, so
    text that is not a definition (or is broken another way) is left
    alone."""
    if not value[index:].startswith('["/function"'):
        return None

    fence = value.find("\n```", index)
    region = value[index:] if fence == -1 else value[index:fence]
    merged = _merge_adjacent_strings(region)
    decoder = json.JSONDecoder()

    for text in (merged, merged + "]" * _unclosed_brackets(merged)):
        try:
            node, _ = decoder.raw_decode(text)
        except json.JSONDecodeError:
            continue

        return node if isinstance(node, list) else None

    return None


def _parse_function_output(value: str) -> tuple[Node | None, bool]:
    """The s-expression `/function` definition node a `/do` implementation
    answer carries, and whether the answer carried a definition candidate no
    repair could parse — `(node, rejected)`, `node` `None` when the answer
    carries no definition.

    How the rest of the answer is shaped is not dictated — prose or code
    fences may surround the definition, or wrap it in an object — so the text
    is scanned for a JSON array whose head is `"/function"` (the first one
    that parses wins), its shape drifts are repaired
    (`_normalize_function_node`), and a definition written in a drifted shape
    — a code string split into adjacent JSON strings, a dropped closing
    bracket — is repaired (`_repaired_definition`). `rejected` is True when
    a `["/function"`-headed candidate was found that no repair made parse —
    the answer meant to carry a definition and failed to: `_exec_do` warns
    about it instead of storing the answer as text silently."""
    decoder = json.JSONDecoder()
    index = value.find("[")
    rejected = False

    while index != -1:
        try:
            node, _ = decoder.raw_decode(value, index)
        except json.JSONDecodeError:
            node = _repaired_definition(value, index)
            rejected = rejected or (node is None and value[index:].startswith('["/function"'))

        if isinstance(node, list) and node and node[0] == "/function":
            return _normalize_function_node(node), rejected

        index = value.find("[", index + 1)

    return None, rejected


def _parse_do_intent(reply: dict[str, Any]) -> DoIntent:
    """The `DoIntent` a classification reply carries, validated: an unknown
    `intent` raises `ModelError`; a `call` that is not a call node (a
    non-empty list headed by a string) and `statements` that are not
    statement nodes (non-empty lists headed by a `/` keyword) are dropped —
    a malformed decomposition falls through to the intent itself rather than
    failing the statement."""
    intent = reply.get("intent")

    if intent not in ("text", "call", "implement"):
        raise ModelError(f"main LLM intent classification returned an unknown intent: {intent!r}")

    def opt_str(key: str) -> str | None:
        value = reply.get(key)

        return value.strip() if isinstance(value, str) and value.strip() else None

    call = reply.get("call")
    statements: list[Node] = []

    if isinstance(reply.get("statements"), list):
        statements = [item for item in reply["statements"] if isinstance(item, list) and bool(item) and isinstance(item[0], str) and item[0].startswith("/")]

    return DoIntent(intent=intent, name=opt_str("name"), language=opt_str("language"), target=opt_str("target"), answer=opt_str("answer"), call=call if isinstance(call, list) and bool(call) and isinstance(call[0], str) else None, statements=statements)


def _strip_code_fences(code: str) -> str:
    """`code` with a surrounding code fence removed — an implementation
    answer for a named language that wraps the code in a fence carries the
    fences, not the code."""
    text = code.strip()

    if text.startswith("```"):
        first = text.find("\n")

        if first != -1:
            text = text[first + 1 :]

        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]

    return text.strip()


def _param_node(param: Param, *, keyword: bool = False) -> Any:
    """A parameter as the models see it: a bare name when it carries neither a
    type nor a default; `[<name>, <type>]` when typed; and `[<name>, <type>,
    <default>]` or `[<name>, <default>]` when it has a default (a keyword
    parameter always carries one)."""
    if param.type is not None:
        return [param.name, param.type, param.default] if keyword or param.has_default else [param.name, param.type]

    return [param.name, param.default] if keyword or param.has_default else param.name


def _definition_node(func: FunctionValue, body: Any) -> Node:
    """A FunctionValue as its `["/function", ...]` definition node: the
    positional parameters, the keyword parameters (omitted when there are
    none; a keyword-only signature then carries an empty positional array),
    the return type and `body`."""
    args = [_param_node(param) for param in func.args]
    kwargs = [_param_node(param, keyword=True) for param in func.kwargs]
    node: Node = ["/function", func.name]

    if kwargs:
        node.append(args)
        node.append(kwargs)
    elif args:
        node.append(args)

    node.append(func.return_type)
    node.append(body)
    return node


def _to_model_node(value: Any) -> Any:
    """Expose a data stack value as the model sees it: a primitive (number,
    string, boolean, null, array or object) is passed through as itself, a
    function as its `["/function", ...]` definition node (the format
    `models._NODE_FORMAT_NOTE` explains)."""
    if isinstance(value, FunctionValue):
        return _definition_node(value, value.body)

    return value


def _function_node(func: FunctionValue) -> Node:
    """A FunctionValue as its `["/function", ...]` definition node with the
    body elided — what a callee prints as when a call enters it, so the body's
    statements nest beneath the function being called."""
    return _definition_node(func, "...")


class MainClient:
    """The main LLM (system two) as a standalone completion client.

    Configured from the environment like the harness's main LLM
    (`OPENAI_BASE_URL` / `OPENAI_API_KEY` / `OPENAI_MODEL` / `OPENAI_SETTINGS`);
    its settings are sent as extra request-body fields and its session id as
    the `x-session-affinity` header. `complete` runs one streamed completion
    with no tools — the shape this endpoint answers for free-form text (a
    non-streamed request comes back empty) — and returns the response content;
    used for the module's `/do` statements. `decide` runs one non-streamed
    completion with a JSON Schema Output schema (a single `decision` boolean) —
    the `/decide` fallback for a decision model input that is too large.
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
            base_url=base_url or os.getenv("OPENAI_BASE_URL", ""),
            api_key=api_key or os.getenv("OPENAI_API_KEY", ""),
        )
        self.model = model or os.getenv("OPENAI_MODEL", DEFAULT_MODEL)
        self.session_id = session_id or str(uuid4())
        self.settings = settings if settings is not None else parse_settings(os.getenv("OPENAI_SETTINGS"))

    async def _create_with_retry(self, call: Callable[[], Coroutine[Any, Any, _T]]) -> _T:
        """Run one model call with the retry policy: rate-limited (429),
        transient (connection / 5xx) failures — raised while creating the
        request or while consuming its stream — are retried up to
        `_MAIN_MAX_ATTEMPTS` times with exponential backoff, the same policy
        as `parser.ParserClient`; any other API error raises `ModelError`."""
        delay = 1.0

        for attempt in range(_MAIN_MAX_ATTEMPTS):
            try:
                return await call()
            except (openai.RateLimitError, openai.InternalServerError, openai.APIConnectionError) as exc:
                if attempt == _MAIN_MAX_ATTEMPTS - 1:
                    raise ModelError(f"main LLM call failed after {_MAIN_MAX_ATTEMPTS} attempts: {exc}") from exc

                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)
            except openai.APIError as exc:
                raise ModelError(str(exc)) from exc

        raise ModelError(f"main LLM call failed after {_MAIN_MAX_ATTEMPTS} attempts")

    async def complete(self, prompt: str) -> str:
        """Run one streamed completion on the main LLM and return its content.

        The request carries no tools (an empty list), so the reply must come
        back as content. Used for the module's `/do` statements.
        """

        async def call() -> str:
            stream = await self.client.chat.completions.create(
                model=self.model,
                messages=[{"role": "user", "content": prompt}],
                tools=[],
                stream=True,
                extra_body=self.settings,
                extra_headers={"x-session-affinity": self.session_id},
            )
            parts: list[str] = []

            async for chunk in stream:
                if chunk.choices and chunk.choices[0].delta.content:
                    parts.append(chunk.choices[0].delta.content)

            return "".join(parts)

        return await self._create_with_retry(call)

    async def decide(self, prompt: str) -> bool:
        """Run one non-streamed structured completion on the main LLM and
        return its boolean decision.

        The reply is constrained by the JSON Schema Output schema
        (`_DECIDE_RESPONSE_FORMAT` — a single `decision` boolean), so a
        decision never has to be parsed out of free text; a reply that is
        invalid JSON or lacks the `decision` boolean raises `ModelError`.
        Used as the `/decide` fallback when the decision model's input is too
        large.
        """

        async def call() -> bool:
            response = await self.client.chat.completions.create(
                model=self.model,
                messages=[{"role": "user", "content": prompt}],
                tools=[],
                response_format=_DECIDE_RESPONSE_FORMAT,
                extra_body=self.settings,
                extra_headers={"x-session-affinity": self.session_id},
            )
            choices = getattr(response, "choices", None)

            if not choices:
                raise ModelError(f"main LLM returned no completion: {str(response)[:200]!r}")

            content = (choices[0].message.content or "").strip()

            try:
                reply = json.loads(content)
            except json.JSONDecodeError as exc:
                raise ModelError(f"main LLM decision returned invalid JSON: {exc}") from exc

            if not isinstance(reply, dict) or not isinstance(reply.get("decision"), bool):
                raise ModelError(f"main LLM decision returned no 'decision' boolean: {content!r}")

            return reply["decision"]

        return await self._create_with_retry(call)

    async def classify(self, prompt: str) -> dict[str, Any]:
        """Run one non-streamed structured completion on the main LLM and
        return the `/do` intent classification reply.

        The reply is constrained by the JSON Schema Output schema
        (`_DO_INTENT_RESPONSE_FORMAT`) — the intent (`text` / `call` /
        `implement`) with the answer, the call node, the function name, the
        language, the target and the statement decomposition that carry it
        out — so the classification never has to be parsed out of free text;
        a reply that is invalid JSON or lacks the `intent` raises
        `ModelError`. Used before carrying out a `/do` text (the
        interpreter's model-first intent pass).
        """

        async def call() -> dict[str, Any]:
            response = await self.client.chat.completions.create(
                model=self.model,
                messages=[{"role": "user", "content": prompt}],
                tools=[],
                response_format=_DO_INTENT_RESPONSE_FORMAT,
                extra_body=self.settings,
                extra_headers={"x-session-affinity": self.session_id},
            )
            choices = getattr(response, "choices", None)

            if not choices:
                raise ModelError(f"main LLM returned no completion: {str(response)[:200]!r}")

            content = (choices[0].message.content or "").strip()

            try:
                reply = json.loads(content)
            except json.JSONDecodeError as exc:
                raise ModelError(f"main LLM intent classification returned invalid JSON: {exc}") from exc

            if not isinstance(reply, dict) or not isinstance(reply.get("intent"), str):
                raise ModelError(f"main LLM intent classification returned no 'intent': {content!r}")

            return reply

        return await self._create_with_retry(call)


class Interpreter:
    """Executes a parsed module: s-expression dispatch, data stack, call stack.

    The interpreter walks the statement nodes recursively (the nesting *is* the
    control flow — a `while` body re-runs by recursion and `break`/`continue`/
    `return` unwind through signals), the function call stack (recursion limited
    to `_MAX_CALL_DEPTH` nested calls) and the data stack (a list of scopes,
    each a dict of variable name -> value). Deterministic expressions are
    interpreted in pure Python; models are consulted only for free-form work
    and every call passes the module's current state, each node type bound to
    exactly one model: `/do` nodes to the main model, `/decide` conditions to
    the decision model (system one), and expressions naming something unknown
    to the extraction LLM (system two). Each model's cumulative call time is
    accumulated (`extraction_seconds` / `decision_seconds` / `main_seconds`), so
    a run's time splits into interpretation time (deterministic) and the three
    model times. The whole run is bounded by a wall-clock limit (`time_limit`
    seconds), checked between statements and enforced around the run with
    `asyncio.timeout`.
    """

    def __init__(self, *, extraction: ExtractionClient, decision: DecisionClient, main: MainClient, time_limit: float = _DEFAULT_TIME_LIMIT) -> None:
        """Create the interpreter; `extraction`/`decision`/`main` are the model
        clients the free-form calls go through — each node type bound to
        exactly one model (main: `/do` nodes, decision: `/decide` nodes,
        extraction: expressions naming something unknown), `time_limit` the
        wall-clock limit for a run in seconds. Each model's cumulative call
        time is accumulated in `extraction_seconds` / `decision_seconds` /
        `main_seconds` for the run's timing breakdown."""
        self.extraction = extraction
        self.decision = decision
        self.main = main
        self.extraction_seconds = 0.0
        self.decision_seconds = 0.0
        self.main_seconds = 0.0
        self.time_limit = time_limit
        self.data_stack: list[dict[str, Any]] = [{}]
        # The binary operators are bound as functions in the global scope:
        # each name resolves like any other function through `_lookup`, and
        # its call delegates to the matching `operator` module function —
        # `operator` itself decides which operands fit.
        self.data_stack[0].update(_builtin_functions())
        # Call frames: the function name and the data-stack depth recorded at
        # call time — returning truncates back to it, so the scopes, closures
        # and definitions the body opened are unwound.
        self.call_stack: list[dict[str, Any]] = []
        self._do_index = 0
        self._do_depth = 0
        self._result_index = 0
        self._executed = 0
        # Trace depth: the tree level the trace is currently at. It grows one
        # level for every descent — into an expression's children, into a call's
        # body, into a loop or branch body — so every visited s-expression node
        # prints one level beneath the node it belongs to.
        self._depth = 0
        self._deadline: float | None = None

    @property
    def _step_indent(self) -> str:
        """The indent an intermediate trace step of the current statement (a
        binding, a `/do` output) prints with: one level beneath the statement,
        level with the statement's value expression."""
        return _TRACE_INDENT * (self._depth + 1)

    async def _visit(self, node: Any) -> None:
        """Print a visited node's entry line — its inline form at the current
        depth, so its children nest beneath it. Only compound nodes print: bare
        symbols and literals are leaves whose single line is their result,
        printed by `_print_eval`."""
        if isinstance(node, list):
            await print_statement(_inline(node), indent=_TRACE_INDENT * self._depth)

    @property
    def state(self) -> dict[str, Any]:
        """The module's current state: the whole data stack collapsed to its
        latest values — every variable mapped to its most recent value (raw JSON
        or `FunctionValue`; inner scopes override outer ones)."""
        flat: dict[str, Any] = {}

        for scope in self.data_stack:
            for key, value in scope.items():
                flat[key] = value

        return flat

    def model_state(self) -> dict[str, Any]:
        """The current state as the models see it: every variable mapped to its
        value (primitives verbatim, `["/function", ...]` definitions for
        functions). This dict is what every model call is given."""
        flat: dict[str, Any] = {}

        for scope in self.data_stack:
            for key, value in scope.items():
                flat[key] = _to_model_node(value)

        return flat

    async def run(self, module: Node) -> dict[str, Any]:
        """Execute a parsed module node (`["/module", <name>, [stmt, ...],
        ["/debug", <path>, <line-ref>]]` — the trailing debug node optional)
        and return the final state.

        The run is bounded by the interpreter's wall-clock limit: the deadline
        is checked between statements (so even a purely deterministic infinite
        loop stops) and the whole walk runs inside `asyncio.timeout` (so a
        model call in flight is cancelled at the limit). Raises
        `InterpreterTimeout` at the limit and `InterpreterError` on any
        invalid or failed execution.
        """
        if not (isinstance(module, list) and len(module) in (3, 4) and module[0] == "/module" and isinstance(module[2], list)):
            raise InterpreterError(f"not a module node: {module!r}")

        self._deadline = time.monotonic() + self.time_limit

        try:
            # The module node prints like any other statement when the run
            # starts, prefixed with the line its `/debug` node records.
            line_ref = _debug_ref(module)
            prefix = f"{line_ref}: " if line_ref else ""
            await print_statement(prefix + self._describe(_strip_debug(module)))

            # The module's statements are its children: they nest one level
            # beneath the module node, the root of the run's trace tree.
            self._depth += 1

            try:
                async with asyncio.timeout(self.time_limit):
                    await self._exec_block(module[2])
            finally:
                self._depth -= 1
        except TimeoutError as exc:
            raise InterpreterTimeout(f"time limit of {self.time_limit:g}s reached") from exc
        except _Break:
            raise InterpreterError("break outside of a loop") from None
        except _Continue:
            raise InterpreterError("continue outside of a loop") from None
        except _Return:
            raise InterpreterError("return outside a function") from None
        finally:
            self._deadline = None

        return self.state

    async def _exec_block(self, body: list[Node]) -> None:
        """Execute a block of statements in order; flow signals propagate."""
        for node in body:
            self._executed += 1

            if self._executed > _MAX_STATEMENT_EXECUTIONS:
                raise InterpreterError(f"module exceeded {_MAX_STATEMENT_EXECUTIONS} statement executions (possible infinite loop)")

            if self._deadline is not None and time.monotonic() >= self._deadline:
                raise InterpreterTimeout(f"time limit of {self.time_limit:g}s reached")

            if not isinstance(node, list) or not node:
                raise InterpreterError(f"malformed statement: {node!r}")

            # The parser ends every statement with an optional `/debug` node;
            # its line reference prefixes the statement's trace line and the
            # debug node itself is never executed.
            line_ref = _debug_ref(node)
            node = _strip_debug(node)
            head = node[0]

            if not isinstance(head, str):
                raise InterpreterError(f"malformed statement: {node!r}")

            if head == "#":
                continue

            prefix = f"{line_ref}: " if line_ref else ""
            await print_statement(prefix + self._describe(node), indent=_TRACE_INDENT * self._depth)

            if head == "/let":
                await self._exec_let(node)
            elif head == "/while":
                await self._exec_while(node)
            elif head == "/if":
                await self._exec_if(node)
            elif head == "/for":
                await self._exec_for(node)
            elif head == "/function":
                self._exec_function(node)
            elif head == "/return":
                if len(node) != 2:
                    raise InterpreterError(f"malformed /return: {node!r}")

                raise _Return(await self._eval(node[1]))
            elif head == "/break":
                raise _Break()
            elif head == "/continue":
                raise _Continue()
            elif head == "/do":
                await self._exec_do(node)
            else:
                raise InterpreterError(f"cannot execute {head!r}")

    @staticmethod
    def _describe(node: Node) -> str:
        """The statement as displayed: its node inline, with the body elided
        when it carries one — the body is the last element, or the
        second-to-last when a trailing debug node follows it (as on the module
        node, which is described before the run starts)."""
        body_at = len(node) - 1

        if len(node) >= 3 and _is_debug(node[-1]) and _is_body(node[-2]):
            body_at = len(node) - 2

        if len(node) >= 2 and _is_body(node[body_at]):
            head = ", ".join(_inline(item) for item in node[:body_at])
            return f"[{head}, ...]"

        return _inline(node)

    async def _exec_let(self, node: Node) -> None:
        """Execute a `/let` node: evaluate its value and bind it under the target.

        The value is evaluated as any other expression: a structural value
        evaluates deterministically, a `/do` value (a free-form `/let`) is
        worked out by the main model — printed as its own `node -> result`
        trace line — and a value naming something unknown falls back to the
        extraction LLM. A null target (a free-form `/let` that names no
        variable) binds a fresh `__result_N` variable.
        """
        if len(node) != 3:
            raise InterpreterError(f"malformed /let: {node!r}")

        target, value_node = node[1], node[2]

        if not isinstance(target, str) or not target.strip():
            target = f"__result_{self._result_index}"
            self._result_index += 1
        else:
            target = target.strip()

        value = await self._eval(value_node)
        base = self.call_stack[-1]["depth"] if self.call_stack else 0
        self._bind(target, value, base)
        await print_binding(target, _to_model_node(value), indent=self._step_indent)

    async def _exec_while(self, node: Node) -> None:
        """Execute a `/while` node: decide the condition, run the body while it
        holds. The condition is re-decided after every body execution — the
        models alternate around the shared data stack for the whole life of the
        loop. The loop opens no scope of its own: the body runs in the enclosing
        scope, so a variable the body creates or updates is visible to the next
        condition decision and survives the loop — like Python's `while`. A
        `/break` in the body leaves the loop and a `/continue` skips to the
        next iteration."""
        if len(node) != 3 or not isinstance(node[2], list):
            raise InterpreterError(f"malformed /while: {node!r}")

        condition, body = node[1], node[2]

        while await self._decide(condition):
            # The body's statements nest one level beneath the `/while`.
            self._depth += 1

            try:
                await self._exec_block(body)
            except _Break:
                break
            except _Continue:
                continue
            finally:
                self._depth -= 1

    async def _exec_if(self, node: Node) -> None:
        """Execute an `/if` node: decide the condition once, run the body when
        it holds (in a fresh scope)."""
        if len(node) != 3 or not isinstance(node[2], list):
            raise InterpreterError(f"malformed /if: {node!r}")

        condition, body = node[1], node[2]

        if not await self._decide(condition):
            return

        self.data_stack.append({})

        # The body's statements nest one level beneath the `/if`.
        self._depth += 1

        try:
            await self._exec_block(body)
        finally:
            self._depth -= 1
            self.data_stack.pop()

    async def _decide(self, condition: Any) -> bool:
        """Decide a `while`/`if` condition: evaluate it and take its truthiness.

        A `/decide` condition is decided by the decision model (system one);
        a deterministic condition evaluates in pure Python; a `/do` condition
        goes to the main model and one naming something unknown to the
        extraction LLM. Free-form conditions are `/decide` so the decision
        model is the one judging them.
        """
        return bool(await self._eval(condition))

    async def _exec_for(self, node: Node) -> None:
        """Execute a `/for` node: evaluate the iterable and iterate the body.

        The iterable is evaluated deterministically when it is structural
        (`range(a, b)`, an array literal, a variable holding one) and by the
        extraction LLM otherwise; its items bind the loop variables in the
        enclosing scope — the loop opens no scope of its own, so the loop
        variables survive the loop, like Python's `for` — several variables
        unpacking each item; an empty iterable skips the body entirely.
        """
        if len(node) != 4 or not isinstance(node[3], list):
            raise InterpreterError(f"malformed /for: {node!r}")

        variables, iterable_node, body = node[1], node[2], node[3]

        if isinstance(variables, str):
            names = (variables.strip(),)
        elif isinstance(variables, list) and variables and all(isinstance(name, str) and name.strip() for name in variables):
            names = tuple(name.strip() for name in variables)
        else:
            raise InterpreterError(f"malformed /for variables: {variables!r}")

        items = await self._iterable(iterable_node)

        for item in items:
            self._bind_loop_names(names, item)

            # The body's statements nest one level beneath the `/for`.
            self._depth += 1

            try:
                await self._exec_block(body)
            except _Break:
                break
            except _Continue:
                continue
            finally:
                self._depth -= 1

    async def _iterable(self, node: Any) -> list[Any]:
        """The items a `/for` iterates: a deterministic iterable evaluates in
        pure Python, a `/do` iterable is worked out by the main model and one
        naming something unknown by the extraction LLM. As the `/for`'s
        expression it prints one level beneath the statement (the boundary
        increment, as in `_eval`): its entry line on visit, its result after."""
        self._depth += 1

        try:
            if _contains_do(node):
                await self._visit(node)
                value = await self._main_do(_render(node))
                await self._print_eval(node, value)
            else:
                try:
                    value = await self._eval_core(node)
                except InterpreterError, _NeedsModel:
                    value = await self._model_evaluate(_render(node))
                    await self._print_eval(node, value)
        finally:
            self._depth -= 1

        if not isinstance(value, list):
            raise InterpreterError(f"for iterable {_render(node)!r} did not evaluate to a collection")

        return value

    def _bind_loop_names(self, names: tuple[str, ...], item: Any) -> None:
        """Bind the loop variables to the current item in the innermost scope —
        the loop opens no scope of its own, so this is the enclosing scope and
        the bindings survive the loop."""
        if len(names) == 1:
            self.data_stack[-1][names[0]] = item
            return

        if not isinstance(item, list) or len(item) != len(names):
            raise InterpreterError(f"for item {item!r} does not match {len(names)} loop variables")

        for name, value in zip(names, item):
            self.data_stack[-1][name] = value

    def _exec_function(self, node: Node) -> FunctionValue:
        """Bind a function definition into the data stack (the body does not
        execute here) and return the bound `FunctionValue`.

        The definition node is structural — the parser already resolved the
        name, the positional parameters, the keyword parameters (with their
        defaults), any type annotations and the `->` return type — so no model
        call is needed. The function value binds like any other value: a
        top-level definition binds globally, one inside a function body binds
        in the defining call's scopes (visible only while that call is active)
        and captures them as a closure. A body that ends in a bare value
        expression — a forgotten `/return` wrapper — has it wrapped
        (`_repair_body`).
        """
        name, args, kwargs, return_type, body = _split_signature(node)
        # A body that ends in a bare value expression (a forgotten `/return`,
        # as in a model answer's body that is just `["/python", ...]`) has the
        # expression wrapped: the trailing expression is the result.
        body = _repair_body(body)
        base = self.call_stack[-1]["depth"] if self.call_stack else 0
        captured = tuple(dict(scope) for scope in self.data_stack[base:]) if self.call_stack else ()
        func = FunctionValue(name=name, args=args, kwargs=kwargs, return_type=return_type, body=body, captured=captured)
        self._bind(name, func, base)

        return func

    async def _resolve_default(self, param: Param) -> Any:
        """A parameter's default value at call time: the extraction model may
        write a default as an s-expression node (a string default as a
        `["/val", ...]` node), so a node default is evaluated against the
        current state; a primitive default is used as is."""
        default = param.default

        if isinstance(default, list) and default and isinstance(default[0], str):
            return await self._eval(default)

        return default

    async def _call(self, func: FunctionValue, args: list[Any], kwargs: list[tuple[str, Any]]) -> Any:
        """Invoke a function value with evaluated arguments and return its
        result (None when the body has no `/return`).

        The call pushes a call frame (recursion is limited to `_MAX_CALL_DEPTH`
        nested calls); the positional arguments bind the parameters in order in
        a fresh scope — the positional parameters first, then the keyword
        parameters — like Python's positional arguments filling a signature
        with defaults; a keyword argument (a `[name, value]` pair from the
        call's kwargs) then binds its parameter by name, overriding its
        default. A call may pass fewer arguments than the signature has — the
        rest taking their defaults — but every parameter must end up bound:
        an unknown keyword, a keyword clashing with a positional argument, or
        an unbound parameter without a default is an error. A closure
        re-pushes its captured scopes below them. The scopes, closures and
        definitions the body opened are unwound when the call returns. The
        callee prints as a visited node — the function being called — and the
        body's statements nest one level beneath it, so the trace shows which
        function a `/return` belongs to.
        """
        params = func.args + func.kwargs

        if len(args) > len(params):
            raise InterpreterError(f"function '{func.name}' takes at most {len(params)} argument(s), got {len(args)}")

        names = [param.name for param in params]
        positional = set(names[: len(args)])

        for name, _ in kwargs:
            if name not in names:
                raise InterpreterError(f"function '{func.name}' has no parameter '{name}'")

            if name in positional:
                raise InterpreterError(f"function '{func.name}' got multiple values for parameter '{name}'")

        if len(self.call_stack) >= _MAX_CALL_DEPTH:
            raise InterpreterError(f"recursion limit exceeded: more than {_MAX_CALL_DEPTH} nested calls")

        depth = len(self.data_stack)

        for scope in func.captured:
            self.data_stack.append(dict(scope))

        self.call_stack.append({"name": func.name, "depth": depth})

        try:
            values: dict[str, Any] = {}

            for param, value in zip(params, args):
                values[param.name] = value

            for name, value in kwargs:
                values[name] = value

            for param in params:
                if param.name in values:
                    continue

                if param.has_default:
                    values[param.name] = await self._resolve_default(param)
                else:
                    raise InterpreterError(f"function '{func.name}' is missing an argument for parameter '{param.name}'")

            self.data_stack.append(values)

            # The callee (the function being called) prints as a visited node — its
            # definition with the body elided — so the body's statements nest beneath
            # it and the trace shows which function a `/return` belongs to.
            await print_statement(_inline(_function_node(func)), indent=_TRACE_INDENT * self._depth)

            self._depth += 1

            try:
                await self._exec_block(func.body)
            except _Return as ret:
                result: Any = ret.value
            else:
                result = None
            finally:
                self._depth -= 1
        finally:
            del self.data_stack[depth:]
            self.call_stack.pop()

        return result

    def _bind(self, key: str, value: Any, base: int) -> None:
        """Bind `value` under `key`, updating the innermost scope that already
        holds `key` within the scopes from `base` on (the current call frame
        when inside a function, so function bodies stay local; every scope at
        the top level, so loop bodies rebind the variables they increment); a
        new variable is created in the innermost scope."""
        for scope in reversed(self.data_stack[base:]):
            if key in scope:
                scope[key] = value
                return

        self.data_stack[-1][key] = value

    def _lookup(self, name: str) -> Any:
        """The value `name` refers to in the data stack (innermost scope first),
        or the `_NO_VALUE` sentinel when no scope holds it (a variable may
        legitimately be bound to null)."""
        for scope in reversed(self.data_stack):
            if name in scope:
                return scope[name]

        return _NO_VALUE

    async def _eval(self, node: Any) -> Any:
        """Evaluate an expression node to its value.

        The s-expression is printed before it is evaluated — so the trace shows
        what is being evaluated even while a slow model call runs — and then
        printed again with its result once the evaluation finishes. (A `/let`
        binding printing after the evaluation is fine: it needs the value.)
        Each node type is bound to exactly one model: a node carrying `/decide`
        anywhere is decided by the decision model (system one — a true/false
        result) and a node carrying `/do` anywhere (free-form) is worked out by
        the main model (a free-form text result) — except a `/do` node that is
        a call to a function the data stack already holds, which is carried out
        as the call. A structural node is evaluated deterministically, and one
        that names something unknown falls back to the extraction LLM.
        """
        # A statement's expression prints one level beneath the statement — the
        # boundary increment (nested expressions descend further in
        # `_eval_core_node`, a call's body one more in `_call`).
        self._depth += 1

        try:
            if _contains_decide(node):
                await self._visit(node)
                value = await self._model_decide(_render(node))
                await self._print_eval(node, value)

                return value

            # A /do value that is a call to a function the data stack already
            # holds is carried out as the call, not worked out by the main
            # model — as a /do statement is (`_exec_do`).
            if isinstance(node, list) and len(node) == 2 and node[0] == "/do" and isinstance(node[1], str):
                call = self._call_from_text(node[1].strip())

                if call is not None:
                    return await self._eval_core(call)

                # A text that mentions a function the data stack holds may
                # ask for a call in free form ("sleep 10 seconds") — the
                # intent classification carries it out as the call node it
                # spells when it is one. A classified call that cannot be
                # evaluated falls through to the main model rather than
                # stopping the run.
                if self._mentions_function(node[1]):
                    intent = await self._classify_do(node[1].strip())

                    if intent.intent == "call" and intent.call is not None:
                        try:
                            return await self._eval(intent.call)
                        except InterpreterError as exc:
                            console.print(f"[yellow]warning:[/] the classified call could not be evaluated ({escape(str(exc))}); falling back to the main model for the /do value")

            if _contains_do(node):
                await self._visit(node)
                value = await self._main_do(_render(node))
                await self._print_eval(node, value)

                return value

            try:
                return await self._eval_core(node)
            except _NeedsModel:
                value = await self._model_evaluate(_render(node))
                await self._print_eval(node, value)

                return value
        finally:
            self._depth -= 1

    async def _model_decide(self, text: str) -> bool:
        """Ask the decision model (system one) to decide free-form text against
        the module's current state — the instructions carry the complete state
        (every variable and its value) so the decision can be made precisely;
        the call's time accumulates in `decision_seconds`. Only `/decide`
        nodes reach the decision model. When the decision model rejects the
        input as too large (`DecisionInputTooLarge`), a warning is printed and
        the decision falls back to the main model (`_main_decide`)."""
        started = time.perf_counter()
        state = self.model_state()
        instructions = _DECIDE_INSTRUCTIONS + "\n\nCurrent data stack (variable name -> value):\n" + json.dumps(state, indent=2, default=str)

        try:
            return await self.decision.decide(text, instructions, state)
        except DecisionInputTooLarge as exc:
            console.print(f"[yellow]warning:[/] decision model input is too large ({escape(str(exc))}); falling back to the main model for this /decide")

            return await self._main_decide(text, state)
        finally:
            self.decision_seconds += time.perf_counter() - started

    async def _main_decide(self, text: str, state: dict[str, Any]) -> bool:
        """Decide free-form text with the main model as a fallback for a
        decision model input that is too large; the call's time accumulates in
        `main_seconds`. The main model answers through a structured completion
        (`MainClient.decide` — a single `decision` boolean), so the verdict is
        always structured."""
        prompt = _DECIDE_FALLBACK_INSTRUCTION + "\n\n" + _NODE_FORMAT_NOTE + "\n\nExpression: " + text + "\n\nCurrent data stack (variable name -> value):\n" + json.dumps(state, indent=2, default=str)

        return await self.main.decide(prompt)

    async def _model_evaluate(self, text: str) -> Any:
        """Ask the extraction LLM (system two) to work out an expression that
        names something unknown against the module's current state and return
        its value; the call's time accumulates in `extraction_seconds`.
        Unknown names are the only thing the extraction LLM is called for."""
        started = time.perf_counter()

        try:
            return await self.extraction.evaluate(text, _EVALUATE_INSTRUCTION, self.model_state())
        finally:
            self.extraction_seconds += time.perf_counter() - started

    async def _print_eval(self, node: Any, value: Any) -> None:
        """Print one evaluated s-expression: the evaluation trace line for one
        node, printed as soon as its evaluation finishes — nested nodes print
        first, so the trace reads innermost-out. A bare symbol is a state line —
        `name = value`, like the binding that holds it; a literal leaf is the
        value itself; a compound node prints just `-> result` (its entry line
        printed on visit). A string result displayed truncated
        (`ui.is_truncated_string` — long or multi-line) is rendered by
        `ui.render_string`."""
        rendered = render_string(value) if isinstance(value, str) else _inline(value)
        indent = _TRACE_INDENT * self._depth

        if isinstance(node, str):
            await print_statement(f"{node} = {rendered}", indent=indent)

            return

        if not isinstance(node, list):
            await print_statement(rendered, indent=indent)

            return

        await print_statement(f"-> {rendered}", indent=indent)

    async def _eval_core(self, node: Any) -> Any:
        """Evaluate a structural expression node in pure Python and trace it:
        `_eval_core_node` prints the node's entry line on visit (and every
        nested node's, which print first), then this prints the result line
        once the evaluation finishes."""
        value = await self._eval_core_node(node)
        await self._print_eval(node, value)

        return value

    async def _eval_core_node(self, node: Any) -> Any:
        """Evaluate a structural expression node in pure Python.

        Literals, arrays, `/python` code, `range`, calls (including chained
        calls and the built-in operator functions) and bare-symbol references
        are evaluated here; a `/do` node or a name that is neither a variable
        nor a function raises `_NeedsModel`
        (the caller routes it to a model). Function bodies run through the
        statement walker, so this is async even though the evaluation itself is
        deterministic. A compound node prints its entry line on visit
        (`_visit`) and evaluates its children one depth beneath.
        """
        if not isinstance(node, list):
            if isinstance(node, str):
                # A bare symbol: a variable or function reference.
                value = self._lookup(node)

                if value is not _NO_VALUE:
                    return value

                raise _NeedsModel(node)

            return node

        if not node:
            raise InterpreterError("malformed expression: empty list")

        # A compound node: print its entry line, then evaluate one depth beneath
        # so its children (arguments, the callee, a chained head) nest under it.
        await self._visit(node)

        self._depth += 1

        try:
            return await self._eval_list(node)
        finally:
            self._depth -= 1

    async def _eval_list(self, node: Node) -> Any:
        """Evaluate a non-empty list expression — the head dispatches to a
        special form, a built-in, a variable or a function call. Runs one trace
        depth beneath the node's entry line (printed by `_eval_core_node`)."""
        head = node[0]

        if isinstance(head, list):
            # A chained call: the head is itself a call whose result is a function.
            func = await self._eval_core(head)

            if not isinstance(func, FunctionValue):
                raise InterpreterError(f"{_inline(head)} does not evaluate to a function")

            args_exprs, kwargs_pairs = _call_parts(node)
            args = [await self._eval_core(arg) for arg in args_exprs]
            kwargs = [(name, await self._eval_core(expr)) for name, expr in kwargs_pairs]

            return await self._call(func, args, kwargs)

        if not isinstance(head, str):
            raise InterpreterError(f"malformed expression: {node!r}")

        if head == "/do":
            if len(node) != 2:
                raise InterpreterError(f"malformed /do: {node!r}")

            raise _NeedsModel(head)

        if head == "/val":
            if len(node) != 2:
                raise InterpreterError(f"malformed /val: {node!r}")

            return node[1]

        if head == "/python":
            if len(node) != 3 or not isinstance(node[1], list) or not isinstance(node[2], str):
                raise InterpreterError(f"malformed /python: {node!r}")

            # The declared names are passed from the data stack into the
            # Python context (along with the `operator` module), and each is
            # bound at the top of the executed source (`name = vars()['name']`
            # — `vars()` being this exec's own context): the source names the
            # variables it reads, so ruff and ty see them defined — while a
            # name the code uses that was never passed stays undefined and its
            # NameError is still visible, at the check and at the call. The
            # code's result is whatever it leaves in `__res` — None when it
            # leaves none.
            env: dict[str, Any] = {"operator": operator}
            lines: list[str] = []

            for name in node[1]:
                if not isinstance(name, str) or not name.strip():
                    raise InterpreterError(f"invalid /python name: {name!r}")

                stripped = name.strip()
                value = self._lookup(stripped)

                if value is _NO_VALUE:
                    raise InterpreterError(f"/python: '{name}' is not in the data stack")

                env[stripped] = value

                if stripped.isidentifier():
                    lines.append(f"{stripped} = vars()[{stripped!r}]")

            return _run_python_code("\n".join([*lines, node[2]]), env)

        if head == "/python-call":
            if len(node) not in (3, 4) or not isinstance(node[1], str) or not node[1].strip() or not isinstance(node[2], list):
                raise InterpreterError(f"malformed /python-call: {node!r}")

            keyword_node = node[3] if len(node) == 4 else []

            if not isinstance(keyword_node, list):
                raise InterpreterError(f"malformed /python-call: {node!r}")

            # Resolve the dotted path first — a bad path fails before any
            # argument is evaluated.
            func = _resolve_python_path(node[1].strip())

            # The positional arguments are evaluated and always passed as
            # `*args`; each `[name, expr]` pair in the optional keyword list is
            # evaluated and passed as `**kwargs` (there is no dict/object
            # syntax in s-expressions, so a dict is a list of `[name, expr]`
            # pairs — `[["b", "b"]]` is `{"b": b}`).
            args = [await self._eval_core(arg) for arg in node[2]]
            kwargs: dict[str, Any] = {}

            for pair in keyword_node:
                if not isinstance(pair, list) or len(pair) != 2 or not isinstance(pair[0], str) or not pair[0].strip():
                    raise InterpreterError(f"malformed /python-call keyword pair: {pair!r}")

                kwargs[pair[0].strip()] = await self._eval_core(pair[1])

            # The arity is never assumed: `func(*args, **kwargs)` lets the
            # target decide which arguments fit, its errors surfacing as
            # `InterpreterError`.
            try:
                return func(*args, **kwargs)
            except Exception as exc:
                raise InterpreterError(f"/python-call failed: {exc}") from exc

        if head == "array":
            return [await self._eval_core(item) for item in node[1:]]

        # A statement keyword like `/do` — except `/`, the division operator,
        # which is bound as a function like any other operator.
        if head.startswith("/") and head not in _OPS:
            raise InterpreterError(f"cannot evaluate {head!r}")

        # A single-element list is a bare reference — a variable or function
        # value (the value of a function binding is returned as-is — functions
        # are first-class).
        if len(node) == 1:
            value = self._lookup(head)

            if value is not _NO_VALUE:
                return value

            raise _NeedsModel(head)

        # A call: [FUNC, [args...], [kwargs...]?] — its parts are parsed once,
        # so every call form below sees the same structure.
        #
        # Operator calls accept shorthands besides the call form
        # ["<=", ["n", 1]] — the infix ["<=", "n", 1] and the mixed
        # ["<", ["n"], 2] model answers write: an operator head's trailing
        # elements are always taken as the operands (a single trailing array
        # — the call form's argument list — is unwrapped, and one-element
        # arrays are unwrapped to their operand), so no spelling of an
        # operator call ever fails as a malformed call.
        if head in _OPS or head in _UNOPS:
            operands = list(node[1:])

            if len(operands) == 1 and isinstance(operands[0], list):
                operands = operands[0]

            node = [head, [item[0] if isinstance(item, list) and len(item) == 1 else item for item in operands]]

        args_exprs, kwargs_pairs = _call_parts(node)

        if head == "range":
            if kwargs_pairs:
                raise InterpreterError("range takes no keyword arguments")

            bounds = [await self._eval_core(item) for item in args_exprs]

            if not bounds or len(bounds) > 2 or not all(_is_number(value) and float(value).is_integer() for value in bounds):
                raise InterpreterError(f"range needs one or two integer bounds, got {bounds!r}")

            start = int(bounds[0])
            stop = int(bounds[1]) if len(bounds) == 2 else None

            return list(range(start)) if stop is None else list(range(start, stop))

        if head in ("and", "or"):
            if kwargs_pairs:
                raise InterpreterError(f"{head!r} takes no keyword arguments")

            if len(args_exprs) != 2:
                raise InterpreterError(f"malformed {head!r}: {node!r}")

            # Short-circuit: the right operand is evaluated only when the
            # left one does not already decide the result — it may be a `/do`
            # (a model call) or raise, so it must not run when the outcome is
            # already settled. The combination itself goes through the bound
            # `and`/`or` function, so the semantics live in one place — its
            # `/python` body (`operator.__and__`/`__or__` are bitwise and
            # non-short-circuiting, so they cannot define it).
            left = await self._eval_core(args_exprs[0])

            if head == "and" and not left:
                return False

            if head == "or" and left:
                return True

            right = await self._eval_core(args_exprs[1])

            return await self._call(self._lookup(head), [left, right], [])

        if head == "-" and len(args_exprs) == 1:
            if kwargs_pairs:
                raise InterpreterError("unary '-' takes no keyword arguments")

            # Unary negation: `-` is bound as the binary subtraction, so its
            # one-argument form runs the `/python` code directly with the
            # evaluated operand bound as `a`.
            return _run_python_code("__res = operator.__neg__(a)", {"operator": operator, "a": await self._eval_core(args_exprs[0])})

        value = self._lookup(head)

        if value is _NO_VALUE:
            raise _NeedsModel(head)

        if not isinstance(value, FunctionValue):
            raise InterpreterError(f"{head!r} is not a function")

        args = [await self._eval_core(arg) for arg in args_exprs]
        kwargs = [(name, await self._eval_core(expr)) for name, expr in kwargs_pairs]

        return await self._call(value, args, kwargs)

    def _call_from_text(self, text: str) -> Node | None:
        """The call node a `/do` text — a `/do` statement's, or the `/do`
        value of a free-form `/let` — spells when it is a call to a function
        the data stack already holds, or `None` when it is not — text that is
        not a call is free-form and left to the main model.

        The first whitespace-separated token is the callee: it must name a
        `FunctionValue` bound in the data stack, and must not be a built-in
        operator name (an operator in free-form text is reasoning, not a call
        — operators in expressions are structural already). The remaining
        tokens are its arguments — one per token — and the text is a call when
        it supplies at least every required parameter (a parameter without a
        default) and at most the whole signature; the parameters the text does
        not reach take their defaults, so a function whose signature grew
        optional parameters is still called by the shorter text. A token that
        names something in the data stack stays a bare symbol, a JSON primitive
        (a number, `true`/`false`/`null`) is bare, a quoted token is unwrapped,
        and any other token is a string literal (`["/val", ...]`) —
        `https://byterefinery.com` is a value, not a variable."""
        tokens = text.split()

        if not tokens or tokens[0] in _BUILTIN_OPERATOR_NAMES:
            return None

        func = self._lookup(tokens[0])

        if not isinstance(func, FunctionValue):
            return None

        arg_tokens = tokens[1:]
        params = func.args + func.kwargs
        required = sum(1 for param in params if not param.has_default)

        if len(arg_tokens) > len(params) or len(arg_tokens) < required:
            return None

        args: list[Any] = []

        for token in arg_tokens:
            if self._lookup(token) is not _NO_VALUE:
                # A name the data stack holds: a variable or function reference.
                args.append(token)
                continue

            try:
                parsed: Any = json.loads(token)
            except json.JSONDecodeError:
                # Not JSON: a string literal — a URL, a phrase.
                args.append(["/val", token])
                continue

            if isinstance(parsed, str):
                # A quoted token: a string literal.
                args.append(["/val", parsed])
            elif parsed is None or isinstance(parsed, (bool, int, float)):
                args.append(parsed)
            else:
                # A JSON array or object is not a plain call argument.
                return None

        return [tokens[0], args]

    async def _exec_do(self, node: Node) -> None:
        """Carry out a `/do` statement: the model-first intent pass decides
        what its text wants, and the intent is carried out.

        One structured main-model call (`_classify_do`) classifies the text
        into one of three intents — free-form `"text"`, a `"call"` to a
        function the data stack holds, or an `"implement"` ask — with what
        carries it out in the same reply: the answer, the call node, or the
        function name, language and target. A complex ask may come back
        decomposed into `statements` — s-expression statements executed in
        order (each re-classified on its own, bounded by `_MAX_DO_DEPTH`) —
        which is how a compound ask is broken into its steps.

        A pure space-separated call — `webfetch https://byterefinery.com` —
        is carried out deterministically before any model call
        (`_call_from_text`). An `implement` ask is answered either with a
        `/function` definition node — ruff/ty-checked, shape-repaired and
        bound like a `/function` statement's (`_implement_sexpr`) — or, when
        the text names a programming language, with plain code for that
        language stored as a string under the target variable
        (`_implement_in_language`).

        The output is logged like a binding and stored in the data stack as
        `__do_N` (auto-increment; the leading double underscore keeps it apart
        from module variables) unless the intent bound it elsewhere — a
        definition under the function's name, code under its target, a call's
        result under its target.
        """
        if len(node) != 2 or not isinstance(node[1], str):
            raise InterpreterError(f"malformed /do: {node!r}")

        text = node[1].strip()

        if not text:
            raise InterpreterError("empty /do")

        # A /do text that is a pure space-separated call to a function the
        # data stack already holds is carried out as the call, not talked
        # about, without a model call: the call node it spells is evaluated
        # against the data stack and its result is the statement's output.
        call = self._call_from_text(text)

        if call is not None:
            value = await self._eval(call)
            await self._store_do(value)

            return

        # The model-first intent pass: what the text wants is decided by the
        # main model, not by a keyword match — the reply carries the intent
        # with the answer, call node, name, language, target or statement
        # decomposition that carries it out.
        intent = await self._classify_do(text)

        # A complex ask decomposed into statements is carried out by
        # executing them in order — each on its own (a `/do` statement among
        # them classifies again, bounded by `_MAX_DO_DEPTH`).
        if intent.statements and self._do_depth < _MAX_DO_DEPTH:
            self._do_depth += 1

            try:
                await self._exec_block(intent.statements)
            finally:
                self._do_depth -= 1

            return

        if intent.intent == "call" and intent.call is not None:
            value = await self._eval(intent.call)

            if intent.target:
                base = self.call_stack[-1]["depth"] if self.call_stack else 0
                self._bind(intent.target, value, base)
                await print_binding(intent.target, _to_model_node(value), indent=self._step_indent)
            else:
                await self._store_do(value)

            return

        if intent.intent == "implement":
            if intent.language:
                await self._implement_in_language(text, intent)

                return

            stored = await self._implement_sexpr(text)

            if stored is None:
                return

            await self._store_do(stored)

            return

        # Free-form text: the classification's answer when it carried one,
        # else the main model's free-form output.
        value = intent.answer if intent.answer else await self._main_do(text)
        await self._store_do(value)

    async def _implement_sexpr(self, text: str) -> str | None:
        """Carry out an implementation ask in the interpreter's s-expression:
        the main model answers with a `/function` definition node carrying
        the implementation (the `_IMPLEMENT_INSTRUCTION` prompt), and the
        definition is evaluated — bound like a `/function` statement's — so
        the function can be called later.

        The definition's `/python` code is checked with ruff and ty (when they
        are present) before it is bound: a definition whose Python cannot
        hold is no better than prose. A definition written in a drifted shape
        is repaired before it is picked up, and one that cannot be parsed at
        all is warned about. Returns None when the definition was bound (the
        function is in the data stack), else the answer text to store in its
        place.
        """
        value = await self._main_do(text, implement=True)
        definition, rejected = _parse_function_output(value)

        if definition is not None:
            # The /python code the answer carries is checked with ruff and ty
            # (when they are present) before the definition is bound.
            problems = await asyncio.to_thread(_definition_python_problems, definition)

            if problems:
                console.print(f"[yellow]warning:[/] the implementation answer's /python code failed the ruff/ty check ({escape('; '.join(problems))}); storing the answer as text")

                return value

            try:
                func = self._exec_function(definition)
            except InterpreterError as exc:
                console.print(f"[yellow]warning:[/] the implementation answer carries a /function definition the interpreter rejected ({escape(str(exc))}); storing the answer as text")

                return value

            await print_binding(func.name, _to_model_node(func), indent=self._step_indent)

            return None

        if rejected:
            console.print("[yellow]warning:[/] the implementation answer carries a /function definition that could not be parsed (JSON drift the repairs could not fix); storing the answer as text")

        return value

    async def _implement_in_language(self, text: str, intent: DoIntent) -> None:
        """Carry out an implementation ask in a named programming language:
        the main model answers with plain code for the language (no
        s-expression), and the code is stored as a string value under the
        target variable — the variable the text names, else the function's
        name — so later statements can use it; the code is not checked
        (ruff and ty judge the interpreter's Python, not another language's).
        """
        language = intent.language or ""
        prompt = text + f"\n\nImplement this in {language} and return only the code — no prose, no code fences, no explanation."
        started = time.perf_counter()

        try:
            code = _strip_code_fences(await self.main.complete(prompt))
        finally:
            self.main_seconds += time.perf_counter() - started

        target = intent.target or intent.name

        if target:
            base = self.call_stack[-1]["depth"] if self.call_stack else 0
            self._bind(target, code, base)
            await print_binding(target, code, indent=self._step_indent)

            return

        await self._store_do(code)

    async def _store_do(self, value: Any) -> None:
        """Store a `/do` statement's output under the next `__do_N` name and
        print it like a binding."""
        name = f"__do_{self._do_index}"
        self._do_index += 1
        await print_do(name, value, indent=self._step_indent)
        self.data_stack[-1][name] = value

    def _mentions_function(self, text: str) -> bool:
        """True when any whitespace-separated token of `text` names a
        `FunctionValue` in the data stack — the cheap gate that decides
        whether a free-form `/do` value is worth an intent classification (a
        text that names no function the stack holds is free-form)."""
        return any(isinstance(self._lookup(token), FunctionValue) for token in text.split())

    async def _classify_do(self, text: str) -> DoIntent:
        """Classify what a `/do` text wants with one structured main-model
        call — the model-first intent pass: the reply is the intent
        (`text` / `call` / `implement`) with the answer, call node, function
        name, language, target and statement decomposition that carry it
        out, constrained by a JSON Schema (`_DO_INTENT_RESPONSE_FORMAT`) so
        the classification never has to be parsed out of free text; the
        call's time accumulates in `main_seconds`. What the text wants cannot
        be decided deterministically in Python — the main model reads the
        text against the data stack and says."""
        parts = [_DO_INTENT_INSTRUCTION, "/do text: " + text]
        state = self.model_state()

        if state:
            parts.append(_NODE_FORMAT_NOTE)
            parts.append("Current data stack (variable name -> value):\n" + json.dumps(state, indent=2, default=str))

        prompt = "\n\n".join(parts)
        started = time.perf_counter()

        try:
            return _parse_do_intent(await self.main.classify(prompt))
        finally:
            self.main_seconds += time.perf_counter() - started

    async def _main_do(self, text: str, *, implement: bool = False) -> str:
        """Carry out free-form `/do` text with the main model, passing the
        module's current state; returns its text output. The call's time
        accumulates in `main_seconds`.

        An implementation ask — the `"implement"` intent of the `/do`
        classification — carries the `_IMPLEMENT_INSTRUCTION`: the answer is
        an s-expression `/function` definition node the definition is picked
        up from (`_implement_sexpr`); the named-language branch asks for
        plain code instead (`_implement_in_language`)."""
        parts = [text]

        if implement:
            parts.append(_IMPLEMENT_INSTRUCTION)

        state = self.model_state()

        if state:
            parts.append(_NODE_FORMAT_NOTE)
            parts.append("Current data stack (variable name -> value):\n" + json.dumps(state, indent=2, default=str))

        prompt = "\n\n".join(parts)
        started = time.perf_counter()

        try:
            return await self.main.complete(prompt)
        finally:
            self.main_seconds += time.perf_counter() - started


def _print_time_breakdown(interpreter: Interpreter, execution_seconds: float) -> None:
    """Print the run's time split: interpretation time — the execution time not
    spent in model calls, i.e. the deterministic s-expression interpretation —
    plus each model's cumulative call time."""
    models_seconds = interpreter.extraction_seconds + interpreter.decision_seconds + interpreter.main_seconds
    console.print(f"  [yellow]interpretation time:[/] {_format_duration(execution_seconds - models_seconds)}")
    console.print(f"  [yellow]extraction model time:[/] {_format_duration(interpreter.extraction_seconds)}")
    console.print(f"  [yellow]decision model time:[/] {_format_duration(interpreter.decision_seconds)}")
    console.print(f"  [yellow]main model time:[/] {_format_duration(interpreter.main_seconds)}")


async def _amain(argv: list[str]) -> int:
    """CLI entry: parse the given module file and run its s-expressions.

    Exit codes: `0` finished, `1` stopped (module, model or interpreter error),
    `2` time limit reached, `130` interrupted (Ctrl-C).
    """
    cli = argparse.ArgumentParser(description="Run a .m module: parse it with parser.py and execute its s-expressions (deterministic expressions in pure Python, free-form work through the decision and extraction models).")
    cli.add_argument("-f", "--file", metavar="FILE", required=True, help="module file (.m) to run")
    cli.add_argument("-sid", "--session-id", metavar="ID", default="run", help="session id sent as the x-session-affinity header on every model request (default: 'run'); a stable id keeps the server-side models hot-loaded across runs")
    cli.add_argument("-t", "--time-limit", metavar="SECONDS", type=float, default=_DEFAULT_TIME_LIMIT, help=f"max total run time — parsing and execution — in seconds (default: {_DEFAULT_TIME_LIMIT:g}); a long-running program is stopped cleanly at the limit")
    args = cli.parse_args(argv)
    session_id = args.session_id
    parser_client = ParserClient(session_id=session_id)
    interpreter = Interpreter(extraction=ExtractionClient(session_id=session_id), decision=DecisionClient(session_id=session_id), main=MainClient(session_id=session_id), time_limit=args.time_limit)

    console.print(f"[yellow]module:[/] {escape(args.file)}")
    console.print(f"[yellow]session id:[/] {session_id}")
    console.print(f"[yellow]time limit:[/] {args.time_limit:g}s")

    parse_seconds: float | None = None
    run_started: float | None = None

    try:
        async with asyncio.timeout(args.time_limit):
            parse_started = time.perf_counter()
            module = await parse_file(args.file, client=parser_client)
            parse_seconds = time.perf_counter() - parse_started
            console.print(format_sexml(module))
            console.print(f"[yellow]parse time:[/] {_format_duration(parse_seconds)}")
            run_started = time.perf_counter()
            await interpreter.run(module)
            run_seconds = time.perf_counter() - run_started
            console.print(f"[yellow]execution time:[/] {_format_duration(run_seconds)}")
            _print_time_breakdown(interpreter, run_seconds)
    except (TimeoutError, InterpreterTimeout) as exc:
        # The parse time was already printed when parsing finished; if parsing
        # itself hit the limit there is nothing to print for it.
        if run_started is not None:
            run_seconds = time.perf_counter() - run_started
            console.print(f"[yellow]execution time:[/] {_format_duration(run_seconds)} (stopped at the limit)")
            _print_time_breakdown(interpreter, run_seconds)

        console.print(f"[yellow]time limit reached:[/] {str(exc) or f'the run exceeded {args.time_limit:g}s'}")
        console.print(f"[{TOOL_CONTENT_STYLE}]final state:[/]")
        console.print(json.dumps(interpreter.model_state(), indent=2, default=str), soft_wrap=True)
        return 2
    except (ModuleError, ModelError, InterpreterError) as exc:
        console.print(f"[red]interpreter stopped:[/] {escape(str(exc))}")
        return 1

    console.print(f"[{TOOL_CONTENT_STYLE}]final state:[/]")
    console.print(json.dumps(interpreter.model_state(), indent=2, default=str), soft_wrap=True)

    return 0


def main() -> None:
    """Run the CLI (run the module given on the command line)."""
    try:
        raise SystemExit(asyncio.run(_amain(sys.argv[1:])))
    except KeyboardInterrupt:
        raise SystemExit(130) from None


if __name__ == "__main__":
    main()
