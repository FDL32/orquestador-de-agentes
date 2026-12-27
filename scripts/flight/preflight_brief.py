#!/usr/bin/env python3
"""Comprueba un encargo generado y emite el recibo de preflight.

Before: el encargo, el documento y las asignaciones proceden de las rutas
    declaradas por la coordinadora.
During: comprueba la huella generada, resuelve la familia del puesto y, en el
    segundo paso, compone el recibo en memoria.
After: imprime el mensaje previo al lanzamiento o escribe un recibo inmutable.
"""

import argparse
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
TEMPLATES_DIR = ROOT / "prompts/vuelo_pilares_templates"
HOOK_PATH = ROOT / ".agent/hooks/guard_model_level.py"
PLANTILLAS = {
    "implantacion": "BRIEF_IM_PLANTILLA.md",
    "triaje": "BRIEF_TR_PLANTILLA.md",
}
MANIFIESTO = "MANIFIESTO_ARRANQUE_ROLES.md"
TIPOS_BRIEF = {"implantacion": "brief-im", "triaje": "brief-tr"}
RECIBO_VERSION = 1
LANZADORES = {
    "mcp__t3-code__t3_thread_launch": {"estado": "conforme"},
    "mcp__t3-code__delegate_task": {
        "estado": "no_medida",
        "causa": "el encargo a un hijo no se da de alta en el registro, asi que ningun recibo lo ata",
    },
    "mcp__t3-code__t3_thread_configure": {
        "estado": "no_medida",
        "causa": "cambia un hilo que ya existe y no entrega ningun encargo",
    },
}
TICKET_RE = re.compile(r"(?:WOT|WT)-\d{4}-\d+[a-z]{0,2}", re.IGNORECASE)
HEX64_RE = re.compile(r"[0-9a-f]{64}")
HEX12_RE = re.compile(r"[0-9a-f]{12}")


class PreflightError(Exception):
    """Error de contrato del preflight con codigo de salida explicito."""

    def __init__(self, message, rc):
        super().__init__(message)
        self.rc = rc


class _Parser(argparse.ArgumentParser):
    """Parser que conserva el prefijo diagnostico del programa."""

    def error(self, message):
        """Before: argparse detecto una opcion invalida.
        During: transforma el diagnostico en el error del contrato.
        After: eleva ``PreflightError`` con rc 2.
        """
        raise PreflightError(f"opciones invalidas: {message}", 2)


def _ensure_root_on_path():
    """Before: ``ROOT`` identifica la raiz del motor.
    During: inserta esa raiz una sola vez en ``sys.path`` antes de un import.
    After: la raiz queda disponible para los modulos del motor.
    """
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))


def _sha256(data):
    """Before: ``data`` son bytes completos de una entrada.
    During: calcula SHA-256 sin transformar el contenido.
    After: devuelve el digest hexadecimal en minusculas.
    """
    return hashlib.sha256(data).hexdigest()


def _resolved(path):
    """Before: ``path`` es una ruta declarada por la invocacion.
    During: resuelve la ruta sin consultar rutas recibidas en un recibo.
    After: devuelve su representacion portable con barras normales.
    """
    return str(Path(path).resolve()).replace("\\", "/")


def _read_input(path, label):
    """Before: ``path`` identifica una entrada necesaria del preflight.
    During: lee exactamente sus bytes y convierte I/O en rc 2.
    After: devuelve los bytes o eleva un error nombrando la opcion.
    """
    try:
        return Path(path).read_bytes()
    except (OSError, UnicodeError) as exc:
        raise PreflightError(f"{label} no se puede leer: {exc}", 2) from exc


def _load_module(path, name):
    """Before: ``path`` apunta a un modulo Python del motor.
    During: carga el modulo por ruta sin importarlo al importar este archivo.
    After: devuelve el modulo cargado o eleva el error original.
    """
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"no se pudo cargar {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _resolver_familias(rol, agents_json):
    """Before: ``rol`` y ``agents_json`` son entradas validas del CLI.
    During: importa el resolvedor con la raiz del motor y resuelve los puestos.
    After: devuelve solo la familia autora o eleva rc 2 con su causa.
    """
    try:
        _ensure_root_on_path()
        from scripts.flight import resolver_asignacion as resolver

        document, assignments = resolver.load_declaration(agents_json)
        backend_keys = document["ensemble_registry"]["backend_keys"]
        puesto = "im.builder" if rol == "implantacion" else "tr.triador"
        return resolver.resolve(assignments, puesto, backend_keys)["info"]["familia"]
    except (
        ImportError,
        OSError,
        RuntimeError,
        SyntaxError,
        ValueError,
        KeyError,
        TypeError,
    ) as exc:
        raise PreflightError(
            f"--agents-json: no se pudo resolver la familia: {exc}", 2
        ) from exc


def _header(text):
    """Before: ``text`` es el contenido completo del encargo.
    During: extrae y decodifica la cabecera generada por el generador.
    After: devuelve tipo y entradas o eleva rc 1 por cabecera no conforme.
    """
    lines = text.decode("utf-8").splitlines()
    prefix = "<!-- GENERADO por gen_brief_roles.py; Fuente: "
    if len(lines) < 2 or not lines[1].startswith(prefix):
        raise PreflightError("cabecera del encargo ausente o invalida", 1)
    try:
        payload = json.loads(lines[1][len(prefix) :].removesuffix(" -->"))
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise PreflightError(f"cabecera del encargo invalida: {exc}", 1) from exc
    if (
        not isinstance(payload, dict)
        or set(payload) != {"tipo", "entradas", "valores"}
        or not isinstance(payload.get("tipo"), str)
        or not isinstance(payload.get("entradas"), dict)
    ):
        raise PreflightError("cabecera del encargo invalida", 1)
    return payload["tipo"], payload["entradas"]


def _comprobar_fuentes(rol, entries, agents_json):
    """Before: ``entries`` es la cabecera de un encargo ya conforme.
    During: compara por bytes plantilla y manifiesto vigentes y las asignaciones
        de ``--agents-json`` de esta orden; una fuente ausente se salta.
    After: retorna sin valor o eleva rc 1 con el nombre y la ruta vigente.
    """
    sources = {
        "plantilla": TEMPLATES_DIR / PLANTILLAS[rol],
        "manifiesto": TEMPLATES_DIR / MANIFIESTO,
        "asignaciones": agents_json,
    }
    for name, path in sources.items():
        if name not in entries:
            continue
        if entries[name]["sha12"] != _sha256(_read_input(path, name))[:12]:
            raise PreflightError(
                f"la fuente {name} del encargo no es la vigente "
                f"({_resolved(path)}): genera el encargo de nuevo con ella",
                1,
            )


def comprobar_encargo(rol, brief, documento, ticket, agents_json):
    """Before: las rutas requeridas existen y el ticket ya tiene forma valida.
    During: congela la huella, ejecuta ``--comprobar``, coteja ficha y tipo,
        y compara por contenido las fuentes vigentes; las ausentes se saltan.
    After: devuelve solo la huella SHA-256 del encargo o un error rc 1/2 sin
        escribir; no devuelve los bytes.
    """
    brief_path = Path(brief)
    document_path = Path(documento)
    brief_bytes = _read_input(brief_path, "--brief")
    document_bytes = _read_input(document_path, "--documento")
    if rol == "implantacion" and document_path.name != f"FICHA_{ticket}.md":
        raise PreflightError("--documento no es la ficha del ticket", 1)
    try:
        brief_bytes.decode("utf-8")
    except UnicodeError as exc:
        raise PreflightError(f"--brief no es UTF-8: {exc}", 1) from exc
    output = io.StringIO()
    try:
        _ensure_root_on_path()
        from scripts.flight import gen_brief_roles

        with contextlib.redirect_stdout(output):
            rc = gen_brief_roles._main(["--comprobar", str(brief_path)])
    except Exception as exc:
        raise PreflightError(f"--comprobar no conforme: {exc}", 1) from exc
    if rc != 0:
        detail = output.getvalue().strip()
        raise PreflightError(
            f"--comprobar no conforme (rc {rc}): {detail or 'sin diagnostico'}", 1
        )
    tipo, entries = _header(brief_bytes)
    if tipo != TIPOS_BRIEF[rol]:
        raise PreflightError(f"tipo no corresponde a --rol: {tipo}", 1)
    ficha = entries.get("ficha")
    if (
        not isinstance(ficha, dict)
        or set(ficha) != {"ruta", "sha12"}
        or _resolved(ficha.get("ruta", "")) != _resolved(document_path)
        or ficha.get("sha12") != _sha256(document_bytes)[:12]
    ):
        raise PreflightError("entrada ficha no corresponde a --documento", 1)
    _comprobar_fuentes(rol, entries, agents_json)
    return _sha256(brief_bytes)


def _argument_parser():
    """Before: no requiere estado externo.
    During: registra las opciones cerradas del preflight.
    After: devuelve un parser sin abreviaturas.
    """
    parser = _Parser(allow_abbrev=False)
    parser.add_argument("--rol", choices=tuple(TIPOS_BRIEF))
    parser.add_argument("--brief")
    parser.add_argument("--documento")
    parser.add_argument("--ticket")
    parser.add_argument("--reporta-a")
    parser.add_argument("--agents-json")
    parser.add_argument("--thread-id")
    parser.add_argument("--out")
    parser.add_argument("--censo-lanzadores", action="store_true")
    return parser


def _required(value, option):
    """Before: ``value`` procede de una opcion textual.
    During: comprueba que exista y no sea solo espacio.
    After: devuelve el texto recortado o eleva rc 2.
    """
    if not isinstance(value, str) or not value.strip():
        raise PreflightError(f"{option} falta o esta en blanco", 2)
    return value.strip()


def _censo():
    """Before: el gancho declarado en ``HOOK_PATH`` es la fuente del censo.
    During: carga ``EXPECTED_MATCHERS`` y coteja la tabla de lanzadores.
    After: imprime un JSON estable o eleva rc 1/2.
    """
    try:
        hook = _load_module(HOOK_PATH, "preflight_guard_model_level")
        expected = hook.EXPECTED_MATCHERS
    except (AttributeError, ImportError, OSError, SyntaxError, ValueError) as exc:
        raise PreflightError(f"gancho ilegible: {exc}", 2) from exc
    missing = sorted(set(expected) - set(LANZADORES))
    if missing:
        raise PreflightError(f"lanzadores sin tabla: {', '.join(missing)}", 1)
    rows = []
    for name in sorted(expected):
        row = {"nombre": name, **LANZADORES[name]}
        rows.append(row)
    print(json.dumps({"lanzadores": rows}, ensure_ascii=False))
    return 0


def _check_receipt_identity(value, rol, ticket, thread_id, reporta_a):
    """Before: ``value`` tiene las claves escalares del recibo.
    During: valida identidad, ticket y campos textuales no vacios.
    After: retorna nada o eleva rc 2 con el campo defectuoso.
    """
    for field in ("rol", "threadId", "reporta_a"):
        if not isinstance(value.get(field), str) or not value[field].strip():
            raise PreflightError(f"recibo-preflight: {field}", 2)
    if value["rol"] != rol:
        raise PreflightError("recibo-preflight: rol", 2)
    if value["ticket"] is not None and (
        not isinstance(value["ticket"], str) or not value["ticket"].strip()
    ):
        raise PreflightError("recibo-preflight: ticket", 2)
    if value["ticket"] != ticket:
        raise PreflightError("recibo-preflight: ticket", 2)
    if value["threadId"] != thread_id:
        raise PreflightError("recibo-preflight: threadId", 2)
    if value["reporta_a"] != reporta_a:
        raise PreflightError("recibo-preflight: reporta_a", 2)


def _key_error(mapping, expected, prefix):
    """Before: ``mapping`` es un objeto y ``expected`` sus claves cerradas.
    During: identifica claves ausentes y sobrantes con su ruta logica.
    After: devuelve el primer diagnostico estable o ``None``.
    """
    missing = sorted(set(expected) - set(mapping))
    extra = sorted(set(mapping) - set(expected))

    def path_for(key):
        return f"{prefix}.{key}" if prefix else key

    problems = [f"falta {path_for(key)}" for key in missing]
    problems.extend(f"sobra {path_for(key)}" for key in extra)
    return "; ".join(problems) or None


def _check_receipt_scalars(value, rol, ticket, thread_id, reporta_a):
    """Before: ``value`` es un objeto JSON del recibo.
    During: valida version, identidad y estructura de entradas.
    After: retorna nada o eleva rc 2 con el campo defectuoso.
    """
    keys = {
        "version",
        "rol",
        "ticket",
        "threadId",
        "reporta_a",
        "encargo",
        "documento",
        "plantilla",
        "asignaciones",
    }
    if not isinstance(value, dict):
        raise PreflightError("recibo-preflight: claves", 2)
    key_error = _key_error(value, keys, "")
    if key_error:
        raise PreflightError(key_error, 2)
    if type(value.get("version")) is not int or value.get("version") != RECIBO_VERSION:
        raise PreflightError("recibo-preflight: version", 2)
    _check_receipt_identity(value, rol, ticket, thread_id, reporta_a)
    for field in ("encargo", "documento", "plantilla", "asignaciones"):
        if not isinstance(value[field], dict):
            raise PreflightError(f"recibo-preflight: {field}", 2)


def _receipt_object(receipt_bytes, rol, ticket, thread_id, reporta_a):
    """Before: ``receipt_bytes`` contiene el JSON candidato del recibo.
    During: decodifica el objeto y delega la validacion de escalares.
    After: devuelve el objeto JSON o eleva rc 2 con el campo defectuoso.
    """
    try:
        value = json.loads(receipt_bytes.decode("utf-8"))
    except (UnicodeError, ValueError, json.JSONDecodeError) as exc:
        raise PreflightError(f"recibo-preflight invalido: {exc}", 2) from exc
    _check_receipt_scalars(value, rol, ticket, thread_id, reporta_a)
    return value


def _receipt_entry(value, field, expected_keys):
    """Before: ``value[field]`` es una entrada del recibo.
    During: exige el conjunto de claves y sus formas hexadecimales.
    After: devuelve la entrada validada.
    """
    item = value[field]
    key_error = _key_error(item, expected_keys, f"recibo-preflight.{field}")
    if key_error:
        raise PreflightError(key_error, 2)
    if "ruta" in expected_keys and (
        not isinstance(item["ruta"], str) or not item["ruta"].strip()
    ):
        raise PreflightError(f"recibo-preflight: {field}.ruta", 2)
    if "ruta" in expected_keys and not Path(item["ruta"]).is_absolute():
        raise PreflightError(f"recibo-preflight: {field}.ruta", 2)
    digest = item.get("sha256", item.get("sha12"))
    pattern = HEX64_RE if "sha256" in item else HEX12_RE
    if not isinstance(digest, str) or pattern.fullmatch(digest) is None:
        raise PreflightError(
            f"recibo-preflight: {field}.{('sha256' if 'sha256' in item else 'sha12')}",
            2,
        )
    return item


def _validate_receipt_inputs(value, rol, brief, documento, agents_json):
    """Before: ``value`` tiene forma y las rutas actuales vienen de CLI.
    During: compara encargo, documento, plantilla y asignaciones actuales.
    After: devuelve la huella SHA-256 del encargo validado.
    """
    encargo = value["encargo"]
    _receipt_entry(value, "encargo", {"ruta", "sha256"})
    brief_path = Path(brief)
    brief_bytes = _read_input(brief_path, "--brief")
    if os.path.normcase(os.path.normpath(encargo["ruta"])) != os.path.normcase(
        os.path.normpath(_resolved(brief_path))
    ):
        raise PreflightError("recibo-preflight: encargo.ruta", 2)
    if encargo["sha256"] != _sha256(brief_bytes):
        raise PreflightError("recibo-preflight: encargo.sha256", 2)
    document = value["documento"]
    _receipt_entry(value, "documento", {"ruta", "sha12"})
    document_bytes = _read_input(documento, "--documento")
    if os.path.normcase(os.path.normpath(document["ruta"])) != os.path.normcase(
        os.path.normpath(_resolved(documento))
    ):
        raise PreflightError("recibo-preflight: documento.ruta", 2)
    if document["sha12"] != _sha256(document_bytes)[:12]:
        raise PreflightError("recibo-preflight: documento.sha12", 2)
    plantilla = value["plantilla"]
    _receipt_entry(value, "plantilla", {"nombre", "sha12"})
    template = TEMPLATES_DIR / PLANTILLAS[rol]
    template_bytes = _read_input(template, "plantilla")
    if plantilla["nombre"] != PLANTILLAS[rol]:
        raise PreflightError("recibo-preflight: plantilla.nombre", 2)
    if plantilla["sha12"] != _sha256(template_bytes)[:12]:
        raise PreflightError("recibo-preflight: plantilla.sha12", 2)
    assignments = value["asignaciones"]
    _receipt_entry(value, "asignaciones", {"sha12"})
    agents_bytes = _read_input(agents_json, "--agents-json")
    if assignments["sha12"] != _sha256(agents_bytes)[:12]:
        raise PreflightError("recibo-preflight: asignaciones.sha12", 2)
    return encargo["sha256"]


def validar_recibo(
    recibo,
    *,
    rol,
    ticket,
    thread_id,
    reporta_a,
    brief,
    documento,
    agents_json,
):
    """Before: el recibo y todas las entradas actuales son rutas explicitas.
    During: valida forma, rutas y huellas contra el estado actual sin confiar en
        rutas contenidas por el JSON ni volver a generar el encargo.
    After: devuelve la identidad hashada del recibo y del encargo, o rc 2.
    """
    receipt_path = Path(recibo)
    receipt_bytes = _read_input(receipt_path, "--recibo-preflight")
    value = _receipt_object(receipt_bytes, rol, ticket, thread_id, reporta_a)
    encargo_sha256 = _validate_receipt_inputs(value, rol, brief, documento, agents_json)
    return {
        "ruta": _resolved(receipt_path),
        "sha256": _sha256(receipt_bytes),
        "encargo_sha256": encargo_sha256,
    }


def _prepare_options(args):
    """Before: ``args`` procede del parser en modo preflight.
    During: valida campos obligatorios, ticket y la pareja hilo/salida.
    After: devuelve valores normalizados para ejecutar el preflight.
    """
    rol = _required(args.rol, "--rol")
    brief = _required(args.brief, "--brief")
    documento = _required(args.documento, "--documento")
    reporta_a = _required(args.reporta_a, "--reporta-a")
    ticket = args.ticket
    if rol == "implantacion":
        ticket = _required(ticket, "--ticket")
        if TICKET_RE.fullmatch(ticket) is None:
            raise PreflightError("--ticket no tiene forma WOT-AAAA-NNNx", 2)
    elif ticket is not None:
        ticket = ticket.strip() or None
        if ticket is not None and TICKET_RE.fullmatch(ticket) is None:
            raise PreflightError("--ticket no tiene forma WOT-AAAA-NNNx", 2)
    thread_id = args.thread_id
    out = args.out
    if thread_id is None and out is not None:
        raise PreflightError("--out exige --thread-id", 2)
    if thread_id is not None and not thread_id.strip():
        raise PreflightError("--thread-id falta o esta en blanco", 2)
    if thread_id is not None and out is None:
        raise PreflightError("--thread-id exige --out", 2)
    if out is not None and Path(out).exists():
        raise PreflightError("--out ya existe", 2)
    return rol, brief, documento, reporta_a, ticket, thread_id, out


def _make_receipt(
    rol, ticket, thread_id, reporta_a, brief, documento, agents_json, brief_hash
):
    """Before: las opciones y huellas ya pasaron el preflight.
    During: calcula las huellas actuales de documento, plantilla y asignaciones.
    After: devuelve el JSON del recibo con el esquema cerrado.
    """
    receipt = {
        "version": RECIBO_VERSION,
        "rol": rol,
        "ticket": ticket,
        "threadId": thread_id.strip(),
        "reporta_a": reporta_a,
        "encargo": {"ruta": _resolved(brief), "sha256": brief_hash},
        "documento": {
            "ruta": _resolved(documento),
            "sha12": _sha256(_read_input(documento, "--documento"))[:12],
        },
        "plantilla": {
            "nombre": PLANTILLAS[rol],
            "sha12": _sha256(_read_input(TEMPLATES_DIR / PLANTILLAS[rol], "plantilla"))[
                :12
            ],
        },
        "asignaciones": {
            "sha12": _sha256(_read_input(agents_json, "--agents-json"))[:12]
        },
    }
    return json.dumps(receipt, ensure_ascii=False, indent=2) + "\n"


def _prepare(args):
    """Before: ``args`` procede del parser y no mezcla modo censo y preflight.
    During: valida opciones, comprueba el encargo y calcula el recibo en memoria.
    After: devuelve el texto inicial o el JSON del recibo y sus rutas.
    """
    rol, brief, documento, reporta_a, ticket, thread_id, out = _prepare_options(args)
    agents_json = args.agents_json
    if agents_json is None:
        _ensure_root_on_path()
        from scripts.flight import resolver_asignacion as resolver

        agents_json = resolver.DEFAULT_AGENTS_JSON
    author_family = _resolver_familias(rol, agents_json)
    brief_hash = comprobar_encargo(rol, brief, documento, ticket, agents_json)
    if thread_id is None:
        puesto = "im.revisor" if rol == "implantacion" else "tr.triador"
        print(f"CELDA puesto={puesto} familia_autor={author_family}")
        print(
            f"Lee ENTERO tu encargo antes de nada: {_resolved(brief)}; "
            f"sha256 {brief_hash}. Si la huella no coincide, para y avisa a la coordinadora."
        )
        return None
    return Path(out), _make_receipt(
        rol, ticket, thread_id, reporta_a, brief, documento, agents_json, brief_hash
    )


def main(argv=None):
    """Before: ``argv`` contiene las opciones cerradas del preflight.
    During: ejecuta censo o uno de los dos pasos del preflight.
    After: devuelve rc 0, 1 o 2 y diagnostica por stderr con prefijo estable.
    """
    try:
        args = _argument_parser().parse_args(argv)
        if args.censo_lanzadores:
            if any(
                getattr(args, name) is not None
                for name in (
                    "rol",
                    "brief",
                    "documento",
                    "ticket",
                    "reporta_a",
                    "agents_json",
                    "thread_id",
                    "out",
                )
            ):
                raise PreflightError("--censo-lanzadores no admite otras opciones", 2)
            return _censo()
        result = _prepare(args)
        if result is None:
            return 0
        out, text = result
        _ensure_root_on_path()
        from scripts.flight import render_latido

        return render_latido.write_document(argparse.Namespace(out=out), text)
    except PreflightError as exc:
        print(f"preflight_brief: {exc}", file=sys.stderr)
        return exc.rc
    except (ImportError, OSError, RuntimeError, SyntaxError, UnicodeError) as exc:
        print(f"preflight_brief: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
