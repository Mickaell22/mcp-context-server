from __future__ import annotations

import ast
import hashlib
import logging
import os
import posixpath
import re
import threading
from pathlib import Path
from typing import TYPE_CHECKING
import chromadb
import git

if TYPE_CHECKING:
    from sentence_transformers import SentenceTransformer

import db
import security
from config import (
    CHROMA_PERSIST_PATH,
    CHROMA_COLLECTION,
    EMBEDDING_MODEL,
    CHUNK_SIZE,
    CHUNK_OVERLAP,
)

logger = logging.getLogger(__name__)

_model: SentenceTransformer | None = None
_chroma: chromadb.PersistentClient | None = None
_collection = None


# Locks de la inicializacion perezosa: el precalentamiento de main.py y la
# primera consulta pueden llegar a la vez; sin lock ambos cargarian el modelo.
_model_lock = threading.Lock()
_chroma_lock = threading.Lock()
# Etapa en curso de la inicializacion. query_context la cita cuando se le acaba
# el tiempo: sin esto un cuelgue no dejaba rastro de en que paso quedo.
init_stage = "sin iniciar"


def _get_model() -> SentenceTransformer:
    global _model, init_stage
    if _model is None:
        with _model_lock:
            if _model is None:
                # Import diferido: sentence_transformers arrastra torch/transformers/
                # sklearn (~8s de import) que si estuviera a nivel de modulo bloquearia
                # el handshake MCP con Claude Code antes de que el proceso llegue a
                # leer stdin. Lo paga el precalentamiento de main.py en segundo plano.
                init_stage = "importando sentence_transformers"
                from sentence_transformers import SentenceTransformer
                init_stage = f"cargando modelo {EMBEDDING_MODEL}"
                logger.info("Cargando modelo de embeddings: %s", EMBEDDING_MODEL)
                try:
                    # Sin local_files_only, cada carga consulta huggingface.co (5
                    # requests aunque el modelo este en cache). Detras de un proxy
                    # o firewall esa consulta puede colgarse sin limite.
                    _model = SentenceTransformer(EMBEDDING_MODEL, local_files_only=True)
                except OSError:
                    logger.info("Modelo %s no esta en cache: descargando", EMBEDDING_MODEL)
                    init_stage = f"descargando modelo {EMBEDDING_MODEL} de huggingface.co"
                    _model = SentenceTransformer(EMBEDDING_MODEL)
                init_stage = "listo"
    return _model


def _get_collection():
    global _chroma, _collection, init_stage
    if _collection is None:
        with _chroma_lock:
            if _collection is None:
                init_stage = f"abriendo Chroma en {CHROMA_PERSIST_PATH}"
                _chroma = chromadb.PersistentClient(path=CHROMA_PERSIST_PATH)
                _collection = _chroma.get_or_create_collection(
                    name=CHROMA_COLLECTION,
                    metadata={"hnsw:space": "cosine"},
                )
    return _collection


def _rel(path: str, base: str) -> str:
    """Ruta relativa SIEMPRE con '/'. Las rutas se guardan en la Postgres
    compartida entre Windows y Linux y se consultan con patrones tipo
    '%/components/%': con '\' (relpath en Windows) esos patrones no matchean y
    describe/audit muestrean mal. Los datos viejos guardados con '\' se
    corrigen con un reindexado completo."""
    return os.path.relpath(path, base).replace(os.sep, "/")


def _file_hash(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.md5(f.read()).hexdigest()


_COMPONENT_BOUNDARY = re.compile(
    r'^(?:export\s+(?:default\s+)?(?:async\s+)?(?:function|class|const)\b|function\s+[A-Z])'
)


# Cada función de troceo devuelve segmentos como (offset_0based, lineas) para
# poder reconstruir el rango de líneas (inicio y fin) de cada chunk y citarlo.
def _segments_from_boundaries(lines: list[str], boundaries: list[int]) -> list[tuple[int, list[str]]]:
    segments: list[tuple[int, list[str]]] = []
    if boundaries[0] > 0:
        segments.append((0, lines[:boundaries[0]]))
    for i, start in enumerate(boundaries):
        end = boundaries[i + 1] if i + 1 < len(boundaries) else len(lines)
        segments.append((start, lines[start:end]))
    return segments


def _chunk_tsx(lines: list[str]) -> list[tuple[int, list[str]]] | None:
    """Divide TSX/JSX en segmentos en límites de componente/función top-level."""
    boundaries = [i for i, line in enumerate(lines) if _COMPONENT_BOUNDARY.match(line)]
    if len(boundaries) < 2:
        return None
    return _segments_from_boundaries(lines, boundaries)


# A diferencia de _COMPONENT_BOUNDARY (pensado para componentes React: exige mayuscula en
# 'function Nombre'), esto acepta cualquier nombre en minuscula -- un .js plano de un proyecto
# sin framework (ej. un app.js monolitico de funciones sueltas, caso real: Bitacora de Compras)
# no sigue la convencion de nombrado de componentes y antes caia entero al fallback generico de
# ventanas fijas de CHUNK_SIZE lineas, diluyendo cada funcion junto con las vecinas no
# relacionadas y degradando el retrieval semantico (ver mcp-context CLAUDE.md / postmortem).
_JS_TOP_BOUNDARY = re.compile(
    r'^(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s+\w+\s*\('
    r'|^(?:export\s+)?class\s+\w+'
    r'|^(?:export\s+)?(?:const|let|var)\s+\w+\s*=\s*(?:async\s*)?(?:\(|function\b)'
)

# Mismo criterio para PHP procedural (funciones sueltas en archivos de src/lib/*.php, sin
# clases ni namespaces la mayoria de las veces). No hay parser AST de PHP en la stdlib de
# Python -- a diferencia de _chunk_python, esto confia en que las declaraciones top-level no
# llevan indentacion, igual que _JS_TOP_BOUNDARY.
_PHP_TOP_BOUNDARY = re.compile(
    r'^function\s+\w+\s*\('
    r'|^(?:abstract\s+|final\s+)?class\s+\w+'
)


def _chunk_js(lines: list[str]) -> list[tuple[int, list[str]]] | None:
    """Divide JS/TS plano (sin JSX) en segmentos en límites de function/class/const-flecha
    top-level."""
    boundaries = [i for i, line in enumerate(lines) if _JS_TOP_BOUNDARY.match(line)]
    if len(boundaries) < 2:
        return None
    return _segments_from_boundaries(lines, boundaries)


def _chunk_php(lines: list[str]) -> list[tuple[int, list[str]]] | None:
    """Divide PHP en segmentos por function/class top-level (sin indentación)."""
    boundaries = [i for i, line in enumerate(lines) if _PHP_TOP_BOUNDARY.match(line)]
    if len(boundaries) < 2:
        return None
    return _segments_from_boundaries(lines, boundaries)


def _chunk_css(lines: list[str]) -> list[tuple[int, list[str]]] | None:
    """Divide CSS/SCSS en bloques de reglas top-level preservando :root y .dark completos."""
    segments: list[tuple[int, list[str]]] = []
    current: list[str] = []
    start_idx = 0
    depth = 0

    for i, line in enumerate(lines):
        if not current:
            start_idx = i
        current.append(line)
        depth += line.count("{") - line.count("}")
        if depth <= 0 and any(ln.strip() for ln in current):
            segments.append((start_idx, current[:]))
            current = []
            depth = 0

    if current and any(ln.strip() for ln in current):
        segments.append((start_idx, current))

    return segments if len(segments) >= 2 else None


def _chunk_python(content: str, lines: list[str]) -> list[tuple[int, list[str]]] | None:
    """Divide Python en segmentos por def/class top-level, manteniendo cada función
    o clase completa en un chunk (con sus decoradores). Mejora el retrieval: una
    función con un bug queda en una unidad coherente en vez de diluida en 150 líneas.

    Devuelve None si no se puede parsear o si hay <2 definiciones top-level
    (entonces se usa el fallback por líneas)."""
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return None

    boundaries: list[int] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            start = node.lineno
            if node.decorator_list:
                # incluir los decoradores (ej. @router.put(...)) en el mismo chunk
                start = min(start, min(d.lineno for d in node.decorator_list))
            boundaries.append(start - 1)  # ast es 1-based; lines es 0-based

    boundaries = sorted(set(boundaries))
    if len(boundaries) < 2:
        return None
    return _segments_from_boundaries(lines, boundaries)


def _pack_segments(segments: list[tuple[int, list[str]]], header: str) -> list[tuple[str, int, int]]:
    """Convierte segmentos (offset, lineas) en chunks (contenido, linea_inicial_1based,
    linea_final_1based), subdividiendo por líneas los que exceden CHUNK_SIZE."""
    result: list[tuple[str, int, int]] = []
    for offset, seg in segments:
        if len(seg) <= CHUNK_SIZE:
            result.append((header + "".join(seg), offset + 1, offset + len(seg)))
        else:
            start = 0
            while start < len(seg):
                end = min(start + CHUNK_SIZE, len(seg))
                result.append((header + "".join(seg[start:end]), offset + start + 1, offset + end))
                start += CHUNK_SIZE - CHUNK_OVERLAP
    return result


def _chunk_content(content: str, rel_path: str = "") -> list[tuple[str, int, int]]:
    """Devuelve lista de (contenido, linea_inicial_1based, linea_final_1based) en el archivo original."""
    header = f"// {rel_path}\n" if rel_path else ""
    lines = content.splitlines(keepends=True)

    ext = Path(rel_path).suffix.lower() if rel_path else ""
    if ext in {".tsx", ".jsx"}:
        segments = _chunk_tsx(lines)
        if segments:
            return _pack_segments(segments, header)

    if ext in {".js", ".ts"}:
        segments = _chunk_js(lines)
        if segments:
            return _pack_segments(segments, header)

    if ext == ".php":
        segments = _chunk_php(lines)
        if segments:
            return _pack_segments(segments, header)

    if ext in {".css", ".scss", ".sass"}:
        segments = _chunk_css(lines)
        if segments:
            return _pack_segments(segments, header)

    if ext == ".py":
        segments = _chunk_python(content, lines)
        if segments:
            return _pack_segments(segments, header)

    chunks: list[tuple[str, int, int]] = []
    start = 0
    while start < len(lines):
        end = min(start + CHUNK_SIZE, len(lines))
        chunks.append((header + "".join(lines[start:end]), start + 1, end))
        start += CHUNK_SIZE - CHUNK_OVERLAP
    return chunks


_PY_SYMBOL_RE = re.compile(r'^\s*(?:async\s+)?def\s+(\w+)|^\s*class\s+(\w+)', re.M)
_JS_SYMBOL_RE = re.compile(
    r'(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s+(\w+)'
    r'|class\s+(\w+)'
    r'|(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s*)?[\(<]',
    re.M,
)


def _extract_symbols(content: str, ext: str) -> str:
    """Nombres de funciones/clases definidas en el chunk, separados por coma.
    ChromaDB solo acepta escalares en metadata, por eso se guarda como string."""
    if ext == ".py":
        pat = _PY_SYMBOL_RE
    elif ext in {".js", ".ts", ".jsx", ".tsx"}:
        pat = _JS_SYMBOL_RE
    else:
        return ""
    seen: set[str] = set()
    out: list[str] = []
    for m in pat.finditer(content):
        for g in m.groups():
            if g and g not in seen:
                seen.add(g)
                out.append(g)
    return ",".join(out[:20])


def _make_chunk_id(project_id: int, rel_path: str, chunk_index: int) -> str:
    key = f"{project_id}:{rel_path}:{chunk_index}"
    return hashlib.sha1(key.encode()).hexdigest()


def _extract_imports(full_path: str, content: str, rel_path: str) -> list[dict]:
    """Extrae nombres importados de archivos Python y JS/TS."""
    ext = Path(full_path).suffix.lower()
    imports = []

    if ext == ".py":
        try:
            tree = ast.parse(content)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        imports.append({"file_path": rel_path, "import_name": alias.name})
                elif isinstance(node, ast.ImportFrom):
                    if node.module:
                        imports.append({"file_path": rel_path, "import_name": node.module})
                    for alias in node.names:
                        if alias.name != "*":
                            imports.append({"file_path": rel_path, "import_name": alias.name})
        except SyntaxError:
            pass

    elif ext in {".js", ".ts", ".jsx", ".tsx"}:
        # import { X, Y } from 'module'
        for m in re.finditer(r"import\s*\{([^}]+)\}", content):
            for part in m.group(1).split(","):
                name = part.strip().split(" as ")[0].strip()
                if name and name != "*":
                    imports.append({"file_path": rel_path, "import_name": name})
        # import X from 'module'
        for m in re.finditer(r"import\s+(\w+)\s+from\s+['\"]", content):
            imports.append({"file_path": rel_path, "import_name": m.group(1)})
        # require('module')
        for m in re.finditer(r"require\s*\(\s*['\"]([^'\"]+)['\"]", content):
            imports.append({"file_path": rel_path, "import_name": m.group(1)})

    return imports


def _git_ignored_paths(project_path: str) -> set[str]:
    """Paths (relativos al proyecto) que el propio git marca como ignorados por
    .gitignore. Es la fuente de verdad de 'archivo generado' de cada ecosistema
    (ios/Flutter/ephemeral, .dart_tool, coverage, etc.) sin mantener listas a mano.
    Cubre el repo raíz o, si el proyecto es un directorio padre no-git, los repos
    hijos de primer nivel. Sin repo git devuelve vacío (se indexa lo permitido)."""
    if os.path.isdir(os.path.join(project_path, ".git")):
        roots = [project_path]
    else:
        try:
            roots = [
                e.path for e in os.scandir(project_path)
                if e.is_dir() and os.path.isdir(os.path.join(e.path, ".git"))
            ]
        except OSError:
            return set()

    ignored: set[str] = set()
    for root in roots:
        try:
            # --directory colapsa dirs ignorados enteros en una sola entrada 'dir/'
            out = git.Repo(root).git.ls_files(
                "--others", "--ignored", "--exclude-standard", "--directory", "-z"
            )
        except Exception as e:
            logger.warning("No se pudo consultar .gitignore en %s: %s", root, e)
            continue
        for entry in out.split("\0"):
            if not entry:
                continue
            rel = _rel(os.path.join(root, entry.rstrip("/")), project_path)
            ignored.add(rel)
    return ignored


def delete_project_chunks(project_id: int) -> None:
    """Borra todos los chunks de un proyecto de la coleccion de ChromaDB."""
    collection = _get_collection()
    collection.delete(where={"project_id": project_id})


def _delete_file_chunks(collection, project_id: int, rel_path: str) -> None:
    try:
        collection.delete(
            where={"$and": [{"project_id": {"$eq": project_id}}, {"file_path": {"$eq": rel_path}}]}
        )
    except Exception as e:
        logger.warning("No se pudo borrar chunks de %s: %s", rel_path, e)


# Chroma resuelve un get() con un parametro SQLite por chunk: sin limite, un
# proyecto de mas de ~32k chunks (limite de variables de SQLite) falla con
# "too many SQL variables". Por eso se pagina.
_GET_PAGE = 5000


def _indexed_paths(collection, project_id: int, page: int = _GET_PAGE) -> set[str]:
    """Rutas que tienen al menos un chunk de este proyecto en el Chroma local."""
    paths: set[str] = set()
    offset = 0
    while True:
        metas = collection.get(
            where={"project_id": project_id}, include=["metadatas"], limit=page, offset=offset
        )["metadatas"]
        paths.update(m["file_path"] for m in metas)
        if len(metas) < page:
            return paths
        offset += page


# Tramos del porcentaje: el escaneo de archivos es barato, los embeddings en CPU
# son casi todo el tiempo. `progress(percent, mensaje)` es opcional y se llama
# desde el hilo del indexado.
_PCT_SCAN_MAX = 15.0
_PCT_EMBED_END = 95.0
_EMBED_BATCH = 128


def index_project(
    project_id: int,
    project_path: str,
    incremental: bool = False,
    progress=None,
) -> tuple[int, list[str]]:
    progress = progress or (lambda percent, message: None)
    progress(0.0, "Cargando modelo de embeddings")
    collection = _get_collection()
    model = _get_model()
    progress(1.0, "Leyendo archivos")

    existing_hashes: dict[str, str] = db.get_file_hashes(project_id) if incremental else {}
    if existing_hashes:
        # Los hashes viven en Postgres y los vectores en el Chroma local: pueden
        # divergir (caso real: migrar el equipo de Kali a NixOS con el mismo
        # DEVICE_ID dejo 8 de 57 archivos en Chroma y el incremental respondia
        # "49 sin cambios"). Un hash solo cuenta si el archivo tiene chunks aqui;
        # si no, se re-indexa como nuevo. Una sola consulta de metadatos.
        present = _indexed_paths(collection, project_id)
        existing_hashes = {p: h for p, h in existing_hashes.items() if p in present}

    if not incremental:
        collection.delete(where={"project_id": project_id})

    all_files_for_db: list[dict] = []
    new_imports: list[dict] = []
    changed_paths: list[str] = []

    new_chunks: list[str] = []
    new_ids: list[str] = []
    new_metadatas: list[dict] = []
    skipped = 0
    seen = 0

    ignored = _git_ignored_paths(project_path)

    for root, dirs, files in os.walk(project_path):
        rel_root = _rel(root, project_path)
        dirs[:] = [
            d for d in dirs
            if not security.is_dir_blocked(d)
            and posixpath.normpath(posixpath.join(rel_root, d)) not in ignored
        ]

        for filename in files:
            full_path = os.path.join(root, filename)
            allowed, reason = security.is_file_allowed(full_path)
            if not allowed:
                logger.debug("Ignorando %s: %s", full_path, reason)
                continue

            rel_path = _rel(full_path, project_path)
            if rel_path in ignored:
                logger.debug("Ignorando %s: listado en .gitignore", full_path)
                continue

            seen += 1
            if seen % 200 == 0:
                # ponytail: no se conoce el total de archivos sin recorrer dos
                # veces; la curva seen/(seen+1500) sube monotona y nunca pasa el
                # tope del tramo. Es una estimacion, no un conteo exacto.
                progress(1.0 + (_PCT_SCAN_MAX - 1.0) * seen / (seen + 1500), f"Leyendo archivos ({seen})")

            try:
                file_hash = _file_hash(full_path)
            except OSError:
                continue

            if incremental and existing_hashes.get(rel_path) == file_hash:
                all_files_for_db.append({
                    "file_path": rel_path,
                    "file_size": os.path.getsize(full_path),
                    "content_hash": file_hash,
                })
                skipped += 1
                continue

            try:
                with open(full_path, "r", encoding="utf-8", errors="ignore") as f:
                    content = f.read()
            except OSError:
                continue

            chunks = _chunk_content(content, rel_path)
            if not chunks:
                continue

            if incremental and rel_path in existing_hashes:
                _delete_file_chunks(collection, project_id, rel_path)

            all_files_for_db.append({
                "file_path": rel_path,
                "file_size": os.path.getsize(full_path),
                "content_hash": file_hash,
            })
            changed_paths.append(rel_path)
            new_imports.extend(_extract_imports(full_path, content, rel_path))

            ext = Path(rel_path).suffix.lower()
            for i, (chunk, start_line, end_line) in enumerate(chunks):
                new_chunks.append(chunk)
                new_ids.append(_make_chunk_id(project_id, rel_path, i))
                new_metadatas.append({
                    "project_id": project_id,
                    "file_path": rel_path,
                    "chunk_index": i,
                    "start_line": start_line,
                    "end_line": end_line,
                    "symbols": _extract_symbols(chunk, ext),
                })

    # archivos eliminados del disco en modo incremental
    if incremental:
        current_paths = {f["file_path"] for f in all_files_for_db}
        for deleted_path in set(existing_hashes.keys()) - current_paths:
            _delete_file_chunks(collection, project_id, deleted_path)

    if new_chunks:
        logger.info("Generando embeddings para %d chunks...", len(new_chunks))
        total = len(new_chunks)
        # Por lotes (antes: un solo encode de todos los chunks, minutos sin una
        # sola senal y toda la matriz de embeddings viva en RAM). Cada lote se
        # codifica y se guarda enseguida, y de paso da un punto de progreso real.
        for i in range(0, total, _EMBED_BATCH):
            j = i + _EMBED_BATCH
            embeddings = model.encode(new_chunks[i:j], show_progress_bar=False).tolist()
            collection.add(
                ids=new_ids[i:j],
                documents=new_chunks[i:j],
                embeddings=embeddings,
                metadatas=new_metadatas[i:j],
            )
            done = min(j, total)
            progress(
                _PCT_SCAN_MAX + (_PCT_EMBED_END - _PCT_SCAN_MAX) * done / total,
                f"Embeddings {done}/{total} chunks",
            )

    progress(_PCT_EMBED_END, "Guardando indice en Postgres")
    db.log_indexed_files(project_id, all_files_for_db)

    if incremental:
        db.update_file_imports(project_id, changed_paths, new_imports)
    else:
        db.log_file_imports(project_id, new_imports)

    db.update_last_indexed(project_id)

    new_count = len(all_files_for_db) - skipped
    logger.info(
        "Proyecto %d: %d archivos nuevos/cambiados, %d sin cambios, %d chunks",
        project_id, new_count, skipped, len(new_chunks),
    )
    return new_count, [f["file_path"] for f in all_files_for_db]
