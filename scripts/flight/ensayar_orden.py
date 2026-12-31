"""Run an order in a checked, disposable clone of a destination.

Before: the caller supplies a destination repository and a steps file.
During: the module creates a private shared clone, isolates its Git identity,
hooks, push URL, and link, then runs the steps and all admission controls.
After: rc 0 means every step and control passed; rc 1 means a step, control,
configuration check, mixed-ending check, or cleanup failed; rc 2 means setup
failed and no steps ran. This is not a cage: a step using a real destination
or motor path can still write there. With ``-e``, ``! order`` counts only when
it is the LAST order in the file; in the middle use ``if order; then exit 1;
fi``.
"""

# ruff: noqa: S603, S607

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path


_repo_root = Path(__file__).resolve()
while _repo_root != _repo_root.parent and not (_repo_root / "scripts").is_dir():
    _repo_root = _repo_root.parent
if str(_repo_root) not in sys.path:
    sys.path.insert(0, str(_repo_root))

from scripts.prefix_resolver import _git_env_without_repo_identity  # noqa: E402


MOTOR_ROOT = _repo_root


class EnsayoError(RuntimeError):
    """A fail-closed error while preparing or checking an order."""


def _di(texto: str) -> None:
    """Print one ASCII-safe, flushed diagnostic.

    Before: ``texto`` may contain paths or other non-ASCII user data.
    During: escapes non-ASCII characters without changing the message shape.
    After: emits one diagnostic line on stdout and flushes it immediately.
    """
    ascii_text = texto.encode("ascii", "backslashreplace").decode()
    print(f"[ensayo] {ascii_text}", flush=True)


def _entorno() -> dict[str, str]:
    """Build a Git-neutral environment for the rehearsal.

    Before: the process may inherit repository selectors and config includes.
    During: removes repository identity selectors and config count overrides.
    After: returns an isolated copy suitable for Git and child processes.
    """
    env = _git_env_without_repo_identity()
    for nombre in ("GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS"):
        env.pop(nombre, None)
    return env


def _correr(orden, clon, env) -> int:
    """Run a child with inherited output and no input.

    Before: ``orden`` is an argv sequence, ``clon`` is its working directory,
    and ``env`` has already been sanitized for the order.
    During: flushes parent streams and runs the child without a shell.
    After: returns the child's integer return code.
    """
    sys.stdout.flush()
    sys.stderr.flush()
    return subprocess.run(
        orden,
        cwd=clon,
        env=env,
        stdin=subprocess.DEVNULL,
        check=False,
    ).returncode


def _controles(motor, clon, base, fichas) -> list[tuple[str, list[str]]]:
    """Build the ordered admission-control commands.

    Before: ``motor`` identifies the scripts, ``clon`` is a checked clone,
    ``base`` is its starting commit, and ``fichas`` are changed relative paths.
    During: creates one argv-only command for each required control.
    After: returns commands in contract, admission, graph, and ficha order.
    """
    scripts = motor / "scripts"
    controles: list[tuple[str, list[str]]] = []
    for nombre, argumentos in (
        ("check_backlog_contract.py", ["--project-root", clon.as_posix()]),
        (
            "check_backlog_admission.py",
            ["--git-root", clon.as_posix(), "--base", base, "--head", "HEAD"],
        ),
        (
            "check_backlog_dependency_graph.py",
            ["--project-root", clon.as_posix()],
        ),
    ):
        controles.append(
            (nombre, [sys.executable, (scripts / nombre).as_posix(), *argumentos])
        )
    for ficha in fichas:
        nombre = "check_backlog_admission.py"
        controles.append(
            (
                nombre,
                [
                    sys.executable,
                    (scripts / nombre).as_posix(),
                    "--check-ficha",
                    ficha,
                    "--for-admission",
                    "--git-root",
                    clon.as_posix(),
                ],
            )
        )
    return controles


def _salida(cwd: Path, env: dict[str, str], *args: str) -> str:
    """Run Git and return its untrimmed stdout.

    Before: ``cwd`` is an explicit repository directory and ``args`` are Git
    arguments.
    During: forces the C locale and captures stdout/stderr with UTF-8 decoding.
    After: returns stdout, or raises ``EnsayoError`` with the command and
    stderr when Git exits nonzero.
    """
    command = ["git", *args]
    local_env = dict(env)
    local_env["LC_ALL"] = "C"
    result = subprocess.run(
        command,
        cwd=cwd,
        env=local_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
        check=False,
    )
    if result.returncode != 0:
        raise EnsayoError(f"git fallo: {' '.join(command)}; stderr: {result.stderr}")
    return result.stdout


def _exigir_fuera_de_git(ruta: Path, env: dict[str, str]) -> None:
    """Reject a temporary directory that is inside a Git worktree.

    Before: ``ruta`` is the candidate temporary directory.
    During: asks Git for the containing repository using the sanitized env.
    After: returns only when Git confirms that the path is outside a repository.
    """
    local_env = dict(env)
    local_env["LC_ALL"] = "C"
    result = subprocess.run(
        ["git", "rev-parse", "--git-dir"],
        cwd=ruta,
        env=local_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
        check=False,
    )
    if result.returncode == 0:
        raise EnsayoError(f"temporal dentro de git: {ruta}")
    if "not a git repository" not in result.stderr.lower():
        raise EnsayoError(f"no se pudo comprobar temporal: {result.stderr}")


def _leer_enlace(destino: Path) -> dict:
    """Read the destination link as a JSON object, accepting a BOM.

    Before: ``destino`` is the repository whose link is to be copied.
    During: reads the fixed link path as UTF-8 with BOM support and parses JSON.
    After: returns the object, or raises ``EnsayoError`` for missing or invalid
    content.
    """
    path = destino / ".agent" / "config" / "motor_destination_link.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise EnsayoError(f"enlace ilegible: {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise EnsayoError(f"enlace invalido: {path}")
    return value


def _bash(env: dict[str, str]) -> str:
    """Locate the shell used to execute steps.

    Before: ``env`` is the sanitized process environment.
    During: uses PATH outside Windows and walks Git's installation parents on
    Windows, checking ``bin/bash.exe`` before ``usr/bin/bash.exe``.
    After: returns an existing executable path or raises ``EnsayoError``.
    """
    if os.name != "nt":
        bash = shutil.which("bash", path=env.get("PATH"))
        if bash:
            return bash
        raise EnsayoError("bash no encontrado")
    exec_path = _salida(_repo_root, env, "--exec-path").strip()
    if not exec_path:
        raise EnsayoError("git no dio exec-path")
    current = Path(exec_path).resolve()
    for parent in (current, *current.parents):
        for candidate in (
            parent / "bin" / "bash.exe",
            parent / "usr" / "bin" / "bash.exe",
        ):
            if candidate.is_file():
                return candidate.as_posix()
    raise EnsayoError("bash de git no encontrado")


def _clonar(destino: Path, clon: Path, ganchos: Path, env: dict[str, str]) -> None:
    """Create the shared clone with a private hook path.

    Before: ``destino`` is the source repository and ``clon`` is absent inside
    the private temporary tree.
    During: invokes Git clone with long paths and the private hook override.
    After: returns when the clone exists, otherwise raises ``EnsayoError``.
    """
    orden = [
        "git",
        "-c",
        "core.longpaths=true",
        "-c",
        f"core.hooksPath={ganchos.as_posix()}",
        "clone",
        "--quiet",
        "--shared",
        "--",
        destino.as_posix(),
        clon.as_posix(),
    ]
    result = subprocess.run(
        orden,
        cwd=clon.parent,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
        check=False,
    )
    if result.returncode:
        raise EnsayoError(f"clone fallo: {' '.join(orden)}; stderr: {result.stderr}")


def _comprobar_propio(clon: Path, propia: Path, env: dict[str, str]) -> None:
    """Confirm that the clone and common Git directory stay inside ``propia``.

    Before: ``clon`` was just created by the clone operation.
    During: resolves Git's absolute worktree and common-directory paths.
    After: returns only when both paths are descendants of the private root.
    """
    salida = _salida(
        clon,
        env,
        "rev-parse",
        "--path-format=absolute",
        "--show-toplevel",
        "--git-common-dir",
    ).splitlines()
    if len(salida) != 2:
        raise EnsayoError("git no dio las dos rutas del clon")
    raiz = propia.resolve()
    rutas = [Path(valor).resolve() for valor in salida]
    if any(not ruta.is_relative_to(raiz) for ruta in rutas):
        raise EnsayoError("clon o git comun fuera de la carpeta propia")


def _claves_del_enlace(motor: Path, clon: Path) -> dict[str, str]:
    """Return the four topology paths for the copied link.

    Before: ``motor`` and ``clon`` are resolved roots for this run.
    During: converts both roots to portable slash-separated strings.
    After: returns the four link keys required by the destination contract.
    """
    motor_text = motor.resolve().as_posix()
    clon_text = clon.resolve().as_posix()
    return {
        "motor_root": motor_text,
        "motor_checkout": motor_text,
        "destination_root": clon_text,
        "motor_workspace_root": clon_text,
    }


def _preparar_clon(
    clon: Path,
    propia: Path,
    ganchos: Path,
    motor: Path,
    enlace: dict,
    env: dict[str, str],
) -> None:
    """Prepare identity, hooks, push destination, and topology link.

    Before: ``clon`` passed the ownership check and ``enlace`` came from the
    destination.
    During: writes only inside the private clone and its private temporary tree.
    After: the clone is ready for the steps with no BOM in its link file.
    """
    _salida(clon, env, "config", "user.name", "ensayo")
    _salida(clon, env, "config", "user.email", "ensayo@example.invalid")
    _salida(clon, env, "config", "core.longpaths", "true")
    _salida(clon, env, "config", "core.hooksPath", ganchos.as_posix())
    sin_envio = propia / "sin_envio"
    sin_envio.mkdir()
    _salida(clon, env, "remote", "set-url", "--push", "origin", sin_envio.as_posix())
    enlace.update(_claves_del_enlace(motor, clon))
    link = clon / ".agent" / "config" / "motor_destination_link.json"
    link.parent.mkdir(parents=True, exist_ok=True)
    with link.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(enlace, indent=2, ensure_ascii=False))
        stream.write("\n")


def _mixtos(clon: Path, tramo: list[str], env: dict[str, str]) -> list[str]:
    """Find changed files with mixed index or worktree endings.

    Before: ``tramo`` contains relative changed paths from the clone's range.
    During: asks Git for NUL-delimited end-of-line metadata.
    After: returns only changed paths marked ``i/mixed`` or ``w/mixed``.
    """
    wanted = {path for path in tramo if path}
    mixed: list[str] = []
    for registro in _salida(clon, env, "ls-files", "--eol", "-z").split("\0"):
        if not registro:
            continue
        datos, _, ruta = registro.partition("\t")
        fields = datos.split()
        if len(fields) < 2:
            continue
        if ruta in wanted and ("i/mixed" in fields[:2] or "w/mixed" in fields[:2]):
            mixed.append(ruta)
    return mixed


def _config_comun(repo: Path, env: dict[str, str]) -> Path:
    """Resolve the common Git config path for a repository.

    Before: ``repo`` is a Git repository.
    During: asks Git for its absolute common directory.
    After: returns that directory's ``config`` path.
    """
    common = _salida(
        repo, env, "rev-parse", "--path-format=absolute", "--git-common-dir"
    ).strip()
    return Path(common).resolve() / "config"


def _huella(path: Path) -> bytes | None:
    """Read a config fingerprint without turning absence into an exception.

    Before: ``path`` is a candidate Git config file.
    During: reads its exact bytes.
    After: returns bytes, or ``None`` when the file cannot be read.
    """
    try:
        return path.read_bytes()
    except OSError:
        return None


def _larga(path: Path) -> str:
    """Return a Windows long-path spelling when it is needed.

    Before: ``path`` is the private directory created for this run.
    During: resolves it and adds the Windows long-path prefix when applicable.
    After: returns a filesystem spelling suitable for ``shutil.rmtree``.
    """
    value = os.path.abspath(os.fsdecode(path))
    if os.name == "nt" and not value.startswith("\\\\?\\"):
        return "\\\\?\\" + value
    return value


def _escribible(funcion, ruta, _info) -> None:
    """Make one read-only path writable and retry its removal.

    Before: ``funcion`` is the removal callback and ``ruta`` may be read-only.
    During: grants owner permissions and invokes the callback once.
    After: the callback has received the writable path.
    """
    os.chmod(ruta, 0o700)
    funcion(ruta)


def _borrar(propia: Path) -> bool:
    """Remove the private temporary tree, retrying transient failures.

    Before: ``propia`` is the directory created by this invocation's mkdtemp.
    During: removes it up to three times, waiting between OSError failures.
    After: returns true only when the directory no longer exists.
    """
    for intento in range(3):
        if not propia.exists():
            return True
        try:
            shutil.rmtree(_larga(propia), onerror=_escribible)
        except OSError:
            if intento < 2:
                time.sleep(0.5)
                continue
            return not propia.exists()
        return not propia.exists()
    return not propia.exists()


def _cabeza(destino: Path, env: dict[str, str]) -> str:
    """Read a destination HEAD for the non-blocking change warning.

    Before: ``destino`` is the repository checked before the run.
    During: resolves HEAD through the same sanitized Git environment.
    After: returns the SHA, or an empty string when it cannot be read.
    """
    try:
        return _salida(destino, env, "rev-parse", "HEAD").strip()
    except (EnsayoError, OSError):
        return ""


def _montar(destino, propia, enlace, motor, env) -> tuple[Path, str]:
    """Create and prepare the private clone.

    Before: all pre-mount inputs have passed validation.
    During: creates hooks, clones, verifies ownership, and prepares the clone.
    After: returns the clone path and its initial HEAD SHA.
    """
    clon = propia / "clon"
    ganchos = propia / "ganchos"
    ganchos.mkdir()
    _clonar(destino, clon, ganchos, env)
    _comprobar_propio(clon, propia, env)
    _preparar_clon(clon, propia, ganchos, motor, enlace, env)
    return clon, _salida(clon, env, "rev-parse", "HEAD").strip()


def _controlar(clon, base, motor, env) -> bool:
    """Run every control and inspect changed files and clone residue.

    Before: ``clon`` contains the committed result of the steps.
    During: discovers the changed tramo, runs every control, checks endings and
    reports any uncommitted status line.
    After: returns true when any control, ending, or residue check failed.
    """
    malo = False
    tramo = _salida(
        clon,
        env,
        "diff",
        "--name-only",
        "-z",
        "--no-renames",
        "--diff-filter=d",
        base,
        "HEAD",
    ).split("\0")  # sin vacios
    fichas = [
        ruta
        for ruta in tramo
        if ruta.startswith(".agent/collaboration/FICHA_")
        and ruta.endswith(".md")
        and "/" not in ruta[len(".agent/collaboration/") :]
    ]
    for nombre, orden in _controles(motor, clon, base, fichas):
        codigo = _correr(orden, clon, env)
        _di(f"control {nombre} rc={codigo}")
        malo = malo or codigo != 0
    mixtos = _mixtos(clon, tramo, env)
    _di(f"control finales de linea rc={int(bool(mixtos))}")
    for ruta in mixtos:
        _di(ruta)
    restos = _salida(
        clon, env, "status", "--porcelain", "--untracked-files=all"
    ).splitlines()
    _di(f"control restos rc={int(bool(restos))}")
    for linea in restos:
        _di(linea)
    return malo or bool(mixtos) or bool(restos)


def main(argv=None) -> int:
    """Run one order and always attempt to remove its private tree.

    Before: argv names an existing destination and steps file.
    During: mounts, executes, controls, compares configs, and cleans up.
    After: returns 0, 1, or 2 according to the public order contract.
    """
    parser = argparse.ArgumentParser(description="Ensaya una orden en un clon.")
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--pasos", type=Path, required=True)
    args = parser.parse_args(argv)
    env = _entorno()
    motor = Path(MOTOR_ROOT).resolve()
    propia: Path | None = None
    rc = 1
    try:
        try:
            pasos = args.pasos.expanduser().resolve()
            if not pasos.is_file():
                raise EnsayoError(f"pasos no es fichero: {pasos}")
            destino = args.project_root.expanduser().resolve()
            enlace = _leer_enlace(destino)
            bash = _bash(env)
            antes = {}
            for repo in (destino, motor):
                config = _config_comun(repo, env)
                antes[config] = _huella(config)
            cabeza = _salida(destino, env, "rev-parse", "HEAD").strip()
            _exigir_fuera_de_git(Path(tempfile.gettempdir()), env)
            propia = Path(tempfile.mkdtemp(prefix="ensayo_orden_")).resolve()
            clon, base = _montar(destino, propia, enlace, motor, env)
        except (EnsayoError, OSError) as exc:
            _di(f"no se pudo montar: {exc}")
            rc = 2
        else:
            env.update(
                {
                    "AGENT_PROJECT_ROOT": clon.as_posix(),
                    "ENSAYO_DESTINO": clon.as_posix(),
                    "ENSAYO_MOTOR": motor.as_posix(),
                    "ENSAYO_CARPETA": pasos.parent.as_posix(),
                    "ENSAYO_PYTHON": Path(sys.executable).as_posix(),
                    "PYTHONUTF8": "1",
                    "PYTHONDONTWRITEBYTECODE": "1",
                }
            )
            codigo = _correr([bash, "-eu", pasos.as_posix()], clon, env)
            _di(f"pasos rc={codigo}")
            malo = codigo != 0
            try:
                malo = _controlar(clon, base, motor, env) or malo
            except (EnsayoError, OSError) as exc:
                _di(f"controles no se pudieron ejecutar: {exc}")
                malo = True
            for config, huella in antes.items():
                if _huella(config) != huella:
                    _di(f"CONFIG CAMBIADA: {config}")
                    malo = True
            if _cabeza(destino, env) != cabeza:
                _di("AVISO: el HEAD del destino ha cambiado durante el ensayo")
            rc = int(malo)
    finally:
        if propia is not None and not _borrar(propia):
            _di(f"no se pudo borrar {propia.as_posix()}")
            rc = 1
    _di(f"rc={rc}")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
