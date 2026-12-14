# Module syntax

A module is a text file with the `.m` extension. Its first non-blank,
non-comment line must be `/module`. A module compiles to an s-expression —
a JSON-serializable tree of lists — performed by `parser.py` (how it works is
documented in `PARSER.md`). This document describes the module's text syntax
and the s-expression grammar it compiles to.

## Text syntax

A module is a sequence of lines:

- A **statement** starts with a `/` keyword (`/let`, `/while`, …). A statement
  is one line; to spread it over several lines, end each continued line with
  `\` — the backslash is removed and the lines are joined, so a statement is
  still a single logical unit.
- A **comment** is a line whose first non-blank character is `#`. Comments
  stand on their own lines and are kept as nodes. A `#` that appears after a
  statement's text is just part of that text: trailing/inline comments are not
  recognised and are not an error (the text may legitimately contain `#`).
- **Blank lines** are ignored.
- `/while`, `/if`, `/for` and `/function` open a **body** that is closed by a
  standalone `/end`. Bodies nest to any depth, and the `end` lines themselves
  carry no structure — the nesting *is* the structure.

## Statements

| Statement | Body | Meaning |
|---|---|---|
| `/let <text>` | — | Bind a value. `<text>` is either an expression (`i = 0`, `add 2 3`) or free-form prose — see *Free-form `/let`* below. |
| `/while <condition>` … `/end` | yes | Repeat the body while the condition holds. |
| `/if <condition>` … `/end` | yes | Run the body once when the condition holds. |
| `/for <vars> in <iterable>` … `/end` | yes | Iterate a collection; several `<vars>` unpack each item (`/for a, b in [[1, 2], [3, 4]]`). |
| `/break` | — | Leave the innermost enclosing loop. |
| `/continue` | — | Skip to the next iteration of the innermost enclosing loop. |
| `/function <name> <params>` … `/end` | yes | Define a function. Parameters may be typed (`x: int`) and the signature may carry a return type (`-> int`). A function defined inside another captures it as a closure; functions are first-class values. |
| `/return <value>` | — | Return a value from the enclosing function body. |
| `/do <text>` | — | Hand `<text>` to the reasoning model as a free-form instruction — the universal "figure this out" node. |

Conditions, `for` headers, `let` texts and function signatures are free form:
they are interpreted by the model, never parsed by Python.

## S-expressions

A module compiles to an s-expression: a JSON-serializable object. A **node**
is either a primitive (string, number, boolean, `null`) or a list
`[head, ...items]`. The whole module is `["/module", <name>, [stmt, ...],
["/debug", <path>, "line 1"]]`, where `<name>` is the dotted module name the
source path compiles to (`demos/demo1/12_write_game.m` →
`demos.demo1.12_write_game`) and the trailing debug node carries the source
path (both `null` when parsing a bare string) and the line the `/module`
header was found on.

### Literals

- Integers, floats, booleans and null are written **bare**: `0`, `2.5`,
  `true`, `false`, `null`.
- A **string literal** must be wrapped: `["/val", "hello"]`. A bare string is
  always a *symbol* — a variable, parameter or function name — never a string
  value. (`"hello"` on its own means the variable `hello`; the literal string
  is `["/val", "hello"]`.)

### Operators and expressions

Operators are calls to the operator functions the interpreter binds: the
operator symbol is the head, in the same call form as every function —
`["+", [a, b]]` — and each operand is itself a full expression. Binary
arithmetic `+`, `-`, `*`, `/`, `//`, `%`, `**` (power); comparison `==`, `!=`,
`<`, `<=`, `>`, `>=`; unary negation `["-", [a]]` (one argument) and `not`
(also `!`) as `["not", [a]]`. Each maps to the matching dunder in Python's
`operator` module when called (the interpreter binds `"+"` to
`operator.__add__`), but the concise form is what the parser writes — the long
`/python-call` dunder form is only for arbitrary Python paths.

Precedence is respected and chains are left-associative:

- `a + b` → `["+", ["a", "b"]]`
- `n % 2 == 0` → `["==", [["%", ["n", 2]], 0]]`
- `x + y + n` → `["+", [["+", ["x", "y"]], "n"]]`

`and` and `or` short-circuit and are not the bitwise dunders: `["and", [a, b]]`
and `["or", [a, b]]`.

An array literal is `["array", item, ...]`; the empty array `[]` is
`["array"]`.

### Function calls

A call is `[FUNC, [args...], [kwargs...]?]` regardless of how it is written:
FUNC is the function name (a bare string) — or a nested call for a chained
call; `[args...]` is the positional arguments, an array (empty `[]` when there
are none); `[kwargs...]` is the optional keyword arguments — an array of
`[name, value]` pairs, each naming a parameter of the function:

- space-separated: `add 2 3` → `["add", [2, 3]]`
- parenthesised: `apply_twice(inc, 5)` → `["apply_twice", ["inc", 5]]`
- keyword: `sub b = 30`, `f(x, b = 3)` → `["sub", [], [["b", 30]]]`,
  `["f", ["x"], [["b", 3]]]`
- chained: `f(x)(x)` → `[["f", ["x"]], ["x"]]` — the result of `f(x)` (itself
  a function) is applied to `x`.
- zero arguments: `greet()` → `["greet", []]`

An argument that is a function name stays a bare symbol (`"inc"` above).

Arguments bind the parameters in order — the positional parameters first, then
the keyword parameters — like Python's positional arguments filling a signature
with defaults: `add(a, b = 10)` called as `add 2 3` binds `a = 2, b = 3`, and
`add 10` binds `a = 10`, leaving `b` to its default. A keyword argument binds
its parameter by name, overriding its default: `sub(b = 30)` binds `b = 30`,
leaving `a` to its default. An unknown keyword name, a keyword clashing with a
positional argument, or a parameter left unbound without a default is an error.

### Statement nodes

| Source | Node |
|---|---|
| `/module` | `["/module", <name>, [stmt, ...], ["/debug", <path>, "line 1"]]` |
| `/let i = 0` | `["/let", "i", 0]` |
| `/while n < 10` … `/end` | `["/while", ["<", ["n", 10]], [stmt, ...]]` |
| `/while game is not implemented` … `/end` | `["/while", ["/decide", "game is not implemented"], [stmt, ...]]` |
| `/if n <= 1` … `/end` | `["/if", ["<=", "n", 1], [stmt, ...]]` |
| `/for i in range(5)` … `/end` | `["/for", "i", ["range", [5]], [stmt, ...]]` |
| `/for a, b in xs` … `/end` | `["/for", ["a", "b"], <iterable>, [stmt, ...]]` |
| `/function add a b` … `/end` | `["/function", "add", ["a", "b"], null, [stmt, ...]]` |
| `/function f (x: int) -> int` … `/end` | `["/function", "f", [["x", "int"]], "int", [stmt, ...]]` |
| `/function add (a, b: int = 10) -> int` … `/end` | `["/function", "add", ["a"], [["b", "int", 10]], "int", [stmt, ...]]` |
| `/function greet` … `/end` | `["/function", "greet", null, [stmt, ...]]` |
| `/return sum` | `["/return", "sum"]` |
| `/do what is r0` | `["/do", "what is r0"]` |
| `/break` | `["/break"]` |
| `/continue` | `["/continue"]` |
| `# note` | `["#", "note"]` |

The `/function` node is `name`, optional `args`, optional `kwargs`,
`return_type` and `body`, with `return_type` `null` when the signature has no
`->`. `args` holds the positional parameters — a bare symbol when untyped,
`[<name>, <type>]` when typed (or `[<name>, <type>, <default>]` with a
default) — and is present only when the function takes positional parameters.
`kwargs` holds the keyword parameters, each carrying its default (`[<name>,
<default>]` or `[<name>, <type>, <default>]`) — and is present only when the
signature has them, in which case the `args` array must be present too (empty
when the function takes no positional parameters). The body is
always the last element (before the trailing debug node, below); `end` lines
vanish.

Every statement and comment node ends with an optional trailing debug node —
`["/debug", "line 8"]`, or `["/debug", "lines 4-6"]` when the statement spans
several lines — recording the source lines it came from. The tables and the
example below omit it; the interpreter never executes debug nodes.

### `/do` — free-form reasoning

`["/do", "<text>"]` is the universal, non-deterministic evaluator: any text
that is not a deterministic expression becomes a `/do` node. It appears
standalone — a `/do` statement on its own line (`/do what is r0`) — and as
the value of a free-form `/let`.

What a `/do` text wants is decided by the **main model**, not by a keyword
match: one structured main-model call classifies the text against the
current data stack and returns its intent with what carries it out.

- `"text"` — free-form reasoning: the classification's answer (or a
  follow-up main-model call) is the statement's output.
- `"call"` — the text asks to carry out a function the data stack holds
  (`/do webfetch the news from <url> and summarize it`): the classification
  returns the call node, which is evaluated against the data stack. A pure
  space-separated call — `/do webfetch https://byterefinery.com` — is
  carried out deterministically without a model call.
- `"implement"` — the text asks to implement a function: the answer is an
  s-expression `/function` definition node satisfying the stated
  requirements (repaired and ruff/ty-checked before it is bound, so the
  function can be called later), or — when the text names a programming
  language (`/do implement <X> function in <python>`) — plain code for that
  language, stored as a string value under the target variable (the
  function's name when none is stated).

A complex ask may be decomposed by the classification into `statements` —
s-expression statements executed in order (a compound ask broken into its
steps; each `/do` step is classified again, depth-bounded).

A `/do` **statement** stores its output in the data stack as `__do_N`
(auto-increment), so later statements and the final state can use it —
unless the intent bound it elsewhere (a definition under the function's
name, code under its target, a call's result under its target). A
`/do` **value** does not create a variable: its output is bound by the
enclosing statement itself — a free-form `/let` binds it to its target. A
`/do` value that mentions a function the data stack holds is classified
too, and carried out as a call when the classification says so.

A free-form `/while`/`if` condition is not a `/do`: it is a `["/decide",
"<text>"]` node, judged by the decision model — `/while game is not
implemented` → `["/while", ["/decide", "game is not implemented"], ...]`.

### Free-form `/let`

A `/let` whose text is prose rather than an expression is split into a target
variable and a `/do` value:

- with a target: `/let what is final i and store in r0` →
  `["/let", "r0", ["/do", "what is final i"]]`
- without a target: `/let sleep 60 seconds` →
  `["/let", null, ["/do", "sleep 60 seconds"]]` — the `null` target is
  resolved by the interpreter to a fresh variable.

A `/let` that *is* an expression keeps its deterministic form:
`/let sum = a + b` → `["/let", "sum", ["+", "a", "b"]]`.

Because extraction runs through a model, very hard expressions can be parsed
wrongly — keep statements and expressions short.

## Example

```
/module

/let n = 0
/let evens = []

/while n < 10
    /let n = n + 1

    /if n % 2 == 0
        /let evens = evens + [n]
    /end
/end

/let what are the even numbers from 1 to 10 and store them in r0
```

compiles to (debug nodes omitted):

```
["/module", "<name>", [
  ["/let", "n", 0],
  ["/let", "evens", ["array"]],
  ["/while", ["<", "n", 10], [
    ["/let", "n", ["+", "n", 1]],
    ["/if", ["==", ["%", "n", 2], 0], [
      ["/let", "evens", ["+", "evens", ["array", "n"]]],
    ]],
  ]],
  ["/let", "r0", ["/do", "what are the even numbers from 1 to 10"]],
]]
```