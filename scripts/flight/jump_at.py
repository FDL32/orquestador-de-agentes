"""Resolve the effective context jump threshold for one backend candidate."""

import argparse
import json
import sys
from pathlib import Path


GENERIC_JUMP_AT = 250000


def effective_jump_at(config: dict, backend_key: str) -> int:
    """Return the configured jump threshold or the generic fallback.

    Before: ``config`` is a parsed agents configuration and ``backend_key`` is
        the candidate identifier to resolve.
    During: inspect only the candidate's optional ``contexto.salto`` value,
        accepting positive integers and treating every other shape as absent.
    After: return the candidate threshold when valid, otherwise exactly
        ``GENERIC_JUMP_AT`` without raising for candidate-level defects.
    """
    if not isinstance(config, dict) or not isinstance(backend_key, str):
        return GENERIC_JUMP_AT
    registry = config.get("ensemble_registry")
    if not isinstance(registry, dict):
        return GENERIC_JUMP_AT
    backend_keys = registry.get("backend_keys")
    if not isinstance(backend_keys, dict):
        return GENERIC_JUMP_AT
    entry = backend_keys.get(backend_key)
    if not isinstance(entry, dict):
        return GENERIC_JUMP_AT
    contexto = entry.get("contexto")
    if not isinstance(contexto, dict):
        return GENERIC_JUMP_AT
    salto = contexto.get("salto")
    if isinstance(salto, bool) or not isinstance(salto, int) or salto <= 0:
        return GENERIC_JUMP_AT
    return salto


def resolve_from_file(path: Path, backend_key: str) -> int:
    """Load a JSON configuration and resolve one candidate's threshold.

    Before: ``path`` identifies a UTF-8 JSON agents configuration.
    During: read and decode the file, rejecting a non-object JSON root before
        delegating to ``effective_jump_at``.
    After: return the effective threshold; I/O and JSON errors propagate to
        the CLI boundary for conversion to return code 2.
    """
    with Path(path).open("r", encoding="utf-8") as handle:
        config = json.load(handle)
    if not isinstance(config, dict):
        raise ValueError("agents config root must be an object")
    return effective_jump_at(config, backend_key)


def _parser() -> argparse.ArgumentParser:
    """Build the command-line parser for the candidate threshold resolver."""
    root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser()
    parser.add_argument("--candidate", required=True)
    parser.add_argument(
        "--agents-json",
        type=Path,
        default=root / ".agent" / "config" / "agents.json",
    )
    return parser


def main(argv=None) -> int:
    """Resolve a candidate from the CLI and print only its decimal threshold.

    Before: ``argv`` is optional CLI-style input with a required candidate.
    During: load the selected JSON and report configuration failures on
        stderr, preserving an empty stdout and return code 2.
    After: return 0 after printing exactly one integer line on success.
    """
    args = _parser().parse_args(argv)
    try:
        result = resolve_from_file(args.agents_json, args.candidate)
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
