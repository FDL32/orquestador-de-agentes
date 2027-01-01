"""List focal tests for a preview or contrast one recorded integration without pytest.

Before: the motor, candidate and integration mode identify one resultant tree.
During: verify the two motor modules, resolve the refs, preview the resultant
    tree, derive focal candidates or contrast a recorded integration, and
    remove the temporary checkout.
After: print a list only for that motor/candidate/mode combination.  SOLTAR is
    data for the caller, not permission to drop tests from the batch.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path


MOTOR_ROOT = Path(__file__).resolve().parents[2]
if str(MOTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(MOTOR_ROOT))

from scripts.flight import integrate_ticket, suite_preflight  # noqa: E402


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Parse the read-only focal listing arguments.

    Before: ``argv`` is the optional command-line argument sequence.
    During: require a motor root and candidate, with optional mode and focal
        paths.
    After: return the parsed namespace without touching the filesystem.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--motor-root", required=True, type=Path)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--cherry-pick", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--focal", nargs="+", default=[])
    parser.add_argument("--contraste", action="store_true")
    parser.add_argument("--llamada")
    parser.add_argument("--soltadas", nargs="+", action="extend", default=[])
    parser.add_argument("--project-root", type=Path)
    return parser.parse_args(argv)


def _ascii(value: object) -> str:
    """Return text safe for the ASCII-only listing contract.

    Before: ``value`` is a message or rendered listing value.
    During: stringify it and escape non-ASCII characters with backslash
        replacement.
    After: return ASCII text suitable for stdout or stderr.
    """
    return str(value).encode("ascii", "backslashreplace").decode("ascii")


def _emit_stderr(lines: list[str]) -> None:
    """Emit diagnostic lines using the contract's ASCII representation.

    Before: ``lines`` contains diagnostics from one failed or warned step.
    During: write each line to stderr and never touch stdout.
    After: all supplied diagnostics are visible in their original order.
    """
    for line in lines:
        print(_ascii(line), file=sys.stderr)


def _verify_motor_code(motor_root: Path) -> None:
    """Require both imported modules to match the motor copies byte-for-byte.

    Before: ``motor_root`` names the repository whose resultant tree is read.
    During: compare the imported source bytes with the two corresponding motor
        paths.
    After: return on an exact match, or raise when a path is unreadable/different.
    """
    for module in (suite_preflight, integrate_ticket):
        current = Path(module.__file__)
        motor_copy = motor_root / "scripts" / "flight" / current.name
        try:
            if current.read_bytes() != motor_copy.read_bytes():
                raise RuntimeError(f"codigo distinto: {motor_copy}")
        except OSError as exc:
            raise RuntimeError(f"codigo ilegible: {motor_copy}: {exc}") from exc


def _focal_decisions(
    tree: Path, candidates: list[str], requested: list[str]
) -> dict[str, str]:
    """Classify requested files as SOLTAR or CONSERVAR from the derived list.

    Before: ``tree`` is the resultant checkout and ``candidates`` is its exact
        derived focal list.
    During: normalize each requested path, require a real file and verify that
        the whole file or every enumerated node-id is present.
    After: return the requested-path mapping in request order.
    """
    candidate_set = set(candidates)
    decisions: dict[str, str] = {}
    for raw_path in requested:
        relative = suite_preflight._normalise_path(raw_path)
        path = tree / Path(relative)
        release = False
        if path.is_file():
            if relative in candidate_set:
                release = True
            else:
                nodeids = suite_preflight._nodeids_for_file(tree, relative)
                release = all(nodeid in candidate_set for nodeid in nodeids)
        decisions[relative] = "SOLTAR" if release else "CONSERVAR"
    return decisions


def _render_listing(
    head: str,
    candidate_sha: str,
    mode: str,
    result: dict,
    tree: Path,
    requested: list[str],
    as_json: bool,
) -> str:
    """Render the complete successful focal listing or JSON object.

    Before: ``result`` is a derived or empty report from the resultant tree.
    During: group candidates by first-seen file, count aliases and classify
        requested focal paths.
    After: return one complete ASCII-ready text payload without printing it.
    """
    candidates = result.get("candidates", [])
    file_order: list[str] = []
    counts: dict[str, int] = {}
    for candidate in candidates:
        relative = candidate.split("::", 1)[0]
        if relative not in counts:
            file_order.append(relative)
            counts[relative] = 0
        counts[relative] += 1

    aliases: dict[str, list[str]] = {}
    for relative in file_order:
        found = suite_preflight._repeated_test_aliases(tree, relative)
        if found:
            aliases[relative] = found
    focal = _focal_decisions(tree, candidates, requested)
    if as_json:
        return json.dumps(
            {
                "m": head,
                "candidate": candidate_sha,
                "mode": mode,
                "status": result["status"],
                "candidates": candidates,
                "aliases": aliases,
                "focal": focal,
            },
            ensure_ascii=True,
        )

    lines = [f"M {head} CANDIDATO {candidate_sha} MODO {mode}"]
    if candidates:
        for relative in file_order:
            if relative in candidates:
                lines.append(f"{relative} ENTERO")
            else:
                lines.append(f"{relative} {counts[relative]}")
            lines.extend(
                f"ALIAS REPETIDO {relative}: {alias}"
                for alias in aliases.get(relative, [])
            )
        lines.append(f"TOTAL {len(candidates)} focales en {len(file_order)} ficheros")
    else:
        lines.append("0 focales derivados")
    for relative, decision in focal.items():
        lines.append(f"{decision} {relative}")
    return "\n".join(lines)


def _contrast(  # noqa: C901
    motor: Path, project: Path, candidate: str, llamada: str, soltadas: list[str]
) -> tuple[int, list[str]]:
    """Before: arguments identify one motor, destination, candidate and call.

    During: validate the unique receipt, ancestry and exact blobs from its
        resulting tree, deriving node ids from temporary copies only.
    After: return rc 0/1 with the complete listing, or raise for rc 2 handling.
    """
    _verify_motor_code(motor)
    if not integrate_ticket.valid_call_number(llamada):
        raise RuntimeError("--llamada mal formada")
    if len(candidate) != 40 or any(
        char not in "0123456789abcdef" for char in candidate
    ):
        raise RuntimeError("--candidate no es SHA40 hexadecimal minuscula")
    paths = integrate_ticket.receipts_with_call(project, llamada)
    if len(paths) != 1:
        raise RuntimeError("--llamada no identifica exactamente un recibo")
    receipt_problem = integrate_ticket.receipt_problem(project, paths[0].stem)
    if receipt_problem is not None:
        raise RuntimeError(f"recibo no valido: {receipt_problem}")
    try:
        receipt = json.loads(paths[0].read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"recibo ilegible: {exc}") from exc
    if not isinstance(receipt, dict) or receipt.get("llamada") != llamada:
        raise RuntimeError("recibo sin llamada coincidente")
    mode = receipt.get("mode")
    expected_tip = (
        receipt.get("audited_tip") if mode == "cherry-pick" else receipt.get("tip")
    )
    if mode not in {"integrate", "cherry-pick"} or expected_tip != candidate:
        raise RuntimeError("recibo de otro candidato o modo")
    if receipt.get("merged") is not True:
        raise RuntimeError("recibo sin merge confirmado")
    focales = receipt.get("focales")
    if not isinstance(focales, list) or not all(
        isinstance(item, str) for item in focales
    ):
        raise RuntimeError("recibo sin focales textuales")
    head_after = receipt.get("head_after")
    timestamp = receipt.get("ts")
    if not isinstance(head_after, str) or not isinstance(timestamp, str):
        raise RuntimeError("recibo sin head_after o ts textual")
    if integrate_ticket._tip_in_head(motor, head_after) is not True:
        raise RuntimeError("head_after no es HEAD ni antepasado del motor")

    results: list[str] = []
    result_rc = 0
    with tempfile.TemporaryDirectory(prefix="gate-focales-") as temporary:
        tree = Path(temporary)
        focal_set = set(focales)
        for raw_path in soltadas:
            relative = suite_preflight._normalise_path(raw_path)
            ls_rc, listing = integrate_ticket._git(
                motor,
                "--literal-pathspecs",
                "ls-tree",
                "-z",
                "--full-tree",
                head_after,
                "--",
                relative,
            )
            if ls_rc != 0:
                raise RuntimeError(f"git ls-tree rc={ls_rc} para {relative}")
            record = next((item for item in listing.split("\x00") if "\t" in item), "")
            meta, separator, route = record.partition("\t")
            parts = meta.split()
            if (
                not separator
                or route != relative
                or len(parts) != 3
                or parts[1] != "blob"
            ):
                results.append(f"NO CORRIDA {relative}")
                result_rc = 1
                continue
            blob = parts[2]
            try:
                completed = subprocess.run(  # noqa: S603
                    ["git", "-C", str(motor), "cat-file", "blob", blob],  # noqa: S607
                    capture_output=True,
                    check=False,
                    timeout=60,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise RuntimeError(
                    f"git cat-file ilegible para {relative}: {exc}"
                ) from exc
            if completed.returncode != 0:
                raise RuntimeError(
                    f"git cat-file rc={completed.returncode} para {relative}"
                )
            target = tree / Path(relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(completed.stdout)
            nodeids = suite_preflight._nodeids_for_file(tree, relative)
            covered = relative in focal_set or (
                bool(nodeids) and set(nodeids) <= focal_set
            )
            if covered:
                results.append(f"CORRIDA {relative}")
            else:
                results.append(f"NO CORRIDA {relative}")
                result_rc = 1
    return result_rc, [
        f"INTEGRACION {head_after} {timestamp} LLAMADA {llamada}",
        *results,
    ]


def main(argv: list[str] | None = None) -> int:  # noqa: C901
    """List derived focal tests or contrast one recorded integration without merging.

    Before: command-line refs identify a motor and candidate integration.
    During: verify code, resolve refs, preview the resultant tree, derive the
        list or contrast a recorded call, calculate all output while the tree
        exists and always remove it.
    After: print exactly one successful listing (or JSON) with rc 0; failures
        print only diagnostics to stderr and return rc 1 or 2.
    """
    args = _parse_args(argv)
    motor = args.motor_root
    mode = "cherry-pick" if args.cherry_pick else "integrate"
    temporary_tree: Path | None = None
    removal_lines: list[str] = []
    try:
        if args.contraste:
            if (
                args.cherry_pick
                or args.json
                or args.focal
                or args.llamada is None
                or args.project_root is None
                or not args.soltadas
            ):
                _emit_stderr(
                    [
                        "NO VERIFICABLE contraste requiere --llamada, "
                        "--project-root y --soltadas; no va con --cherry-pick, "
                        "--json ni --focal"
                    ]
                )
                return 2
            rc, lines = _contrast(
                motor, args.project_root, args.candidate, args.llamada, args.soltadas
            )
            print("\n".join(_ascii(line) for line in lines))
            return rc
        if args.llamada is not None or args.soltadas or args.project_root is not None:
            _emit_stderr(
                ["NO VERIFICABLE las opciones nuevas solo valen con --contraste"]
            )
            return 2
        _verify_motor_code(motor)
        candidate_rc, candidate_sha = integrate_ticket._git(
            motor, "rev-parse", "--verify", f"{args.candidate}^{{commit}}"
        )
        head_rc, head = integrate_ticket._git(motor, "rev-parse", "HEAD")
        if candidate_rc != 0 or not candidate_sha or head_rc != 0 or not head:
            raise RuntimeError("el candidato o HEAD no resuelven")

        merge_base: str | None = None
        if args.cherry_pick:
            merge_rc, merge_base = integrate_ticket._git(
                motor, "merge-base", head, candidate_sha
            )
            if merge_rc != 0 or not merge_base:
                raise RuntimeError("no hay merge-base entre HEAD y candidato")
            base = merge_base
        else:
            ancestor_rc, _ = integrate_ticket._git(
                motor, "merge-base", "--is-ancestor", head, candidate_sha
            )
            if ancestor_rc != 0:
                _emit_stderr(
                    [
                        f"FAIL el candidato {candidate_sha[:12]} no es un ff sobre el HEAD {head[:12]}"
                    ]
                )
                return 1
            base = head

        changed = suite_preflight._diff_files(motor, base, candidate_sha)
        deleted = suite_preflight._diff_files(
            motor, base, candidate_sha, diff_filter="D"
        )
        temporary_tree, checkout_lines = integrate_ticket._resultant_tree_checkout(
            motor, mode, head, candidate_sha, merge_base
        )
        if temporary_tree is None:
            _emit_stderr(checkout_lines)
            return 1 if checkout_lines and checkout_lines[0].startswith("FAIL") else 2

        try:
            with contextlib.redirect_stdout(sys.stderr):
                result = suite_preflight.derive_ticket_focales(
                    temporary_tree, changed, deleted
                )
            if result["status"] == "unverifiable":
                failure_lines = [f"NO VERIFICABLE {result['cause']}"]
                output = None
                result_rc = 2
            elif result["status"] in {"derived", "empty"}:
                output = _render_listing(
                    head,
                    candidate_sha,
                    mode,
                    result,
                    temporary_tree,
                    args.focal,
                    args.json,
                )
                failure_lines = []
                result_rc = 0
            else:
                failure_lines = [
                    f"NO VERIFICABLE estado de derivacion inesperado: {result['status']}"
                ]
                output = None
                result_rc = 2
        finally:
            removal_lines = integrate_ticket._remove_resultant_tree(
                motor, temporary_tree
            )

        if failure_lines:
            _emit_stderr([*failure_lines, *removal_lines])
            return result_rc
        if removal_lines:
            _emit_stderr(removal_lines)
        print(_ascii(output))
        return result_rc
    except Exception as exc:
        _emit_stderr([f"NO VERIFICABLE {type(exc).__name__}: {exc}", *removal_lines])
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
