"""The harness around `Agent`: configuration, tools, skills and the session loop.

The harness owns everything above the agent loop: it loads the configuration
(model endpoint, session id), selects the tools, loads the working directory's
skills and `AGENTS.md`, composes the system message, builds the pattern
expansion map for user messages (see `expand.py`), and drives the conversation
— either a one-shot `run` of given messages or an interactive session (`chat`)
where it prompts for a user message and runs the agent on it, turn after turn,
until the input ends. It passes its choices to the `Agent` (tools, system
message, expansion map) and calls `agent.run` per turn with original,
unexpanded messages; the agent owns the tool-calling loop itself and expands
each user message exactly once, at insertion time, into the expanded
conversation it sends to the LLM, while its original conversation keeps the
originals.
"""

import argparse
import asyncio
import os
import re
from pathlib import Path
from types import TracebackType
from typing import Any, Self
from uuid import uuid4

from dotenv import load_dotenv
from prompt_toolkit import PromptSession
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.key_processor import KeyPressEvent
from rich.markup import escape

from agent import Agent, AgentError
from expand import Expander, Expansion, ExpansionHandler
from models import DecisionClient, ExtractionClient, ModelError, openai_api_key, openai_base_url, openai_model, openai_settings
from module import Module, ModuleError, ModuleInterrupted, ModuleOutcome, ModuleRunner, is_module
from tool import TOOLS, Tool
from ui import ROLE_STYLES, TOOL_CONTENT_STYLE, console, console_state, print_message, print_tools

load_dotenv()

# A `/skill:NAME args` invocation: the name plus its arguments; the arguments
# run to the next `/skill:` occurrence or the end of the line.
_SKILL_INVOCATION_RE = re.compile(r"/skill:(\S+)((?:(?!/skill:)[^\n])*)")

# A `@PATH` file reference: `@` not preceded by a word character (so
# `a@b.com` does not match), followed by a whitespace-free path token.
_FILE_REFERENCE_RE = re.compile(r"(?<!\w)@([^\s]+)")


def _read_skill_description(text: str) -> str | None:
    """Read the `description` field from SKILL.md text with a YAML frontmatter block.

    Supports single-line `key: value` pairs plus indented block continuations
    (plain, literal `|`, and folded `>` scalars). Returns None when the text
    has no frontmatter or no `description` field.
    """
    lines = text.splitlines()

    if not lines or lines[0].strip() != "---":
        return None

    end: int | None = None

    for i, line in enumerate(lines[1:], start=1):
        if line.strip() in ("---", "..."):
            end = i
            break

    if end is None:
        return None

    frontmatter = lines[1:end]

    for idx, line in enumerate(frontmatter):
        if not line.strip() or line[:1] in (" ", "\t"):
            continue

        key, sep, value = line.partition(":")

        if not sep or key.strip() != "description":
            continue

        value = value.strip()

        if value in ("|", ">", "|-", ">-", "|+", ">+"):
            block: list[str] = []

            for follow in frontmatter[idx + 1 :]:
                if follow.strip() and follow[:1] not in (" ", "\t"):
                    break

                block.append(follow.strip())

            joiner = "\n" if value.startswith("|") else " "
            return joiner.join(block).strip() or None

        return value.strip("'\"") or None

    return None


def _load_skills(workdir: Path) -> list[tuple[str, str | None, str, str]]:
    """Load skills found in `workdir/.agents/skills`.

    Each subdirectory is a skill named after the directory. Returns a list of
    ``(name, description, relative_path, content)`` tuples sorted by name,
    where description comes from the skill's `SKILL.md` frontmatter and
    relative_path is the `SKILL.md` path relative to `workdir`.
    """
    skills_dir = workdir / ".agents" / "skills"

    if not skills_dir.is_dir():
        return []

    skills: list[tuple[str, str | None, str, str]] = []

    for skill_dir in sorted((p for p in skills_dir.iterdir() if p.is_dir()), key=lambda p: p.name):
        skill_md = skill_dir / "SKILL.md"

        if not skill_md.is_file():
            continue

        try:
            text = skill_md.read_text(encoding="utf-8")
        except OSError:
            continue

        skills.append((skill_dir.name, _read_skill_description(text), skill_md.relative_to(workdir).as_posix(), text))

    return skills


def _render_skills_section(workdir: Path) -> str | None:
    """Render the `<skills>` section for skills found in `workdir/.agents/skills`.

    Returns None when there is no `.agents/skills` directory or no skills with
    a description.
    """
    entries: list[str] = []

    for name, description, _path, _text in _load_skills(workdir):
        if description is None:
            continue

        entries.append(f'<skill name="{name}"><description>{description}</description></skill>')

    if not entries:
        return None

    return "<skills>\n" + "\n".join(entries) + "\n</skills>"


def _make_skill_expander(skills_by_name: dict[str, tuple[str, str]]) -> ExpansionHandler:
    """Build the expansion handler for `/skill:NAME args` invocations.

    `skills_by_name` maps a skill name to its `(relative_path, content)`
    `SKILL.md` pair. A known name is replaced by the invocation tag below,
    where each opening and closing tag starts on its own line (no
    indentation):

        <skill name="NAME">
        <file path="PATH">
        ...SKILL.md content...
        </file>
        <arguments>args</arguments>
        </skill>

    where args is the match's arguments group (the text up to the next
    `/skill:` occurrence or the end of the line) and PATH is the skill's
    `SKILL.md` path relative to the working directory; unknown skill names
    (arguments included) are returned unchanged.
    """

    async def expand(match: re.Match[str]) -> str:
        name = match.group(1)
        skill = skills_by_name.get(name)

        if skill is None:
            return match.group(0)

        rel_path, text = skill
        arguments = match.group(2).strip()
        return f'<skill name="{name}">\n<file path="{rel_path}">\n{text.strip("\n")}\n</file>\n<arguments>{arguments}</arguments>\n</skill>'

    return expand


def _make_file_expander(workdir: Path) -> ExpansionHandler:
    """Build the expansion handler for `@PATH` file references.

    The path is resolved against `workdir` (a leading `~` expands to the home
    directory) and the occurrence is replaced by a `<file>` tag holding the
    file's text content:

        <file path="PATH">
        ...file content...
        </file>

    where PATH is relative to `workdir` when the file lives inside it and
    absolute otherwise; unreadable or non-text files are returned unchanged.
    """

    async def expand(match: re.Match[str]) -> str:
        raw = match.group(0)
        path = Path(match.group(1)).expanduser()

        if not path.is_absolute():
            path = workdir / path

        try:
            text = path.read_text(encoding="utf-8")
        except OSError, UnicodeDecodeError:
            return raw

        try:
            display = path.relative_to(workdir).as_posix()
        except ValueError:
            display = path.as_posix()

        return f'<file path="{display}">\n{text.strip("\n")}\n</file>'

    return expand


class Harness:
    """Drives an `Agent` session: configuration, tools, skills and the loop.

    Owns the working directory, the tools passed to the agent, the skills
    loaded from `workdir/.agents/skills`, the expansion map for user messages
    (registered patterns such as `/skill:NAME args` and `@PATH`, see
    `expand.py`), the composed system message (base prompt plus `AGENTS.md`
    and the `<skills>` section) and the session loop. The `Agent` it creates
    owns the LLM client, the conversation and the tool-calling loop; the
    harness passes it tools, the system message and the expansion map at
    construction, and original (unexpanded) messages per turn — the agent
    expands each user message exactly once, at insertion time, into the
    expanded conversation it sends to the LLM, while its original conversation
    keeps the originals.
    """

    def __init__(
        self,
        workdir: Path | None = None,
        tools: list[Tool] | None = None,
        session_id: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        extraction_session_id: str | None = None,
        decision_session_id: str | None = None,
    ) -> None:
        """Create the harness and its agent.

        `workdir` defaults to the current directory; `tools` to the built-in
        local tools (read, write, edit, bash); endpoint, key and model come
        from the given arguments or the `OPENAI_BASE_URL`, `OPENAI_API_KEY`
        and `OPENAI_MODEL` environment variables; the sampling and thinking
        settings come from `OPENAI_SETTINGS`. `session_id` is the main
        LLM's session id; `extraction_session_id` / `decision_session_id`
        override the extraction and decision model session ids, defaulting to
        the main one.
        """
        self.workdir = workdir if workdir is not None else Path.cwd()
        self.tools = tools if tools is not None else TOOLS
        self._tools_printed = False
        skills_by_name = {name: (rel_path, text) for name, _description, rel_path, text in _load_skills(self.workdir)}
        self.expander = Expander(
            [
                Expansion("skill", _SKILL_INVOCATION_RE, _make_skill_expander(skills_by_name)),
                Expansion("file", _FILE_REFERENCE_RE, _make_file_expander(self.workdir)),
            ]
        )
        self.system_message = self._build_system_message()
        self.agent = Agent(
            base_url=base_url if base_url is not None else openai_base_url(),
            api_key=api_key if api_key is not None else openai_api_key(),
            model=model if model is not None else openai_model(),
            tools=self.tools,
            session_id=session_id,
            system_message=self.system_message,
            expander=self.expander,
            settings=openai_settings(),
        )
        self.extraction = ExtractionClient(session_id=extraction_session_id or self.agent.session_id)
        self.decision = DecisionClient(session_id=decision_session_id or self.agent.session_id)

    def _build_system_message(self) -> str:
        """Compose the system message passed to the agent.

        A base prompt describing the agent, its tools and the working
        directory, extended with the workdir's `AGENTS.md` (wrapped in
        `<file path="AGENTS.md">` tags) and, when a `.agents/skills` directory
        is present, a `<skills>` section listing each skill with its
        `SKILL.md` description.
        """
        tool_names = ", ".join(tool.name for tool in self.tools)
        system_content = f"You are a helpful AI agent harness that can accomplish tasks using the tools provided to you ({tool_names}). Your current working directory is {self.workdir}; relative paths are resolved against it. Use the tools as needed, reason about their results, and give a clear final answer when the task is complete."

        agents_md = self.workdir / "AGENTS.md"

        if agents_md.is_file():
            system_content += f'\n\n<file path="AGENTS.md">\n{agents_md.read_text(encoding="utf-8").strip()}\n</file>'

        skills_section = _render_skills_section(self.workdir)

        if skills_section is not None:
            system_content += f"\n\n{skills_section}"

        return system_content

    async def print_conversation(self) -> None:
        """Render the conversation setup without running the agent (no LLM call).

        Prints the tools tree, then the system message, exactly as they would
        be sent to the LLM. Called once at session start by the CLI, in every
        mode; `run` and `chat` then skip printing the tools tree because it
        has already been shown.
        """
        if not self._tools_printed:
            await print_tools(self.tools)
            self._tools_printed = True

        await print_message({"role": "system", "content": self.system_message})

    async def run_module(self, text: str, module_path: str | None = None) -> ModuleOutcome:
        """Run a module given as text and report how it ended.

        `text`'s first non-blank line is the `/module` header. The module is
        the turn's user message: it is printed and injected into the
        conversation as-is (the LLM never evaluates it — the harness parses
        it to s-expressions and runs them). `module_path`, when the module
        came from a file, is shown on the `module started` marker. The
        execution log is framed by `module started` and `module finished`
        markers; the synthetic assistant turn (the final data stack) is
        recorded right after the module finished. Returns the outcome:
        `finished` when the module ran to completion, `interrupted` when the
        user pressed ESC, `stopped` for every other stop reason (parse
        error, model failure, detected infinite loop); each is reported
        before returning.
        """
        user_message: dict[str, Any] = {"role": "user", "content": text}
        await print_message(user_message)
        await self.agent.add_message(user_message)

        try:
            module = Module.parse(text)
        except ModuleError as exc:
            console.print(f"[red]module stopped:[/] {escape(str(exc))}")
            return ModuleOutcome.stopped

        console_state.role_start()
        origin = f' (file "{module_path}")' if module_path is not None else ""
        console.print(f"[{TOOL_CONTENT_STYLE}]module started{origin}[/]")

        runner = ModuleRunner(agent=self.agent, extraction=self.extraction, decision=self.decision)

        try:
            await runner.run(module.statements)
        except ModuleInterrupted:
            console.print("[yellow]module interrupted:[/] stopped by user (ESC)")
            console_state.end_section()
            return ModuleOutcome.interrupted
        except (ModuleError, ModelError, AgentError) as exc:
            console.print(f"[red]module stopped:[/] {escape(str(exc))}")
            console_state.end_section()
            return ModuleOutcome.stopped

        console.print(f"[{TOOL_CONTENT_STYLE}]module finished[/]")
        console_state.end_section()

        await runner.record_turn()

        return ModuleOutcome.finished

    async def close(self) -> None:
        """Close the agent (and its OpenAI client)."""
        await self.agent.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: type[BaseException] | None, exc_value: BaseException | None, exc_traceback: TracebackType | None) -> None:
        await self.close()

    async def run(self, messages: list[Any]) -> list[Any]:
        """Run the agent on `messages` (a one-shot conversation).

        The original messages are passed to the agent untouched: the agent's
        original conversation keeps them exactly as typed (precise history),
        and the agent expands each user message exactly once, at insertion
        time, into the expanded conversation it sends to the LLM. The tools
        tree and the messages are printed, then the agent's tool loop runs;
        the resulting original conversation is returned.
        """
        if not self._tools_printed:
            await print_tools(self.tools)
            self._tools_printed = True

        for message in messages:
            if isinstance(message, dict):
                await print_message(message)

        return await self.agent.run(messages)

    async def turn(self) -> bool:
        """One interactive turn: read a user message and run the agent on it.

        Prints a `user:` label, then opens a prompt_toolkit editor on the next
        line (multi-line input, pasted multi-line text, no history; ENTER
        submits, Ctrl+J inserts a newline, Ctrl+C clears the input). The
        original typed text is passed to the agent: its original conversation
        keeps the text exactly as typed, and the agent expands it exactly once,
        at insertion time, into the expanded conversation it sends to the LLM.
        Returns False on empty input or EOF (Ctrl-D), which ends the session
        cleanly.
        """
        text = await self._read_user_input()

        if text is None:
            return False

        if is_module(text):
            # A module message: run it as a module — recorded as the turn's
            # user message plus the synthetic assistant answer — then offer
            # the next message.
            await self.run_module(text)
            return True

        await self.agent.run([{"role": "user", "content": text}])
        return True

    async def chat(self) -> None:
        """Interactive session: run turns (prompt, agent loop) until the input ends.

        The tools tree is printed once, at the start (skipped when `run` or
        `print_conversation` has already printed it); after each assistant
        final answer the input is offered again, until EOF (Ctrl-D) ends the
        session cleanly.
        """
        if not self._tools_printed:
            await print_tools(self.tools)
            self._tools_printed = True

        while await self.turn():
            pass

    def _input_key_bindings(self) -> KeyBindings:
        """Custom key bindings for the inline user input editor.

        Ctrl+J inserts a newline (the default binding submits the prompt), and
        Ctrl+C clears the current input (the default binding aborts the prompt).
        """
        kb = KeyBindings()

        @kb.add("c-j")
        def _insert_newline(event: KeyPressEvent) -> None:
            event.current_buffer.newline()

        @kb.add("c-c")
        def _clear_input(event: KeyPressEvent) -> None:
            event.current_buffer.reset()

        return kb

    async def _read_user_input(self) -> str | None:
        """Prompt for an inline user message on the terminal.

        Prints a `user:` label (user role color) on its own line, then opens a
        prompt_toolkit editor on the next line with no prefix: ENTER submits,
        Ctrl+J inserts a newline, Ctrl+C clears the current input, multi-line
        text can be typed or pasted from other apps, no history is kept.
        Returns the typed text, or None on empty input or EOF (Ctrl-D), which
        ends the session cleanly.
        The synchronous prompt_toolkit API is run in a worker thread
        (`asyncio.to_thread`) because it starts its own event loop and cannot run
        in ours.
        """
        session = PromptSession(key_bindings=self._input_key_bindings())

        while True:
            console_state.role_start()
            console.print(f"[{ROLE_STYLES['user']}]user:[/]")

            try:
                text = await asyncio.to_thread(session.prompt)
            except EOFError:
                return None

            except KeyboardInterrupt:
                # A real SIGINT (Ctrl+C itself is bound to clear the input);
                # re-prompt for a fresh input.
                console.print()
                continue

            if not text:
                return None

            if text.strip():
                return text


async def demo0():
    """One-shot: the harness runs a single task through the agent."""
    async with Harness(session_id=str(uuid4())) as harness:
        await harness.run(
            [
                {
                    "role": "user",
                    "content": "Create Fibonacci sequence generator in python in /tmp dir",
                }
            ]
        )


async def demo1():
    """One-shot with `/skill:` invocations (expanded by the harness)."""
    async with Harness(session_id=str(uuid4())) as harness:
        await harness.run(
            [
                {
                    "role": "user",
                    "content": """\
Read @demo1.py and analyze.
/skill:websearch byterefinery x github website company
Analyze /skill:webfetch https://byterefinery.com
            """,
                }
            ]
        )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(description="Agent harness: local tools (read, write, edit, bash), skills and an interactive session loop.")
    parser.add_argument(
        "-d",
        "--directory",
        metavar="DIR",
        help="working directory for all tool operations; must exist (default: current directory)",
    )
    parser.add_argument(
        "-ni",
        "--no-interactive",
        action="store_true",
        help="non-interactive mode: run the -p/--prompt message once and exit; without -p/--prompt, render the conversation (system message) and exit",
    )
    parser.add_argument(
        "-i",
        "--interactive",
        action="store_true",
        help="interactive mode: after running the -p/--prompt message or the module, enter the interactive session loop",
    )
    parser.add_argument(
        "-p",
        "--prompt",
        metavar="MSG",
        help="first user message; with -ni/--no-interactive it is the only turn, otherwise the interactive session starts with it",
    )
    parser.add_argument(
        "-f",
        "--file",
        metavar="FILE",
        help="read the first user message from FILE (a module is run and the process exits with its status, unless -i/--interactive enters the session loop; otherwise simple text); same modes as -p/--prompt",
    )
    parser.add_argument(
        "-sid",
        "--session-id",
        metavar="ID",
        help="session id sent as the main LLM's x-session-affinity header (default: $AGENT_SESSION_ID if set, else a random UUID); a stable id keeps server-side model affinity across runs",
    )
    parser.add_argument(
        "-esid",
        "--extraction-session-id",
        metavar="ID",
        help="session id sent with the extraction LLM's requests (default: the main session id)",
    )
    parser.add_argument(
        "-dsid",
        "--decision-session-id",
        metavar="ID",
        help="session id sent with the decision model's requests (default: the main session id)",
    )
    parser.add_argument(
        "prog",
        nargs="?",
        metavar="PROG",
        help="agent module (.m file) to run and exit (non-interactive unless -i/--interactive is given); the path is resolved against the current directory, then the -d working directory",
    )
    return parser.parse_args(argv)


async def main() -> None:
    args = parse_args()

    workdir: Path | None = None
    invocation_cwd = Path.cwd()

    if args.directory is not None:
        workdir = Path(args.directory).expanduser().resolve()

        if not workdir.is_dir():
            console.print(f"[red]error:[/] not a directory: {escape(args.directory)}")
            raise SystemExit(1)

        os.chdir(workdir)

    # The main LLM's session id: an explicit --session-id, else $AGENT_SESSION_ID
    # (a stable id keeps server-side model affinity across runs), else a random
    # UUID. Passing it explicitly keeps the agent from generating (and warning
    # about) its own.
    session_id = args.session_id or os.getenv("AGENT_SESSION_ID") or str(uuid4())
    extraction_session_id = args.extraction_session_id or session_id
    decision_session_id = args.decision_session_id or session_id

    # Always print the current working directory and every model's session id.
    console.print(f"[yellow]working directory:[/] {escape(str(Path.cwd()))}")
    console.print(f"[yellow]session id:[/] {session_id}")
    console.print(f"[yellow]extraction session id:[/] {extraction_session_id}")
    console.print(f"[yellow]decision session id:[/] {decision_session_id}")
    # The banners are non-role output; mark them so the next role block
    # (tools:) gets its separating blank line like any other.
    console_state.line_ended()

    # The harness owns the working directory: it looks for `AGENTS.md` and
    # `.agents/skills` inside it to compose the system message and the skill
    # expansions. Pass it explicitly rather than relying on the process cwd.
    async with Harness(workdir=workdir, session_id=session_id, extraction_session_id=extraction_session_id, decision_session_id=decision_session_id) as harness:
        # Render the conversation (system message) in every mode, before any
        # turn runs.
        await harness.print_conversation()

        if args.prompt is not None and args.file is not None:
            console.print("[red]error:[/] -p/--prompt and -f/--file are mutually exclusive")
            raise SystemExit(1)

        if args.interactive and args.no_interactive:
            console.print("[red]error:[/] -i/--interactive and -ni/--no-interactive are mutually exclusive")
            raise SystemExit(1)

        if args.prog is not None:
            if args.prompt is not None or args.file is not None:
                console.print("[red]error:[/] a module file is mutually exclusive with -p/--prompt and -f/--file")
                raise SystemExit(1)

            module_path: Path | None = None
            bases = [invocation_cwd]

            if workdir is not None and workdir != invocation_cwd:
                bases.append(workdir)

            for base in bases:
                candidate = Path(args.prog).expanduser()

                if not candidate.is_absolute():
                    candidate = base / candidate

                if candidate.is_file():
                    module_path = candidate
                    break

            if module_path is None:
                console.print(f"[red]error:[/] module file not found: {escape(args.prog)}")
                raise SystemExit(1)

            try:
                module_text = module_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                console.print(f"[red]error:[/] cannot read module file: {escape(str(exc))}")
                raise SystemExit(1)

            outcome = await harness.run_module(module_text, module_path=str(module_path))

            if not args.interactive:
                raise SystemExit(0 if outcome is ModuleOutcome.finished else 1)

            # With -i, fall through to the interactive loop below.

        prompt_text: str | None = None

        if args.prompt is not None:
            prompt_text = args.prompt

        elif args.file is not None:
            prompt_file: Path | None = None
            bases = [invocation_cwd]

            if workdir is not None and workdir != invocation_cwd:
                bases.append(workdir)

            for base in bases:
                candidate = Path(args.file).expanduser()

                if not candidate.is_absolute():
                    candidate = base / candidate

                if candidate.is_file():
                    prompt_file = candidate
                    break

            if prompt_file is None:
                console.print(f"[red]error:[/] prompt file not found: {escape(args.file)}")
                raise SystemExit(1)

            try:
                prompt_text = prompt_file.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                console.print(f"[red]error:[/] cannot read prompt file: {escape(str(exc))}")
                raise SystemExit(1)

            if not prompt_text.strip():
                console.print(f"[red]error:[/] prompt file is empty: {escape(args.file)}")
                raise SystemExit(1)

        if prompt_text is not None:
            if is_module(prompt_text):
                outcome = await harness.run_module(prompt_text, module_path=str(prompt_file))

                if not args.interactive:
                    # Without -i, a module run is one-shot and non-interactive:
                    # exit with a status code instead of offering the input loop.
                    if outcome is ModuleOutcome.finished:
                        raise SystemExit(0)

                    if outcome is ModuleOutcome.interrupted:
                        raise SystemExit(130)

                    raise SystemExit(1)
                # With -i, fall through to the interactive loop below.
            else:
                await harness.run([{"role": "user", "content": prompt_text}])

        if args.no_interactive:
            return

        await harness.chat()


if __name__ == "__main__":
    # logging.basicConfig(
    #     level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    # )
    asyncio.run(main())
