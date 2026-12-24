"""PreToolUse hook that refuses commands which would publish or damage the user's work.

This is a safety net against mistakes, not a security boundary.

Run as ``python -m tools.command_guard [--unattended]`` with the hook's JSON on stdin.
Exit status 0 allows the tool call; 2 refuses it, with the reason on stderr.
"""

import json
import os
import re
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

SHELLS = {"sh", "bash", "zsh", "dash"}
KEYWORDS = {"if", "then", "else", "elif", "while", "until", "do", "!", "{", "}", "coproc"}
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
ASSIGNMENT = re.compile(r"^[A-Za-z_]\w*(\[[^\]]*\])?\+?=")

# Wrapper programs, mapped to their options that take a separate value.
WRAPPERS: dict[str, set[str]] = {
    "env": {"-u", "-C", "--unset", "--chdir"},
    "command": set(),
    "builtin": set(),
    "exec": {"-a"},
    "nohup": set(),
    "nice": {"-n", "--adjustment"},
    "time": {"-o", "-f", "--output", "--format"},
    "timeout": {"-s", "-k", "--signal", "--kill-after"},
    "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
    "sudo": {"-u", "-g", "-h", "-p", "-C", "-D", "-r", "-t", "-U", "-R", "-T",
             "--user", "--group", "--host", "--prompt", "--chdir"},
    "xargs": {"-I", "-n", "-P", "-L", "-d", "-E", "-a", "-s", "--max-args", "--max-procs",
              "--delimiter", "--arg-file", "--max-chars"},
}

GIT_VALUE_OPTIONS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix",
                     "--config-env"}
DOCKER_VALUE_OPTIONS = {"-H", "--host", "-c", "--context", "--config", "-l", "--log-level"}
# Git subcommands whose operands name paths, and their options that take a separate value:
# short option letters, then long options.
PATH_COMMANDS: dict[str, tuple[str, set[str]]] = {
    "add": ("", {"--chmod", "--pathspec-from-file"}),
    "commit": ("mFCct", {"--message", "--file", "--author", "--date", "--reuse-message",
                         "--reedit-message", "--template", "--trailer", "--fixup", "--squash",
                         "--cleanup", "--pathspec-from-file"}),
    "checkout": ("bB", {"--orphan", "--conflict", "--pathspec-from-file"}),
    "switch": ("cC", {"--create", "--force-create", "--orphan", "--conflict"}),
    "restore": ("s", {"--source", "--conflict", "--pathspec-from-file"}),
    "rm": ("", {"--pathspec-from-file"}),
    "mv": ("", set()),
}
# Short options whose value can only be attached, so it is not read as more options.
ATTACHED_VALUES = {"commit": "Su"}
PROTECTED_PATHS = (".devcontainer", ".shared")
NOT_LITERAL = re.compile(r"[$*?\[`]|\{[^}]*(,|\.\.)[^}]*\}")
BROAD_ADVICE = "name the files, or use git -C DIR for another repository."


@dataclass
class Command:
    """One simple command found in a shell text."""

    pipeline: int
    scope: tuple[int, ...] = ()
    words: list[str] = field(default_factory=list)
    documents: list[str] = field(default_factory=list)


class _Parser:
    """Split shell text into simple commands, including those inside substitutions."""

    def __init__(self, text: str) -> None:
        self.text = text.replace("\\\n", "")
        self.pos = 0
        self.commands: list[Command] = []
        self.pipelines = 0
        self.scopes = 0

    def _peek(self, offset: int = 0) -> str:
        index = self.pos + offset
        return self.text[index] if index < len(self.text) else ""

    def parse(self, closer: str = "", scope: tuple[int, ...] = ()) -> None:
        """Parse commands until the end of the text or the ``closer`` character."""
        self.pipelines += 1
        command = Command(self.pipelines, scope)
        word: list[str] | None = None
        redirect = ""
        heredocs: list[tuple[str, bool, Command]] = []

        def end_word() -> None:
            nonlocal word, redirect
            if word is None:
                return
            value = "".join(word)
            if redirect in ("<<", "<<-"):
                heredocs.append((value, redirect == "<<-", command))
            elif redirect == "<<<":
                command.documents.append(value)
            elif not redirect:
                command.words.append(value)
            word, redirect = None, ""

        def end_command(new_pipeline: bool = True) -> None:
            nonlocal command, redirect
            end_word()
            redirect = ""
            self.commands.append(command)
            if new_pipeline:
                self.pipelines += 1
                command = Command(self.pipelines, scope)
            else:
                command = Command(command.pipeline, scope)

        while self.pos < len(self.text):
            char = self._peek()
            if char == closer:
                self.pos += 1
                end_command()
                return
            if char in " \t":
                end_word()
                self.pos += 1
            elif char == "\n":
                # A newline straight after a pipe continues the pipeline.
                end_word()
                if command.words:
                    end_command()
                self.pos += 1
                for delimiter, strip_tabs, owner in heredocs:
                    owner.documents.append(self._heredoc(delimiter, strip_tabs))
                heredocs.clear()
            elif char == "#" and word is None:
                newline = self.text.find("\n", self.pos)
                self.pos = len(self.text) if newline < 0 else newline
            elif char in "<>" or (char == "&" and self._peek(1) == ">"):
                if self._peek(1) == "(":
                    end_word()
                    self.pos += 2
                    self._nested(scope)
                    continue
                if word is not None and "".join(word).isdigit():
                    word = None
                end_word()
                match = re.compile(r"<<<|<<-|<<|&>>|&>|>>|>&|<&|<>|>\||<|>").match(
                    self.text, self.pos)
                redirect = match.group()
                self.pos = match.end()
            elif char in ";&|()":
                if char == "(":
                    end_command()
                    self.pos += 1
                    self._nested(scope)
                    continue
                piped = char == "|" and self._peek(1) != "|"
                end_command(new_pipeline=not piped)
                self.pos += 2 if self._peek(1) == char or (piped and self._peek(1) == "&") else 1
            else:
                if word is None:
                    word = []
                word.append(self._word_part(scope))

        if closer:
            raise ValueError(f"missing {closer}")
        end_command()

    def _nested(self, scope: tuple[int, ...]) -> None:
        """Parse a subshell or substitution, which is a level of its own."""
        self.scopes += 1
        self.parse(")", (*scope, self.scopes))

    def _word_part(self, scope: tuple[int, ...]) -> str:
        """Consume one quoted string, escape, substitution or plain character."""
        char = self._peek()
        if char == "\\":
            self.pos += 2
            return self.text[self.pos - 1:self.pos]
        if char == "'":
            end = self.text.index("'", self.pos + 1)
            value = self.text[self.pos + 1:end]
            self.pos = end + 1
            return value
        if char == "$" and self._peek(1) == "'":
            match = re.compile(r"\$'((?:\\.|[^'\\])*)'", re.DOTALL).match(self.text, self.pos)
            if match is None:
                raise ValueError("unterminated quote")
            self.pos = match.end()
            return match.group(1)
        if char == '"':
            return self._double_quoted(scope)
        if char == "$" and self._peek(1) == "(":
            self.pos += 2
            self._nested(scope)
            return "$()"
        if char == "`":
            return self._backticks(scope)
        self.pos += 1
        return char

    def _double_quoted(self, scope: tuple[int, ...]) -> str:
        self.pos += 1
        parts: list[str] = []
        while self.pos < len(self.text):
            char = self._peek()
            if char == '"':
                self.pos += 1
                return "".join(parts)
            if char == "\\" and self._peek(1) in ('"', "\\", "$", "`"):
                parts.append(self._peek(1))
                self.pos += 2
            elif char == "`" or (char == "$" and self._peek(1) == "("):
                parts.append(self._word_part(scope))
            else:
                parts.append(char)
                self.pos += 1
        raise ValueError("unterminated quote")

    def _backticks(self, scope: tuple[int, ...]) -> str:
        match = re.compile(r"`((?:\\.|[^`\\])*)`", re.DOTALL).match(self.text, self.pos)
        if match is None:
            raise ValueError("unterminated backtick")
        self.pos = match.end()
        inner = _Parser(match.group(1).replace("\\`", "`"))
        inner.pipelines, inner.scopes = self.pipelines, self.scopes + 1
        inner.parse(scope=(*scope, inner.scopes))
        self.commands.extend(inner.commands)
        self.pipelines, self.scopes = inner.pipelines, inner.scopes
        return "$()"

    def _heredoc(self, delimiter: str, strip_tabs: bool) -> str:
        """Consume a heredoc body up to its delimiter line."""
        lines: list[str] = []
        while self.pos < len(self.text):
            end = self.text.find("\n", self.pos)
            end = len(self.text) if end < 0 else end
            line = self.text[self.pos:end]
            self.pos = end + 1
            if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                break
            lines.append(line)
        return "\n".join(lines)


def split_commands(text: str) -> list[Command]:
    """Return the simple commands in ``text``; raise ValueError if quoting is broken."""
    parser = _Parser(text)
    parser.parse()
    return [command for command in parser.commands if command.words or command.documents]


def _skip_options(words: Sequence[str], value_options: set[str]) -> int:
    """Return the index of the first word that is neither an option nor an option's value."""
    index = 0
    while index < len(words) and words[index].startswith(("-", "+")) and words[index] != "-":
        option = words[index]
        index += 1
        if option == "--":
            break
        if option.startswith("--"):
            index += option in value_options
            continue
        # In a cluster such as -Eu, the first value option takes the rest or the next word.
        for position, letter in enumerate(option[1:], start=1):
            if f"-{letter}" in value_options:
                index += position == len(option) - 1
                break
    return index


def _unwrap(words: list[str]) -> list[str]:
    """Drop keywords, assignments and wrapper programs from the front of a command."""
    while words:
        name = os.path.basename(words[0])
        if words[0] in KEYWORDS or ASSIGNMENT.match(words[0]):
            words = words[1:]
        elif name in WRAPPERS:
            rest = words[1:]
            if name == "env":
                for index, option in enumerate(rest):
                    if option in ("-S", "--split-string") and index + 1 < len(rest):
                        return ["eval", *rest[index + 1:]]
            if name == "command" and rest[:1] in (["-v"], ["-V"]):
                return []
            words = rest[_skip_options(rest, WRAPPERS[name]):]
            if name == "timeout":
                words = words[1:]
        else:
            break
    return words


def _is_within(path: str, directory: str) -> bool:
    return path == directory or path.startswith(directory + os.sep)


def _resolve(base: str, path: str) -> str:
    return os.path.realpath(os.path.join(base, path))


def _split_args(
    args: list[str], subcommand: str
) -> tuple[set[str], list[str], list[str] | None]:
    """Split a git subcommand's arguments into options, operands and the words after ``--``.

    Short options are reported one letter at a time, and option values are dropped. The last
    item is None if there is no ``--``.
    """
    short_values, long_values = PATH_COMMANDS[subcommand]
    options: set[str] = set()
    operands: list[str] = []
    words = iter(args)
    for word in words:
        if word == "--":
            return options, operands, list(words)
        if word.startswith("--"):
            name = word.partition("=")[0]
            options.add(name)
            if word in long_values:
                next(words, None)
        elif word.startswith("-") and word != "-":
            for position, letter in enumerate(word[1:], start=1):
                options.add(f"-{letter}")
                if letter in short_values:
                    if position == len(word) - 1:
                        next(words, None)
                    break
                if letter in ATTACHED_VALUES.get(subcommand, ""):
                    break
        else:
            operands.append(word)
    return options, operands, None


class _Guard:
    """Apply the refusal rules to the commands of one tool call."""

    def __init__(self, unattended: bool, cwd: str, root: str) -> None:
        self.unattended = unattended
        self.cwd = os.path.realpath(cwd)
        self.root = os.path.realpath(root)

    def check_text(self, text: str, directory: str) -> str | None:
        """Return the reason for refusing shell ``text``, or None to allow it."""
        try:
            commands = split_commands(text)
        except (ValueError, RecursionError):
            return self._check_unparsed(text)
        shell_pipelines = {
            command.pipeline for command in commands
            if (words := _unwrap(command.words)) and os.path.basename(words[0]) in SHELLS
        }
        pipelines = Counter(command.pipeline for command in commands)
        directories: dict[tuple[int, ...], str] = {(): directory}
        for command in commands:
            here = next(directories[command.scope[:length]]
                        for length in range(len(command.scope), -1, -1)
                        if command.scope[:length] in directories)
            reason = self._check_command(command, here)
            if reason is None and command.pipeline in shell_pipelines:
                reason = next(filter(None, (self.check_text(document, here)
                                            for document in command.documents)), None)
            if reason:
                return reason
            words = _unwrap(command.words)
            # A cd inside a pipeline runs in a subshell and moves nothing.
            if words and words[0] in ("cd", "pushd", "popd") and pipelines[command.pipeline] == 1:
                directories[command.scope] = self._change_directory(words, here)
        return None

    def _change_directory(self, words: list[str], directory: str) -> str:
        """Return where ``cd`` leads, or the project root if the target is not literal."""
        targets = [word for word in words[1:] if word == "-" or not word.startswith("-")]
        if words[0] == "popd" or len(targets) != 1 or targets[0] == "-":
            return self.root
        return self._target(directory, targets[0])

    def _target(self, directory: str, path: str) -> str:
        """Resolve a directory argument, taking a non-literal one to be the project root."""
        path = os.path.expanduser(path)
        return self.root if NOT_LITERAL.search(path) else _resolve(directory, path)

    def _check_unparsed(self, text: str) -> str | None:
        """Refuse broken shell text only if it names a refused program and subcommand."""
        words = [os.path.basename(word) for word in re.split(r"[\s'\"`;&|()<>$]+", text) if word]
        for program, subcommand in zip(words, words[1:]):
            refused = program == "git" and subcommand in ("push", "send-pack")
            if self.unattended:
                refused = refused or (
                    program == "git" and _is_within(self.cwd, self.root)
                    and subcommand in ("merge", "pull", "rebase", "stash", "clean")
                ) or (program, subcommand) in {
                    ("twine", "upload"), ("npm", "publish"), ("pnpm", "publish"),
                    ("yarn", "publish"), ("uv", "publish"), ("poetry", "publish"),
                    ("cargo", "publish"), ("docker", "push"),
                }
            if refused:
                return (f"Refused '{program} {subcommand}' in a command with unreadable quoting:"
                        " leave that step to the user, or fix the quoting.")
        return None

    def _check_command(self, command: Command, directory: str) -> str | None:
        words = _unwrap(command.words)
        if not words:
            return None
        program, args = os.path.basename(words[0]), words[1:]
        if program in SHELLS:
            index = _skip_options(args, {"-o", "-O"})
            if any(re.fullmatch(r"-\w*c\w*", option) for option in args[:index]):
                return self.check_text(args[index], directory) if index < len(args) else None
            return None
        if program == "eval":
            return self.check_text(" ".join(args), directory)
        if program == "git":
            return self._check_git(args, directory)
        if not self.unattended:
            return None
        if program == "gh":
            return self._check_gh(args)
        if program in ("agy", "gemini"):
            return f"Refused {program}: use Claude models only."
        if program == "docker":
            return self._check_docker(args, command.documents)
        positional = args[_skip_options(args, set()):]
        runs_twine = (
            program == "twine"
            or (re.fullmatch(r"python[\d.]*", program)
                and any(pair == ("-m", "twine") for pair in zip(args, args[1:])))
            or ((program == "uvx" or (program == "uv" and "run" in positional[:2]))
                and any(re.match(r"(.*/)?twine($|[@=])", word) for word in args))
        )
        publishes = (
            (runs_twine and "upload" in args)
            or (program in ("npm", "pnpm", "yarn", "uv", "poetry", "cargo")
                and positional[:1] == ["publish"])
        )
        if publishes:
            tool = "twine" if runs_twine else program
            return f"Refused publishing with {tool}: leave releases to the user."
        return None

    def _check_git(self, args: list[str], directory: str) -> str | None:
        index = _skip_options(args, GIT_VALUE_OPTIONS)
        for position, option in enumerate(args[:index]):
            if option == "-C" and position + 1 < index:
                directory = self._target(directory, args[position + 1])
        if index >= len(args):
            return None
        subcommand, rest = args[index], args[index + 1:]
        if subcommand in ("push", "send-pack") or (subcommand == "subtree" and "push" in rest):
            return f"Refused git {subcommand}: commit locally and leave pushing to the user."
        if not self.unattended or not _is_within(directory, self.root):
            return None
        if (subcommand in ("merge", "pull", "rebase", "clean")
                or (subcommand == "stash" and rest[:1] != ["list"])):
            return f"Refused git {subcommand}: commit your own files on the current branch."
        if subcommand == "reset" and "--hard" in rest:
            return "Refused git reset --hard: restore or revert only your own files by name."
        if subcommand not in PATH_COMMANDS:
            return None
        options, operands, after = _split_args(rest, subcommand)
        if subcommand == "add" and options & {"-A", "-u", "--all", "--update"}:
            return f"Refused adding everything: {BROAD_ADVICE}"
        if subcommand == "commit" and options & {"-a", "--all"}:
            return f"Refused git commit --all: {BROAD_ADVICE}"
        if ((subcommand == "checkout" and options & {"-f", "--force"})
                or (subcommand == "switch"
                    and options & {"-f", "--force", "--discard-changes"})):
            return f"Refused forced git {subcommand}: it discards uncommitted edits."
        if subcommand != "switch":
            # With --, the operands of checkout and restore before it name a revision.
            paths = [*operands, *(after or [])]
            if subcommand in ("checkout", "restore") and after is not None:
                paths = after
            for path in paths:
                if self._touches_protected(directory, path):
                    return (f"Refused git {subcommand} of {path}: it may take in or discard the"
                            f" user's edits; {BROAD_ADVICE}")
        if subcommand == "switch" or (subcommand == "checkout" and after is None):
            return self._check_branch(rest, operands)
        return None

    def _touches_protected(self, directory: str, path: str) -> bool:
        """Say whether a pathspec is, is inside or holds a protected path, or is not literal."""
        if path.startswith(":") or NOT_LITERAL.search(path):
            return True
        target = _resolve(directory, os.path.expanduser(path))
        return any(_is_within(target, item) or _is_within(item, target)
                   for item in (_resolve(self.root, name) for name in PROTECTED_PATHS))

    @staticmethod
    def _check_branch(args: list[str], operands: list[str]) -> str | None:
        target = operands[:1]
        for position, word in enumerate(args[:-1]):
            if word in ("-b", "-B", "-c", "-C", "--create", "--force-create", "--orphan"):
                target = [args[position + 1]]
        if target and target[0] in ("main", "master"):
            return f"Refused switching to {target[0]}: stay on the working branch."
        return None

    @staticmethod
    def _check_gh(args: list[str]) -> str | None:
        positional = args[_skip_options(args, {"-R", "--repo"}):]
        if not positional:
            return None
        if positional[0] == "api":
            method = "GET"
            for position, word in enumerate(positional):
                if word in ("-X", "--method"):
                    method = "".join(positional[position + 1:position + 2])
                elif word.startswith("--method="):
                    method = word.partition("=")[2]
                elif word.startswith("-X"):
                    method = word[2:].lstrip("=")
                if (word.startswith(("-f", "-F", "--field", "--raw-field", "--input"))
                        or method.upper() != "GET"):
                    return "Refused gh api write: only plain GET requests are allowed."
            return None
        names = [word for word in positional if not word.startswith("-")][:2]
        if names == ["auth", "status"]:
            return None
        if {"view", "list", "status", "diff", "checks", "search"} & set(names):
            return None
        return "Refused gh: only read-only subcommands such as view or list are allowed."

    @staticmethod
    def _check_docker(args: list[str], documents: list[str]) -> str | None:
        if any(word in ("--privileged", "--privileged=true") for word in args):
            return "Refused docker --privileged: run the container without it."
        if any("docker.sock" in word or "docker-host.sock" in word
               for word in (*args, *documents)):
            return "Refused docker command using the Docker socket: do not expose it."
        positional = args[_skip_options(args, DOCKER_VALUE_OPTIONS):]
        if (positional[:1] == ["push"] or positional[:2] == ["image", "push"]
                or (positional[:2] == ["buildx", "build"] and "--push" in positional)):
            return "Refused docker push: leave publishing to the user."
        return None


def check(data: object, unattended: bool, root: str | None = None) -> str | None:
    """Return why the hook input ``data`` must be refused, or None to allow it.

    Raise ValueError if ``data`` is not a well-formed hook input.
    """
    if not isinstance(data, dict):
        raise ValueError("input is not an object")
    tool, tool_input = data.get("tool_name"), data.get("tool_input")
    if not isinstance(tool, str) or not isinstance(tool_input, dict):
        raise ValueError("tool_name or tool_input is missing")
    cwd = data.get("cwd") or os.getcwd()
    if not isinstance(cwd, str):
        raise ValueError("cwd is not a string")
    guard = _Guard(unattended, cwd, root or project_root(cwd))
    if tool == "Bash":
        command = tool_input.get("command")
        if not isinstance(command, str):
            raise ValueError("command is missing")
        return guard.check_text(command, guard.cwd)
    if tool not in EDIT_TOOLS or not unattended:
        return None
    path = tool_input.get("file_path") or tool_input.get("notebook_path")
    if not isinstance(path, str):
        raise ValueError("file_path is missing")
    target = _resolve(guard.cwd, path)
    protected = (*PROTECTED_PATHS, ".claude",
                 "src/tools/command_guard.py", "scripts/unattended-run.sh")
    for name in protected:
        if _is_within(target, _resolve(guard.root, name)):
            return f"Refused editing {name}: it is protected; leave that change to the user."
    return None


def project_root(cwd: str) -> str:
    """Return CLAUDE_PROJECT_DIR, else the directory above ``cwd`` holding .git, else ``cwd``."""
    if configured := os.environ.get("CLAUDE_PROJECT_DIR"):
        return configured
    start = Path(cwd).resolve()
    return str(next((path for path in (start, *start.parents) if (path / ".git").exists()), start))


def main(argv: Sequence[str] | None = None) -> int:
    """Run the hook on stdin and return its exit status."""
    args = sys.argv[1:] if argv is None else argv
    try:
        reason = check(json.load(sys.stdin), "--unattended" in args)
    except ValueError as error:
        reason = f"Refused: malformed hook input ({type(error).__name__})."
    if reason:
        print(" ".join(reason.split()), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
