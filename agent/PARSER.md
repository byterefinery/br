# parser.py — compiling modules to s-expressions

`parser.py` compiles `.m` module text into a **structural s-expression** using
the extraction LLM. It is standalone (not wired into the harness) and parses
both raw strings and files. The grammar of the s-expression it produces is
documented in `SYNTAX.md`; this document describes how the parser works.

## Pipeline

```
text ──► extraction LLM (per statement) ──► nodes ──► tree
```

The module text is split into statements and fed to the extraction LLM one
statement at a time; each call returns that statement's s-expression node and
the nodes are assembled into the module tree. Parsing is **stateless** — there
is no data stack at parse time — so every statement is parsed from its text
alone. The whole module is `["/module", <name>, [stmt, ...], ["/debug",
<path>, "line 1"]]`, where `<name>` is the dotted module name the source path
compiles to (`demos/demo1/12_write_game.m` → `demos.demo1.12_write_game`) and
the trailing debug node carries the source path and the line the `/module`
header was found on.

## Splitting the text into statements

There is no separate scanning pass and no intermediate statement representation:
`_parse_block` splits the module text into statements and, as each is reached,
feeds it to the model and appends the resulting node to the tree. The splitting
rules are:

- Blank lines are skipped.
- A line whose first non-blank character is `#` is kept as a comment
  `["#", text]`.
- A trailing `\` continues a statement onto the next line; `_read_statement`
  drops the backslash and joins the lines with `\n`.
- The first token of a statement is its keyword. `/while`, `/if`, `/for` and
  `/function` are **openers**: their body is the statements up to a standalone
  `/end`, which is consumed and otherwise vanishes (the nesting *is* the
  structure). Any other keyword is a plain statement.
- Malformed shapes raise `ModuleError`: a missing `/module` header, a statement
  not starting with `/`, a stray `/end`, an unterminated block, an empty
  module, or a statement whose continuation `\` has no next line.

## Debug nodes

Every statement and comment node ends with an optional debug node —
`["/debug", "line 8"]`, or `["/debug", "lines 4-6"]` when the statement spans
several lines (`\` continuations) — recording the source lines it came from.
For an opener, the `/end` line and the body are not part of the statement's
own lines. The module node's debug node carries the source path and the line
the `/module` header was found on instead.
Debug nodes are never executed; `interpreter.py` strips them before running a
statement — they exist only for debugging.

## The extraction model

`ParserClient.parse_statement` sends one statement's text to the extraction
LLM with:

- a system prompt stating the s-expr grammar plus worked examples;
- **JSON Schema Output** (`response_format={"type": "json_schema", ...}`) with
  a *recursive* node schema, so the reply is constrained to
  `{"node": <node>}` where a node is a primitive or an array of nodes.

The model returns the statement's node **without** its body; for an opener the
body is parsed recursively and appended. `/break` and `/continue` are built
directly (`["/break"]`, `["/continue"]`) and never reach the model.

The model makes the semantic calls the grammar leaves open:

- deterministic expression vs free-form (`/do`);
- a free-form `/let`'s target variable (or `null`);
- function signatures — positional parameters (`[name, type]` when typed),
  keyword parameters with defaults (`[name, type, default]`) and the `->`
  return type;
- normalising call surface forms (space / paren / chained / keyword) into the
  `[FUNC, [args...], [kwargs...]?]` call form.

`_validate` checks the returned node is a list headed by the scanned keyword;
`json_value` round-trips it so every node stays JSON-serializable.

## Sequential, session affinity and retries

Parsing is strictly **sequential** — one statement at a time, never concurrent.
A **stable session id** (the CLI's `-sid`, sent as the `x-session-affinity`
header on every request) makes the server route all calls to the same backend
with the model hot-loaded; this matters during development and when running
programs. Rate-limited (429) and transient (5xx / connection) failures are
retried with exponential backoff (up to `_PARSE_MAX_ATTEMPTS`, doubling from
1s and capped at 30s); any other API error raises immediately.

## Formatting

`format_sexml(node)` renders a node compactly for display: statement bodies
are blocks (one statement per line), a statement carrying a body keeps its
header on one line with the body indented beneath, and everything else
(expressions, simple statements, primitives) is inline. It detects bodies
structurally — a list whose every element is a statement or comment — so it is
grammar-agnostic. The CLI prints a node with it.

## Command line

```
uv run parser.py -f demos/demo1/00_loop_if_array_even.m -sid test
```

- `-f` / `--file`: the `.m` module to parse.
- `-sid` / `--session-id`: session id for model affinity (default `parse`).
- The s-expression is printed to stdout; diagnostics go to stderr.

## Configuration

The extraction LLM is configured like `models.ExtractionClient`:
`EXTRACTION_OPENAI_BASE_URL` / `EXTRACTION_OPENAI_API_KEY` /
`EXTRACTION_OPENAI_MODEL` / `EXTRACTION_OPENAI_SETTINGS`, each falling back to
the corresponding `OPENAI_*` variable. Settings are sent as extra request-body
fields; the session id as the `x-session-affinity` header.

## Public API

- `parse(text, *, path=None, client=None) -> Node` — parse module text into
  `["/module", <name>, [stmt, ...], ["/debug", <path>, "line 1"]]`.
- `parse_file(path, *, client=None) -> Node` — parse a file (the dotted module
  name is derived from the path; the path itself and the line the `/module`
  header was found on are recorded in the module node's debug node).
- `ParserClient` — the extraction client; `parse_statement(statement)` returns
  one statement's node.
- `format_sexml(node, ind=0) -> str` — compact display rendering.
- `ModuleError` — raised on invalid modules or failed model calls.

`Node` is `list[Any]`.

## Relationship to module.py

`module.py` is the harness's integrated module runner; it keeps each statement's
payload verbatim and evaluates it with the models. `parser.py` is the separate,
structural compiler described here — it only produces the s-expression (no
evaluation) and is not integrated into the harness.