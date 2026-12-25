#!/usr/bin/env python3
"""Run a command WITHOUT a pipe and report its REAL exit code (WOT-2026-022p).

Before:
    A caller wants the exit code of a command. The recurring trap: running
    ``cmd | tail`` and reading ``$?`` returns the exit of the LAST pipeline
    stage (``tail``), not of ``cmd``. A failing ``cmd`` whose output is piped
    thus looks like exit 0 -- the "autoengano-por-pipe" that fabricated a false
    fail-open verdict that reached memory (2026-07-11/12).

During:
    Runs argv as a single process (no shell, no pipe), capturing stdout+stderr.
    Saves the complete combined output when requested, prints the LAST N lines
    of the combined output for the human, reports omitted lines when applicable,
    then prints the REAL exit code of the command on its own line, and exits
    with that same code.

After:
    - stdout: the last N lines of the command output, then
      ``[run-and-exit] exit_code: <n>``.
    - stdout: when output is omitted, one ``omitted_lines`` line precedes the
      printed tail.
    - ``--save`` writes the complete captured output in UTF-8 before the tail
      is emitted; save failures are warnings and do not change the command rc.
    - process exit code == the command's real exit code (never the consumer's).
    - Exit 127 if the command cannot be launched (not found).

Usage:
    python scripts/tools/run_and_exit.py [--tail N] [--save FILE] -- <cmd> [args...]

Bare ``python``, ``python.exe``, ``python3``, and ``python3.exe`` commands run
with the same interpreter as this wrapper (``sys.executable``). To use a
different interpreter, pass its absolute or relative path with a separator.
Prefer this over ``<cmd> | tail`` + ``$?`` whenever you need the exit code of a
command whose output you also want to skim.
"""

from __future__ import annotations

import argparse
import contextlib
import subprocess
import sys
from pathlib import Path


_PYTHON_ALIASES = frozenset({"python", "python.exe", "python3", "python3.exe"})


def _resolve_command(cmd: list[str]) -> list[str]:
    """Resolve bare Python aliases to the interpreter running this wrapper.

    Before:
        A command may name ``python`` or ``python3`` without selecting the
        interpreter that is executing this wrapper.

    During:
        Copy the command and replace only the four bare Python aliases,
        comparing case-insensitively. Any executable containing a path
        separator remains literal.

    After:
        Return an argv list whose selected Python alias is ``sys.executable``;
        all other commands and the input list remain unchanged.
    """
    resolved = list(cmd)
    if not resolved:
        return resolved

    executable = resolved[0]
    if (
        "/" not in executable
        and "\\" not in executable
        and executable.casefold() in _PYTHON_ALIASES
    ):
        resolved[0] = sys.executable
    return resolved


def _emit_line(stream, text):
    """Write one line, degrading unrepresentable characters if needed.

    Before:
        A captured output line may contain characters that the destination
        stream cannot encode.

    During:
        Write normally, then retry with ``backslashreplace`` through the
        stream's byte buffer or its text interface.

    After:
        Exactly one line is emitted without allowing an encoding failure to
        interrupt the caller's exit-code reporting.
    """
    line = text + "\n"
    try:
        stream.write(line)
    except UnicodeEncodeError:
        encoding = getattr(stream, "encoding", None) or "utf-8"
        encoded = line.encode(encoding, errors="backslashreplace")
        buffer = getattr(stream, "buffer", None)
        if buffer is not None:
            with contextlib.suppress(Exception):
                stream.flush()
            buffer.write(encoded)
        else:
            stream.write(encoded.decode(encoding))


def run_and_exit(cmd: list[str], tail: int = 20, save: str | None = None) -> int:
    """Run cmd, optionally save complete output, and report its real exit code.

    Before:
        A caller needs the command's complete captured output and/or a short
        human-readable tail without losing the command's real exit code.

    During:
        Run argv without a shell, optionally save stdout followed by stderr in
        UTF-8, report omitted lines, and print the selected tail.

    After:
        Return the command's own ``returncode``. Save failures become one
        warning and do not change that return code; the exit-code line remains
        the final line emitted for an existing command.
    """
    if not cmd:
        print("[run-and-exit] ERROR: no command given", file=sys.stderr)
        return 2
    cmd = _resolve_command(cmd)
    try:
        proc = subprocess.run(  # noqa: S603 - explicit argv, no shell
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except FileNotFoundError:
        print(f"[run-and-exit] ERROR: command not found: {cmd[0]}", file=sys.stderr)
        return 127

    combined = (proc.stdout or "") + (proc.stderr or "")
    lines = combined.splitlines()
    try:
        if save is not None:
            try:
                with Path(save).open("w", encoding="utf-8", newline="") as output_file:
                    output_file.write(combined)
            except (OSError, ValueError) as error:
                warning = (
                    f"[run-and-exit] WARNING: could not save output to {save}: {error}"
                )
                warning = warning.replace("\r", r"\r").replace("\n", r"\n")
                _emit_line(
                    sys.stderr,
                    warning,
                )
        if tail > 0 and len(lines) > tail:
            _emit_line(sys.stdout, f"[run-and-exit] omitted_lines: {len(lines) - tail}")
        for line in lines[-tail:] if tail > 0 else lines:
            _emit_line(sys.stdout, line)
    finally:
        # The REAL exit code of the command, never the consumer's.
        print(f"[run-and-exit] exit_code: {proc.returncode}")
    return proc.returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run a command without a pipe and report its real exit code."
    )
    parser.add_argument(
        "--tail",
        type=int,
        default=20,
        help="Print the last N lines; report omitted lines when applicable (0 = all). Default 20.",
    )
    parser.add_argument(
        "--save",
        default=None,
        metavar="FILE",
        help="Save the complete captured output to FILE (UTF-8). Put it before --.",
    )
    parser.add_argument(
        "cmd",
        nargs=argparse.REMAINDER,
        help="The command to run (put it after -- to avoid flag clashes).",
    )
    args = parser.parse_args(argv)

    cmd = args.cmd
    # argparse.REMAINDER keeps a leading "--"; strip one if present.
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    return run_and_exit(cmd, tail=args.tail, save=args.save)


if __name__ == "__main__":
    raise SystemExit(main())
