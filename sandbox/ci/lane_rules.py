"""Which CI jobs are made only of steps known to stay inside their own container.

An allow-list. Every action, every command of every ``run`` step and every script
those commands start must be known here; ``check_job`` raises ``Doubt`` for all else.
What it cannot see is in docs/decisions/0021-ci-cells-side-by-side.md.
"""
from __future__ import annotations

import json
import os
import re
import shlex
from pathlib import Path


class Doubt(Exception):
    """Something this module does not know to be safe."""


_SETUP = r"actions/setup-(?:node|python|go|java)|pnpm/action-setup"
_ACTIONS = re.compile(rf"(?:actions/(?:checkout|cache)|{_SETUP}|shivammathur/setup-php)"
                      r"@[A-Za-z0-9_.-]+")
# The host's container engine, and the cell's WordPress site, whose port is open on the host only.
_HOST = re.compile(
    r"\b(?:docker|podman|nerdctl|buildah)(?:-compose)?\s+(?:compose|run|exec|build|buildx|up|start|pull|ps|info|cp)\b"
    r"|[\"'`/](?:docker|podman|nerdctl|buildah)(?:-compose)?[\"'`\s]|docker\.sock|DOCKER_HOST|testcontainers"
    r"|dockerode|host\.docker\.internal|\bwp-env\b|WP_BASE_URL|SANDBOX_INSTANCE", re.I)
_LOCAL = re.compile(r"\blocalhost\b|\b127\.\d|\b0\.0\.0\.0\b|::1\b|\b172\.17\.", re.I)
# Variables that change which program or script a known command starts.
_STEERING = re.compile(r"(?:PATH|ENV|BASH_ENV|NODE_OPTIONS|NODE_PATH|COMPOSER|npm_config_\w+)$", re.I)
_ASSIGNMENT = re.compile(r"([A-Za-z_]\w*)\+?=")
_KEYWORDS = {"if", "then", "elif", "else", "while", "until", "do", "done", "fi", "!", "{", "}", "time"}
# Commands that read and write files and text, or act on this shell alone.
_PLAIN = set("""[ [[ test true false : echo printf cat head tail grep egrep fgrep sed sort uniq wc tr cut tee ls pwd
    mkdir rm cp mv touch chmod ln dirname basename realpath date sleep exit set export unset read nproc id whoami uname
    hostname diff cmp jq zip unzip gzip gunzip sha256sum md5sum stat du df find for break continue shift local
    apt-get docker-php-ext-install docker-php-ext-enable docker-php-ext-configure""".split())
# Known programs: the names of their config files, and the subcommand they must have.
_TOOLS = {name: ("", None) for name in (
    "tsc", "vue-tsc", "eslint", "prettier", "stylelint", "svelte-check", "esbuild", "phpcs", "phpcbf", "phpstan",
    "psalm", "php-cs-fixer")}
_TOOLS |= {"vitest": ("vite*.config.*", None), "jest": ("jest*.config.*", None), "phpunit": ("phpunit*.xml*", None),
           "pest": ("phpunit*.xml*", None), "vite": ("vite.config.*", "build"),
           "webpack": ("webpack*.config.*", None), "rollup": ("rollup*.config.*", None),
           "playwright": ("", "install"), "playwright-core": ("", "install"), "prisma": ("", "generate")}
_TEST_RUNNERS = {"vitest", "jest", "phpunit", "pest"}
_BIN = re.compile(r"(?:\./)?(?:vendor/bin|node_modules/\.bin)/([A-Za-z0-9_-]+)$")
_NOT_TESTS = re.compile(r"\.|(?:node_modules|vendor|dist|build|e2e|playwright)$")
_IS_TEST = re.compile(r"(?:^|/)(?:tests?|specs?|__tests__)[^/]*/|\.(?:test|spec)\.\w+$|Test\.php$")
_CODE = (".js", ".mjs", ".cjs", ".ts", ".mts", ".jsx", ".tsx", ".php", ".json", ".xml", ".yml", ".yaml", ".dist")
# Options that change neither the folder, the shell nor the packages a package manager works on.
_OPTIONS = set("""-v --version -s --silent -q --quiet -y --yes -n --no-interaction -D --save-dev --no-save --if-present
    --no-audit --no-fund --prefer-offline --legacy-peer-deps --frozen-lockfile --immutable --omit=dev --production
    --prefer-dist --no-progress --no-dev --no-scripts --optimize-autoloader -o --ignore-platform-reqs --strict
    --no-ansi""".split())
_NPM_HOOKS = ("preinstall", "install", "postinstall", "prepublish", "preprepare", "prepare", "postprepare")
_NODE_MODULES = set("""assert buffer crypto events fs fs/promises os path perf_hooks process readline stream
    string_decoder test timers timers/promises url util zlib""".split())
_BUILD_PACKAGES = {"esbuild", "postcss", "rolldown", "rollup", "terser", "typescript", "vite"}
_IMPORT = re.compile(r"(?:\bfrom|\bimport|\b(?:require|import)\s*\()\s*([\"'])(.+?)\1")
_HIDDEN_IMPORT = re.compile(r"\b(?:require|import)\s*\(\s*(?![\"'\s])|\beval\s*\(|\bFunction\s*\(|createRequire"
                            r"|getBuiltinModule|process\.binding")
_PUBLIC_URL = re.compile(r"https://(?:[a-z0-9-]+\.)+(?!localhost|local|internal|test|lan)[a-z]{2,}(?:/|$)", re.I)
_CURL_OPTION = re.compile(r"-[fsSLOo]+$|--(?:fail|silent|show-error|location|output|retry(?:-delay)?)$")
_EXPRESSION = "$GITHUB_EXPRESSION"
_MAX_FILES, _MAX_BYTES = 5000, 1024 * 1024


class _Shell:
    """The simple commands of a script, as lists of words; ``Doubt`` for syntax it does not read."""

    def __init__(self, text: str):
        self.text, self.at, self.commands = text.replace("\\\n", " "), 0, []
        self.block()

    def block(self, closing: str = "") -> None:
        words, word, target = [], None, False  # ``target``: the next word is a redirection's file.
        while self.at <= len(self.text):
            char = self.text[self.at:self.at + 1]
            self.at += 1
            following = self.text[self.at:self.at + 1]
            if char == "#" and word is None:
                self.at = (self.text + "\n").index("\n", self.at)
            elif char in " \t\r\n;&|<>)":  # Also the end of the text, an empty ``char``.
                if char in ("<", ">") and word is not None and word.isdigit():
                    word = None
                if word is not None and not target:
                    words.append(word)
                target, word = target and word is None, None
                if target and char not in (" ", "\t"):
                    raise Doubt("a redirection without a file")
                if char in ("<", ">"):
                    if following == "(" or char == following == "<":
                        raise Doubt("here-documents and process substitution are not read")
                    while self.text[self.at:self.at + 1] in (">", "&", "|"):
                        self.at += 1
                    target = True
                elif char not in (" ", "\t", "\r") and not (char == "&" and following == ">"):
                    if words:
                        self.commands.append(words)
                    words = []
                    if char in ("", ")"):
                        if (char or "") != closing:
                            raise Doubt("unbalanced parentheses")
                        return
            elif char == "(":
                if words or word is not None:
                    raise Doubt("functions and arrays are not read")
                self.block(")")
            elif char == "'":
                end = self.text.index("'", self.at)
                word, self.at = (word or "") + self.text[self.at:end], end + 1
            elif char == '"':
                word = (word or "") + self.quoted()
            elif char == "\\":
                word, self.at = (word or "") + following, self.at + 1
            elif char == "`" or self.text.startswith(_EXPRESSION, self.at - 1):
                raise Doubt("backquotes and unquoted expressions are not read")
            else:
                word = (word or "") + (self.dollar() if char == "$" else char)

    def quoted(self) -> str:
        value = ""
        while (char := self.text[self.at]) != '"':
            self.at += 1
            if char == "`":
                raise Doubt("backquotes are not read")
            if char == "\\":
                char, self.at = self.text[self.at], self.at + 1
            elif char == "$":
                char = self.dollar()
            value += char
        self.at += 1
        return value

    def dollar(self) -> str:
        """After a ``$``: read a substitution to its end; its commands count like any other."""
        rest = self.text[self.at:self.at + 2]
        if rest == "((" or rest[:1] == "{":
            end = "))" if rest == "((" else "}"
            stop = self.text.index(end, self.at)
            if re.search(r"[(`]" if end == "}" else r"[^\w\s$+*/%-]", self.text[self.at + len(end):stop]):
                raise Doubt("a command inside an expansion is not read")
            self.at = stop + len(end)
        elif rest[:1] == "(":
            self.at += 1
            self.block(")")
        elif rest[:1] in ("'", '"'):
            raise Doubt("this quoting is not read")
        return "$"


class _Job:
    def __init__(self, root: Path):
        self.root, self.seen = root.resolve(), set()

    def inside(self, folder: Path, name: str) -> Path:
        path = (folder / name).resolve()
        if "$" in name or not path.is_relative_to(self.root) or not path.exists():
            raise Doubt(f"cannot follow {name}")
        return path

    def once(self, *key) -> bool:
        if key in self.seen:
            return False
        self.seen.add(key)
        if len(self.seen) > _MAX_FILES:
            raise Doubt("too much to read")
        return True

    @staticmethod
    def read(path: Path) -> str:
        if path.stat().st_size > _MAX_BYTES:
            raise Doubt(f"{path.name} is too large to read")
        return path.read_text(errors="replace")

    def shell(self, text: str, folder: Path) -> None:
        for words in _Shell(text).commands:
            line = " ".join(words)
            if _HOST.search(line + " ") or _LOCAL.search(line):
                raise Doubt(f"reaches the host: {line[:80]}")
            self.command(words, folder)

    def command(self, words: list[str], folder: Path) -> None:
        while words and (words[0] in _KEYWORDS or _ASSIGNMENT.match(words[0])):
            assigned = _ASSIGNMENT.match(words[0])
            if assigned and _STEERING.match(assigned[1]):
                raise Doubt(f"sets {assigned[1]}")
            words = words[1:]
        if not words:
            return
        name, *args = words
        binary = _BIN.match(name)
        if name in _PLAIN:
            if name == "find" and any(arg.startswith(("-exec", "-ok")) for arg in args):
                raise Doubt("find starts other commands")
            if name == "export":
                self.command([arg for arg in args if "=" in arg], folder)
        elif name == "xargs":
            while args and args[0].startswith("-"):
                args = args[2:] if args[0] in ("-n", "-P", "-I", "-L", "-d") else args[1:]
            self.command(args, folder)
        elif name in ("bash", "sh", ".", "source"):
            while args and re.fullmatch(r"-[eux]+", args[0]):
                args = args[1:]
            if args[:1] != ["/etc/os-release"]:
                self.script((args or ["$"])[0], folder)
        elif name in ("npm", "pnpm", "yarn"):
            self.packages(name, args, folder)
        elif name == "npx":
            self.tool([arg for arg in args if arg not in ("--yes", "-y", "--no", "--no-install")], folder)
        elif name == "composer":
            self.composer(args, folder)
        elif name == "php":
            while args[:1] == ["-d"]:
                args = args[2:]
            if not args or args[0] not in ("-l", "-v", "-m", "-i", "--version") and (
                    Path(args[0]).name != "composer-setup.php"):
                self.tool([arg if _BIN.match(arg) else "a php script" for arg in args[:1]] + args[1:], folder)
        elif name == "node":
            files = [arg for arg in args if arg != "--test"]
            for file in (files if "--test" in args else files[:1] or ["$"]):
                if file not in ("-v", "--version"):
                    self.javascript(self.inside(folder, file))
        elif name == "curl":
            if not all(_CURL_OPTION.match(arg) or arg.isdigit() or arg.startswith(("/", "./")) or _PUBLIC_URL.match(arg)
                       for arg in args):
                raise Doubt("curl to an address that is not public")
        elif binary or name in _TOOLS:
            self.tool(words, folder)
        elif "/" in name:
            self.script(name, folder)
        else:
            raise Doubt(f"unknown command {name}")

    def script(self, name: str, folder: Path) -> None:
        path = self.inside(folder, name)
        if not self.once("script", path, folder):
            return
        text = self.read(path)
        first = text.partition("\n")[0]
        if not (re.match(r"#!.*\b(?:ba|da)?sh\b", first) or path.suffix == ".sh" and not first.startswith("#!")):
            raise Doubt(f"{name} is not a shell script")
        self.shell(text, folder)

    def tool(self, words: list[str], folder: Path) -> None:
        name = words[0] if words else ""
        name = (_BIN.match(name) or [name, name])[1]
        if name not in _TOOLS:
            raise Doubt(f"unknown program {name}")
        configs, subcommand = _TOOLS[name]
        if subcommand and words[1:2] != [subcommand]:
            raise Doubt(f"{name} without {subcommand}")
        named = [arg.rpartition("=")[2] for arg in words[1:]]
        files = [*folder.glob(configs)] if configs else []
        files += [folder / arg for arg in named if arg and (folder / arg).is_file()]
        for path in files:
            text = self.clean(path)
            for word in set(re.findall(r"[\w./-]+", text)):
                if (path.parent / word).is_file():
                    self.clean(path.parent / word)
        if name in _TEST_RUNNERS:
            if (folder / "package.json").is_file() and _HOST.search(json.dumps(self.manifest(folder).get("jest", ""))):
                raise Doubt("the jest settings reach the host")
            for parent, folders, names in os.walk(folder):
                folders[:] = [each for each in folders if not _NOT_TESTS.match(each)]
                for each in names:
                    path = Path(parent, each)
                    if each.endswith(_CODE) and _IS_TEST.search(path.relative_to(folder).as_posix()):
                        self.clean(path)

    def clean(self, path: Path) -> str:
        """The text of a file a program loads, when it names neither the engine nor the site."""
        if not self.once("file", path):
            return ""
        text = self.read(path)
        if _HOST.search(text):
            raise Doubt(f"{path.name} reaches the host")
        return text

    def javascript(self, path: Path) -> None:
        if not path.is_file():
            path = next((each for suffix in (".js", ".mjs", ".cjs", ".ts", "/index.js", "/index.ts")
                         if (each := Path(f"{path}{suffix}")).is_file()), path)
        path = self.inside(path.parent, path.name)
        if not self.once("javascript", path) or path.suffix == ".json":
            return
        text = self.read(path)
        if _HOST.search(text) or _LOCAL.search(text) or _HIDDEN_IMPORT.search(text):
            raise Doubt(f"{path.name} may reach the host")
        for _quote, name in _IMPORT.findall(text):
            if name.startswith("."):
                self.javascript(path.parent / name)
            elif name.removeprefix("node:") not in _NODE_MODULES and name.split("/")[0] not in _BUILD_PACKAGES:
                raise Doubt(f"{path.name} imports {name}")

    def manifest(self, folder: Path, name: str = "package.json") -> dict:
        return json.loads(self.read(self.inside(folder, name)))

    def packages(self, manager: str, args: list[str], folder: Path) -> None:
        own = args[:args.index("--")] if "--" in args else args
        plain = [arg for arg in own if not arg.startswith("-")]
        command = plain[0] if plain else "install" if manager != "npm" else ""
        if command == "exec":
            return self.tool([arg for arg in args[args.index("exec") + 1:] if arg != "--"], folder)
        if unknown := {arg for arg in own if arg.startswith("-")} - _OPTIONS:
            raise Doubt(f"{manager} with {min(unknown)}")
        for place in {self.root, folder}:
            settings = place / ".npmrc"
            if settings.is_file() and re.search("workspace|prefix|shell|recursive", self.read(settings)):
                raise Doubt(".npmrc changes where scripts run")
        if set(own) & {"-v", "--version"} or command in ("audit", "ls", "list", "view", "outdated"):
            return
        manifest = self.manifest(folder)
        scripts = manifest.get("scripts") or {}
        if command in ("ci", "install", "i", "add"):
            if manifest.get("workspaces") or (folder / "pnpm-workspace.yaml").is_file():
                raise Doubt("an install in workspaces runs their scripts")
            for hook in _NPM_HOOKS:
                self.shell(scripts.get(hook, ""), folder)
            return
        if command in ("run", "run-script"):
            name = given = plain[1]
        elif command in ("test", "t") or manager != "npm" and command in scripts:
            name, given = "test" if command == "t" else command, command
        else:
            raise Doubt(f"unknown {manager} command {command}")
        if name not in scripts and manager != "npm":
            raise Doubt(f"no script {name}")  # They start a program of that name instead; npm only fails.
        rest = [arg for arg in args[args.index(given, len(args[:args.index(command)]) + (given != command)) + 1:]
                if arg != "--"]
        for key in (f"pre{name}", name, f"post{name}"):
            body = scripts.get(key, "")
            if body and key == name:
                body = " ".join((body, *map(shlex.quote, rest)))
            if self.once("package", folder, body):
                self.shell(body, folder)

    def composer(self, args: list[str], folder: Path) -> None:
        command = next((arg for arg in args if not arg.startswith("-")), "--version")
        if unknown := {arg for arg in args if arg.startswith("-")} - _OPTIONS:
            raise Doubt(f"composer with {min(unknown)}")
        if command in ("install", "update", "require", "dump-autoload"):
            scripts = self.manifest(folder, "composer.json").get("scripts") or {}
            if any(name.startswith(("pre-", "post-")) for name in scripts):
                raise Doubt("composer.json has scripts of its own for this")
        elif command not in ("--version", "validate", "show", "audit", "diagnose"):
            raise Doubt(f"unknown composer command {command}")


def check_job(data: dict, job: dict, root: Path) -> None:
    """Raise ``Doubt`` unless every step of ``job`` is known to stay in its own container."""
    reader, container = _Job(Path(root)), job.get("container")
    image = str(container.get("image") if isinstance(container, dict) else container or "")
    # act lets a job reach its services only through the host's ports.
    if ("uses" in job or job.get("services") or re.search(r"(?:^|/)docker\b", image)
            or isinstance(container, dict) and set(container) - {"image", "env"}):
        raise Doubt("a reusable workflow, services or container settings")
    steps = [{key: item for key, item in step.items() if key not in ("run", "name", "if")} for step in job["steps"]]
    settings = json.dumps([data.get("env"), {**job, "steps": steps, "name": ""}], default=str)
    if _HOST.search(settings) or _LOCAL.search(settings):
        raise Doubt("the settings reach the host")
    defaults = {**((data.get("defaults") or {}).get("run") or {}), **((job.get("defaults") or {}).get("run") or {})}
    scopes = [data, job, container if isinstance(container, dict) else {}, *job["steps"]]
    if any(_STEERING.match(name) for scope in scopes for name in scope.get("env") or {}):
        raise Doubt("env changes which programs start")
    after_php = False
    for step in job["steps"]:
        if uses := step.get("uses"):
            if not _ACTIONS.fullmatch(uses) or (step.get("with") or {}).get("run_install"):
                raise Doubt(f"unknown action {uses}")
            if after_php and re.match(_SETUP, uses):
                # setup-php points the steps after it at the tool cache both lanes share.
                raise Doubt("a setup action after setup-php")
            after_php = after_php or uses.startswith("shivammathur/")
            continue
        run = {**defaults, **{key: step[key] for key in ("shell", "working-directory") if key in step}}
        if run.get("shell", "bash") not in ("bash", "sh"):
            raise Doubt("another shell")
        reader.shell(re.sub(r"\$\{\{.*?\}\}", lambda _found: _EXPRESSION, step["run"], flags=re.S),
                     reader.inside(reader.root, run.get("working-directory") or "."))
