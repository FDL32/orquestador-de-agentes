#!/usr/bin/env python3
"""Stop the active coordinator until the owning canon section was on screen.

Before: a PreToolUse payload for Bash or PowerShell arrives on stdin.
During: programs of the activity map run by the command, or by a script outside
the motor that the command runs, are matched with the session transcript.
After: rc 2 names the section and the order that prints it when some of its
lines were never shown since the last compaction; rc 0 and silence otherwise,
except that an internal failure passes with a notice in the session.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any


MOTOR_ROOT = Path(__file__).resolve().parents[2]
# _RUN recognizes interpreters and variable launchers, including valued options such as -X utf8.
# $P/$PY may occur anywhere; another variable launcher is valid only at an order start.
_START = r"(?:^|[\n;|&({]|\b(?:do|then|else|time)\s|\s--\s)\s*(?:\w+=\S+\s+)*"
# It also recognizes wrappers before a program, such as run quota $PY ... or env -u X python ... .
_RUN = (
    r"(?:(?<![\w./$-])(?:[^\s\"'=(]*[\\/])?(?:python[\w.]*|(?:py|bash|sh)(?:\.exe)?|source)"
    r"|(?<![\w\\])\$\{?P(?:Y\w*)?\}?|" + _START + r"[\"']?\$\{?\w+\}?)"
    r"[\"']?\s+(?:-[XW]\s*\S+\s+|-\w+\s+)*[\"']?"
)
# _SCRIPT recognizes scripts launched by an interpreter, including PowerShell's call operator.
_SCRIPT = re.compile(
    _RUN + r"([^\s\"';|&()<>]+\.(?:sh|py|ps1))|&\s*[\"']?([^\s\"';|&]+\.ps1)"
)
# _CD recognizes directory changes so a relative script is resolved from each command directory.
_CD = re.compile(r"(?:^|[\n;|&({])\s*(?:cd|pushd)\s+[\"']?([^\s\"';|&()<>]+)")
# _ASSIGN collects variables assigned by the order so script paths can be resolved.
_ASSIGN = re.compile(r"(?:^|[\s;&])(\w+)=(\"[^\"]*\"|'[^']*'|[^\s;&]+)")

# _WRITTEN keeps the marker, whether it is quoted, and the heredoc body.
_WRITTEN = re.compile(
    r"(?P<head>\bcat\b(?=[^\n;|&]*>)[^\n;|&]*<<-?\s*(?P<quote>[\"']?)(?P<end>\w+)"
    r"[^\n]*\n)(?P<body>.*?)^\s*(?P=end)$",
    re.S | re.M,
)
# _IMPORT recognizes importing a mapped module, which executes it without an interpreter command.
_IMPORT = r"^\s*(?:import\s+(?:[\w.]+\.)?{0}\b|from\s+[\w.]*\s*import\s+[^\n]*\b{0}\b|from\s+(?:[\w.]+\.)?{0}\s+import)"


def _load(path: Path, name: str) -> Any:
    """Load a motor module by path, or raise to the fail-open boundary.

    Before: a module path and a temporary import name are supplied.
    During: the module specification is created and executed.
    After: the loaded module is returned to the caller.
    """
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def activities(root: Path) -> dict[str, dict[str, str]]:
    """Read the activity anchors and resolve each owner to ``route:line``.

    Before: the full index takes seconds because it validates the whole tree.
    During: ``git grep`` finds the anchors and the canonical grammar parses
        them; validation stays with the commit guard that owns it.
    After: anchors that do not resolve are left out.
    """
    grammar = _load(
        root / "scripts/flight/check_pilares_views_fresh.py", "canon_first_grammar"
    )._ACTIVITY_RE
    listing = subprocess.run(  # noqa: S603
        [  # noqa: S607
            "git",
            "-C",
            str(root),
            "grep",
            "-n",
            "^<!-- ACTIVIDAD:",
            "--",
            "*.md",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        check=True,
    ).stdout
    result = {}
    for row in listing.splitlines():
        route, number, anchor = row.split(":", 2)
        match = grammar.fullmatch(anchor.strip())
        if match is None:
            continue
        key, name, _state, owner, program, _control, _debt = match.groups()
        line = int(number) + 1
        if owner != "aqui":
            route, heading = owner.split("#", 1)
            body = (root / route).read_text(encoding="utf-8").splitlines()
            line = next((n for n, x in enumerate(body, 1) if x.startswith(heading)), 0)
        if line:
            result[key] = {
                "nombre": name,
                "dueno": f"{route}:{line}",
                "programa": program,
            }
    return result


def section(root: Path, owner: str) -> tuple[Path, int, int, list[str]]:
    """Return path, first line, last line and visible lines of an owner section.

    Before: ``owner`` is ``route:line`` as given by the activity index.
    During: the section ends at the next heading of its level or above, or at
        the next activity anchor; headings inside code fences do not count.
    After: blank lines and comments are left out of the returned text.
    """
    route, number = owner.rsplit(":", 1)
    path = root / route
    lines = path.read_text(encoding="utf-8").splitlines()
    start = int(number) - 1
    head = re.match(r"(#+) ", lines[start])
    level = len(head[1]) if head else 9
    end, fenced = start + 1, False
    while end < len(lines):
        line = lines[end]
        fenced ^= line.startswith("```")
        found = re.match(r"(#+) ", line)
        if (found and not fenced and len(found[1]) <= level) or line.startswith(
            "<!-- ACTIVIDAD"
        ):
            break
        end += 1
    text = [x.strip() for x in lines[start:end]]
    return path, start + 1, end, [x for x in text if x and not x.startswith("<!--")]


def programs(index: dict[str, dict[str, str]]) -> dict[str, list[tuple[str, str]]]:
    """Map program basename to (subcommand, activity), leaving templates out.

    Before: ``index`` is the canonical activity index.
    During: an owner that is a ``_PLANTILLA`` is skipped, because the session
        reads it already rendered and the tick has its own control.
    After: a basename may carry several activities, one per subcommand.
    """
    result: dict[str, list[tuple[str, str]]] = {}
    for key, record in index.items():
        if record["programa"] == "ninguno" or "_PLANTILLA" in record["dueno"]:
            continue
        for item in record["programa"].split(","):
            part = item.split()
            result.setdefault(Path(part[0]).name, []).append(
                (part[1] if len(part) > 1 else "", key)
            )
    return result


def _drop_written(text: str) -> str:
    """Drop cat-written text only when it is certainly just text.

    Before: a command text may contain a heredoc that writes a file.
    During: the body is kept when the written file is named anywhere else in the
        command, when an unquoted marker leaves a substitution to be run, or when
        the cat line has a pipe. How the file is launched does not matter.
    After: only the cat line remains of plain written text; in doubt, all stays.
    """

    def keep(match: re.Match[str]) -> str:
        """Return the whole heredoc in doubt, or only its cat line."""
        files = re.findall(r">\s*[\"']?([^\s\"'<>;|&]+)", match["head"])
        names = [re.split(r"[\\/]", name)[-1] for name in files]
        rest = text[: match.start()] + text[match.end() :]
        launched = any(name in rest or match["head"].count(name) > 1 for name in names)
        expands = not match["quote"] and re.search(r"\$\(|`", match["body"])
        piped = "|" in match["head"][match.end("end") - match.start() :]
        return match[0] if launched or expands or piped else match["head"]

    return _WRITTEN.sub(keep, text)


def used(text: str, names: dict[str, list[tuple[str, str]]]) -> set[str]:
    """Return the activities whose program is run by ``text``.

    Before: ``text`` is a command or the body of a script.
    During: the program must follow an interpreter; a subcommand activity wins
        over the plain one. ``--help`` runs nothing. A pause needs PAUSADA.
    After: merely naming or searching a program returns nothing.
    """
    found: set[str] = set()
    text = _drop_written(text)
    for name, items in names.items():
        if re.search(_IMPORT.format(re.escape(Path(name).stem)), text, re.M):
            found.update(key for _sub, key in items)
        pattern = (
            _RUN
            + r"(?:[^\s\"';|&]*[\\/.])?"
            + re.escape(Path(name).stem)
            + r"(?:\.py)?(?![\w.])[\"']?((?:\\\r?\n|[^\n;|&])*)"
        )
        for match in re.finditer(pattern, text):
            tail = match[1]
            if re.search(r"(?<!\S)(?:--help|-h)(?!\S)", tail):
                continue
            exact = [
                key
                for sub, key in items
                if sub
                and re.search(rf"(?<![^\s=\"']){re.escape(sub)}(?![^\s\"'])", tail)
            ]
            if len(exact) > 1 and not re.search("PAUSADA|ACTIVA|\\$", tail):
                exact = [key for key in exact if key != "A-25"]
            found.update(exact or [key for sub, key in items if not sub])
    return found


def _is_motor_program(path: Path) -> bool:
    """Tell a program of any motor checkout from a script kept in its runtime.

    Before: an existing script path is supplied.
    During: each ancestor with ``MANIFEST.distribute`` is checked, except its own
        ``.agent/runtime/`` scripts, which count as project-owned.
    After: ``True`` marks another motor program and ``False`` permits inspection.
    """
    return any(
        (up / "MANIFEST.distribute").is_file()
        and not path.relative_to(up).as_posix().startswith(".agent/runtime/")
        for up in path.parents
    )


def scripts(command: str, cwd: Path) -> list[Path]:
    """Return scripts outside the motor that the command runs directly.

    Before: ``command`` may name scripts through variables or ``cd`` changes.
    During: cat-written text is dropped first, then assignments and ``cd``
        directory changes are expanded, and ``/c/`` paths become drive paths.
    After: only existing files outside a motor checkout, or scripts in that
        motor's own ``.agent/runtime/`` directory, are returned for inspection.
    """
    command = _drop_written(command)
    values = {m[1]: m[2].strip("\"'") for m in _ASSIGN.finditer(command)}

    def expand(raw: str) -> str:
        """Expand command variables repeatedly and normalize a /drive/ path."""
        for _ in range(3):
            raw = re.sub(r"\$\{?(\w+)\}?", lambda m: values.get(m[1], m[0]), raw)
        return re.sub(r"^/([a-zA-Z])/", r"\1:/", raw)

    places = [cwd]
    for match in _CD.finditer(command):
        places.append(places[-1] / expand(match[1]))
    result = []
    for match in _SCRIPT.finditer(command):
        raw = expand(match[1] or match[2])
        result.extend(
            path
            for path in dict.fromkeys(place / raw for place in places)
            if path.is_file() and not _is_motor_program(path.resolve())
        )
    return result


def _result_text(block: Any) -> str:
    """Return the text of one tool-result block, or an empty string.

    Before: one arbitrary transcript content block is supplied.
    During: string content or text fields in dictionary blocks are normalized.
    After: the visible result text is returned, with malformed blocks as empty.
    """
    if not isinstance(block, dict) or block.get("type") != "tool_result":
        return ""
    body = block.get("content")
    if isinstance(body, str):
        return body
    return "\n".join(x.get("text", "") for x in body or [] if isinstance(x, dict))


def shown(records: Any) -> set[str]:
    """Collect every line shown by a tool since the last compaction.

    Before: ``records`` yields transcript lines.
    During: tool results are split in lines, with and without line numbers.
    After: a compaction empties the set: a summary is not the canon.
    """
    seen: set[str] = set()
    for raw in records:
        if '"compact_boundary"' in raw:
            try:
                if json.loads(raw).get("subtype") == "compact_boundary":
                    seen.clear()
            except ValueError:
                pass
            continue
        if '"tool_result"' not in raw:
            continue
        try:
            content = json.loads(raw)["message"]["content"]
        except (ValueError, KeyError, TypeError):
            continue
        for block in content if isinstance(content, list) else []:
            for line in _result_text(block).splitlines():
                line = line.strip()
                seen.add(line)
                seen.add(re.sub(r"^(?:[^\s:]+[:-])?\d+[\t:→-]\s*", "", line).strip())  # fmt: skip
    return seen


def pending(command: str, cwd: Path, root: Path, transcript: Path) -> list[str]:
    """Return one message per activity whose section was not fully shown.

    Before: a command, its working directory, canon root and transcript path are supplied.
    During: mapped programs and recursively launched scripts are found, then their owner
        sections are compared with transcript lines since the last compaction.
    After: missing sections become actionable ``sed`` messages; complete work is empty.
    """
    index = activities(root)
    names = programs(index)
    keys = used(command, names)
    pile, visited = scripts(command, cwd), set()
    while pile:
        path = pile.pop()
        if path in visited:
            continue
        visited.add(path)
        body = path.read_text(encoding="utf-8", errors="replace")
        keys |= used(body, names)
        pile += scripts(body, cwd)
    if not keys:
        return []
    with transcript.open(encoding="utf-8", errors="replace") as handle:
        seen = shown(handle)
    result = []
    for key in sorted(keys):
        path, first, last, text = section(root, index[key]["dueno"])
        missing = sum(line not in seen for line in text)
        if missing:
            result.append(
                f"{key} «{index[key]['nombre']}»: faltan {missing} de {len(text)} "
                f"lineas. Leelas: sed -n '{first},{last}p' \"{path.as_posix()}\""
            )
    return result


def main() -> int:
    """Read one payload; deny only the active coordinator, fail open on errors.

    Before: a JSON PreToolUse payload is read from standard input.
    During: eligible Bash or PowerShell program orders are checked only for an active
        coordinator, while internal failures are converted to a pass-through notice.
    After: rc 2 is emitted for unread canon, otherwise rc 0 and the appropriate notice.
    """
    for stream in (sys.stdin, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        payload = json.load(sys.stdin)
        command = payload["tool_input"]["command"]
        if payload.get("tool_name") not in {"Bash", "PowerShell"} or not re.search(
            r"\.(?:py|sh|ps1)\b|\s-m\s", command
        ):
            return 0
        notice = _load(
            Path(__file__).with_name("pretooluse_triaje_notice.py"), "canon_first_co"
        )
        if not notice._is_active_coordinator(payload):
            return 0
    except Exception:
        return 0
    try:
        messages = pending(
            command, Path(payload["cwd"]), MOTOR_ROOT, Path(payload["transcript_path"])
        )
    except Exception as exc:
        text = f"CANON PRIMERO no ha podido mirar esta orden ({type(exc).__name__})."
        text += " Pasa sin comprobar: lee tu la seccion y avisa del fallo."
        output = {"hookEventName": "PreToolUse", "additionalContext": text}
        print(json.dumps({"systemMessage": text, "hookSpecificOutput": output}))
        return 0
    if not messages:
        return 0
    print(
        "CANON PRIMERO: esta orden usa un programa del mapa y su texto oficial no ha "
        "salido entero en esta sesion. Lee, compara tu orden o tu guion con el, y "
        "repite.\n" + "\n".join(messages),
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
