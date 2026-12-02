"""Read-only Windows Search WorkingSetRules diagnostics.

Before: the caller may be the heartbeat detector or the manual pipeline close
    command.  The probe has no write access and does not require the Search
    service to answer a COM request.
During: on Windows it lazily imports stdlib ``winreg``, opens the key in the
    explicit 64-bit view (vista de 64 bits, import perezoso), reads ``ItemCount``
    and the subkey count separately, and checks exclusion coverage by ancestor.
    Outside Windows it returns an explicit ``NO-APLICA`` finding without
    importing ``winreg``.
After: return a report labelled ``OK``, ``AVISO``, ``ACCION``, ``CIEGO`` or
    ``NO-APLICA``.  AVISO classes include ``indexador-ciego``,
    ``indexador-no-aplica``, ``indexador-discrepancia-conteo``, threshold
    exceedance (500 for AVISO and 1000 for ACCION, sourced from the incident
    report (informe) and ``indexador-raiz-sin-excluir``; they never become a pipeline gate.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterable
from typing import Any


# Source: Windows Search incident report, line 87 (investigate above a few hundred).
INDEXADOR_UMBRAL_AVISO = 500
# Source: Windows Search incident report, line 87 (act above one thousand).
INDEXADOR_UMBRAL_ACCION = 1000

REGISTRY_SUBKEY = (
    "SOFTWARE\\Microsoft\\Windows Search\\CrawlScopeManager\\"
    "Windows\\SystemIndex\\WorkingSetRules"
)

# Source: Windows Search incident report, line 57 (the eleven parent roots of interest).
INDEXADOR_RAICES = (
    ".agent/runtime/tmp",
    "tests/sandbox",
    ".t3",
    "orca/workspaces",
    "orquestador_de_" + "agentes_dev",
    "tmp_or8",
    "AppData/Local/Temp",
    "C:/Temp",
    "C:/tmp",
    "C:/w",
    "Proyectos_Python",
)


def _report(label, findings, *, item_count=None, num_subkeys=None):
    return {
        "label": label,
        "findings": findings,
        "item_count": item_count,
        "num_subkeys": num_subkeys,
    }


def _normalise_path(value: Any) -> tuple[str, ...]:
    text = str(value).strip().replace("\\", "/")
    text = re.sub(r"^[a-z][a-z0-9+.-]*://", "", text, flags=re.IGNORECASE)
    text = text.lstrip("/") if text.startswith("///") else text
    return tuple(
        part.casefold() for part in text.rstrip("/").split("/") if part and part != "."
    )


def _is_exclusion(value: Any) -> bool:
    if isinstance(value, bool):
        return not value
    if isinstance(value, int):
        return value == 0
    return str(value).strip().casefold() in {"0", "false", "no"}


def _rule_values(winreg_module, key) -> dict[str, Any]:
    value_count = winreg_module.QueryInfoKey(key)[1]
    values = {}
    for index in range(value_count):
        name, value, _value_type = winreg_module.EnumValue(key, index)
        values[str(name).casefold()] = value
    return values


def _rule_path(name: str, values: dict[str, Any]) -> Any:
    for candidate in ("url", "path", "scope", "location"):
        if candidate in values:
            return values[candidate]
    return name


def _covered_by_ancestor(exclusion: tuple[str, ...], root: tuple[str, ...]) -> bool:
    if not exclusion or not root:
        return False
    limit = min(len(exclusion), len(root))
    return any(exclusion[-length:] == root[:length] for length in range(1, limit + 1))


def _root_findings(exclusion_paths: Iterable[str], roots: Iterable[str]):
    exclusions = [_normalise_path(path) for path in exclusion_paths]
    findings = []
    for root in roots:
        root_parts = _normalise_path(root)
        if not any(_covered_by_ancestor(path, root_parts) for path in exclusions):
            findings.append(
                (
                    "indexador-raiz-sin-excluir",
                    "AVISO",
                    f"Raiz del indexador sin exclusion: {root}",
                )
            )
    return findings


def read_indexer_registry(*, winreg_module=None, roots=None):
    """Read the 64-bit WorkingSetRules key without modifying Windows Search.

    Before: ``sys.platform`` and an optional injected ``winreg_module`` select
        the platform seam; tests inject a registry double and never touch HKLM.
    During: lazily import ``winreg`` only on ``win32``; use ``KEY_WOW64_64KEY``
        plus ``KEY_READ``, query ``ItemCount`` and ``QueryInfoKey`` separately,
        and inspect exclusion rules through ancestor coverage.
    After: return one diagnostic label and AVISO findings for ``indexador-ciego``,
        ``indexador-no-aplica``, ``indexador-discrepancia-conteo``, threshold
        warnings, or ``indexador-raiz-sin-excluir``.  Thresholds are named
        500/1000 constants sourced from the incident report and never gate a
        pipeline.
    """
    if sys.platform != "win32":
        return _report(
            "NO-APLICA",
            [("indexador-no-aplica", "AVISO", "Windows Search solo aplica en Windows")],
        )

    if winreg_module is None:
        import winreg

        winreg_module = winreg

    try:
        access = winreg_module.KEY_WOW64_64KEY | winreg_module.KEY_READ
        with winreg_module.OpenKey(
            winreg_module.HKEY_LOCAL_MACHINE,
            REGISTRY_SUBKEY,
            0,
            access,
        ) as key:
            item_count = winreg_module.QueryValueEx(key, "ItemCount")[0]
            num_subkeys = winreg_module.QueryInfoKey(key)[0]
            exclusion_paths = []
            for index in range(num_subkeys):
                name = winreg_module.EnumKey(key, index)
                with winreg_module.OpenKey(key, name, 0, access) as rule_key:
                    values = _rule_values(winreg_module, rule_key)
                if _is_exclusion(values.get("include")):
                    exclusion_paths.append(_rule_path(name, values))
    except (PermissionError, FileNotFoundError, OSError):
        return _report(
            "CIEGO",
            [("indexador-ciego", "AVISO", "No se pudo leer WorkingSetRules")],
        )

    findings = []
    if item_count != num_subkeys:
        findings.append(
            (
                "indexador-discrepancia-conteo",
                "AVISO",
                f"ItemCount={item_count} difiere de subclaves={num_subkeys}",
            )
        )
    if num_subkeys > INDEXADOR_UMBRAL_ACCION:
        findings.append(
            (
                "indexador-umbral-accion",
                "AVISO",
                f"WorkingSetRules supera {INDEXADOR_UMBRAL_ACCION}: {num_subkeys}",
            )
        )
    elif num_subkeys > INDEXADOR_UMBRAL_AVISO:
        findings.append(
            (
                "indexador-umbral-aviso",
                "AVISO",
                f"WorkingSetRules supera {INDEXADOR_UMBRAL_AVISO}: {num_subkeys}",
            )
        )
    findings.extend(
        _root_findings(exclusion_paths, INDEXADOR_RAICES if roots is None else roots)
    )
    label = (
        "ACCION"
        if any(item[0] == "indexador-umbral-accion" for item in findings)
        else ("AVISO" if findings else "OK")
    )
    return _report(
        label,
        findings,
        item_count=item_count,
        num_subkeys=num_subkeys,
    )


def check_indexer(out):
    """Adapt the shared registry report to the heartbeat finding protocol.

    Before: ``out`` is the heartbeat accumulator and the registry probe is read-only.
    During: copy diagnostic counters and return the probe's findings unchanged.
    After: return findings for ``_notify_all``; no pipeline gate or registry write occurs.
    """
    report = read_indexer_registry()
    out["indexador"] = {
        "label": report["label"],
        "item_count": report["item_count"],
        "num_subkeys": report["num_subkeys"],
    }
    return report["findings"]
