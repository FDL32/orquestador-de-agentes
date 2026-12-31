#!/usr/bin/env python3
"""Ejecuta el bloque canonico de un latido sin pasar por un shell.

Before: recibe un fichero LATIDO generado desde la plantilla y un rol activo.
During: valida identidad, paridad del bloque, ordenes, controles de tarea y recibo.
After: guarda el registro binario del tick y devuelve el rc agregado del contrato.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import difflib
import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any


MOTOR = Path(__file__).resolve().parents[2]
TOPE_S = 300
ROLES = ("coordinadora", "supervisora")
_MARKER = re.compile(r"\{\{[^{}\r\n]+\}\}|<[A-Za-z][A-Za-z0-9_.:-]*>")
_EVENT_MARKERS = {"<evento>", "<nivel>", "<motivo>", "<titulo>", "<mensaje>"}
_SUPPORTED_ANGLE = _EVENT_MARKERS | {
    "<roster-sha12>",
    "<guard-rc>",
    "<quota-rc>",
    "<quota-summary>",
    "<project-dir>",
    "<project-dir-supervisora>",
    "<project-dir-coordinadora>",
    "<marker>",
    "<marker-supervisora>",
    "<marker-coordinadora>",
}
_OUTPUT_RE = re.compile(
    r"^tick_(?:coordinadora|supervisora)_[^_]+_\d{8}T\d{6}_\d{6}\.txt$"
)
_WIRING: Any | None = None
_ROSTER_ROLE_KEY: Any | None = None
_GUIONES: Any | None = None
_CI: Any | None = None
_VENTANA: Any | None = None


def _wiring():
    """Carga los helpers de tokenizacion y extraccion del guard.

    Before: el motor contiene el guard junto a este modulo.
    During: carga el fichero por ruta, sin importar el entorno del llamador.
    After: devuelve el modulo cargado o propaga un error legible.
    """
    global _WIRING
    if _WIRING is not None:
        return _WIRING
    path = Path(__file__).with_name("check_latido_alert_wiring.py")
    spec = importlib.util.spec_from_file_location("tick_latido_wiring", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"guard ilegible: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _WIRING = module
    return module


def _roster_role_key():
    """Carga las claves compatibles del roster por la ruta del modulo.

    Before: ``roster_role_key.py`` vive junto a este guion.
    During: carga una unica vez el modulo canonico de claves de coordinacion.
    After: devuelve el modulo con ``ROLE_KEYS`` disponible.
    """
    global _ROSTER_ROLE_KEY
    if _ROSTER_ROLE_KEY is not None:
        return _ROSTER_ROLE_KEY
    path = Path(__file__).with_name("roster_role_key.py")
    spec = importlib.util.spec_from_file_location("tick_latido_roster_role_key", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"guard ilegible: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _ROSTER_ROLE_KEY = module
    return module


def _guiones():
    """Carga el detector de guiones propios por la ruta del motor.

    Before: ``guiones_propios.py`` vive junto a este guion.
    During: carga una unica vez el modulo de deteccion sin usar imports globales.
    After: devuelve el modulo cargado o propaga un error legible.
    """
    global _GUIONES
    if _GUIONES is not None:
        return _GUIONES
    path = Path(__file__).with_name("guiones_propios.py")
    spec = importlib.util.spec_from_file_location("tick_latido_guiones_propios", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"guiones propios ilegible: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _GUIONES = module
    return module


def _ci():
    """Carga el control del CI de lo publicado por la ruta del motor.

    Before: ``ci_publicado.py`` vive junto a este guion.
    During: carga una unica vez el modulo sin usar imports globales.
    After: devuelve el modulo cargado o propaga un error legible.
    """
    global _CI
    if _CI is not None:
        return _CI
    path = Path(__file__).with_name("ci_publicado.py")
    spec = importlib.util.spec_from_file_location("tick_latido_ci_publicado", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"control del CI ilegible: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _CI = module
    return module


def _ventana():
    """Carga la ventana de P43 por la ruta del motor.

    Before: ``ventana_latidos.py`` vive junto a este guion.
    During: carga una unica vez el modulo sin usar imports globales.
    After: devuelve el modulo cargado o propaga un error legible.
    """
    global _VENTANA
    if _VENTANA is not None:
        return _VENTANA
    path = Path(__file__).with_name("ventana_latidos.py")
    spec = importlib.util.spec_from_file_location("tick_latido_ventana", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"ventana de latidos ilegible: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _VENTANA = module
    return module


def _safe_print(value: object = "") -> None:
    """Imprime texto incluso si la consola no representa Unicode.

    Before: ``value`` es una linea de salida del tick.
    During: codifica con la codificacion declarada por stdout y reemplaza lo imposible.
    After: la linea queda escrita sin propagar un error de consola.
    """
    text = str(value)
    stream = sys.stdout
    encoding = getattr(stream, "encoding", None) or "utf-8"
    try:
        if hasattr(stream, "buffer"):
            stream.buffer.write(
                (text + "\n").encode(encoding, errors="backslashreplace")
            )
            stream.flush()
        else:
            safe = text.encode(encoding, errors="backslashreplace").decode(
                encoding, errors="strict"
            )
            stream.write(safe + "\n")
    except (AttributeError, OSError, UnicodeError):
        stream.write(
            text.encode("ascii", errors="backslashreplace").decode("ascii") + "\n"
        )


def ejecuta_orden(
    argumentos: list[str], entorno: dict[str, str]
) -> tuple[int | None, bytes, bytes, str]:
    """Ejecuta una orden con salida temporal y tope de tiempo.

    Before: ``argumentos`` no contiene shell y ``entorno`` es una copia aislada.
    During: captura bytes exactos, mata el proceso en timeout en POSIX (y el arbol
        mediante ``taskkill`` en Windows), y tolera ejecutables ausentes.
    After: devuelve ``(rc, stdout, stderr, motivo)``; rc ``None`` indica fallo de ejecucion.
    """
    if not argumentos:
        return None, b"", b"", "orden vacia"
    out_path = err_path = None
    try:
        with (
            tempfile.NamedTemporaryFile(delete=False) as out,
            tempfile.NamedTemporaryFile(delete=False) as err,
        ):
            out_path, err_path = out.name, err.name
        stdout_handle = stderr_handle = None
        try:
            stdout_handle = open(out_path, "wb")  # noqa: SIM115
            stderr_handle = open(err_path, "wb")  # noqa: SIM115
            process = subprocess.Popen(  # noqa: S603
                argumentos,
                stdin=subprocess.DEVNULL,
                stdout=stdout_handle,
                stderr=stderr_handle,
                env=entorno,
            )
        except (FileNotFoundError, OSError) as exc:
            return None, b"", b"", f"{Path(argumentos[0]).name}: {exc}"
        finally:
            if stdout_handle is not None:
                stdout_handle.close()
            if stderr_handle is not None:
                stderr_handle.close()
        try:
            process.wait(timeout=TOPE_S)
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                subprocess.run(  # noqa: S603
                    ["taskkill", "/T", "/F", "/PID", str(process.pid)],  # noqa: S607
                    capture_output=True,
                    check=False,
                )
            else:
                process.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=10)
            value = (
                None,
                Path(out_path).read_bytes(),
                Path(err_path).read_bytes(),
                f"{Path(argumentos[0]).name} agoto el tiempo",
            )
            return value
        value = (
            process.returncode,
            Path(out_path).read_bytes(),
            Path(err_path).read_bytes(),
            "",
        )
        return value
    finally:
        for item in (out_path, err_path):
            if item:
                with contextlib.suppress(OSError):
                    Path(item).unlink()


def texto_tarea(
    codigo: str, rol: str, vuelo: str, ruta: Path, python: str, motor: Path
) -> str:
    """Construye el texto unico de la tarea programada.

    Before: identidad, rol, vuelo, ruta, interprete y motor ya fueron validados.
    During: normaliza rutas a barras y concatena el contrato sin saltos.
    After: devuelve exactamente el prompt que debe guardar T3.
    """
    ruta_texto = ruta.absolute().as_posix()
    motor_texto = motor.absolute().as_posix()
    return (
        f"Latido de {codigo}, {rol} del vuelo {vuelo}. Sigue ENTERO {ruta_texto}. "
        f"Su bloque de tick se ejecuta con {python} {motor_texto}/scripts/flight/tick_latido.py "
        f"--latido {ruta_texto} --rol {rol}, sin otro guion y sin filtrar su salida. "
        "Si el roster ya no te da este puesto, deshabilita esta tarea y para."
    )


def texto_tarea_reset(
    codigo: str, rol: str, vuelo: str, cupo: str, orden: str, ventana: str, hora: str
) -> str:
    """Construye el prompt literal de la tarea puntual de reset.

    Before: recibe la identidad del puesto, las dos ordenes y la respuesta validada.
    During: concatena las ordenes ya formateadas y conserva sus acentos graves literales.
    After: devuelve una sola linea con la ventana y hora propuestas.
    """
    return (
        f"Latido de reset de `{codigo}`, `{rol}` del vuelo `{vuelo}`. Si el roster ya no te da este puesto, "
        f"borra esta tarea y para. Primero mide el cupo: `{cupo}`. Despues ejecuta: `{orden}` --disparo `{ventana}`"
        f" --despertar `{hora}`. Si la salida dice MOVER, pasa a la cuenta que nombra, entre turnos, los IM y TR claude "
        "que esten en la de refugio; si no hay ninguno, no hagas nada. Si dice ARMAR, REARMAR o NO_MEDIDO y trae "
        "run_at_propuesto_utc, programa esta misma tarea para esa hora y cambia en este texto la ventana y la hora "
        "por las de la salida. En cualquier otro caso, nada mas."
    )


def _orden_reset(bindings: dict[str, str], hilo: str) -> list[str]:
    """Compone la orden reset-watch con la cache que vive junto al monitor.

    Before: ``bindings`` son los valores de la cabecera.
    During: parte la orden de cupo con el analizador del tick.
    After: devuelve la orden; sin monitor, la cache es NO_MEDIDO.
    """
    try:
        parts = _wiring().tokenize(bindings.get("{{COMANDO_CUPO_OPCIONAL}}", ""))
    except ValueError:
        parts = []
    cache = "NO_MEDIDO"
    if ("word", "--monitor") in parts:
        kind, monitor = [*parts, ("op", "")][parts.index(("word", "--monitor")) + 1]
        if kind == "word" and not monitor.startswith("--") and Path(monitor).name:
            cache = Path(monitor).with_name("cc-usage-cache.json").as_posix()
    return [
        bindings["{{PYTHON}}"],
        f"{MOTOR.as_posix()}/scripts/flight/account_cycle.py",
        "reset-watch",
        "--cache",
        cache,
        "--thread-id",
        hilo,
    ]


def _lineas_reset(
    stdout: bytes, command: list[str], identity: dict[str, Any], role: str, cupo: str
) -> list[str]:
    """Traduce una respuesta rc 10 en aviso y tarea, o la marca como ilegible.

    Before: ``stdout`` es la salida cruda del mando y ``command`` su argv.
    During: valida el primer objeto JSON, la resolucion, la hora, la ventana y el task_id.
    After: devuelve dos lineas de control validas o una linea NO_MEDIDO.
    """
    try:
        data = json.loads(stdout.decode("utf-8").split("\n", 1)[0])
        if not isinstance(data, dict):
            raise ValueError("payload no es objeto")
        que, hora, ventana = (
            data["resolucion"],
            data["run_at_propuesto_utc"],
            data["ventana_disparo"],
        )
        if que not in {"ARMAR", "REARMAR"} or not (
            isinstance(hora, str)
            and re.fullmatch(
                r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?Z",
                hora,
            )
            and ventana in {"5h", "semanal"}
        ):
            raise ValueError(que)
        once = data.get("once")
        if que == "REARMAR" and not (
            isinstance(once, dict)
            and isinstance(once.get("task_id"), str)
            and once["task_id"]
        ):
            raise ValueError("task_id ausente")
        task_id = once["task_id"] if que == "REARMAR" else None
        tarea = {
            "titulo": f"latido-reset {identity['codigo']} {ventana}",
            "tipo": "once",
            "runAt": hora,
            "task_id": task_id,
            "prompt": texto_tarea_reset(
                identity["codigo"],
                role,
                identity["vuelo"],
                cupo,
                " ".join(
                    f'"{part}"' if any(char.isspace() for char in part) else part
                    for part in command
                ),
                ventana,
                hora,
            ),
        }
    except (ValueError, KeyError, TypeError):
        return ["NO_MEDIDO latido-reset salida no esperada"]
    return [
        f"AVISO latido-reset {que} {hora}",
        f"TAREA latido-reset {json.dumps(tarea)}",
    ]


def _identity(text: str, role: str) -> dict[str, Any] | None:
    """Lee identidad y cadencia desde las lineas de contrato.

    Before: ``text`` es el contenido UTF-8 del latido.
    During: colapsa espacios para identidad y busca la cadencia declarada.
    After: devuelve campos de identidad o ``None`` si falta cualquier campo.
    """
    compact = " ".join(text.split())
    match = re.search(
        r"Identidad:\s*eres\s+(?P<codigo>[^,]+),\s*(?P<rol>\w+)\s+del\s+vuelo\s+(?P<vuelo>[^,]+),\s*hilo\s+(?P<hilo>[^\s.]+)",
        compact,
        re.IGNORECASE,
    )
    cadence_match = re.search(
        r"cadencia\s+de\s+(?P<min>\d+)\s+minutos", compact, re.IGNORECASE
    )
    identity = match.groupdict() if match else None
    cadence = int(cadence_match.group("min")) if cadence_match else None
    if not identity or cadence is None or identity["rol"] != role:
        return None
    identity["cadencia"] = cadence
    return identity


def _block(text: str, role: str, module: Any) -> list[str]:
    """Extrae lineas del bloque de tick de un rol mediante el guard canonico.

    Before: texto y rol corresponden a una plantilla con marcadores versionados.
    During: delega la localizacion del bloque y descarta solo lineas de valla.
    After: devuelve las lineas comparables del bloque.
    """
    raw = module._template_tick_block(text, role)
    lines = [
        line.strip()
        for line in raw.splitlines()
        if line.strip() not in {"```", "```text"}
    ]
    while lines and not lines[-1]:
        lines.pop()
    return lines


def _marker_names(template_text: str) -> list[str] | None:
    """Lee el orden de marcadores declarado por la plantilla.

    Before: ``template_text`` es la plantilla canonica del latido.
    During: localiza su unica linea de cabecera y extrae sus marcadores.
    After: devuelve el orden declarado o ``None`` si la plantilla es ilegible.
    """
    headers = [
        line
        for line in template_text.splitlines()
        if line.lstrip().startswith("<!-- Marcadores declarados:")
    ]
    if len(headers) != 1:
        return None
    match = re.fullmatch(
        r"\s*<!--\s*Marcadores declarados:\s*(.*?)\s*-->\s*", headers[0]
    )
    if match is None:
        return None
    markers = re.findall(r"\{\{[A-Z][A-Z0-9_]*\}\}", match.group(1))
    return markers or None


def _marker_header(
    text: str, marker_names: list[str]
) -> tuple[dict[str, str] | None, str | None]:
    """Lee una cabecera materializada respetando la gramatica de la plantilla.

    Before: ``text`` es un latido renderizado y ``marker_names`` procede de la plantilla.
    During: exige una sola cabecera y permite espacios solo en los dos marcadores
        declarados como texto libre.
    After: devuelve los valores ligados o el diagnostico de cabecera ilegible.
    """
    headers = [
        line
        for line in text.splitlines()
        if line.lstrip().startswith("<!-- Marcadores declarados:")
    ]
    if len(headers) != 1:
        return None, "TICK_LATIDO_ROTO: cabecera de marcadores ilegible"
    parts = [r"\s*<!--\s*Marcadores declarados:\s*"]
    group_names: list[tuple[str, str]] = []
    for index, marker in enumerate(marker_names):
        name = f"marker_{index}"
        separator = r"\s+" if index else ""
        if marker in {"{{CASCADA_CONTEXTO}}", "{{COMANDO_CUPO_OPCIONAL}}"}:
            value_pattern = r".*?"
        elif marker == "{{CADENCIA_MIN}}":
            value_pattern = r"\d+"
        else:
            value_pattern = r"\S+"
        parts.extend((separator, f"(?P<{name}>{value_pattern})"))
        group_names.append((marker, name))
    parts.append(r"\s*-->\s*")
    match = re.fullmatch("".join(parts), headers[0])
    if match is None:
        return None, "TICK_LATIDO_ROTO: cabecera de marcadores ilegible"
    return {marker: match.group(name) for marker, name in group_names}, None


def _resolved_line(line: str, bindings: dict[str, str]) -> str:
    """Sustituye todos los marcadores ya ligados en una linea.

    Before: ``line`` contiene marcadores declarados y ``bindings`` sus valores.
    During: reemplaza cada marcador ligado sin inferir valores nuevos.
    After: devuelve la linea materializada para la comparacion literal.
    """
    for marker, value in bindings.items():
        line = line.replace(marker, value)
    return line


def _same_path(value: str, expected: Path) -> bool:
    """Compare a rendered path with the active motor.

    Before: ``value`` is a rendered path and ``expected`` is the active motor.
    During: resolve both paths and apply platform case rules.
    After: return whether both identify the same directory.
    """
    try:
        return os.path.normcase(
            str(Path(value.replace("/", os.sep)).resolve())
        ) == os.path.normcase(str(expected.resolve()))
    except (OSError, RuntimeError, ValueError):
        return False


def _parity_engine(
    template: list[str],
    actual: list[str],
    bindings: dict[str, str],
) -> tuple[set[int], set[int], tuple[int, str, str] | None, dict[str, str]]:
    """Compara lineas ya ligadas desde la cabecera, con alineacion estable.

    Before: ``template`` contiene marcadores y ``bindings`` procede de la cabecera.
    During: fija marcadores angulares, alinea las lineas con ``difflib`` y valida
        cada pareja con el matcher canonico.
    After: devuelve diferencias de plantilla, diferencias del latido, primera
        diferencia y los bindings sin inferir valores por mayoria.
    """
    fixed = dict(bindings)
    fixed.update(
        {
            marker: marker
            for line in template
            for marker in _MARKER.findall(line)
            if marker in _SUPPORTED_ANGLE
        }
    )
    expected = [_resolved_line(line, fixed) for line in template]
    matcher = difflib.SequenceMatcher(None, expected, actual, autojunk=False)
    expected_distinct: set[int] = set()
    actual_distinct: set[int] = set()
    first: tuple[int, str, str] | None = None
    pairs: list[tuple[int, int]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            pairs.extend(
                (i, j) for i, j in zip(range(i1, i2), range(j1, j2), strict=False)
            )
            continue
        expected_distinct.update(range(i1, i2))
        actual_distinct.update(range(j1, j2))
        if first is None:
            first = (
                j1 + 1,
                expected[i1] if i1 < len(expected) else "<ausente>",
                actual[j1] if j1 < len(actual) else "<ausente>",
            )
    wiring = _wiring()
    for template_index, actual_index in pairs:
        trial = dict(fixed)
        if not wiring._match_parity_line(
            template[template_index],
            actual[actual_index],
            trial,
        ):
            expected_distinct.add(template_index)
            actual_distinct.add(actual_index)
            if first is None:
                first = (
                    actual_index + 1,
                    expected[template_index],
                    actual[actual_index],
                )
    return expected_distinct, actual_distinct, first, fixed


def _header_contradictions(
    bindings: dict[str, str], identity: dict[str, Any], role: str, latido: Path
) -> list[tuple[str, str, str]]:
    """Contrasta los marcadores de identidad conocidos fuera del bloque.

    Before: la cabecera ya fue parseada y la identidad procede del paso cero.
    During: valida identidad, roster, ruta, cadencia y el proveedor de cupo.
    After: devuelve contradicciones como ``(marcador, esperado, hallado)``.
    """
    expected: dict[str, str] = {
        "{{ROL}}": role,
        "{{ID_PROPIO}}": str(identity["codigo"]),
        "{{HILO_PROPIO}}": str(identity["hilo"]),
        "{{VUELO_ID}}": str(identity["vuelo"]),
        "{{CADENCIA_MIN}}": str(identity["cadencia"]),
        "{{ROL_ROSTER}}": (
            " o ".join(_roster_role_key().ROLE_KEYS)
            if role == "coordinadora"
            else "supervisor"
        ),
    }
    route_marker = (
        "{{LATIDO_COORDINADORA}}"
        if role == "coordinadora"
        else "{{LATIDO_SUPERVISORA}}"
    )
    expected[route_marker] = latido.absolute().as_posix()
    contradictions = []
    for marker, value in expected.items():
        found = bindings.get(marker, "<ausente>")
        if marker == route_marker:
            matches = _same_path(found, latido)
        elif marker == "{{ROL_ROSTER}}" and role == "coordinadora":
            matches = found in _roster_role_key().ROLE_KEYS
        else:
            matches = found == value
        if not matches:
            contradictions.append((marker, value, found))
    quota = bindings.get("{{COMANDO_CUPO_OPCIONAL}}", "")
    if quota:
        try:
            words = [
                value for kind, value in _wiring().tokenize(quota) if kind == "word"
            ]
        except ValueError:
            words = []
        expected_script = (MOTOR / "scripts" / "flight" / "quota_tick.py").resolve()
        actual_script = Path(words[1]) if len(words) > 1 else None
        valid_script = actual_script is not None and os.path.normcase(
            str(actual_script.resolve())
        ) == os.path.normcase(str(expected_script))
        python = bindings.get("{{PYTHON}}", "")
        valid_python = bool(words) and words[0] == python
        if not valid_script or not valid_python:
            expected_quota = f"{python} {expected_script.as_posix()}"
            contradictions.append(("{{COMANDO_CUPO_OPCIONAL}}", expected_quota, quota))
    return contradictions


def _script_name(args: list[str]) -> str:
    """Devuelve el nombre del script de una orden.

    Before: ``args`` es una orden ya tokenizada.
    During: busca el primer argumento Python, PowerShell o script reconocible.
    After: devuelve basename o una cadena vacia.
    """
    for arg in args:
        if arg.endswith((".py", ".ps1")):
            return Path(arg).name
    return ""


def _script_name_from_line(line: str) -> str:
    """Extrae un nombre de script directamente de la linea original.

    Before: ``line`` puede no haber sido tokenizada por el guard.
    During: busca el ultimo componente de una ruta Python o PowerShell.
    After: devuelve el basename o una cadena vacia sin depender de estado previo.
    """
    match = re.search(r"(?:^|[\\/\s])([^\\/\s]+\.(?:py|ps1))(?:\s|$)", line)
    return match.group(1) if match else ""


def _python_from_block(lines: list[str]) -> str:
    """Find the interpreter rendered at the start of a Python command.

    Before: ``lines`` contains a resolved role block.
    During: ignore PowerShell and locate a command containing ``/scripts/``.
    After: return the first token or the current interpreter as fallback.
    """
    for line in lines:
        if ".py" in line and "tick_latido.py" not in line:
            return line.strip().split()[0]
    return sys.executable


def _project_dir() -> str:
    """Calcula la ruta de proyecto Claude derivada del motor.

    Before: ``MOTOR`` es la raiz del motor activo.
    During: reemplaza cada caracter no alfanumerico por guion.
    After: devuelve una ruta absoluta con barras.
    """
    encoded = re.sub(r"[^A-Za-z0-9]", "-", str(MOTOR.resolve()))
    return (Path.home() / ".claude" / "projects" / encoded).as_posix()


def _replace_args(  # noqa: C901
    args: list[str],
    identity: dict[str, Any],
    bindings: dict[str, str],
    roster_path: Path | None,
) -> tuple[list[str] | None, str]:
    """Resuelve marcadores de una orden o clasifica su aplazamiento.

    Before: tokens de una orden, identidad y mediciones disponibles.
    During: sustituye huecos dentro del argumento y conserva quota-summary como un token.
    After: devuelve argumentos ejecutables o ``None`` y el motivo de no ejecucion.
    """
    session_code = identity["codigo"]
    if "--session-code" in args:
        position = args.index("--session-code") + 1
        if position < len(args):
            session_code = args[position]
    values: dict[str, str] = {
        "<marker>": session_code,
        "<marker-supervisora>": session_code,
        "<marker-coordinadora>": session_code,
        "<project-dir>": _project_dir(),
        "<project-dir-supervisora>": _project_dir(),
        "<project-dir-coordinadora>": _project_dir(),
    }
    if roster_path is not None:
        values["<roster-sha12>"] = hashlib.sha256(roster_path.read_bytes()).hexdigest()[
            :12
        ]
    for marker, value in bindings.items():
        if marker.startswith("{{") or marker not in values:
            values[marker] = value
    for marker in _EVENT_MARKERS:
        values.pop(marker, None)
    for marker in ("<guard-rc>", "<quota-rc>", "<quota-summary>"):
        if values.get(marker) == marker:
            values.pop(marker, None)
    for marker in ("<guard-rc>", "<quota-rc>", "<quota-summary>"):
        values.setdefault(marker, marker)
    unresolved: set[str] = set()
    for token in args:
        for marker in _MARKER.findall(token):
            if marker not in values:
                if marker in {"<guard-rc>", "<quota-rc>", "<quota-summary>"}:
                    continue
                unresolved.add(marker)
    if unresolved:
        event_only = unresolved <= _EVENT_MARKERS
        return None, "DE EVENTO" if event_only else "NO EJECUTADA " + ",".join(
            sorted(unresolved)
        )
    return [
        _MARKER.sub(lambda match: values[match.group()], token) for token in args
    ], ""


def _split_redirect(
    parts: list[tuple[str, str]],
) -> tuple[list[str], str | None, str | None]:
    """Validate the single supported final stdout redirect.

    Before: the canonical tokenizer has produced the complete ordered sequence.
    During: accept only one final ``> path`` pair and reject every other operator
        placement.
    After: return command tokens, an optional target, and an error operator.
    """
    tokens = [value for kind, value in parts if kind == "word"]
    operators = [value for kind, value in parts if kind == "op"]
    if not operators:
        return tokens, None, None
    if (
        operators != [">"]
        or len(parts) < 2
        or parts[-2][0] != "op"
        or parts[-2][1] != ">"
        or parts[-1][0] != "word"
    ):
        return tokens, None, " ".join(operators)
    return tokens[:-1], tokens[-1], None


def _unmeasured_command(tokens: list[str], missing: list[tuple[str, str]]) -> list[str]:
    """Remove unavailable measurement options and append one reason per field.

    Before: tokens contain measurement options and marker values.
    During: remove each option together with its following value.
    After: return a valid command with repeatable ``--unmeasured`` arguments.
    """
    remove = {
        "guard_rc": "--guard-rc",
        "quota_rc": "--quota-rc",
        "quota_summary": "--quota-summary",
        "roster_sha12": "--roster-sha12",
    }
    result: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        fields = [field for field, _ in missing if remove[field] == token]
        if fields:
            index += 2
            continue
        if token in {"<guard-rc>", "<quota-rc>", "<quota-summary>", "<roster-sha12>"}:
            index += 1
            continue
        result.append(token)
        index += 1
    for field, reason in missing:
        result.extend(("--unmeasured", f"{field}={reason}"))
    return result


def _first_line(data: bytes) -> str:
    """Decode the first non-empty output line without console encoding failures.

    Before: ``data`` is raw child output.
    During: decode with backslash replacement and skip blank lines.
    After: return one printable line or ``sin salida``.
    """
    for line in data.decode("utf-8", errors="backslashreplace").splitlines():
        if line.strip():
            return line
    return "sin salida"


def _family(line: str) -> str:
    """Derive a family from lowercase identifier segments.

    Before: ``line`` starts with URGENTE or AVISO.
    During: accept only lowercase/digit/underscore segments and stop at the first boundary.
    After: return the family or ``sin-clave`` for invalid keys.
    """
    match = re.match(r"^\s*(?:URGENTE|AVISO)\b\s*(.*)$", line)
    if not match:
        return ""
    rest = match.group(1).strip()
    if not rest or rest.startswith(":"):
        return "sin-clave"
    key = rest.split()[0]
    parts = []
    for part in key.split("-"):
        if not re.fullmatch(r"[a-z0-9_]+", part):
            break
        if re.search(r"\d", part) or (
            len(part) >= 8 and re.fullmatch(r"[0-9a-fA-F]+", part)
        ):
            break
        parts.append(part)
    return "-".join(parts) or "sin-clave"


def _sqlite_tasks(  # noqa: C901
    db: Path, watched: set[str] | None = None
) -> tuple[list[dict[str, Any]] | None, str]:
    """Read enabled interval tasks using a read-only SQLite URI.

    Before: ``db`` points to the state database and ``watched`` are relevant threads.
    During: inspect only enabled interval rows and tolerate broken foreign rows.
    After: return normalized tasks or a named measurement failure.
    """
    if not db.is_file():
        return None, "T3 ausente"
    try:
        connection = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(scheduled_tasks)")
        }
        required = {"thread_id", "prompt", "enabled", "schedule_json"}
        if not required <= columns:
            return None, "tabla scheduled_tasks incompleta"
        rows = []
        for thread_id, prompt, enabled, schedule_json in connection.execute(
            "SELECT thread_id,prompt,enabled,schedule_json FROM scheduled_tasks"
        ):
            if not enabled:
                continue
            try:
                schedule = json.loads(schedule_json)
            except (TypeError, ValueError):
                if watched is not None and thread_id not in watched:
                    continue
                return None, "schedule_json ilegible"
            if not isinstance(schedule, dict):
                if watched is not None and thread_id not in watched:
                    continue
                return None, "schedule_json no es objeto"
            if schedule.get("type") == "interval":
                rows.append(
                    {
                        "thread_id": thread_id,
                        "prompt": prompt,
                        "every": schedule.get("everyMs"),
                    }
                )
        return rows, ""
    except sqlite3.Error as exc:
        return None, str(exc)
    finally:
        with contextlib.suppress(UnboundLocalError, AttributeError):
            connection.close()


def _aviso_p43(
    familia: str, codigo: object, tarea: dict[str, Any] | None, minutos: int | None
) -> str:
    """Escribe un aviso de latido fuera de sitio con la llamada que lo arregla.

    Before: ``tarea`` es la de T3, o ``None`` si no se ha encontrado.
    During: ``minutos`` es la cadencia que toca ahora; ``None`` es en pausa y 0,
        la que ya tenia.
    After: devuelve una linea; sin tarea, solo la familia y el codigo.
    """
    linea = f"AVISO {familia} {codigo}"
    if tarea is None:
        return linea
    return f"{linea}: {_ventana().orden(tarea['id'], minutos)}"


def _task_control_engine(  # noqa: C901
    identity: dict[str, Any],
    role: str,
    latido: Path,
    roster: Path,
    now: float,
    etapa: str = "cerrada",
) -> tuple[list[str], int]:
    """Check task ownership and interval for both active heartbeat posts.

    Before: identity, role, heartbeat path, roster, current time, and P43 stage are available.
    During: validate the roster, state database tasks, and both heartbeat assignments
        against the cadence that the stage asks for.
    After: return task diagnostics and the highest task-control status.
    """
    try:
        roster_data = json.loads(roster.read_text(encoding="utf-8"))
        active = roster_data["active_roles"]
        coordinator = active.get("orquestador", active.get("coordinadora"))
        supervisor = active["supervisor"]
        if not isinstance(coordinator, dict) or not isinstance(supervisor, dict):
            raise ValueError("puestos ilegibles")
    except (OSError, UnicodeError, ValueError, KeyError, TypeError) as exc:
        return [f"NO_MEDIDO latido-tarea roster={exc}"], 2
    context = roster_data.get("cadena_contexto", [])
    if not isinstance(context, list):
        return ["NO_MEDIDO latido-tarea cadena_contexto no es lista"], 2
    db_value = os.environ.get("T3_STATE_DB")
    db = (
        Path(db_value)
        if db_value
        else Path.home() / ".t3" / "userdata" / "statev2.sqlite"
    )
    watched = {coordinator.get("threadId"), supervisor.get("threadId")}
    watched.update(
        entry.get("threadId")
        for entry in context
        if isinstance(entry, dict) and entry.get("threadId")
    )
    tasks, reason = _sqlite_tasks(db, watched)
    if tasks is None:
        return [f"NO_MEDIDO latido-tarea {reason}"], 2
    python = sys.executable
    for line in _block(latido.read_text(encoding="utf-8-sig"), role, _wiring()):
        if ".py" in line and "tick_latido.py" not in line:
            python = line.strip().split()[0]
            break
    expected = texto_tarea(
        identity["codigo"],
        role,
        identity["vuelo"],
        latido,
        python or sys.executable,
        MOTOR,
    )
    own = coordinator if role == "coordinadora" else supervisor
    other_role = "supervisora" if role == "coordinadora" else "coordinadora"
    other = supervisor if role == "coordinadora" else coordinator
    messages: list[str] = []
    status = 0
    ventana = _ventana()
    try:
        todas = ventana.tareas(db)
    except sqlite3.Error as exc:
        todas = []
        messages.append(f"NO_MEDIDO latido-p43 tareas: {exc}")

    def tarea_de(puesto: dict[str, Any], rol: str, encendida: bool):
        """Before: puesto y rol son los del roster. During: busca su latido por el texto.
        After: devuelve el ultimo en ese estado, o ``None``.
        """
        inicio = f"Latido de {puesto.get('session_code')}, {rol} "
        suyas = [
            tarea
            for tarea in todas
            if tarea["hilo"] == puesto.get("threadId")
            and tarea["encendida"] is encendida
            and tarea["texto"].startswith(inicio)
        ]
        return suyas[-1] if suyas else None

    toca = ventana.cadencia(etapa, role, identity["cadencia"])
    if own.get("session_code") != identity.get("codigo"):
        messages.append(f"AVISO latido-tarea-puesto-distinto {identity.get('codigo')}")
        status = 1
    matches = [task for task in tasks if task["thread_id"] == own.get("threadId")]
    if toca is None:
        if matches:
            messages.append(
                _aviso_p43(
                    "latido-tarea-sobra",
                    identity.get("codigo"),
                    tarea_de(own, role, True),
                    None,
                )
            )
            status = 1
    elif len(matches) != 1:
        messages.append(
            _aviso_p43(
                f"latido-tarea-{'ninguna' if not matches else 'mas-de-una'}",
                identity.get("codigo"),
                None if matches else tarea_de(own, role, False),
                toca,
            )
        )
        status = 1
    elif matches[0]["prompt"] != expected or matches[0]["every"] != toca * 60000:
        messages.append(
            _aviso_p43(
                "latido-tarea-texto-o-intervalo-distinto",
                identity.get("codigo"),
                tarea_de(own, role, True) if matches[0]["prompt"] == expected else None,
                toca,
            )
        )
        status = 1
    other_matches = [
        task for task in tasks if task["thread_id"] == other.get("threadId")
    ]
    # La cadencia habitual del otro se lee mas abajo; aqui solo si toca pausa.
    otro_en_pausa = ventana.cadencia(etapa, other_role, 0) is None
    if otro_en_pausa and other_matches:
        messages.append(
            _aviso_p43(
                "latido-tarea-otro-sobra",
                other.get("session_code"),
                tarea_de(other, other_role, True),
                None,
            )
        )
        status = 1
    elif not otro_en_pausa and len(other_matches) != 1:
        parada = None if other_matches else tarea_de(other, other_role, False)
        messages.append(
            _aviso_p43(
                f"latido-tarea-otro-{'ninguna' if not other_matches else 'mas-de-una'}",
                other.get("session_code"),
                parada,
                0,
            )
        )
        status = 1
    if otro_en_pausa or len(other_matches) != 1:
        other_matches = []
    other_prompt = "" if not other_matches else str(other_matches[0]["prompt"])
    route_match = re.search(r"Sigue ENTERO (.+?)\. Su bloque", other_prompt)
    if route_match is None and other_matches:
        messages.append(
            f"AVISO latido-tarea-otro-texto-distinto {other.get('session_code')}"
        )
        status = 1
    if route_match is not None:
        try:
            other_path = Path(route_match.group(1))
            other_text = other_path.read_text(encoding="utf-8-sig")
            other_identity = _identity(other_text, other_role)
            if other_identity is None:
                raise ValueError("latido del otro puesto ilegible")
            other_python = sys.executable
            for line in _block(other_text, other_role, _wiring()):
                if ".py" in line and "tick_latido.py" not in line:
                    other_python = line.strip().split()[0]
                    break
            expected_other = texto_tarea(
                other_identity["codigo"],
                other_role,
                other_identity["vuelo"],
                other_path,
                other_python,
                MOTOR,
            )
            toca_otro = ventana.cadencia(etapa, other_role, other_identity["cadencia"])
            mal_texto = (
                other_identity["codigo"] != other.get("session_code")
                or other_prompt != expected_other
            )
            if mal_texto or other_matches[0]["every"] != toca_otro * 60000:
                messages.append(
                    _aviso_p43(
                        "latido-tarea-otro-texto-o-intervalo-distinto",
                        other.get("session_code"),
                        None if mal_texto else tarea_de(other, other_role, True),
                        toca_otro,
                    )
                )
                status = 1
        except (OSError, UnicodeError, ValueError, RuntimeError) as exc:
            messages.append(f"AVISO latido-tarea-otro {exc}")
            status = 1
    active_ids = {coordinator.get("threadId"), supervisor.get("threadId")}
    for entry in context:
        if not isinstance(entry, dict) or entry.get("threadId") in active_ids:
            continue
        if any(task["thread_id"] == entry.get("threadId") for task in tasks):
            messages.append(
                f"AVISO latido-tarea-viva {entry.get('session_code', entry.get('threadId'))}"
            )
            status = 1
    if etapa in ventana.ABIERTAS:
        for tarea in todas:
            if (
                tarea["encendida"]
                and tarea["hilo"] not in watched
                and ventana.es_latido(tarea["texto"], identity["vuelo"])
            ):
                messages.append(
                    _aviso_p43("latido-tarea-ajena-sobra", tarea["hilo"], tarea, None)
                )
                status = 1
    return messages, status


def _cleanup(ops: Path, now: float, keep: Path | None = None) -> None:
    """Remove only tick output files older than seven days.

    Before: ``ops`` is an existing operation directory and ``now`` is epoch time.
    During: match only the exact tick text filename pattern and compare mtime,
        preserving the output just written by the current tick.
    After: old matching files are removed; all other files remain untouched.
    """
    for path in ops.iterdir():
        if keep is not None and path == keep:
            continue
        if _OUTPUT_RE.fullmatch(path.name):
            try:
                if now - path.stat().st_mtime > 7 * 86400:
                    path.unlink()
            except OSError:
                pass


def _control_recibo(  # noqa: C901
    ops: Path,
    role: str,
    roster: Path,
    now: float,
    etapa: str = "cerrada",
    desde: float = 0.0,
) -> tuple[list[str], int, str]:
    """Check freshness of the other heartbeat receipt.

    Before: ``ops`` contains zero or more JSONL tick records and roster names both posts.
    During: ignore broken JSON lines, select the other role/code, and compare age to three
        cadences; the age never counts time before the current P43 stage began.
    After: return messages, rc, and the other session code for the next record.
    """
    try:
        data = json.loads(roster.read_text(encoding="utf-8"))
        active = data["active_roles"]
        coordinator = active.get("orquestador", active.get("coordinadora"))
        supervisor = active["supervisor"]
        other = supervisor if role == "coordinadora" else coordinator
        other_role = "supervisora" if role == "coordinadora" else "coordinadora"
        other_code = other["session_code"]
    except (OSError, UnicodeError, ValueError, KeyError, TypeError) as exc:
        return [f"NO_MEDIDO latido-recibo roster={exc}"], 2, ""
    if _ventana().cadencia(etapa, other_role, 0) is None:
        return [], 0, other_code
    path = ops / "latido_ticks.jsonl"
    if not path.exists():
        return [], 0, other_code
    if not path.is_file():
        return ["NO_MEDIDO latido-recibo fichero ilegible"], 2, other_code
    try:
        records = []
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                value = json.loads(line)
            except (TypeError, ValueError):
                continue
            if isinstance(value, dict):
                records.append(value)
    except (OSError, UnicodeError) as exc:
        return [f"NO_MEDIDO latido-recibo fichero={exc}"], 2, other_code
    direct = [
        record
        for record in records
        if record.get("rol") == other_role and record.get("codigo") == other_code
    ]
    source = direct[-1] if direct else None
    fallback_source = False
    if source is None:
        own = [
            record
            for record in records
            if record.get("rol") == role and record.get("otro_codigo") == other_code
        ]
        source = own[0] if own else None
        fallback_source = source is not None
    if source is None:
        return [], 0, other_code
    try:
        cadence = float(source.get("cadencia_min"))
        if fallback_source:
            db_value = os.environ.get("T3_STATE_DB")
            db = (
                Path(db_value)
                if db_value
                else Path.home() / ".t3" / "userdata" / "statev2.sqlite"
            )
            task_rows, _ = _sqlite_tasks(db, {other.get("threadId")})
            if task_rows:
                other_task = next(
                    (
                        task
                        for task in task_rows
                        if task["thread_id"] == other.get("threadId")
                    ),
                    None,
                )
                if other_task and other_task.get("every"):
                    cadence = float(other_task["every"]) / 60000
        age = now - max(float(source.get("fecha")), desde)
    except (TypeError, ValueError):
        return ["NO_MEDIDO latido-recibo cadencia o fecha ilegible"], 2, other_code
    if age >= cadence * 3 * 60:
        return (
            [f"AVISO latido-recibo {other_code} edad={int(age // 60)}m"],
            1,
            other_code,
        )
    return [], 0, other_code


def _main_engine(  # noqa: C901
    argv: list[str] | None = None,
    *,
    ejecuta: Callable = ejecuta_orden,
    ahora: float | None = None,
) -> int:
    """Run one heartbeat or print its schedule payload.

    Before: ``argv`` names a heartbeat and role; optional dependencies are injectable for tests.
    During: validate parity, execute safe commands, run controls, persist raw output and JSONL.
    After: return 0/1/2/3 by the documented priority; unexpected exceptions return 2 with a named line.
    """
    print = _safe_print
    try:
        import argparse

        parser = argparse.ArgumentParser()
        parser.add_argument("--latido", required=True)
        parser.add_argument("--rol", choices=ROLES, required=True)
        parser.add_argument("--programar", action="store_true")
        args = parser.parse_args(argv)
        now = time.time() if ahora is None else ahora
        latido = Path(args.latido)
        text = latido.read_text(encoding="utf-8-sig")
        identity = _identity(text, args.rol)
        if identity is None:
            print("TICK_LATIDO_ROTO: identidad, rol o cadencia ilegible")
            return 2
        wiring = _wiring()
        actual_lines = _block(text, args.rol, wiring)
        python_value = _python_from_block(actual_lines)
        if args.programar:
            print(f"titulo: Latido {identity['codigo']}")
            print(
                f"texto: {texto_tarea(identity['codigo'], args.rol, identity['vuelo'], latido, python_value, MOTOR)}"
            )
            print(
                f'intervalo: {{"type":"interval","everyMs":{identity["cadencia"] * 60000}}}'
            )
            return 0
        template_path = (
            MOTOR / "prompts" / "vuelo_pilares_templates" / "LATIDO_PLANTILLA.md"
        )
        template_lines = _block(
            template_path.read_text(encoding="utf-8"), args.rol, wiring
        )
        marker_names = _marker_names(template_path.read_text(encoding="utf-8"))
        header_bindings, header_error = _marker_header(text, marker_names or [])
        if header_error or header_bindings is None or marker_names is None:
            print(header_error or "TICK_LATIDO_ROTO: cabecera de marcadores ilegible")
            return 2
        if not _same_path(header_bindings["{{MOTOR_ROOT}}"], MOTOR):
            header_bindings["{{MOTOR_ROOT}}"] = MOTOR.resolve().as_posix()
        header_contradictions = _header_contradictions(
            header_bindings, identity, args.rol, latido
        )
        contradictions = list(header_contradictions)
        quota_step = re.search(
            r"Mide cupo y cuenta con `([^`]*)`", " ".join(text.split())
        )
        quota_header = header_bindings.get("{{COMANDO_CUPO_OPCIONAL}}", "")
        normalized_quota_header = " ".join(quota_header.split())
        if quota_step is None or quota_step.group(1) != normalized_quota_header:
            contradictions.append(
                (
                    "{{COMANDO_CUPO_OPCIONAL}}",
                    quota_header,
                    "<paso 7 ilegible>" if quota_step is None else quota_step.group(1),
                )
            )
        quota_header_contradiction = any(
            marker == "{{COMANDO_CUPO_OPCIONAL}}"
            for marker, _, _ in header_contradictions
        )
        different, actual_different, first_difference, bindings = _parity_engine(
            template_lines, actual_lines, header_bindings
        )
        if quota_header_contradiction:
            quota_line = header_bindings.get("{{COMANDO_CUPO_OPCIONAL}}", "")
            actual_different.update(
                index for index, line in enumerate(actual_lines) if line == quota_line
            )
        ops_value = bindings.get("{{OPS_DIR}}", "")
        roster_value = bindings.get("{{FLIGHT_DIR}}", "")
        if not ops_value or not roster_value:
            print("TICK_LATIDO_ROTO: falta --ops-dir o --roster-path")
            return 2
        ops, roster = Path(ops_value), Path(roster_value)
        if roster.is_dir():
            roster = roster / "flight_roster.json"
        if not ops.is_dir():
            print("TICK_LATIDO_ROTO: ops-dir ilegible")
            return 2
        if contradictions:
            for marker, expected, found in contradictions:
                print(
                    f"BLOQUE DISTINTO cabecera {marker} esperado={expected} hallado={found}"
                )
            print("vuelve a generar el latido con render_latido.py --from-template")
        if first_difference:
            line_number, expected, found = first_difference
            print(
                f"BLOQUE DISTINTO linea={line_number} esperado={expected} hallado={found}"
            )
            print("vuelve a generar el latido con render_latido.py --from-template")
        env = os.environ.copy()
        tick_id = f"{identity['codigo']}-{dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime('%Y%m%dT%H%M%S')}-{os.getpid()}"
        env["LATIDO_TICK_ID"] = tick_id
        failures = False
        results: list[dict[str, Any]] = []
        outputs: list[tuple[str, int | None, bytes, bytes, str, list[str]]] = []
        pending: list[tuple[int, str, list[str], str | None]] = []
        for index, line in enumerate(actual_lines):
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            if index in actual_different:
                print(f"NO EJECUTADA linea={index + 1} motivo=bloque-distinto {line}")
                results.append(
                    {
                        "nombre": "orden",
                        "estado": "NO EJECUTADA bloque-distinto",
                        "rc": 2,
                        "texto": line,
                    }
                )
                failures = True
                continue
            tokens: list[str] = []
            try:
                parts = wiring.tokenize(line)
                tokens = [value for kind, value in parts if kind == "word"]
            except ValueError as exc:
                name = _script_name_from_line(line)
                results.append(
                    {
                        "nombre": name,
                        "estado": "NO EJECUTADA",
                        "rc": 2,
                        "texto": line,
                        "motivo": str(exc),
                    }
                )
                print(f"NO EJECUTADA {name} {exc}")
                continue
            command_tokens, redirect, operator_error = _split_redirect(parts)
            if operator_error:
                name = _script_name(tokens)
                print(f"NO EJECUTADA {name} operador={operator_error}")
                results.append(
                    {
                        "nombre": name,
                        "estado": "NO EJECUTADA",
                        "rc": 2,
                        "texto": line,
                        "motivo": f"operador={operator_error}",
                    }
                )
                continue
            dependency = any(
                marker in line
                for marker in (
                    "<guard-rc>",
                    "<quota-rc>",
                    "<quota-summary>",
                    "<roster-sha12>",
                )
            )
            resolved, reason = _replace_args(
                command_tokens, identity, bindings, roster if roster.is_file() else None
            )
            if dependency:
                pending.append((index, line, command_tokens, redirect))
                continue
            if resolved is None:
                print(f"{_script_name(tokens)} {reason}")
                results.append(
                    {
                        "nombre": _script_name(tokens),
                        "estado": reason,
                        "rc": 0 if reason == "DE EVENTO" else 2,
                        "texto": line,
                        "motivo": reason,
                    }
                )
                continue
            command = resolved
            rc, stdout, stderr, reason = ejecuta(command, env)
            name = _script_name(command)
            outputs.append((name, rc, stdout, stderr, reason, command))
            results.append({"nombre": name, "estado": "ejecutada", "rc": rc})
            if redirect and rc is not None:
                try:
                    Path(redirect).write_bytes(stdout)
                except OSError as exc:
                    failures = True
                    print(f"NO EJECUTADA salida={redirect}: {exc}")
            if name == "quota_tick.py":
                if rc is not None:
                    bindings["<quota-rc>"] = str(rc)
                quota = next(
                    (
                        line
                        for line in (stdout + b"\n" + stderr)
                        .decode("utf-8", errors="backslashreplace")
                        .splitlines()
                        if "QUOTA" in line
                    ),
                    "",
                )
                if quota:
                    bindings["<quota-summary>"] = quota
            if name == "check_roster_matches_acting_thread.py" and rc is not None:
                bindings["<guard-rc>"] = str(rc)
        for _index, line, tokens, redirect in pending:
            command, reason = _replace_args(
                tokens, identity, bindings, roster if roster.is_file() else None
            )
            fields = []
            if "<guard-rc>" in line and bindings.get("<guard-rc>") in {
                None,
                "<guard-rc>",
            }:
                fields.append(("guard_rc", "guard no medido"))
            if "<quota-rc>" in line and bindings.get("<quota-rc>") in {
                None,
                "<quota-rc>",
            }:
                fields.append(("quota_rc", "cupo no medido"))
            if "<quota-summary>" in line and bindings.get("<quota-summary>") in {
                None,
                "<quota-summary>",
            }:
                fields.append(("quota_summary", "cupo no medido"))
            if "<roster-sha12>" in line and not roster.is_file():
                fields.append(("roster_sha12", "roster no medible"))
            if fields and command is not None:
                command = _unmeasured_command(command, fields)
            elif command is None:
                command = _unmeasured_command(tokens, fields)
            rc, stdout, stderr, reason = ejecuta(command, env)
            name = _script_name(command)
            outputs.append((name, rc, stdout, stderr, reason, command))
            results.append({"nombre": name, "estado": "ejecutada", "rc": rc})
            if redirect and rc is not None:
                try:
                    Path(redirect).write_bytes(stdout)
                except OSError as exc:
                    failures = True
                    print(f"NO EJECUTADA salida={redirect}: {exc}")
        reset_lines: list[str] = []
        if outputs:
            command = _orden_reset(header_bindings, identity["hilo"])
            rc, stdout, stderr, reason = ejecuta(command, env)
            outputs.append((_script_name(command), rc, stdout, stderr, reason, command))
            results.append(
                {"nombre": _script_name(command), "estado": "ejecutada", "rc": rc}
            )
            if rc == 10:
                if header_bindings["{{HILO_PROPIO}}"] != identity["hilo"]:
                    reset_lines = [
                        "NO_MEDIDO latido-reset hilo distinto en la cabecera"
                    ]
                else:
                    reset_lines = _lineas_reset(
                        stdout, command, identity, args.rol, quota_header
                    )
        stamp = dt.datetime.fromtimestamp(now, dt.timezone.utc)
        output_path = (
            ops
            / f"tick_{args.rol}_{identity['codigo']}_{stamp.strftime('%Y%m%dT%H%M%S_%f')}.txt"
        )
        with output_path.open("wb") as handle:
            for _name, rc, stdout, stderr, _reason, command in outputs:
                handle.write(f"ORDEN {' '.join(command)} rc={rc}\n".encode())
                handle.write(stdout)
                handle.write(stderr)
                if _reason:
                    handle.write(
                        f"NO EJECUTADA {' '.join(command)} motivo={_reason}\n".encode()
                    )
            for result in results:
                if result["estado"] != "ejecutada":
                    handle.write(
                        f"NO EJECUTADA {result.get('texto', result['nombre'])} motivo={result.get('motivo', result['estado'])} rc={result['rc']}\n".encode()
                    )
        _cleanup(ops, now, output_path)
        warnings = 0
        failures = (
            failures
            or bool(contradictions)
            or bool(different)
            or bool(actual_different)
            or any(
                item["rc"] in (2, None) or item["estado"].startswith("NO EJECUTADA")
                for item in results
            )
        )
        stall_three = False
        families: Counter[str] = Counter()
        for name, rc, stdout, stderr, reason, _command in outputs:
            data = stdout + b"\n" + stderr
            lines = data.decode("utf-8", errors="backslashreplace").splitlines()
            for line in lines:
                if line.startswith(
                    (
                        "ASENTAR",
                        "ESPERA",
                        "PAUSADA",
                        "NO_MEDIDO",
                        "ASIENTO",
                        "CTX_LECTURA",
                    )
                ):
                    print(line)
                if (
                    re.match(r"^\s*(?:URGENTE|AVISO)\b", line)
                    and _family(line) == "sin-clave"
                ):
                    print(line)
                if re.match(r"^\s*(?:URGENTE|AVISO)\b", line):
                    families[_family(line)] += 1
                    warnings += 1
                if (
                    line.startswith("CTX_LECTURA")
                    and re.search(r"\bestado=OK\b", line) is None
                ):
                    warnings += 1
            if name == "comms_alert.py" and "--scan" in _command:
                if rc == 0:
                    warnings += 1
                elif rc == 2:
                    failures = True
            elif rc == 10:
                warnings += 1
            if name == "flight_stall_check.py" and rc == 3:
                stall_three = True
            print(f"{name} rc {rc if rc is not None else 'None'} {_first_line(data)}")
            if reason:
                print(f"NO EJECUTADA {name}: {reason}")
        ventana = _ventana().mira(roster.parent, MOTOR)
        control_lines, control_rc = _task_control_engine(
            identity, args.rol, latido, roster, now, ventana.etapa
        )
        receipt_lines, receipt_rc, other_code = _control_recibo(
            ops, args.rol, roster, now, ventana.etapa, ventana.desde
        )
        control_lines.extend(receipt_lines)
        if ventana.motivo:
            control_lines.append(f"NO_MEDIDO latido-p43 {ventana.motivo}")
        elif ventana.etapa != "cerrada":
            control_lines.append(f"P43 {ventana.etapa}")
        control_lines.extend(reset_lines)
        try:
            own_lines, own_rc = _guiones().revisa(
                args.rol, ops, roster.parent, MOTOR, now
            )
        except Exception as exc:
            own_lines, own_rc = (
                [f"NO_MEDIDO guion-propio: {type(exc).__name__}: {exc}"],
                2,
            )
        control_lines.extend(own_lines)
        control_rc = max(control_rc, own_rc)
        try:
            ci_lines, ci_rc = _ci().revisa(args.rol, roster.parent, MOTOR, now)
        except Exception as exc:
            ci_lines, ci_rc = [f"NO_MEDIDO ci: {type(exc).__name__}: {exc}"], 1
        control_lines.extend(ci_lines)
        control_rc = max(control_rc, ci_rc)
        if not bindings.get("{{COMANDO_CUPO_OPCIONAL}}"):
            control_lines.append("NO_MEDIDO cupo: el latido no trae orden de cupo")
            control_rc = max(control_rc, 1)
        control_rc = max(control_rc, receipt_rc)
        for line in control_lines:
            print(line)
            if line.startswith("AVISO"):
                families[_family(line)] += 1
                warnings += 1
            elif line.startswith("NO_MEDIDO"):
                warnings += 1
        for family, count in families.items():
            print(f"familia {family}: {count}")
        print(f"avisos total: {sum(families.values())}")
        rc_final = (
            2
            if failures or control_rc == 2
            else 3
            if stall_three
            else 1
            if warnings
            or any((rc not in (0, 10, None) for _, rc, *_ in outputs))
            or control_rc
            else 0
        )
        record = {
            "fecha": now,
            "fecha_iso": stamp.isoformat(),
            "rol": args.rol,
            "codigo": identity["codigo"],
            "latido_sha12": hashlib.sha256(latido.read_bytes()).hexdigest()[:12],
            "bloque_sha12": hashlib.sha256(
                "\n".join(actual_lines).encode()
            ).hexdigest()[:12],
            "ordenes": results,
            "familias": dict(families),
            "rc": rc_final,
            "cadencia_min": identity["cadencia"],
            "otro_codigo": other_code,
            "tick_id": tick_id,
            "salida": str(output_path),
        }
        with (ops / "latido_ticks.jsonl").open("ab") as handle:
            handle.write(
                (
                    json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
                ).encode("utf-8")
            )
        return rc_final
    except Exception as exc:
        print(f"TICK_LATIDO_ROTO: {type(exc).__name__}: {exc}")
        return 2


def main(
    argv: list[str] | None = None,
    *,
    ejecuta: Callable = ejecuta_orden,
    ahora: float | None = None,
) -> int:
    """Coordina la ejecucion del tick.

    Before: recibe argumentos CLI y dependencias opcionales.
    During: delega la ejecucion al motor de compatibilidad.
    After: devuelve el rc del tick.
    """
    return _main_engine(argv, ejecuta=ejecuta, ahora=ahora)


if __name__ == "__main__":
    raise SystemExit(main())
