#!/usr/bin/env python3
"""Hook de Claude Code: recuerda usar mcp-context justo cuando se lo salta.

La regla del CLAUDE.md global se cumple en consultas grandes, pero en las
chicas Claude va directo a Grep/Glob/Explore. Este hook mete un recordatorio
en ese momento (no bloquea: una búsqueda trivial sigue permitida).

- PreToolUse (Grep|Glob|Agent): si la sesión aún no usó mcp-context, agrega
  `additionalContext` (como mucho MAX_AVISOS veces por sesión). Si conoce la
  lista de proyectos y el directorio no es uno indexado, no dice nada.
- PostToolUse (mcp__mcp-context__.*): marca la sesión como "ya lo usó"; si fue
  `list_projects`, guarda las rutas indexadas para que el aviso diga el nombre.

Estado en $XDG_CACHE_HOME/mcp-context-hook (por defecto ~/.cache). Nunca
rompe la sesión: ante cualquier error sale callado.
"""

import json
import os
import sys
from pathlib import Path

MAX_AVISOS = 2

CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "mcp-context-hook"


def _proyectos(respuesta) -> list[dict]:
    """Saca {name, path, last_indexed} de la respuesta de list_projects, venga
    como lista de bloques de texto con JSON o ya estructurada."""
    encontrados: list[dict] = []

    def recorrer(x):
        if isinstance(x, str):
            try:
                recorrer(json.loads(x))
            except ValueError:
                pass
        elif isinstance(x, dict):
            if isinstance(x.get("path"), str) and isinstance(x.get("name"), str):
                encontrados.append({k: x.get(k) for k in ("name", "path", "last_indexed")})
            for v in x.values():
                recorrer(v)
        elif isinstance(x, list):
            for v in x:
                recorrer(v)

    recorrer(respuesta)
    return encontrados


def _proyecto_de(cwd: str, proyectos: list[dict]) -> dict | None:
    cwd = os.path.realpath(cwd)
    mejor = None
    for p in proyectos:
        ruta = os.path.realpath(p["path"])
        if (cwd == ruta or cwd.startswith(ruta + os.sep)) and (mejor is None or len(ruta) > len(mejor["path"])):
            mejor = {**p, "path": ruta}
    return mejor


def main() -> None:
    entrada = json.load(sys.stdin)
    evento = entrada.get("hook_event_name")
    sesion = entrada.get("session_id") or ""
    herramienta = entrada.get("tool_name") or ""
    if not sesion:
        return
    marca = CACHE / "sesiones" / sesion
    lista = CACHE / "proyectos.json"

    if evento == "PostToolUse" and herramienta.startswith("mcp__mcp-context__"):
        marca.parent.mkdir(parents=True, exist_ok=True)
        marca.write_text("usado")
        if herramienta.endswith("__list_projects"):
            proyectos = _proyectos(entrada.get("tool_response"))
            if proyectos:
                tmp = lista.with_suffix(".tmp")
                tmp.write_text(json.dumps(proyectos, ensure_ascii=False))
                tmp.replace(lista)
        return

    if evento != "PreToolUse":
        return
    if herramienta == "Agent" and (entrada.get("tool_input") or {}).get("subagent_type") not in ("Explore", "general-purpose", None):
        return
    estado = marca.read_text() if marca.exists() else "0"
    if estado == "usado" or int(estado) >= MAX_AVISOS:
        return

    proyecto = None
    if lista.exists():
        proyecto = _proyecto_de(entrada.get("cwd") or os.getcwd(), json.loads(lista.read_text()))
        if proyecto is None:
            return  # directorio no indexado: la regla no aplica
    if proyecto:
        aviso = (
            f"Recordatorio (regla global de mcp-context): estás en '{proyecto['name']}', indexado en mcp-context"
            f"{' (último índice ' + str(proyecto['last_indexed']) + ')' if proyecto.get('last_indexed') else ''}. "
            f"Antes de {herramienta}, usa query_context(project='{proyecto['name']}') o find_usages, salvo que sea "
            "una búsqueda trivial de 1-2 strings o ya sepas el archivo y la línea exactos."
        )
    else:
        aviso = (
            "Recordatorio (regla global de mcp-context): todavía no consultaste mcp-context en esta sesión. Si este "
            "directorio es un proyecto indexado (list_projects), usa query_context/find_usages antes de "
            f"{herramienta}, salvo búsqueda trivial de 1-2 strings."
        )
    marca.parent.mkdir(parents=True, exist_ok=True)
    marca.write_text(str(int(estado) + 1))
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": aviso}}, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception:  # el hook nunca corta el trabajo de Claude
        pass
