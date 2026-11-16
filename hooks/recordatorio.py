#!/usr/bin/env python3
"""Hook de Claude Code: obliga a consultar mcp-context antes de buscar a ciegas.

La regla del CLAUDE.md global se cumplía en consultas grandes, pero en las
chicas Claude iba directo a Grep/Glob/Explore. El dueño prefirió gastar unos
tokens de más a que se lo salte, así que en un proyecto indexado se bloquea.

- PreToolUse (Grep|Glob|Agent): en un proyecto indexado, si la sesión aún no
  usó mcp-context, bloquea (código 2) con el query_context a usar; desde la
  primera consulta queda libre. Si todavía no conoce la lista de proyectos,
  solo recuerda (como mucho MAX_AVISOS veces). Fuera de los indexados, nada.
- PostToolUse (mcp__mcp-context__.*): marca la sesión como "ya lo usó"; si fue
  `list_projects`, guarda las rutas indexadas para que el aviso diga el nombre.

Apagado: variable MCP_CONTEXT_HOOK=off, o crear el archivo `off` en la carpeta
de estado (efecto inmediato, sin reiniciar Claude Code). Borrarlo lo reactiva.

Estado en $XDG_CACHE_HOME/mcp-context-hook (por defecto ~/.cache). Nunca
rompe la sesión: ante cualquier error sale callado.
"""

import json
import os
import sys
import time
from pathlib import Path

MAX_AVISOS = 2
CADUCA_SESION = 7 * 24 * 3600  # los marcadores de sesiones viejas se borran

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
                encontrados.append({k: x.get(k) for k in ("name", "path", "last_indexed", "index_stale")})
            for v in x.values():
                recorrer(v)
        elif isinstance(x, list):
            for v in x:
                recorrer(v)

    recorrer(respuesta)
    return encontrados


def _norm(ruta: str) -> str:
    # normcase: en Windows "c:\users" y "C:\Users" son la misma ruta (en Linux no cambia nada)
    return os.path.normcase(os.path.realpath(ruta))


def _proyecto_de(cwd: str, proyectos: list[dict]) -> dict | None:
    cwd = _norm(cwd)
    mejor = None
    for p in proyectos:
        ruta = _norm(p["path"])
        if (cwd == ruta or cwd.startswith(ruta + os.sep)) and (mejor is None or len(ruta) > len(mejor["path"])):
            mejor = {**p, "path": ruta}
    return mejor


def _limpiar(carpeta: Path) -> None:
    corte = time.time() - CADUCA_SESION
    for f in carpeta.glob("*"):
        try:
            if f.stat().st_mtime < corte:
                f.unlink()
        except OSError:
            pass


def main() -> None:
    entrada = json.load(sys.stdin)
    evento = entrada.get("hook_event_name")
    sesion = entrada.get("session_id") or ""
    herramienta = entrada.get("tool_name") or ""
    if not sesion or os.environ.get("MCP_CONTEXT_HOOK", "").lower() == "off" or (CACHE / "off").exists():
        return
    marca = CACHE / "sesiones" / sesion
    lista = CACHE / "proyectos.json"

    if evento == "PostToolUse" and herramienta.startswith("mcp__mcp-context__"):
        marca.parent.mkdir(parents=True, exist_ok=True)
        if not marca.exists():
            _limpiar(marca.parent)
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
        nombre = proyecto["name"]
        print(
            f"Bloqueado por la regla de mcp-context: estás en '{nombre}', indexado. Antes de {herramienta}, "
            f"consulta query_context(project='{nombre}') (o find_usages / get_file) al menos una vez en esta "
            "sesión; después Grep/Glob quedan libres."
            + (f" El índice puede estar viejo: corre antes index_project(project='{nombre}', incremental=True)."
               if proyecto.get("index_stale") else ""),
            file=sys.stderr,
        )
        sys.exit(2)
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
