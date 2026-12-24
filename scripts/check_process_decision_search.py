#!/usr/bin/env python
"""Guard: una decision de proceso DECLARADA en un artefacto debe declarar su
busqueda previa de protocolo (AGENTS.md, WOT-2026-104b) o su recibo
mecanico PRIMARY_SOURCE_CHECK (WOT-2026-231a).

Que protege
-----------
AGENTS.md seccion "Decision de proceso sin instruccion exacta => BUSCA
protocolo documentado antes de suponer uno (2026-10-14)" y el contrato de
escalado A8 (.agent/rules/common/contract_full_read_and_process_search.md).
El guard cablea dos modos complementarios:
1. Modo retrocompatible 104b: cuando un artefacto se autodeclara con el
   marcador DECISION DE PROCESO:, exige BUSQUEDA-PREVIA: o un recibo valido.
2. Modo obligatorio (--mandatory, WOT-2026-231a): invocado directamente por
   entrypoints tipificados; exige la presencia y validez del recibo
   PRIMARY_SOURCE_CHECK independientemente de cualquier marcador.

Estructura de PRIMARY_SOURCE_CHECK
----------------------------------
El recibo vive dentro del artefacto auditado en formato estructurado (YAML)
y declara:
- estado: TIPIFICADA-FORMA o NO TIPIFICADA.
- universo: mapeo de raices declaradas a su conteo respectivo.
- conteo_total: suma entera de los conteos declarados.
- comando, cwd, root, fecha, rc: metadatos obligatorios de ejecucion.
- revision_motor (opcional en el recibo): sha completo del motor en que se midio;
  solo cuenta con delivery_authority: repo_motor.
- citas: lista de {ruta, linea, texto} comprobadas sobre ficheros versionados.
En caso de NO TIPIFICADA:
- conflicto: descripcion explicita del motivo.
- siguiente_peldano: escalado formal (supervisora, bucle_de_gobierno, usuario).
- control_positivo: estructura con el mismo universo y una cita comprobable.

ALCANCE DECLARADO (lo que este guard NO hace)
----------------------------------------------
Verifica que la forma y las citas existan y contengan el texto literal en el
universo versionado. La semantica de la cita queda fuera del checker y NO se
certifica (WOT-2026-231a).

Before / During / After
-----------------------
Before: recibe rutas de artefactos y opcionalmente el flag --mandatory.
During: elimina fences de codigo; valida el marcador y BUSQUEDA-PREVIA: en
    modo general, o parsea y valida exhaustivamente PRIMARY_SOURCE_CHECK:
    en modo obligatorio o cuando el recibo esta presente.
After: exit 0 si cumple; exit 1 con defecto exacto; exit 2 si la ruta no existe.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

import yaml


_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
_AGENT_DIR = _REPO_ROOT / ".agent"
if str(_AGENT_DIR) not in sys.path:
    sys.path.insert(1, str(_AGENT_DIR))


_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)

_DECISION_MARKER_RE = re.compile(
    r"(?m)^[ 	]*(?:#{1,6}[ 	]*|[-*][ 	]*)?DECISION DE PROCESO\s*:",
    re.IGNORECASE,
)

_BUSQUEDA_MARKER_RE = re.compile(
    r"(?m)^[ 	]*(?:#{1,6}[ 	]*|[-*][ 	]*)?BUSQUEDA-PREVIA\s*:",
    re.IGNORECASE,
)

_PRIMARY_SOURCE_RE = re.compile(
    r"(?m)^[ 	]*(?:#{1,6}[ 	]*|[-*][ 	]*)?PRIMARY_SOURCE_CHECK\s*:",
    re.IGNORECASE,
)

_PROTOCOLO_ENCONTRADO_LABEL_RE = re.compile(r"(?i)PROTOCOLO ENCONTRADO\s*:")

_PROTOCOLO_ENCONTRADO_RE = re.compile(r"(?im)PROTOCOLO ENCONTRADO\s*:[ 	]*(\S.*)$")

_NO_ENCONTRE_RE = re.compile(r"(?i)NO ENCONTRE PROTOCOLO")

_EXCEPCION_TRIVIAL_RE = re.compile(
    r"(?im)EXCEPCION\s*:\s*trivial\b[ 	]*[-:]?[ 	]*(\S.*)?$"
)

SEMANTIC_DISCLAIMER = (
    "[PRIMARY_SOURCE_CHECK] NOTA: la forma verificable ha sido contrastada; "
    "la semantica de la cita queda fuera del checker y no se certifica."
)

ALLOWED_NEXT_STEPS = {"supervisora", "bucle_de_gobierno", "usuario"}


def _strip_fences(text: str) -> str:
    """Elimina bloques ```...``` para no disparar sobre ejemplos/documentacion."""
    return _FENCE_RE.sub("", text)


def has_decision_marker(text: str) -> bool:
    return bool(_DECISION_MARKER_RE.search(_strip_fences(text)))


def has_primary_source_receipt(text: str) -> bool:
    return bool(_PRIMARY_SOURCE_RE.search(_strip_fences(text)))


def busqueda_previa_defect(text: str) -> str | None:
    """Devuelve el defecto (str) si BUSQUEDA-PREVIA: no cumple, o None si OK."""
    scrubbed = _strip_fences(text)
    if not _BUSQUEDA_MARKER_RE.search(scrubbed):
        return (
            "falta la seccion 'BUSQUEDA-PREVIA:' (exige una de: "
            "'PROTOCOLO ENCONTRADO: <ruta>', 'NO ENCONTRE PROTOCOLO', "
            "'EXCEPCION: trivial <justificacion>')"
        )
    m = _PROTOCOLO_ENCONTRADO_RE.search(scrubbed)
    if m and m.group(1).strip():
        return None
    if _NO_ENCONTRE_RE.search(scrubbed):
        return None
    m = _EXCEPCION_TRIVIAL_RE.search(scrubbed)
    if m and (m.group(1) or "").strip():
        return None
    if m:
        return (
            "'EXCEPCION: trivial' declarada sin texto de justificacion "
            "(una etiqueta vacia no basta)"
        )
    if _PROTOCOLO_ENCONTRADO_LABEL_RE.search(scrubbed):
        return "'PROTOCOLO ENCONTRADO:' declarado sin ruta (texto vacio tras los dos puntos)"
    return (
        "'BUSQUEDA-PREVIA:' presente pero ninguna de las 3 formas validas "
        "('PROTOCOLO ENCONTRADO: <ruta>' / 'NO ENCONTRE PROTOCOLO' / "
        "'EXCEPCION: trivial <justificacion>') esta declarada"
    )


def extract_receipt_data(text: str) -> dict | None:
    """Extrae y parsea el bloque YAML de PRIMARY_SOURCE_CHECK si existe."""
    scrubbed = _strip_fences(text)
    m = _PRIMARY_SOURCE_RE.search(scrubbed)
    if not m:
        return None

    raw_lines = scrubbed[m.start() :].splitlines()
    yaml_lines = [raw_lines[0]]
    for line in raw_lines[1:]:
        stripped = line.strip()
        if not stripped:
            yaml_lines.append(line)
            continue
        if line.startswith((" ", "	")) or (
            line.startswith("- ") and not line.startswith("---")
        ):
            yaml_lines.append(line)
        elif re.match(r"^[a-zA-Z0-9_]+:\s*", line):
            break
        else:
            break

    block = chr(10).join(yaml_lines)
    try:
        parsed = yaml.safe_load(block)
        if isinstance(parsed, dict):
            if "PRIMARY_SOURCE_CHECK" in parsed and isinstance(
                parsed["PRIMARY_SOURCE_CHECK"], dict
            ):
                return parsed["PRIMARY_SOURCE_CHECK"]
            return parsed
    except Exception:
        return None
    return None


def _git_files_for_root(
    root_name: str, base_dir: Path, revision: str | None = None
) -> list[str]:
    """Devuelve solo rutas versionadas de una raiz, opcionalmente en un commit."""
    command = [
        "git",
        "ls-tree",
        "-r",
        "--name-only",
        revision or "HEAD",
        "--",
        root_name,
    ]
    try:
        out = subprocess.check_output(  # noqa: S603
            command,
            cwd=base_dir,
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except (subprocess.SubprocessError, OSError):
        return []
    return [f for f in out.splitlines() if f.strip()]


def _measure_root_count(
    root_name: str, base_dir: Path, revision: str | None = None
) -> int:
    """Mide el conteo de ficheros versionados en una raiz declarada."""
    return len(_git_files_for_root(root_name, base_dir, revision))


def _read_delivery_authority(text: str) -> str | None:
    """Lee la autoridad de entrega con el default legacy de este guard.

    Before: ``text`` puede no declarar ``delivery_authority``.
    During: importa ``scope_gate`` de forma perezosa y delega el parsing con
        default destino. Si ``scope_gate`` no es importable y el texto menciona
        la clave, no se puede saber la autoridad: se devuelve ``None`` para que
        ``_resolve_measurement_scope`` falle cerrado en vez de medir el destino
        (fail-open medido por la revision 2 de WOT-2026-231t).
    After: ``repo_destino`` para recibos legacy, la autoridad declarada, o
        ``None`` cuando el resolvedor canonico no esta disponible y el texto
        menciona ``delivery_authority``.
    """
    try:
        import scope_gate
    except Exception:
        if "delivery_authority" in text:
            return None
        return "repo_destino"
    return scope_gate.read_delivery_authority(text, default="repo_destino")


def _resolve_motor_root(base_dir: Path) -> Path | None:
    """Resuelve el motor enlazado y convierte cualquier fallo en ``None``.

    Before: ``base_dir`` identifica el repositorio destino que puede tener un link.
    During: importa ``runtime.motor_link`` de forma perezosa -- evita arrastrar
        ``runtime.__init__`` (``bus``/``resolve_project_root``) al importar el
        guard -- y consulta el resolver unico.
    After: devuelve la raiz del motor o ``None`` si no puede resolverse; un fallo
        de importacion degrada a ``None`` para que ``repo_motor`` falle cerrado.
    """
    try:
        from runtime.motor_link import resolve_motor_root
    except Exception:
        return None
    try:
        return resolve_motor_root(base_dir)
    except Exception:
        return None


def _roots_present_in(root: Path, universo: object, revision: str | None) -> bool:
    """Comprueba que todas las raices declaradas tienen ficheros versionados.

    Before: ``universo`` puede tener una forma no valida.
    During: mide cada clave mediante ``git ls-tree`` en ``root``.
    After: devuelve ``True`` solo si cada raiz mide más de cero ficheros.
    """
    if not isinstance(universo, dict) or not universo:
        return False
    return all(
        _measure_root_count(str(root_name), root, revision) > 0
        for root_name in universo
    )


def _has_motor_link(base_dir: Path) -> bool:
    """True si ``base_dir`` declara un link de destino (tiene el fichero de link).

    Before: ``base_dir`` es la raiz de contexto del recibo.
    During: comprueba la existencia de
        ``.agent/config/motor_destination_link.json`` (el motor nunca lo lleva;
        un destino siempre si esta instalado).
    After: un root que DECLARA link es un destino: nunca se mide como fallback
        aunque sus raices coincidan con las del motor (WOT-2026-231t, revision 2).
    """
    return (base_dir / ".agent" / "config" / "motor_destination_link.json").exists()


def _motor_revision_from_receipt(
    receipt: dict, motor: Path, require: bool, require_ancestor: bool
) -> tuple[str | None, str | None]:
    """Resuelve y valida la revision del motor declarada por un recibo.

    Before: ``receipt`` contiene opcionalmente ``revision_motor`` y ``motor``
        es el arbol Git que se va a medir.
    During: valida el SHA completo, comprueba que sea un commit del motor y,
        cuando se solicita, que sea ancestro de su ``HEAD``.
    After: devuelve ``(revision, None)`` si la revision es valida, o
        ``(None, defecto)`` si falta cuando es obligatoria o no supera un gate.
    """
    sha = receipt.get("revision_motor")
    if sha is None:
        if require:
            return (
                None,
                "falta 'revision_motor' en PRIMARY_SOURCE_CHECK: el sha completo "
                "del motor en que se midio",
            )
        return None, None
    if not isinstance(sha, str) or re.fullmatch(r"[0-9a-f]{40}", sha) is None:
        return (
            None,
            "'revision_motor' debe ser un sha completo de 40 caracteres, entre comillas",
        )

    motor_display = str(motor.resolve())
    try:
        exists = subprocess.run(  # noqa: S603
            ["git", "cat-file", "-e", f"{sha}^{{commit}}"],  # noqa: S607
            cwd=motor,
            capture_output=True,
            check=False,
        )
    except OSError:
        exists = None
    if exists is None or exists.returncode != 0:
        return (
            None,
            f"'revision_motor' {sha[:12]} no existe en el motor '{motor_display}'",
        )

    if require_ancestor:
        try:
            ancestor = subprocess.run(  # noqa: S603
                ["git", "merge-base", "--is-ancestor", sha, "HEAD"],  # noqa: S607
                cwd=motor,
                capture_output=True,
                check=False,
            )
        except OSError:
            ancestor = None
        if ancestor is None or ancestor.returncode != 0:
            return (
                None,
                f"'revision_motor' {sha[:12]} no es ancestro del HEAD del motor "
                f"'{motor_display}'",
            )

    return sha, None


def _resolve_measurement_scope(
    text: str,
    receipt: dict,
    base_dir: Path,
    motor_dir: Path | None,
    revision: str | None,
    *,
    allow_base_dir_fallback: bool = False,
    require_motor_revision: bool = False,
    require_ancestor: bool = True,
) -> tuple[Path | None, str | None, str | None]:
    """Resuelve raiz y revision efectivos para validar un recibo.

    Before: ``receipt`` contiene el universo y ``base_dir`` es el repo de contexto.
    During: aplica autoridad, ``--motor-dir``, link de motor y, SOLO si el llamador
        lo autoriza (``allow_base_dir_fallback``), el fallback de ``base_dir``.
    After: devuelve ``(raiz, revision, error)``. En la rama ``repo_motor`` sin
        motor resoluble se falla cerrado con causa nombrada; ``base_dir`` solo se
        mide si el llamador lo autorizo explicitamente (el CLI con ``--base-dir``
        explicito, que es lo que hace ``rc 0`` con ``--base-dir M`` en m-01) Y ese
        root no declara link de destino (``_has_motor_link``): un destino -- incluso
        con ``--base-dir`` explicito -- nunca se mide "por si acaso" aunque sus
        raices coincidan con las del motor (Objetivo de la ficha y m-02; hueco
        cazado por las dos lentes P34). La ADMISION no activa el fallback, asi que
        jamas mide el destino.

    Con ``revision_motor`` en el recibo se miden citas y conteos en esa revision
    del motor; sin el campo se mide el HEAD (disco) del motor como hasta ahora.
    La ``revision`` del recibo apunta al destino y no se usa en el motor.
    """
    authority = _read_delivery_authority(text)
    if authority is None:
        return (
            None,
            None,
            "no se pudo determinar delivery_authority (scope_gate no importable); "
            "no se mide el destino",
        )
    if authority != "repo_motor":
        return base_dir, revision, None
    if motor_dir is not None:
        motor_revision, defect = _motor_revision_from_receipt(
            receipt, motor_dir, require_motor_revision, require_ancestor
        )
        if defect:
            return None, None, defect
        return motor_dir, motor_revision, None
    resolved = _resolve_motor_root(base_dir)
    if resolved is not None:
        motor_revision, defect = _motor_revision_from_receipt(
            receipt, resolved, require_motor_revision, require_ancestor
        )
        if defect:
            return None, None, defect
        return resolved, motor_revision, None
    if allow_base_dir_fallback and not _has_motor_link(base_dir):
        motor_revision, defect = _motor_revision_from_receipt(
            receipt, base_dir, require_motor_revision, require_ancestor
        )
        if defect:
            return None, None, defect
        effective_revision = motor_revision or revision
        if _roots_present_in(base_dir, receipt.get("universo"), effective_revision):
            return base_dir, effective_revision, None
    return (
        None,
        None,
        "delivery_authority=repo_motor pero no se pudo resolver el motor "
        f"(sin --motor-dir y sin link en '{base_dir}'); no se mide el destino",
    )


def _is_path_in_universe(ruta_str: str, universe_roots: list[str]) -> bool:
    norm_ruta = Path(ruta_str).as_posix().lstrip("./")
    for r in universe_roots:
        norm_r = Path(r).as_posix().lstrip("./").rstrip("/")
        if norm_ruta == norm_r or norm_ruta.startswith(norm_r + "/"):
            return True
    return False


def _read_citation_lines(
    ruta: str, base_dir: Path, revision: str | None
) -> tuple[list[str] | None, str | None]:
    """Lee una cita desde el commit indicado o, por compatibilidad, del disco."""
    if revision is not None:
        try:
            content = subprocess.check_output(  # noqa: S603
                ["git", "show", f"{revision}:{ruta}"],  # noqa: S607
                cwd=base_dir,
                stderr=subprocess.DEVNULL,
            )
        except (subprocess.SubprocessError, OSError):
            return None, (
                f"la ruta citada '{ruta}' no existe en disco ni en el commit "
                f"{revision[:12]}"
            )
    else:
        target_file = base_dir / ruta
        if not target_file.is_file():
            return None, f"la ruta citada '{ruta}' no existe en disco"
        try:
            content = target_file.read_bytes()
        except Exception as e:
            return None, f"error al leer '{ruta}': {e}"
    return content.decode("utf-8", errors="replace").splitlines(), None


def _validate_citation(
    cita: dict,
    universe_roots: list[str],
    base_dir: Path,
    revision: str | None = None,
) -> str | None:
    """Comprueba la forma verificable de una cita de fuente primaria."""
    if not isinstance(cita, dict):
        return "la cita debe ser un objeto con ruta, linea y texto"
    for req in ["ruta", "linea", "texto"]:
        if req not in cita:
            return f"falta el campo obligatorio '{req}' en la cita"

    ruta = str(cita["ruta"])
    if not _is_path_in_universe(ruta, universe_roots):
        return f"la cita '{ruta}' esta fuera del universo declarado o es una fuente omitida"

    try:
        linea = int(cita["linea"])
    except (ValueError, TypeError):
        return f"la linea declarada '{cita['linea']}' debe ser un entero"

    lines, read_error = _read_citation_lines(ruta, base_dir, revision)
    if read_error:
        return read_error
    if lines is None:
        return f"error al leer '{ruta}'"

    if linea < 1 or linea > len(lines):
        return f"la linea {linea} no existe en '{ruta}' (total lineas: {len(lines)})"

    texto = str(cita["texto"])
    if texto not in lines[linea - 1]:
        matching_lines = [
            str(index + 1) for index, line in enumerate(lines) if texto in line
        ][:3]
        suffix = (
            f"; el texto esta en la linea {', '.join(matching_lines)}"
            if matching_lines
            else "; el texto no aparece en el fichero"
        )
        return (
            f"la linea {linea} de '{ruta}' no contiene el texto citado '{texto}'"
            f"{suffix}"
        )

    return None


def _check_receipt_metadata(receipt: dict) -> tuple[str | None, str]:
    """Verifica presencia de campos y estado."""
    if not isinstance(receipt, dict):
        return ("el bloque PRIMARY_SOURCE_CHECK no es un diccionario valido", "")

    if (
        receipt.get("semantica_certificada") is True
        or "certifica semantica" in str(receipt).lower()
    ):
        return (
            "la semantica de la cita no puede declararse como certificada (el checker solo verifica forma)",
            "",
        )

    required_fields = [
        "estado",
        "universo",
        "conteo_total",
        "comando",
        "cwd",
        "root",
        "fecha",
        "rc",
    ]
    for f in required_fields:
        if f not in receipt or receipt[f] is None:
            return (f"falta el campo obligatorio '{f}' en PRIMARY_SOURCE_CHECK", "")

    estado = str(receipt["estado"]).strip().upper()
    if estado not in {"TIPIFICADA-FORMA", "NO TIPIFICADA"}:
        return (
            f"estado '{receipt['estado']}' no valido (debe ser TIPIFICADA-FORMA o NO TIPIFICADA)",
            "",
        )

    return (None, estado)


def _check_universe_counts(
    universo: dict,
    conteo_total_raw: object,
    base_dir: Path,
    revision: str | None = None,
) -> tuple[str | None, list[str]]:
    """Verifica conteos declarados contra el universo vivo por cada raiz."""
    if not isinstance(universo, dict) or not universo:
        return ("el campo 'universo' debe ser un diccionario no vacio de raices", [])

    total_declared = 0
    universe_roots = list(universo.keys())
    for root_name, cnt in universo.items():
        if not isinstance(cnt, int) or isinstance(cnt, bool):
            return (f"el conteo de la raiz '{root_name}' debe ser un entero", [])
        if cnt < 0:
            return (f"el conteo de la raiz '{root_name}' debe ser entero >= 0", [])
        total_declared += cnt

    if not isinstance(conteo_total_raw, int) or isinstance(conteo_total_raw, bool):
        return ("el campo 'conteo_total' debe ser un entero", [])

    if conteo_total_raw != total_declared:
        return (
            f"conteo_total ({conteo_total_raw}) no coincide con la suma del universo ({total_declared})",
            [],
        )

    measured_total = 0
    for root_name in universe_roots:
        err, measured = _check_measured_root(
            root_name, universo[root_name], base_dir, revision
        )
        if err:
            return (err, [])
        measured_total += measured

    if measured_total == 0:
        return ("el universo medido total es 0", [])

    return (None, universe_roots)


def _check_measured_root(
    root_name: str,
    declared: int,
    base_dir: Path,
    revision: str | None = None,
) -> tuple[str | None, int]:
    """Mide una raiz y compara su valor declarado con el valor vivo."""
    measured = _measure_root_count(root_name, base_dir, revision)
    if measured == 0:
        if revision is not None:
            return (
                f"la raiz declarada '{root_name}' no existe en disco ni en el commit "
                f"{revision[:12]}",
                0,
            )
        return (
            f"la raiz declarada '{root_name}' esta vacia (0 ficheros encontrados)",
            0,
        )
    if declared != measured:
        return (
            f"el conteo declarado para la raiz '{root_name}' ({declared}) "
            f"no coincide con el medido ({measured})",
            0,
        )
    return (None, measured)


def _check_tipificada_receipt(
    receipt: dict,
    universe_roots: list[str],
    base_dir: Path,
    revision: str | None = None,
) -> str | None:
    citas = receipt.get("citas")
    if not isinstance(citas, list) or not citas:
        return "el recibo TIPIFICADA-FORMA exige una lista no vacia de 'citas'"
    for cita in citas:
        err = _validate_citation(cita, universe_roots, base_dir, revision)
        if err:
            return err
    return None


def _check_no_tipificada_receipt(
    receipt: dict,
    universe_roots: list[str],
    base_dir: Path,
    revision: str | None = None,
) -> str | None:
    conflicto = receipt.get("conflicto")
    if not conflicto or not str(conflicto).strip():
        return "falta el campo obligatorio 'conflicto' en recibo NO TIPIFICADA"

    siguiente = str(receipt.get("siguiente_peldano", "")).strip().lower()
    if siguiente not in ALLOWED_NEXT_STEPS:
        return (
            f"el campo 'siguiente_peldano' ('{siguiente}') debe ser uno de: "
            f"{', '.join(sorted(ALLOWED_NEXT_STEPS))}"
        )

    cp = receipt.get("control_positivo")
    if not isinstance(cp, dict):
        return "el recibo NO TIPIFICADA exige 'control_positivo' estructurado"

    cp_universo = cp.get("universo")
    expected_universe = {root: receipt["universo"][root] for root in universe_roots}
    if cp_universo != expected_universe:
        return "el universo del control_positivo no coincide con las raices declaradas (claves y conteos)"

    cp_cita = cp.get("cita")
    err = _validate_citation(cp_cita, universe_roots, base_dir, revision)
    if err:
        return f"error en cita de control_positivo: {err}"

    return None


def validate_primary_source_receipt(
    receipt: dict, base_dir: Path, revision: str | None = None
) -> tuple[str | None, str]:
    """Valida exhaustivamente un recibo PRIMARY_SOURCE_CHECK."""
    err, estado = _check_receipt_metadata(receipt)
    if err:
        return (err, estado)

    err, roots = _check_universe_counts(
        receipt["universo"], receipt["conteo_total"], base_dir, revision
    )
    if err:
        return (err, estado)

    if estado == "TIPIFICADA-FORMA":
        err = _check_tipificada_receipt(receipt, roots, base_dir, revision)
    else:
        err = _check_no_tipificada_receipt(receipt, roots, base_dir, revision)

    return (err, estado)


def check_artifact(
    text: str,
    base_dir: Path | None = None,
    mandatory: bool = False,
    revision: str | None = None,
    expected_candidate_id: str | None = None,
    motor_dir: Path | None = None,
    allow_base_dir_fallback: bool = False,
    require_motor_revision: bool = False,
    require_ancestor: bool = True,
) -> str | None:
    """None si OK/no-aplica; str con el defecto exacto si bloquea.

    ``allow_base_dir_fallback`` solo lo activa el CLI cuando ``--base-dir`` se
    pasa explicitamente (via que hace ``rc 0`` con ``--base-dir M`` en m-01);
    por defecto (admision y auto-deteccion) un ``repo_motor`` sin motor
    resoluble falla cerrado y jamas mide ``base_dir``.
    ``require_motor_revision`` y ``require_ancestor`` controlan la revision del
    motor declarada en el recibo.
    """
    if base_dir is None:
        base_dir = Path(".")

    receipt = extract_receipt_data(text)
    if receipt is not None:
        if expected_candidate_id is not None:
            actual_candidate_id = str(receipt.get("candidato_id", "")).strip()
            if actual_candidate_id != expected_candidate_id:
                return (
                    "el recibo PRIMARY_SOURCE_CHECK no esta ligado a la alta "
                    f"{expected_candidate_id}"
                )
        measurement_root, effective_revision, scope_error = _resolve_measurement_scope(
            text,
            receipt,
            base_dir,
            motor_dir,
            revision,
            allow_base_dir_fallback=allow_base_dir_fallback,
            require_motor_revision=require_motor_revision,
            require_ancestor=require_ancestor,
        )
        if scope_error:
            return scope_error
        if measurement_root is None:
            return "no se pudo resolver el alcance de medicion del recibo"
        defecto, _ = validate_primary_source_receipt(
            receipt, measurement_root, effective_revision
        )
        return defecto

    if mandatory:
        return "modo obligatorio activado pero falta el recibo 'PRIMARY_SOURCE_CHECK:'"

    if not has_decision_marker(text):
        return None

    return busqueda_previa_defect(text)


def find_base_dir(path: Path) -> Path:
    """Resuelve la raiz del repositorio subiendo por los padres o via cwd/git."""
    curr = path.resolve()
    for parent in [curr, *list(curr.parents)]:
        if (parent / ".git").exists() or (parent / "AGENTS.md").is_file():
            return parent
    try:
        top = subprocess.check_output(
            ["git", "rev-parse", "--show-toplevel"],  # noqa: S607
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        if top:
            return Path(top)
    except Exception:  # noqa: S110
        pass
    return Path.cwd()


def main() -> int:
    ap = argparse.ArgumentParser(
        description=(
            "Verifica que un artefacto que se autodeclara DECISION DE "
            "PROCESO: declare su BUSQUEDA-PREVIA: de protocolo (AGENTS.md, "
            "WOT-2026-104b) o su recibo PRIMARY_SOURCE_CHECK (WOT-2026-231a)."
        )
    )
    ap.add_argument(
        "--mandatory",
        action="store_true",
        help="Modo obligatorio: exige recibo PRIMARY_SOURCE_CHECK valido independientemente del marcador.",
    )
    ap.add_argument(
        "--base-dir",
        type=Path,
        default=None,
        help="Directorio raiz del repositorio (por defecto autodetectado buscando .git o AGENTS.md).",
    )
    ap.add_argument(
        "--motor-dir",
        type=Path,
        default=None,
        help="Directorio raiz del motor para recibos con delivery_authority=repo_motor.",
    )
    ap.add_argument(
        "artefactos", nargs="+", help="ruta(s) del fichero a verificar (una o varias)"
    )
    args = ap.parse_args()

    worst = 0
    for raw in args.artefactos:
        path = Path(raw)
        if not path.is_file():
            print(
                f"[process-decision-search] ERROR: no encontrado: {path}",
                file=sys.stderr,
            )
            worst = max(worst, 2)
            continue

        base_dir = (
            args.base_dir.resolve()
            if args.base_dir is not None
            else find_base_dir(path)
        )
        text = path.read_text(encoding="utf-8", errors="replace")
        defect = check_artifact(
            text,
            base_dir=base_dir,
            mandatory=args.mandatory,
            motor_dir=args.motor_dir.resolve() if args.motor_dir is not None else None,
            # Solo un --base-dir explicito autoriza medir el propio base_dir si
            # el motor no resuelve (m-01: `--base-dir M`); la admision y la
            # auto-deteccion fallan cerrado (m-02 / Objetivo de la ficha).
            allow_base_dir_fallback=args.base_dir is not None,
        )

        if defect is None:
            receipt = extract_receipt_data(text)
            if receipt is not None:
                estado = str(receipt.get("estado", "")).strip().upper()
                print(
                    f"[PRIMARY_SOURCE_CHECK] OK: {path.name} declara recibo valido ({estado})"
                )
                print(SEMANTIC_DISCLAIMER)
            elif has_decision_marker(text):
                print(
                    f"[process-decision-search] OK: {path.name} declara BUSQUEDA-PREVIA valida"
                )
            else:
                print(
                    f"[process-decision-search] OK: {path.name} no declara DECISION DE PROCESO: (no aplica)"
                )
            continue

        if args.mandatory or has_primary_source_receipt(text):
            print(
                f"[PRIMARY_SOURCE_CHECK] BLOQUEA: {path.name} {defect}.",
                file=sys.stderr,
            )
            print(SEMANTIC_DISCLAIMER, file=sys.stderr)
        else:
            print(
                f"[process-decision-search] BLOQUEA: {path.name} declara "
                f"'DECISION DE PROCESO:' y {defect}.",
                file=sys.stderr,
            )
            print(
                '\n  AGENTS.md: "antes de resolver una decision de proceso por '
                "razonamiento propio, comprueba primero si existe un protocolo YA "
                'ESCRITO" -- declara el resultado de esa busqueda antes de seguir.',
                file=sys.stderr,
            )
        worst = max(worst, 1)

    return worst


if __name__ == "__main__":
    sys.exit(main())
