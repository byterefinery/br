"""Model clients for the agent: main LLM, extraction LLM and the decision model.

Three model families are configured here, all from environment variables:

- The **main LLM** (system two) — the conversation LLM used by the harness
  and the agent (tool-calling loop, module `/do` statements).
  `openai_base_url` / `openai_api_key` /
  `openai_model` read `OPENAI_BASE_URL` / `OPENAI_API_KEY` / `OPENAI_MODEL`.
  `openai_settings` reads `OPENAI_SETTINGS`, a comma-separated list of
  `key=value` sampling and thinking pairs (for example
  `temperature=1.0, top_p=0.95, top_k=20, min_p=0.0, presence_penalty=0.0,
  repetition_penalty=1.0, reasoning_effort="high", preserve_thinking=true`),
  parsed into typed values and sent as extra request-body fields.
- The **extraction LLM** (system two) — `ExtractionClient`, a dedicated
  client that executes module data statements with JSON Schema Output
  (no tools) and returns the `(key, value)` binding — a function call is
  reported as a `{"__call": {"function": ..., "args": [...]}}` call marker
  inside the value — evaluates module expressions (`return` values, `for`
  iterables) against the data stack and interprets free-form function
  definitions (the name and the parameters). Every value it parses is
  normalized to a JSON-serializable form (`json_value`); when a statement
  asks to store multiple values they are stored as an array or object — a
  string only when the statement's meaning is one string.
  Configured by `EXTRACTION_OPENAI_BASE_URL` / `EXTRACTION_OPENAI_API_KEY` /
  `EXTRACTION_OPENAI_MODEL`, each falling back to the corresponding `OPENAI_*`
  variable; its settings come from `EXTRACTION_OPENAI_SETTINGS` (also falling
  back to `OPENAI_SETTINGS`) and are sent as extra request-body fields.
- The **decision model** (system one) — `DecisionClient`, the TypeSafe
  `system_one` decision model (`Noul`) that evaluates the condition
  expressions of module `while` and `if` statements. It talks to the same
  endpoint and key as the main LLM (`TYPESAFE_BASE_URL` / `TYPESAFE_API_KEY`
  override) and uses the `Cloudflare/clef-flash` model (`TYPESAFE_DEFAULT_MODEL`
  overrides).

Where the two models are used and combined (see `module.py`): extraction
runs every value a module binds — `/let` data statements and function
calls (`extract`), `/for` iterables and `/return` values (`evaluate`) and
free-form function definitions (`resolve_function`); the decision model runs
the condition expressions of `/while` and `/if` statements (`decide`).
Every one of those calls passes three things to the model: the expression
(the statement text, argument, iterable, return value or condition), an
instruction describing what the expression is for and how its value is
determined, and the module's current state (the data stack — every variable
and its value). The two models are combined in every control-flow statement:
the decision model's condition decides whether a `while` body or `if` branch
runs, the statements inside the body update the data stack via extraction,
and the next condition decision reads that updated state — in a `while` loop
the condition is re-decided after every body execution, so the
two models alternate around the shared data stack for the whole life of the
loop.

Every data stack value the models are given is shown as it is: a primitive
(number, string, boolean, null, array or object) appears as its own JSON value
and a function as a `["/function", <header>, [body...]]` node (see
`_NODE_FORMAT_NOTE`).

Each model client sends its session id as the `x-session-affinity` header on
every request: the main LLM's session id is the agent's `session_id`. The
extraction and decision clients take their session id from the caller (the
harness's `--extraction-session-id` / `--decision-session-id` flags, falling
back to the main session id when not provided); they generate a separate UUID
only when no id is given.
"""

import json
import os
from typing import Any
from uuid import uuid4

import openai
from openai import AsyncOpenAI
from openai.types.chat.completion_create_params import ResponseFormat
from typesafe_sdk import AsyncTypeSafeClient, Noul, TypeSafeError

from ui import console

DEFAULT_MODEL = "Qwen/Qwen3.8-27B"

DECISION_MODEL = "Cloudflare/clef-flash"


def json_value(value: Any) -> Any:
    """Coerce `value` into a JSON-serializable form: dicts, lists, strings,
    numbers, booleans and null. Unknown types fall back to their `str`
    representation, so every value that leaves a model client — and every
    data stack value — stays JSON round-trippable."""
    return json.loads(json.dumps(value, default=str))


class ModelError(RuntimeError):
    """Raised when a model call (extraction or decision) fails."""


class DecisionInputTooLarge(ModelError):
    """Raised when the decision model rejects its input as too large for the
    endpoint (the physical batch size): the caller falls back to the main model
    for the decision."""


def openai_base_url() -> str:
    """The main LLM base URL (`OPENAI_BASE_URL`)."""
    return os.getenv("OPENAI_BASE_URL", "")


def openai_api_key() -> str:
    """The main LLM API key (`OPENAI_API_KEY`)."""
    return os.getenv("OPENAI_API_KEY", "")


def openai_model() -> str:
    """The main LLM model name (`OPENAI_MODEL`)."""
    return os.getenv("OPENAI_MODEL", DEFAULT_MODEL)


def _split_settings_pairs(raw: str) -> list[str]:
    """Split a settings string on commas that are not inside quotes.

    Single and double quotes group the characters between them, so a quoted
    value may contain commas (`prompt="hello, world"` stays one pair).
    Raises ValueError on an unterminated quote.
    """
    pairs: list[str] = []
    current: list[str] = []
    quote: str | None = None

    for char in raw:
        if quote is not None:
            current.append(char)

            if char == quote:
                quote = None
        elif char in ("'", '"'):
            quote = char
            current.append(char)
        elif char == ",":
            pairs.append("".join(current))
            current = []
        else:
            current.append(char)

    if quote is not None:
        raise ValueError(f"unterminated quote in settings string: {raw!r}")

    pairs.append("".join(current))

    return pairs


def _parse_settings_value(value: str) -> Any:
    """Type one settings value.

    Quoted values (`reasoning_effort="high"`) are strings with the quotes
    stripped, `true`/`false` (any case) become booleans, integers and floats
    become numbers, and anything else stays a raw string.
    """
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]

    lowered = value.lower()

    if lowered == "true":
        return True

    if lowered == "false":
        return False

    try:
        return int(value)
    except ValueError:
        pass

    try:
        return float(value)
    except ValueError:
        pass

    return value


def parse_settings(raw: str | None) -> dict[str, Any]:
    """Parse an OpenAI settings string into request-body fields.

    The string is a comma-separated list of `key=value` pairs — sampling and
    thinking controls — for example `temperature=1.0, top_p=0.95, top_k=20,
    min_p=0.0, presence_penalty=0.0, repetition_penalty=1.0`, or
    `reasoning_effort="high", preserve_thinking=true, enable_thinking=false`.
    Values are typed by `_parse_settings_value`; the result maps each key to
    its value and is sent as extra request-body fields, so both standard keys
    (temperature, top_p, presence_penalty, reasoning_effort) and endpoint
    extensions (top_k, min_p, repetition_penalty, enable_thinking,
    preserve_thinking) reach the server. `None` or an empty string parses to
    an empty dict; a pair without `=` or an unterminated quote raises
    ValueError.
    """
    settings: dict[str, Any] = {}

    if raw is None:
        return settings

    for pair in _split_settings_pairs(raw):
        pair = pair.strip()

        if not pair:
            continue

        key, separator, value = pair.partition("=")

        if not separator or not key.strip():
            raise ValueError(f"invalid settings pair, expected key=value: {pair!r}")

        settings[key.strip()] = _parse_settings_value(value.strip())

    return settings


def openai_settings() -> dict[str, Any]:
    """The main LLM settings (`OPENAI_SETTINGS`), parsed."""
    return parse_settings(os.getenv("OPENAI_SETTINGS"))


def extraction_openai_settings() -> dict[str, Any]:
    """The extraction LLM settings (`EXTRACTION_OPENAI_SETTINGS`), parsed.

    Falls back to the main `OPENAI_SETTINGS` when unset or empty.
    """
    return parse_settings(os.getenv("EXTRACTION_OPENAI_SETTINGS")) or openai_settings()


_NODE_FORMAT_NOTE = 'A data stack value is given as it is: a primitive (number, string, boolean, null, array or object) appears as its own JSON value and a function appears as a ["/function", <header>, [body...]] node; when you read a variable\'s value, use it directly.'

_EXTRACTION_SYSTEM = 'You execute data statements of an agent module. You are given the current data stack (a mapping of variable names to their values) and one data statement. Determine the variable name (key) that the statement stores its result into, and the value (value) that variable must hold: the statement\'s meaning processed against the data stack. The statement either names its variable explicitly (for example with \'let\' or \'store ... in ...\') or it does not: use the name the statement names; when it names none — a bare expression, or a description with no variable name in it — reply with the special key `__result`, never invent a name and never take one from the data stack (for example, for the statement \'40 + 2\' the key is \'__result\'). When the statement\'s value is an expression over existing variables (for example \'let i = i + 1\'), evaluate the expression against the current data stack and bind the computed result, not the expression text. When the statement is a function call — it names a function to call with arguments, the function being a function name from the scope list given in the instruction or a data-stack variable whose value is a function — the value is the call marker {"__call": {"function": "<function name>", "args": [<argument values, in order>]}}: evaluate each argument against the data stack (a literal keeps its value, a variable refers to its value, an expression is computed), and report an argument that is a function itself (a function name from the scope list, or a variable whose value is a function) as {"__function": "<name>"} inside the args; the key is then the variable the call\'s result is stored in, exactly as the statement names it. The value is any JSON value — a number, string, boolean, null, array or object — and must be JSON-serializable. When the statement asks to store multiple values, store them together as a JSON array or object, never as a single joined string: for example, for the statement \'what is final i, j and k and store them in r0\' with i = 10, j = 20 and k = 30 in the data stack, the value is [10, 20, 30] or {"i": 10, "j": 20, "k": 30}, not \'10, 20, 30\'. Use a string only when the statement\'s meaning is one string — for example when it asks to join, concatenate or describe several values in text. Reply with a single JSON object only, exactly in the form {"key": "<variable name>", "value": <any JSON value>}.'

_EXTRACTION_RESPONSE_FORMAT: ResponseFormat = {
    "type": "json_schema",
    "json_schema": {
        "name": "data_binding",
        "schema": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "name of the variable that will hold the statement's meaning, or `__result` when the statement names none and you cannot determine one"},
                "value": {"description": 'the processed value the variable must hold (any JSON value; when the statement asks to store multiple values, an array or object; a function call is the call marker {"__call": {"function": "<name>", "args": [...]}})'},
            },
            "required": ["key", "value"],
        },
    },
}

_EXTRACTION_SYSTEM_EVALUATE = 'You evaluate expressions of an agent module. You are given the current data stack (a mapping of variable names to their values) and one expression. Compute the expression\'s value against the data stack: a variable name refers to its value in the data stack, literals keep their value (for example range(5) is the list [0, 1, 2, 3, 4] and range(2, 6) is [2, 3, 4, 5]), and arithmetic follows the usual rules. The value is any JSON value — a number, string, boolean, null, array or object — and must be JSON-serializable; when the expression yields multiple values, return them as an array or object. Reply with a single JSON object only, exactly in the form {"value": <any JSON value>}.'

_EXTRACTION_VALUE_RESPONSE_FORMAT: ResponseFormat = {
    "type": "json_schema",
    "json_schema": {
        "name": "expression_value",
        "schema": {
            "type": "object",
            "properties": {
                "value": {"description": "the computed value of the expression (any JSON value; multiple values as an array or object)"},
            },
            "required": ["value"],
        },
    },
}

_EXTRACTION_SYSTEM_FUNCTION = 'You interpret function definition statements of an agent module. You are given the current data stack, one statement, and an instruction. A function definition statement is free-form text: it names the function and its parameters. Identify the name of the function (a single identifier — the wording around it is not part of the name) and its parameter names in order (each a single identifier; ignore descriptive wording and type annotations — only the name and the parameter names matter). Reply with a single JSON object only, exactly in the form {"name": "<function name>", "params": ["<parameter name>", ...]}.'

_EXTRACTION_FUNCTION_RESPONSE_FORMAT: ResponseFormat = {
    "type": "json_schema",
    "json_schema": {
        "name": "function_resolution",
        "schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "the function's name"},
                "params": {"type": "array", "items": {"type": "string"}, "description": "the parameter names, in order"},
            },
            "required": ["name", "params"],
        },
    },
}


class ExtractionClient:
    """The system two extraction LLM that executes `data` statements and evaluates expressions.

    A dedicated OpenAI client configured by `EXTRACTION_OPENAI_BASE_URL` /
    `EXTRACTION_OPENAI_API_KEY` / `EXTRACTION_OPENAI_MODEL` / `EXTRACTION_OPENAI_SETTINGS`,
    each falling back to the corresponding `OPENAI_*` variable (see the
    `openai_*` helpers). The settings (sampling and thinking controls) are sent
    as extra request-body fields on every completion. The client
    carries its session id (`session_id`), given by the caller and sent as the
    `x-session-affinity` header; when none is given a UUID is generated at
    construction. Every method runs one
    chat completion with JSON Schema Output (no tools) against the given
    instruction, the current module state (the data stack) and the
    expression: `extract` returns the `(key, value)` binding of a `data`
    statement — the variable name that holds the statement's meaning and its
    processed value, a function call reported as a `{"__call":
    {"function": ..., "args": [...]}}` call marker inside the value; `evaluate`
    computes one expression and returns its value; `resolve_function`
    interprets a free-form function definition and returns its name and
    parameter names.
    """

    def __init__(self, base_url: str | None = None, api_key: str | None = None, model: str | None = None, session_id: str | None = None, settings: dict[str, Any] | None = None) -> None:
        self.client = AsyncOpenAI(
            base_url=base_url or os.getenv("EXTRACTION_OPENAI_BASE_URL") or openai_base_url(),
            api_key=api_key or os.getenv("EXTRACTION_OPENAI_API_KEY") or openai_api_key(),
        )
        self.model = model or os.getenv("EXTRACTION_OPENAI_MODEL") or openai_model()
        self.session_id = session_id or str(uuid4())
        self.settings = settings if settings is not None else extraction_openai_settings()

    @staticmethod
    def _user_content(instruction: str, data: dict[str, Any], label: str, text: str) -> str:
        """Compose the user message of an extraction call: the instruction
        describing what the expression is for, the current module state (the
        data stack) and the expression itself (`text`, labelled `label`)."""
        return f"Instruction: {instruction}\n\n{_NODE_FORMAT_NOTE}\n\nData stack (variable name -> value):\n{json.dumps(data, indent=2, default=str)}\n\n{label}:\n{text}"

    async def extract(self, statement: str, instruction: str, data: dict[str, Any]) -> tuple[str, Any]:
        """Execute one data statement and return its `(key, value)` binding.

        The call passes the statement, the instruction describing what it is
        for and the current module state (the data stack). The key is the
        variable name the statement names; when the statement names none and
        the model cannot determine one, it replies with the `__result`
        placeholder (the runner binds such keys under a fresh `__result_N`).
        A function call is reported as a `{"__call": {"function": "<name>",
        "args": [...]}}` call marker inside the value (a function reference
        as a `{"__function": "<name>"}` marker inside the args)."""
        try:
            response = await self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": _EXTRACTION_SYSTEM},
                    {
                        "role": "user",
                        "content": self._user_content(instruction, data, "Data statement", statement),
                    },
                ],
                response_format=_EXTRACTION_RESPONSE_FORMAT,
                extra_body=self.settings,
                extra_headers={"x-session-affinity": self.session_id},
            )
        except openai.APIError as exc:
            raise ModelError(str(exc)) from exc

        choices = getattr(response, "choices", None)

        if not choices:
            raise ModelError(f"extraction endpoint returned no completion: {str(response)[:200]!r}")

        content = (choices[0].message.content or "").strip()

        if content.startswith("```"):
            content = content.split("\n", 1)[-1].removesuffix("```").strip()

        try:
            binding = json.loads(content)
        except json.JSONDecodeError as exc:
            raise ModelError(f"extraction returned invalid JSON: {exc}") from exc

        if not isinstance(binding, dict) or not isinstance(binding.get("key"), str) or not binding["key"].strip():
            raise ModelError(f"extraction returned a binding without a variable name: {content!r}")

        return binding["key"].strip(), json_value(binding.get("value"))

    async def evaluate(self, expression: str, instruction: str, data: dict[str, Any]) -> Any:
        """Evaluate one expression and return its value.

        The call passes the expression, the instruction describing what it is
        for and the current module state (the data stack). Used for the
        parts of a module that carry expressions rather than a statement to
        bind: `return` values and `for` iterables. The value is any JSON
        value (a number, a list of items, ...).
        """
        try:
            response = await self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": _EXTRACTION_SYSTEM_EVALUATE},
                    {
                        "role": "user",
                        "content": self._user_content(instruction, data, "Expression", expression),
                    },
                ],
                response_format=_EXTRACTION_VALUE_RESPONSE_FORMAT,
                extra_body=self.settings,
                extra_headers={"x-session-affinity": self.session_id},
            )
        except openai.APIError as exc:
            raise ModelError(str(exc)) from exc

        choices = getattr(response, "choices", None)

        if not choices:
            raise ModelError(f"extraction endpoint returned no completion: {str(response)[:200]!r}")

        content = (choices[0].message.content or "").strip()

        if content.startswith("```"):
            content = content.split("\n", 1)[-1].removesuffix("```").strip()

        try:
            binding = json.loads(content)
        except json.JSONDecodeError as exc:
            raise ModelError(f"extraction returned invalid JSON: {exc}") from exc

        if not isinstance(binding, dict) or "value" not in binding:
            raise ModelError(f"extraction returned a value without a 'value' field: {content!r}")

        return json_value(binding["value"])

    async def resolve_function(self, statement: str, instruction: str, data: dict[str, Any]) -> tuple[str, tuple[str, ...]]:
        """Interpret one free-form function definition and return `(name, params)`.

        The function's name and its parameter names (in order), as the
        statement text means them. Used for `/function` statements, whose
        text is free-form.
        """
        try:
            response = await self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": _EXTRACTION_SYSTEM_FUNCTION},
                    {
                        "role": "user",
                        "content": self._user_content(instruction, data, "Function definition", statement),
                    },
                ],
                response_format=_EXTRACTION_FUNCTION_RESPONSE_FORMAT,
                extra_body=self.settings,
                extra_headers={"x-session-affinity": self.session_id},
            )
        except openai.APIError as exc:
            raise ModelError(str(exc)) from exc

        choices = getattr(response, "choices", None)

        if not choices:
            raise ModelError(f"extraction endpoint returned no completion: {str(response)[:200]!r}")

        content = (choices[0].message.content or "").strip()

        if content.startswith("```"):
            content = content.split("\n", 1)[-1].removesuffix("```").strip()

        try:
            resolved = json.loads(content)
        except json.JSONDecodeError as exc:
            raise ModelError(f"extraction returned invalid JSON: {exc}") from exc

        if not isinstance(resolved, dict) or not isinstance(resolved.get("name"), str) or not resolved["name"].strip():
            raise ModelError(f"extraction returned a function definition without a name: {content!r}")

        params = resolved.get("params")

        if not isinstance(params, list) or not all(isinstance(param, str) and param.strip() for param in params):
            raise ModelError(f"extraction returned a function definition with invalid parameters: {content!r}")

        return resolved["name"].strip(), tuple(param.strip() for param in params)


class DecisionClient:
    """The system one decision model (TypeSafe `system_one`, `Noul`).

    The client talks to the same endpoint and key as the main LLM
    (`OPENAI_BASE_URL` / `OPENAI_API_KEY`; `TYPESAFE_BASE_URL` /
    `TYPESAFE_API_KEY` override) and uses the `Cloudflare/clef-flash` model
    (`TYPESAFE_DEFAULT_MODEL` overrides). The client is created lazily on
    the first decision, so sessions that never run a module need no
    decision endpoint. The client carries its session id (`session_id`), given
    by the caller and sent as the `x-session-affinity` header on every
    decision; when none is given a UUID is generated at construction. When the
    endpoint rejects the input as too large for its physical batch size, a
    `DecisionInputTooLarge` is raised so the caller can fall back to the main
    model for the decision.
    """

    def __init__(self, session_id: str | None = None) -> None:
        self._client: AsyncTypeSafeClient | None = None
        self.session_id = session_id or str(uuid4())

    def _get_client(self) -> AsyncTypeSafeClient:
        if self._client is None:
            # Compression is off: the SDK zstd-compresses bodies of 1024 bytes
            # or more by default, and the gateway in front of this endpoint does
            # not support compressed bodies — it answers them with a 404 ("no
            # model id could be identified") instead of a decision.
            self._client = AsyncTypeSafeClient(
                api_key=os.getenv("TYPESAFE_API_KEY") or openai_api_key(),
                base_url=os.getenv("TYPESAFE_BASE_URL") or openai_base_url(),
                model=os.getenv("TYPESAFE_DEFAULT_MODEL", DECISION_MODEL),
                compression=False,
            )
        return self._client

    async def decide(self, expression: str, instructions: str, state: dict[str, Any]) -> bool:
        """Ask the decision model whether `expression` holds in `state` (a `Noul`).

        The decision passes three things to the model: the expression (the
        condition of a `while`/`if` statement), the instructions describing
        what the expression is for and how its value is determined, and the
        module's current state (the data stack — every variable and its
        value). The noul confidence decides the answer: above 0.8 the
        expression is true, below 0.2 false. In between the decision is
        unclear: a warning is printed and a 0.5 tiebreak applies
        (confidence > 0.5 is true, < 0.5 false).
        """
        state_text = "Data stack (variable name -> value):\n" + json.dumps(state, indent=2, default=str)
        question = instructions + "\n\n" + _NODE_FORMAT_NOTE + "\n\nExpression: " + expression

        try:
            response = await self._get_client().system_one(
                state=state_text,
                questions={
                    "decision": Noul(
                        instructions=question,
                        criteria={"true": "the condition evaluates to true", "false": "the condition evaluates to false"},
                    )
                },
                extra_headers={"x-session-affinity": self.session_id},
            )
        except TypeSafeError as exc:
            message = str(exc)

            if "too large" in message.lower():
                raise DecisionInputTooLarge(message) from exc

            raise ModelError(message) from exc

        noul = response.nouls["decision"].noul

        if noul > 0.8:
            return True

        if noul < 0.2:
            return False

        result = "true" if noul > 0.5 else "false"
        console.print(f"[yellow]warning:[/] unclear decision confidence {noul:.2f} is between 0.2 and 0.8; using the 0.5 tiebreak ({result})")
        return noul > 0.5
