"""Comprobacion de citas del candidato sobre el arbol que resultaria.

Before: el integrador entrega un destino git, el arbol de HEAD y, cuando
        procede, un checkout temporal del resultado de la integracion.
During: reconstruye las altas que juzga la admision, valida el inventario y
        compara las citas en HEAD contra el arbol resultante.
After: devuelve un veredicto sin escribir en ningun arbol ni crear temporales.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from scripts import (
    check_backlog_admission as cba,
    check_process_decision_search as cpds,
)
from scripts.flight import check_producer_registry as registry_guard


REGISTRY_REL = ".agent/config/producer_registry.yaml"


class NotVerifiable(RuntimeError):  # noqa: N818
    """La evidencia necesaria no se puede medir de forma segura."""


@dataclass(frozen=True)
class Alta:
    """Alta de destino que puede activar PRIMARY_SOURCE_CHECK."""

    ticket: str
    commit: str
    text: str
    exempt: bool
    require_motor_revision: bool


@dataclass(frozen=True)
class Plan:
    """Plan de comprobacion preparado sin crear un arbol temporal."""

    destino: Path
    altas: tuple[Alta, ...]
    needs_tree: bool


def _decode_blob(blob: bytes) -> str:
    """Decodifica un blob con las mismas reglas de normalizacion de admision.

    Before: ``blob`` es contenido crudo devuelto por ``git cat-file``.
    During: normaliza finales de linea y sustituye bytes no UTF-8.
    After: devuelve texto comparable con las fichas del guard canonico.
    """
    return cba.norm_newlines(blob).decode("utf-8", errors="replace")


def _commit_records(log_text: str) -> list[tuple[str, tuple[str, ...], str]]:
    """Separa la salida de log en commits, padres y diff.

    Before: ``log_text`` procede de un unico ``git log --format`` con SOH como
        separador de registros.
    During: descarta el prefijo previo al primer registro y conserva el orden.
    After: devuelve ``(sha, padres, diff)`` para cada commit del rango.
    """
    records: list[tuple[str, tuple[str, ...], str]] = []
    for raw_record in log_text.split("\x01")[1:]:
        header, separator, diff = raw_record.partition("\n")
        fields = header.split()
        if not fields:
            continue
        records.append((fields[0], tuple(fields[1:]), diff if separator else ""))
    return records


def _descendants(destino: Path, cutoff: str, head: str) -> frozenset[str]:
    """Lee una vez los commits descendientes de un corte.

    Before: ``destino`` es un repositorio git y ``cutoff``/``head`` son
        revisiones del mismo historial.
    During: comprueba la existencia del corte por batch y enumera el rango
        ancestry-path sin convertir fallos de Git en falsos negativos.
    After: devuelve los commits posteriores al corte, o un conjunto vacio si
        el corte falta o no es ancestro de ``head``.
    """
    response = cba._git_batch(
        destino,
        ["cat-file", "--batch-check"],
        f"{cutoff}\n".encode("ascii"),
    )
    if response.decode("utf-8", "replace").strip().endswith("missing"):
        return frozenset()
    return frozenset(
        cba.git(destino, "rev-list", "--ancestry-path", f"{cutoff}..{head}").split()
    )


def _ensure_destination_repo(destino: Path) -> None:
    """Comprueba que ``destino`` es la raiz de su propio repositorio git.

    Before: ``destino`` identifica el repo destino que se va a integrar.
    During: resuelve la raiz que Git ve desde ese directorio y compara inodos.
    After: no devuelve nada si la raiz coincide; en otro caso lanza
        ``NotVerifiable``.
    """
    try:
        top = Path(cba.git(destino, "rev-parse", "--show-toplevel").strip())
        if not os.path.samefile(top, destino):
            raise NotVerifiable(f"el destino no es un repositorio git: {destino}")
    except NotVerifiable:
        raise
    except (cba.MeasurementError, OSError, ValueError) as exc:
        raise NotVerifiable(f"el destino no es un repositorio git: {destino}") from exc


def scan_altas(destino: Path) -> list[Alta]:  # noqa: C901
    """Reconstruye exactamente las altas PRIMARY_SOURCE del rango del push.

    Before: ``destino`` es un repo git destino con ``origin/main`` resoluble.
    During: lee el rango una vez, obtiene padres y fichas por lotes y aplica el
        mismo corte y disparador que ``_primary_source_finding``.
    After: devuelve altas ordenadas por commit e id, incluidas las exentas.
    """
    _ensure_destination_repo(destino)
    try:
        base, head = cba.resolve_default_range(destino)
    except cba.MeasurementError as exc:
        raise NotVerifiable(f"origin/main no resuelve en el destino: {exc}") from exc

    surfaces = [cba.DEFAULT_BACKLOG, *cba.DEFAULT_ARCHIVES]
    try:
        log_text = cba.git(
            destino,
            "log",
            "--reverse",
            "--full-history",
            "--cc",
            "-p",
            "--unified=0",
            "--format=%x01%H%x20%P",
            f"{base}..{head}",
            "--",
            *surfaces,
        )
        records = _commit_records(log_text)
        parent_specs: list[str] = []
        parent_specs_seen: set[str] = set()
        commit_rows: list[tuple[str, tuple[str, ...], set[str]]] = []
        for sha, parsed_parents, diff in records:
            parents = parsed_parents or (f"{sha}^",)
            added_rows, removed_rows = cba._added_rows_from_diff(diff)
            added_ids: set[str] = set()
            removed_ids: set[str] = set()
            for row in added_rows:
                added_ids.update(cba.row_line_ids(row))
            for row in removed_rows:
                removed_ids.update(cba.row_line_ids(row))
            candidates = {
                ticket
                for ticket in added_ids - removed_ids
                if not cba.id_de_mas_de_una_letra(ticket)
            }
            commit_rows.append((sha, parents, candidates))
            if not candidates:
                continue
            for parent in parents:
                for surface in surfaces:
                    spec = f"{parent}:{surface}"
                    if spec not in parent_specs_seen:
                        parent_specs.append(spec)
                        parent_specs_seen.add(spec)
        parent_blobs = cba._read_blob_specs(destino, parent_specs)
    except cba.MeasurementError as exc:
        raise NotVerifiable(f"git fallo al leer las altas del destino: {exc}") from exc

    candidate_pairs: list[tuple[str, str]] = []
    for sha, parents, candidates in commit_rows:
        parent_ids: set[str] = set()
        if not candidates:
            continue
        for parent in parents:
            for surface in surfaces:
                blob = parent_blobs.get(f"{parent}:{surface}")
                if blob is not None:
                    for line in (
                        cba.norm_newlines(blob).decode("utf-8", "replace").splitlines()
                    ):
                        if any(ticket in line for ticket in candidates):
                            parent_ids.update(cba.row_line_ids(line) & candidates)
        candidate_pairs.extend(
            (ticket, sha) for ticket in sorted(candidates - parent_ids)
        )

    filtered_pairs: list[tuple[str, str]] = []
    try:
        tras_corte = frozenset[str]()
        tras_revision = frozenset[str]()
        if candidate_pairs:
            tras_corte = _descendants(destino, cba.PRIMARY_SOURCE_CUTOFF_SHA, head)
            tras_revision = _descendants(destino, cba.REVISION_MOTOR_CUTOFF_SHA, head)
        for ticket, commit in candidate_pairs:
            if commit not in tras_corte:
                continue
            filtered_pairs.append((ticket, commit))
        ficha_specs = [
            f"{commit}:.agent/collaboration/FICHA_{ticket}.md"
            for ticket, commit in filtered_pairs
        ]
        ficha_blobs = cba._read_blob_specs(destino, ficha_specs)
    except cba.MeasurementError as exc:
        raise NotVerifiable(f"git fallo al leer las altas del destino: {exc}") from exc

    altas: list[Alta] = []
    seen: set[tuple[str, str]] = set()
    for ticket, commit in filtered_pairs:
        blob = ficha_blobs.get(f"{commit}:.agent/collaboration/FICHA_{ticket}.md")
        if blob is None:
            continue
        text = _decode_blob(blob)
        if cba._primary_source_trigger(text) is None:
            continue
        pair = (ticket, commit)
        if pair in seen:
            continue
        seen.add(pair)
        altas.append(
            Alta(
                ticket=ticket,
                commit=commit,
                text=text,
                exempt=(
                    ticket in cba.PRIMARY_SOURCE_RETROACTIVE_EXEMPT
                    and commit[:12]
                    in cba.PRIMARY_SOURCE_RETROACTIVE_EXEMPT_COMMITS.get(ticket, ())
                ),
                require_motor_revision=(commit in tras_revision),
            )
        )
    return altas


def load_entries(tree: Path, where: str) -> list[dict]:
    """Carga y valida la forma minima del inventario de productores.

    Before: ``tree`` es un arbol materializado y ``where`` identifica el lado
        que se esta diagnosticando.
    During: usa el cargador YAML canonico y comprueba lista y objetos a mano.
    After: devuelve las entradas del inventario o lanza ``NotVerifiable``.
    """
    try:
        registry = registry_guard.load_registry(tree / REGISTRY_REL)
    except ValueError as exc:
        raise NotVerifiable(
            f"inventario de productores ilegible en {where}: {exc}"
        ) from exc
    entries = registry.get("productores")
    if not isinstance(entries, list):
        raise NotVerifiable(f"productores no es una lista en {where}")
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise NotVerifiable(
                f"la entrada {index} del inventario no es un objeto en {where}"
            )
    return entries


def _candidate_inventory_has_entries(head_tree: Path, candidate: str) -> bool:
    """Decide si el inventario del candidato requiere un arbol resultante.

    Before: ``candidate`` es el ref que el integrador va a aplicar y ``head_tree``
        es un repo donde ese ref puede resolverse.
    During: lee solo el blob del inventario y distingue YAML vacio de cualquier
        contenido que deba validarse.
    After: devuelve ``False`` solo para un objeto con ``productores: []``.
    """
    try:
        blob = cba.rev_content(head_tree, candidate, REGISTRY_REL)
    except cba.MeasurementError as exc:
        raise NotVerifiable(
            f"git fallo al leer el inventario candidato: {exc}"
        ) from exc
    if blob is None:
        return True
    try:
        value = yaml.safe_load(_decode_blob(blob))
    except (yaml.YAMLError, UnicodeError):
        return True
    return not (isinstance(value, dict) and value.get("productores") == [])


def prepare(destino: Path, head_tree: Path, candidate: str) -> Plan:
    """Prepara el plan sin crear el checkout temporal de la integracion.

    Before: ``destino`` contiene el rango a escanear y ``head_tree``/``candidate``
        identifican los dos inventarios que se compararan.
    During: escanea altas, valida HEAD y decide si alguna evidencia exige arbol.
    After: devuelve un ``Plan`` inmutable con las altas incluidas las exentas.
    """
    try:
        altas = scan_altas(destino)
        head_entries = load_entries(head_tree, "HEAD")
        candidate_has_entries = _candidate_inventory_has_entries(head_tree, candidate)
    except cba.MeasurementError as exc:
        raise NotVerifiable(f"git fallo al preparar citas: {exc}") from exc
    needs_tree = (
        any(not alta.exempt for alta in altas)
        or bool(head_entries)
        or candidate_has_entries
    )
    return Plan(destino=destino, altas=tuple(altas), needs_tree=needs_tree)


def _entry_keys(entry: dict[str, Any]) -> list[tuple[str, str]]:
    """Devuelve las claves de cita propias de una entrada del inventario.

    Before: ``entry`` es un objeto ya validado como entrada del inventario.
    During: conserva una clave para script y otra para rotacion si existe.
    After: devuelve las claves como pares de texto estable.
    """
    keys = [(str(entry.get("script_linea")), str(entry.get("script_contiene")))]
    rotation = entry.get("rotacion")
    if isinstance(rotation, dict):
        keys.append(
            (
                str(rotation.get("herramienta_linea")),
                str(rotation.get("herramienta_contiene")),
            )
        )
    return keys


def _key_for_finding(message: str, entry: dict[str, Any]) -> tuple[str, str] | None:
    """Asocia un hallazgo del guard a la clave de la cita, sin usar su texto.

    Before: ``message`` procede de una sola entrada pasada al guard con indice
        local cero.
    During: identifica el campo estructural script o rotacion.
    After: devuelve la clave de ese campo o ``None`` para un mensaje ajeno.
    """
    keys = _entry_keys(entry)
    if "productores[0].rotacion" in message and len(keys) > 1:
        return keys[1]
    if "productores[0].script_linea" in message:
        return keys[0]
    return None


def _registry_records(
    entries: list[dict], tree: Path
) -> list[tuple[tuple[str, str], str, str]]:
    """Resuelve citas por entrada y conserva indice, clave y categoria.

    Before: ``entries`` es una lista valida y ``tree`` contiene su codigo.
    During: invoca el guard para cada entrada aislada y reancla el indice cero
        del mensaje al indice real de la lista.
    After: devuelve registros ``(clave, categoria, mensaje)`` sin comparar
        mensajes entre arboles.
    """
    records: list[tuple[tuple[str, str], str, str]] = []
    for index, entry in enumerate(entries):
        blocking, warnings = registry_guard.resolve_registry_citations(
            {"productores": [entry]}, tree
        )
        for category, messages in (("blocking", blocking), ("warning", warnings)):
            for message in messages:
                key = _key_for_finding(message, entry)
                if key is None:
                    continue
                shown = message.replace("productores[0]", f"productores[{index}]")
                records.append((key, category, shown))
    return records


def _receipt_diagnostics(  # noqa: C901
    text: str, result_tree: Path
) -> tuple[list[str], bool, bool]:
    """Construye diagnosticos de conteos y citas del recibo roto.

    Before: ``text`` produjo un defecto de ``check_artifact`` y ``result_tree``
        es el arbol materializado que se debe explicar.
    During: mide raices versionadas y busca cada ancla en su linea declarada.
    After: devuelve lineas de detalle, si fallo alguna cita y si fallo algun
        conteo de carpeta.
    """
    receipt = cpds.extract_receipt_data(text)
    if not isinstance(receipt, dict):
        return [], False, False
    details: list[str] = []
    bad_root = False
    universe = receipt.get("universo")
    if isinstance(universe, dict):
        for root, declared in universe.items():
            if not isinstance(declared, int) or isinstance(declared, bool):
                continue
            measured = cpds._measure_root_count(str(root), result_tree)
            if measured != declared:
                bad_root = True
                details.append(
                    f"    raiz {root}: {declared} ficheros declarados, "
                    f"{measured} en el arbol resultante"
                )
    citations = receipt.get("citas")
    if not isinstance(citations, list):
        control = receipt.get("control_positivo")
        citations = [control.get("cita")] if isinstance(control, dict) else []
    bad_citation = False
    for citation in citations:
        if not isinstance(citation, dict):
            continue
        route = str(citation.get("ruta", ""))
        line_value = citation.get("linea")
        text_value = str(citation.get("texto", ""))
        try:
            line_number = int(line_value)
        except (TypeError, ValueError):
            continue
        path = result_tree / route
        if not path.is_file():
            bad_citation = True
            details.append(
                f"    {route}:{line_number} citada: el fichero ya no existe en "
                "el arbol resultante"
            )
            continue
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        if 1 <= line_number <= len(lines) and text_value in lines[line_number - 1]:
            continue
        matches = [
            str(index)
            for index, line in enumerate(lines, start=1)
            if text_value in line
        ][:3]
        bad_citation = True
        if matches:
            details.append(
                f"    {route}:{line_number} citada: el texto queda en la linea "
                f"{', '.join(matches)} del arbol resultante"
            )
        else:
            details.append(
                f"    {route}:{line_number} citada: el texto ya no aparece en "
                "el arbol resultante"
            )
    return details, bad_citation, bad_root


def _alta_detail(alta: Alta, defect: str, result_tree: Path) -> list[str]:
    """Formatea un alta rota y su salida accionable.

    Before: ``defect`` es el texto exacto devuelto por ``check_artifact``.
    During: anade solo diagnosticos independientes del motivo textual del
        defecto y selecciona la salida de linea, carpeta o integracion.
    After: devuelve el bloque de detalle del alta, incluida la advertencia fija.
    """
    diagnostics, bad_citation, bad_root = _receipt_diagnostics(alta.text, result_tree)
    lines = [f"  ALTA {alta.ticket} (commit {alta.commit[:12]}): {defect}"]
    lines.extend(diagnostics)
    if bad_citation:
        lines.append("    Salida: no desplazar esa linea, o integrar despues del push.")
    if bad_root:
        lines.append(
            "    Salida: no cambiar los ficheros de esa carpeta, o integrar despues del push."
        )
    if not bad_citation and not bad_root:
        lines.append("    Salida: integrar despues del push.")
    lines.append("    Enmendar la ficha del alta NO lo arregla.")
    return lines


def _check_alta(
    alta: Alta, destino: Path, head_tree: Path, result_tree: Path
) -> tuple[str | None, str | None, list[str]]:
    """Comprueba un alta en resultante y HEAD y prepara su detalle.

    Before: ``alta`` no esta exenta y ambos arboles son materializados.
    During: mide primero el candidato y solo usa HEAD para clasificar el estado
        heredado.
    After: devuelve ``(defecto_resultante, defecto_head, detalle)``.
    """
    result_defect = cpds.check_artifact(
        alta.text,
        base_dir=destino,
        mandatory=True,
        revision=alta.commit,
        expected_candidate_id=alta.ticket,
        motor_dir=result_tree,
        require_motor_revision=alta.require_motor_revision,
    )
    if result_defect is None:
        return None, None, []
    head_defect = cpds.check_artifact(
        alta.text,
        base_dir=destino,
        mandatory=True,
        revision=alta.commit,
        expected_candidate_id=alta.ticket,
        motor_dir=head_tree,
        require_motor_revision=alta.require_motor_revision,
    )
    return result_defect, head_defect, _alta_detail(alta, result_defect, result_tree)


def judge(  # noqa: C901
    plan: Plan, head_tree: Path, result_tree: Path
) -> tuple[int, list[str]]:
    """Emite el veredicto comparando HEAD y el arbol resultante.

    Before: ``plan`` procede de ``prepare`` y ``result_tree`` es el resultado
        exacto que se quiere integrar.
    During: valida ambos inventarios siempre, juzga altas no exentas y separa
        bloqueos nuevos de avisos ya heredados.
    After: devuelve rc 0, 1 o 2 y nunca una linea OK.
    """
    try:
        head_entries: list[dict] | None = None
        result_entries: list[dict] | None = None
        errors: list[Exception] = []
        try:
            head_entries = load_entries(head_tree, "HEAD")
        except (NotVerifiable, cba.MeasurementError) as exc:
            errors.append(exc)
        try:
            result_entries = load_entries(result_tree, "el arbol resultante")
        except (NotVerifiable, cba.MeasurementError) as exc:
            errors.append(exc)
        if errors:
            raise errors[0]
        if head_entries is None or result_entries is None:
            raise NotVerifiable("inventarios no cargados")

        broken: list[str] = []
        warnings: list[str] = []
        broken_count = 0
        for alta in plan.altas:
            if alta.exempt:
                continue
            result_defect, head_defect, detail = _check_alta(
                alta, plan.destino, head_tree, result_tree
            )
            if result_defect is None:
                continue
            if head_defect is None:
                broken.extend(detail)
                broken_count += 1
            else:
                warnings.append(
                    f"AVISO cita ya rota en HEAD: ALTA {alta.ticket} "
                    f"(commit {alta.commit[:12]}): {head_defect}"
                )

        head_records = _registry_records(head_entries, head_tree)
        result_records = _registry_records(result_entries, result_tree)
        head_by_key: dict[tuple[str, str], str] = {
            key: category for key, category, _message in head_records
        }
        for key, category, message in result_records:
            if category == "warning":
                warnings.append(f"AVISO productor: {message}")
                continue
            if head_by_key.get(key) == "blocking":
                warnings.append(f"AVISO cita ya rota en HEAD: PRODUCTOR {message}")
                continue
            broken.append(f"  PRODUCTOR {message}")
            broken.append(
                "    Salida: reanclar la cita del inventario en el mismo ticket."
            )
            broken_count += 1
        if broken_count:
            return (
                1,
                [
                    f"FAIL citas: el candidato rompe {broken_count} cita(s) que en HEAD estan bien",
                    *broken,
                    *warnings,
                ],
            )
        return 0, warnings
    except (NotVerifiable, cba.MeasurementError) as exc:
        return 2, [f"NO VERIFICABLE citas: {exc}"]


def attest_warnings(destino: Path, motor_tree: Path) -> list[str]:
    """Recoge avisos de citas rotas en el arbol actual sin bloquear.

    Before: ``destino`` contiene las altas y ``motor_tree`` es el arbol a
        certificar, que puede ser un checkout sucio del motor.
    During: mide altas e inventario por separado y degrada fallos de medicion a
        avisos, continuando con la otra superficie.
    After: devuelve solo lineas ``AVISO`` y nunca lanza por una medicion fallida.
    """
    warnings: list[str] = []
    try:
        altas = scan_altas(destino)
        for alta in altas:
            if alta.exempt:
                continue
            try:
                defect = cpds.check_artifact(
                    alta.text,
                    base_dir=destino,
                    mandatory=True,
                    revision=alta.commit,
                    expected_candidate_id=alta.ticket,
                    motor_dir=motor_tree,
                    require_motor_revision=alta.require_motor_revision,
                )
            except cba.MeasurementError as exc:
                warnings.append(f"AVISO citas no medibles: {exc}")
                continue
            if defect is not None:
                warnings.append(
                    f"AVISO cita ya rota en HEAD: ALTA {alta.ticket} "
                    f"(commit {alta.commit[:12]}): {defect}"
                )
    except (NotVerifiable, cba.MeasurementError) as exc:
        warnings.append(f"AVISO citas no medibles: {exc}")

    try:
        entries = load_entries(motor_tree, "HEAD")
        for _key, category, message in _registry_records(entries, motor_tree):
            if category == "blocking":
                warnings.append(f"AVISO cita ya rota en HEAD: PRODUCTOR {message}")
            else:
                warnings.append(f"AVISO productor: {message}")
    except (NotVerifiable, cba.MeasurementError) as exc:
        warnings.append(f"AVISO citas no medibles: {exc}")
    return warnings
