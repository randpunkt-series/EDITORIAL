"""
chat36.py — Revisor económico y verificable de código/manuscritos con DeepSeek + Streamlit

Mejoras frente a chat35:
- Modo "Solo historial reciente (sin reenviar archivo)" para preguntas de seguimiento cortas.
- Resumen acumulado ultra-compacto de hallazgos previos en auditoría secuencial para no inflar el historial.
- División segura de líneas extremadamente largas (JSON/LaTeX minificados) en audit_chunk.
- Previsualización exacta del contexto y rangos seleccionados antes de llamar a la API.
- Indicador visible de tarifas efectivas (con multiplicador valle/punta aplicado).
- Caché indexada por SHA-256 sin retener bytes crudos duplicados en memoria.
- Cierre explícito de conexiones SQLite (contextlib.closing) y base de datos unificada chat36_usage.db.
- Filtro por archivo en el historial persistente de consumo.

Instalación:
    pip install streamlit openai tiktoken pypdf python-docx pillow pytesseract

Ejecución:
    streamlit run chat36.py

Clave:
    .streamlit/secrets.toml:
        DEEPSEEK_API_KEY = "tu_clave"

La base de datos local chat36_usage.db se crea junto al programa. Contiene métricas
de uso y progreso (no guarda API keys ni el contenido de los archivos).
"""

from __future__ import annotations

import ast
import csv
import hashlib
import io
import json
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import streamlit as st
from openai import OpenAI, APIError, AuthenticationError, RateLimitError

# ---------------------------------------------------------------------------
# Configuración
# ---------------------------------------------------------------------------

st.set_page_config(page_title="Code Reviewer Económico", page_icon="🔎", layout="wide")

BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"
DB_PATH = Path(__file__).with_name("chat36_usage.db")
DEFAULT_INPUT_BUDGET = 12000
DEFAULT_MAX_FILE_CHARS = 500_000
DEFAULT_OUTPUT = 1024
DEFAULT_TEMPERATURE = 0.2
CHUNK_LINES = 180
PROMPT_MARGIN = 1.08
MESSAGE_OVERHEAD = 12  # margen aproximado por mensaje/rol/cabecera

PRICES = {
    "deepseek-flash": {"input_uncached": 0.15, "input_cached": 0.003, "output": 0.60},
    "deepseek-v4-pro": {"input_uncached": 0.66, "input_cached": 0.022, "output": 1.98},
}
TEXT_EXTENSIONS = {
    ".py", ".txt", ".tex", ".bib", ".js", ".ts", ".html", ".css", ".md",
    ".json", ".yml", ".yaml", ".sql", ".cls", ".toml", ".ini", ".cfg",
    ".sh", ".r", ".jl", ".ipynb", ".csv",
}
SUPPORTED_EXTENSIONS = TEXT_EXTENSIONS | {".pdf", ".docx", ".png", ".jpg", ".jpeg"}

SYSTEM_PROMPT = """Eres un revisor técnico riguroso y conciso.
Trabaja solo con el contexto visible en esta petición y el historial incluido.
No afirmes haber ejecutado código si no se ejecutó realmente.
Separa errores demostrables, riesgos y mejoras opcionales.
Para código: cita funciones y líneas cuando estén disponibles; explica causa,
consecuencia y corrección mínima; conserva API y comportamiento salvo petición.
Para matemáticas: desarrolla pasos relevantes y comprueba dimensiones, hipótesis,
normalizaciones y casos límite. No inventes referencias.
Si el contexto es parcial, dilo claramente y no afirmes haber auditado lo omitido.
Sé directo: evita introducciones, relleno o repetir bloques de código sin cambios salvo que se pida.
Responde en español salvo petición distinta.
"""

# ---------------------------------------------------------------------------
# Persistencia SQLite con cierre explícito
# ---------------------------------------------------------------------------

def db_connect():
    con = sqlite3.connect(DB_PATH, timeout=15)
    con.row_factory = sqlite3.Row
    return closing(con)


def init_db():
    with db_connect() as con:
        with con:
            con.execute("""
                CREATE TABLE IF NOT EXISTS usage (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp_utc TEXT NOT NULL,
                    model TEXT NOT NULL,
                    thinking INTEGER NOT NULL,
                    prompt_tokens INTEGER NOT NULL,
                    completion_tokens INTEGER NOT NULL,
                    cached_tokens INTEGER NOT NULL,
                    reasoning_tokens INTEGER NOT NULL,
                    estimated_cost_usd REAL NOT NULL,
                    file_name TEXT,
                    file_sha256 TEXT,
                    selected_ranges TEXT,
                    price_profile TEXT
                )
            """)
            con.execute("""
                CREATE TABLE IF NOT EXISTS audit_progress (
                    file_sha256 TEXT PRIMARY KEY,
                    file_name TEXT NOT NULL,
                    total_lines INTEGER NOT NULL,
                    chunk_lines INTEGER NOT NULL,
                    next_chunk INTEGER NOT NULL DEFAULT 0,
                    reviewed_ranges TEXT NOT NULL DEFAULT '[]',
                    findings_summary TEXT NOT NULL DEFAULT '',
                    updated_utc TEXT NOT NULL
                )
            """)
            # Migración suave si la tabla existía sin findings_summary
            cols = {r["name"] for r in con.execute("PRAGMA table_info(audit_progress)").fetchall()}
            if "findings_summary" not in cols:
                con.execute("ALTER TABLE audit_progress ADD COLUMN findings_summary TEXT NOT NULL DEFAULT ''")


init_db()


def db_log_usage(entry: dict):
    with db_connect() as con:
        with con:
            con.execute("""
                INSERT INTO usage (
                    timestamp_utc, model, thinking, prompt_tokens, completion_tokens,
                    cached_tokens, reasoning_tokens, estimated_cost_usd, file_name,
                    file_sha256, selected_ranges, price_profile
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                entry["timestamp_utc"], entry["model"], int(entry["thinking"]),
                entry["prompt_tokens"], entry["completion_tokens"], entry["cached_tokens"],
                entry["reasoning_tokens"], entry["estimated_cost_usd"], entry.get("file"),
                entry.get("file_sha256"), json.dumps(entry.get("selected_ranges", [])),
                entry.get("price_profile", "manual"),
            ))


def db_usage_rows(limit: int = 5000, file_filter: str = "") -> list[dict]:
    with db_connect() as con:
        if file_filter.strip():
            rows = con.execute(
                "SELECT * FROM usage WHERE file_name LIKE ? ORDER BY id DESC LIMIT ?",
                (f"%{file_filter.strip()}%", limit),
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT * FROM usage ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
    return [dict(r) for r in rows]


def db_usage_totals() -> dict:
    today = datetime.now(timezone.utc).date().isoformat()
    with db_connect() as con:
        all_row = con.execute("""
            SELECT COUNT(*) n, COALESCE(SUM(estimated_cost_usd),0) cost,
                   COALESCE(SUM(prompt_tokens),0) pin,
                   COALESCE(SUM(completion_tokens),0) pout
            FROM usage
        """).fetchone()
        day_row = con.execute("""
            SELECT COUNT(*) n, COALESCE(SUM(estimated_cost_usd),0) cost
            FROM usage WHERE substr(timestamp_utc,1,10)=?
        """, (today,)).fetchone()
    return {"all": dict(all_row), "today": dict(day_row)}


def get_audit_progress(file_hash: str, file_name: str, total_lines: int) -> dict:
    with db_connect() as con:
        row = con.execute(
            "SELECT * FROM audit_progress WHERE file_sha256=?", (file_hash,)
        ).fetchone()
        if row is None:
            progress = {
                "file_sha256": file_hash, "file_name": file_name,
                "total_lines": total_lines, "chunk_lines": CHUNK_LINES,
                "next_chunk": 0, "reviewed_ranges": [], "findings_summary": "",
            }
            with con:
                con.execute("""
                    INSERT INTO audit_progress
                    (file_sha256,file_name,total_lines,chunk_lines,next_chunk,reviewed_ranges,findings_summary,updated_utc)
                    VALUES (?,?,?,?,?,?,?,?)
                """, (
                    file_hash, file_name, total_lines, CHUNK_LINES, 0, "[]", "",
                    datetime.now(timezone.utc).isoformat(),
                ))
            return progress
        return {
            "file_sha256": row["file_sha256"], "file_name": row["file_name"],
            "total_lines": row["total_lines"], "chunk_lines": row["chunk_lines"],
            "next_chunk": row["next_chunk"],
            "reviewed_ranges": json.loads(row["reviewed_ranges"] or "[]"),
            "findings_summary": row["findings_summary"] or "",
        }


def save_audit_progress(progress: dict):
    with db_connect() as con:
        with con:
            con.execute("""
                UPDATE audit_progress
                SET next_chunk=?, reviewed_ranges=?, findings_summary=?, updated_utc=?
                WHERE file_sha256=?
            """, (
                progress["next_chunk"], json.dumps(progress["reviewed_ranges"]),
                progress.get("findings_summary", ""),
                datetime.now(timezone.utc).isoformat(), progress["file_sha256"],
            ))


def reset_audit_progress(file_hash: str):
    with db_connect() as con:
        with con:
            con.execute("DELETE FROM audit_progress WHERE file_sha256=?", (file_hash,))


# ---------------------------------------------------------------------------
# Tokens, costes, extracción
# ---------------------------------------------------------------------------

@st.cache_resource
def get_token_encoder():
    try:
        import tiktoken
        return tiktoken.get_encoding("cl100k_base")
    except Exception:
        return None


def raw_token_count(text: str) -> int:
    if not text:
        return 0
    enc = get_token_encoder()
    if enc is not None:
        try:
            return len(enc.encode(text))
        except Exception:
            pass
    return max(1, int(len(text) / 2.5) + 1)


def estimate_tokens(text: str) -> int:
    """Estimación con margen calibrado para tokenizer de DeepSeek."""
    return int(raw_token_count(text) * PROMPT_MARGIN + 1) if text else 0


@st.cache_data(show_spinner=False, max_entries=8)
def precompute_line_tokens(file_hash: str, lines: tuple[str, ...]) -> list[int]:
    """Calcula una sola vez el coste en tokens aproximado de cada línea numerada."""
    return [estimate_tokens(f"{i+1}: {line}\n") for i, line in enumerate(lines)]


def trim_to_budget(text: str, budget: int) -> str:
    """Devuelve un prefijo cuyo conteo estimado no excede budget usando cortes directos."""
    if budget <= 0 or not text:
        return ""
    if estimate_tokens(text) <= budget:
        return text
    enc = get_token_encoder()
    if enc is not None:
        try:
            ids = enc.encode(text)
            max_ids = max(0, int((budget - 1) / PROMPT_MARGIN))
            if max_ids == 0:
                return ""
            return enc.decode(ids[:max_ids])
        except Exception:
            pass
    approx_chars = max(0, int(((budget - 1) / PROMPT_MARGIN) * 2.5))
    return text[:approx_chars]


def estimate_messages_tokens(messages: list[dict]) -> int:
    total = 0
    for msg in messages:
        total += estimate_tokens(str(msg.get("content", ""))) + MESSAGE_OVERHEAD
    return total + 8  # priming/cabecera final aproximada


def cost_usd(prompt: int, completion: int, cached: int,
             price_input: float, price_cached: float, price_output: float) -> float:
    cached = min(max(int(cached), 0), max(int(prompt), 0))
    uncached = max(int(prompt) - cached, 0)
    return (uncached * price_input + cached * price_cached
            + max(int(completion), 0) * price_output) / 1_000_000


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def normalize_whitespace(text: str) -> str:
    """Colapsa 3 o más saltos de línea consecutivos en 2 y limpia espacios finales por línea."""
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text)


def extract_content(raw: bytes, filename: str) -> tuple[str, dict]:
    """Extrae texto sin retener copias duplicadas de bytes crudos en st.cache_data."""
    suffix = Path(filename).suffix.lower()
    if suffix == ".pdf":
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(raw))
        content = "\n".join(
            f"\n--- PÁGINA {i} ---\n{page.extract_text() or ''}"
            for i, page in enumerate(reader.pages, 1)
        )
    elif suffix == ".docx":
        from docx import Document
        doc = Document(io.BytesIO(raw))
        parts = [p.text for p in doc.paragraphs if p.text.strip()]
        for idx, table in enumerate(doc.tables, 1):
            parts.append(f"\n--- TABLA {idx} ---")
            parts.extend(" | ".join(c.text.strip() for c in row.cells) for row in table.rows)
        content = "\n".join(parts)
    elif suffix in {".png", ".jpg", ".jpeg"}:
        from PIL import Image
        import pytesseract
        content = pytesseract.image_to_string(Image.open(io.BytesIO(raw)))
    elif suffix == ".ipynb":
        try:
            notebook = json.loads(raw.decode("utf-8"))
            content = "\n\n# --- CELDA ---\n\n".join(
                "".join(cell.get("source", []))
                for cell in notebook.get("cells", []) if cell.get("cell_type") == "code"
            )
        except Exception:
            content = raw.decode("utf-8", errors="replace")
    else:
        content = raw.decode("utf-8-sig", errors="replace")

    if suffix != ".py":
        content = normalize_whitespace(content)

    meta = {
        "bytes": len(raw), "characters": len(content),
        "estimated_tokens": estimate_tokens(content), "extension": suffix,
    }
    return content, meta


# ---------------------------------------------------------------------------
# Análisis AST y selección de contexto
# ---------------------------------------------------------------------------

@dataclass
class Symbol:
    kind: str
    name: str
    start: int
    end: int
    signature: str
    calls: set[str]


def _signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    args = []
    posonly = getattr(node.args, "posonlyargs", [])
    for arg in posonly + node.args.args:
        args.append(arg.arg)
    if node.args.vararg:
        args.append("*" + node.args.vararg.arg)
    if node.args.kwonlyargs:
        args.extend(arg.arg for arg in node.args.kwonlyargs)
    if node.args.kwarg:
        args.append("**" + node.args.kwarg.arg)
    return f"{node.name}({', '.join(args)})"


class _ASTSinglePassVisitor(ast.NodeVisitor):
    """Recorre el AST en una sola pasada O(N) evitando walks anidados."""
    def __init__(self):
        self.symbols: list[Symbol] = []
        self.imports: set[str] = set()
        self.complexity: int = 0
        self._call_stack: list[set[str]] = []

    def _visit_scoped(self, node: ast.AST, kind: str, name: str, sig: str):
        self._call_stack.append(set())
        self.generic_visit(node)
        calls = self._call_stack.pop()
        if self._call_stack:
            self._call_stack[-1].update(calls)
        self.symbols.append(Symbol(
            kind, name, node.lineno, getattr(node, "end_lineno", node.lineno), sig, calls
        ))

    def visit_FunctionDef(self, node: ast.FunctionDef):
        self._visit_scoped(node, "def", node.name, _signature(node))

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef):
        self._visit_scoped(node, "async def", node.name, _signature(node))

    def visit_ClassDef(self, node: ast.ClassDef):
        self._visit_scoped(node, "class", node.name, node.name)

    def visit_Call(self, node: ast.Call):
        if self._call_stack:
            f = node.func
            if isinstance(f, ast.Name):
                self._call_stack[-1].add(f.id)
            elif isinstance(f, ast.Attribute):
                self._call_stack[-1].add(f.attr)
        self.generic_visit(node)

    def visit_Import(self, node: ast.Import):
        self.imports.update(a.name for a in node.names)

    def visit_ImportFrom(self, node: ast.ImportFrom):
        self.imports.add(node.module or "")

    def _bump_complexity(self, node: ast.AST):
        self.complexity += 1
        self.generic_visit(node)

    visit_If = _bump_complexity
    visit_For = _bump_complexity
    visit_AsyncFor = _bump_complexity
    visit_While = _bump_complexity
    visit_Try = _bump_complexity
    visit_ExceptHandler = _bump_complexity
    visit_With = _bump_complexity
    visit_BoolOp = _bump_complexity


@st.cache_data(show_spinner=False, max_entries=12)
def python_analysis(file_hash: str, source: str) -> tuple[str, list[dict], bool]:
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return (
            f"## Análisis AST local\n- Error de sintaxis: línea {exc.lineno}, "
            f"columna {exc.offset}: {exc.msg}\n- No se pudo construir el árbol AST.",
            [], False,
        )

    visitor = _ASTSinglePassVisitor()
    visitor.visit(tree)

    symbols = sorted(visitor.symbols, key=lambda s: (s.start, s.name))
    lines = source.splitlines()
    report = [
        "## Inventario Python local (AST; no consume API)",
        f"- Líneas: {len(lines)} | funciones/métodos: {sum(s.kind != 'class' for s in symbols)}",
        f"- Clases: {sum(s.kind == 'class' for s in symbols)} | imports: {len(visitor.imports)}",
        f"- Indicador estructural simple: {visitor.complexity}",
        "### Imports: " + (", ".join(sorted(visitor.imports)[:30]) or "(ninguno)"),
        "### Símbolos (máximo 80)",
    ]
    report.extend(
        f"- {s.kind} `{s.signature}` L{s.start}-{s.end}"
        for s in symbols[:80]
    )
    if len(symbols) > 80:
        report.append(f"- ... {len(symbols)-80} símbolos adicionales omitidos")
    symbol_dicts = [
        {"kind": s.kind, "name": s.name, "start": s.start, "end": s.end,
         "signature": s.signature, "calls": sorted(s.calls)}
        for s in symbols
    ]
    return "\n".join(report), symbol_dicts, True


def merge_ranges(ranges: list[tuple[int, int]], gap: int = 2) -> list[tuple[int, int]]:
    out: list[list[int]] = []
    for a, b in sorted(ranges):
        if out and a <= out[-1][1] + gap:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def choose_python_context(file_hash: str, source: str, question: str,
                          budget: int) -> tuple[str, list[tuple[int, int]]]:
    _, symbols, parsed = python_analysis(file_hash, source)
    lines = source.splitlines()
    if not lines:
        return "(archivo vacío)", []
    words = {
        w.lower() for w in re.findall(r"[A-Za-z_][A-Za-z_0-9]{2,}", question)
    } - {"porque", "como", "donde", "cuando", "error", "revisa", "analiza",
         "codigo", "archivo", "funcion", "lineas", "programa", "completo"}
    if not parsed or not symbols or not words:
        return choose_text_context(file_hash, source, question, budget)

    scored = []
    for sym in symbols:
        hay = (sym["name"] + " " + sym["signature"]).lower()
        score = sum(2 for w in words if w in hay)
        body = "\n".join(lines[sym["start"]-1:sym["end"]]).lower()
        score += sum(1 for w in words if w in body)
        if score:
            scored.append((score, sym))
    if not scored:
        return choose_text_context(file_hash, source, question, budget)

    scored.sort(key=lambda x: x[0], reverse=True)
    chosen = [sym for _, sym in scored[:5]]
    called = set().union(*(set(s["calls"]) for s in chosen))
    by_name = {}
    for sym in symbols:
        by_name.setdefault(sym["name"], []).append(sym)
    for name in list(called)[:12]:
        for dep in by_name.get(name, [])[:1]:
            if dep not in chosen:
                chosen.append(dep)

    ranges = merge_ranges([
        (max(1, s["start"] - 1), min(len(lines), s["end"] + 1))
        for s in chosen
    ])
    return render_ranges(file_hash, lines, ranges, budget)


def choose_text_context(file_hash: str, source: str, question: str,
                        budget: int) -> tuple[str, list[tuple[int, int]]]:
    lines = source.splitlines()
    if not lines:
        return "(archivo vacío)", []
    words = {
        w.lower() for w in re.findall(r"[A-Za-z_][A-Za-z_0-9]{2,}", question)
    } - {"porque", "como", "donde", "cuando", "error", "revisa", "analiza", "archivo"}
    scored = []
    for i, line in enumerate(lines, 1):
        low = line.lower()
        score = sum(1 for word in words if word in low)
        if score:
            scored.append((score, i))
    if not scored:
        ranges = [(1, min(60, len(lines)))]
    else:
        ranges = merge_ranges([
            (max(1, line - 10), min(len(lines), line + 12))
            for _, line in sorted(scored, reverse=True)[:6]
        ])
    return render_ranges(file_hash, lines, ranges, budget)


def render_ranges(file_hash: str, lines: list[str], ranges: list[tuple[int, int]],
                  budget: int) -> tuple[str, list[tuple[int, int]]]:
    line_toks = precompute_line_tokens(file_hash, tuple(lines))
    parts, kept, used = [], [], 0
    for a, b in ranges:
        header = f"--- LÍNEAS {a}-{b} ---"
        est_block_toks = estimate_tokens(header) + sum(line_toks[a-1:b])
        if used + est_block_toks <= budget:
            block = "\n".join(f"{i}: {lines[i-1]}" for i in range(a, b+1))
            parts.append(f"{header}\n{block}")
            kept.append((a, b))
            used += est_block_toks
    if not parts:
        return render_first_lines(file_hash, lines, budget, line_toks)
    return "\n\n".join(parts), kept


def render_first_lines(file_hash: str, lines: list[str], budget: int,
                       line_toks: list[int] | None = None) -> tuple[str, list[tuple[int, int]]]:
    if line_toks is None:
        line_toks = precompute_line_tokens(file_hash, tuple(lines))
    acc = 0
    best = 0
    for i, tok in enumerate(line_toks, 1):
        if acc + tok <= budget:
            acc += tok
            best = i
        else:
            break
    if best == 0 and lines:
        # Si la primera línea excede el presupuesto por sí sola, recorta por caracteres/tokens
        snippet = trim_to_budget(f"1: {lines[0]}", budget)
        return (snippet + " [...]" if snippet else ""), ([(1, 1)] if snippet else [])
    if best == 0:
        return "", []
    text = "\n".join(f"{i}: {lines[i-1]}" for i in range(1, best+1))
    return text, [(1, best)]


def audit_chunk(file_hash: str, source: str, index: int, chunk_lines: int = CHUNK_LINES,
                max_tokens: int = 6000) -> tuple[str, tuple[int, int] | None]:
    """Construye un bloque contiguo usando tokens pre-calculados por línea; divide líneas gigantes si es necesario."""
    lines = source.splitlines()
    start = index
    if start >= len(lines):
        return "", None
    line_toks = precompute_line_tokens(file_hash, tuple(lines))
    upper = min(start + chunk_lines, len(lines))
    header_overhead = 20

    # Caso especial: una sola línea (ej. JSON/LaTeX minificado) excede todo max_tokens
    if header_overhead + line_toks[start] > max_tokens:
        avail = max(80, max_tokens - header_overhead - 12)
        snippet = trim_to_budget(f"{start+1}: {lines[start]}", avail)
        if not snippet:
            return "", None
        return (
            f"--- BLOQUE (LÍNEA {start+1} PARCIAL POR LONGITUD): LÍNEAS {start+1}-{start+1} ---\n{snippet} [...]",
            (start+1, start+1),
        )

    acc = header_overhead
    best_end = start
    for i in range(start, upper):
        if acc + line_toks[i] <= max_tokens:
            acc += line_toks[i]
            best_end = i + 1
        else:
            break

    if best_end <= start:
        return "", None
    body = "\n".join(f"{i+1}: {lines[i]}" for i in range(start, best_end))
    return (f"--- BLOQUE: LÍNEAS {start+1}-{best_end} ---\n{body}",
            (start+1, best_end))


# ---------------------------------------------------------------------------
# Prompt, historial y resumen de auditoría
# ---------------------------------------------------------------------------

def summarize_finding_compact(answer: str, span: tuple[int, int], max_chars: int = 240) -> str:
    """Extrae las primeras líneas útiles de una respuesta de auditoría para memoria ultra-compacta."""
    clean_lines = [
        ln.strip() for ln in answer.splitlines()
        if ln.strip() and not ln.strip().startswith("```")
    ]
    joined = " | ".join(clean_lines)[:max_chars]
    return f"[L{span[0]}-{span[1]}] {joined}"


def compact_history(history: list[dict], max_messages: int = 4, max_assistant_chars: int = 850) -> list[dict]:
    """Conserva turnos recientes recortando respuestas largas del asistente para ahorrar entrada."""
    compacted = []
    for m in history[-max_messages:]:
        role = m.get("role")
        if role not in {"user", "assistant"}:
            continue
        content = str(m.get("content", ""))
        if role == "assistant" and len(content) > max_assistant_chars:
            content = content[:max_assistant_chars] + "\n[...respuesta previa truncada para ahorrar tokens]"
        compacted.append({"role": role, "content": content})
    return compacted


def build_messages(question: str, file_context: str, inventory: str,
                   history: list[dict], budget: int, include_file: bool,
                   audit_summary: str = "") -> list[dict]:
    clean_q = normalize_whitespace(question.strip())
    fixed = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": clean_q},
    ]
    fixed_cost = estimate_messages_tokens(fixed)
    remaining = max(0, budget - fixed_cost)

    hist = compact_history(history, max_messages=4)
    selected_history = []
    hist_budget = min(900, int(remaining * 0.15))
    used = 0
    for msg in reversed(hist):
        n = estimate_tokens(msg["content"]) + MESSAGE_OVERHEAD
        if used + n <= hist_budget:
            selected_history.insert(0, msg)
            used += n

    remaining -= used
    context_msg = None
    if include_file and (file_context or inventory or audit_summary):
        context_parts = []
        if file_context:
            context_parts.append(file_context)
        if inventory:
            context_parts.append(inventory)
        if audit_summary:
            context_parts.append("Resumen compacto de bloques previos auditados:\n" + audit_summary)
        context = "\n\n".join(context_parts)
        context_budget = max(0, remaining - 2 * MESSAGE_OVERHEAD)
        context = trim_to_budget(
            "Contexto del archivo (puede ser parcial; respeta rangos):\n\n" + context,
            context_budget,
        )
        if context:
            context_msg = {"role": "user", "content": context}

    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    if context_msg:
        messages.append(context_msg)
    messages.extend(selected_history)
    messages.append({"role": "user", "content": clean_q})

    while estimate_messages_tokens(messages) > budget and context_msg:
        excess = estimate_messages_tokens(messages) - budget
        current = context_msg["content"]
        target = max(0, estimate_tokens(current) - excess - 10)
        trimmed = trim_to_budget(current, target)
        if trimmed == current or not trimmed:
            messages.remove(context_msg)
            context_msg = None
        else:
            context_msg["content"] = trimmed
    while estimate_messages_tokens(messages) > budget and selected_history:
        removed = selected_history.pop(0)
        messages.remove(removed)
    return messages


def safe_get(obj: Any, *names: str, default: Any = None) -> Any:
    cur = obj
    for name in names:
        if cur is None:
            return default
        cur = cur.get(name) if isinstance(cur, dict) else getattr(cur, name, None)
    return default if cur is None else cur


def extract_usage(response: Any) -> dict:
    usage = safe_get(response, "usage", default={})
    prompt = int(safe_get(usage, "prompt_tokens", default=0) or 0)
    completion = int(safe_get(usage, "completion_tokens", default=0) or 0)
    pd = safe_get(usage, "prompt_tokens_details", default={})
    cached = safe_get(pd, "cached_tokens", default=None)
    if cached is None:
        cached = safe_get(usage, "prompt_cache_hit_tokens", default=0)
    cd = safe_get(usage, "completion_tokens_details", default={})
    reasoning = safe_get(cd, "reasoning_tokens", default=None)
    if reasoning is None:
        reasoning = safe_get(usage, "reasoning_tokens", default=0)
    return {
        "prompt_tokens": prompt, "completion_tokens": completion,
        "cached_tokens": int(cached or 0), "reasoning_tokens": int(reasoning or 0),
    }


def call_deepseek(client: OpenAI, model: str, messages: list[dict],
                  max_output: int, temperature: float, thinking: bool,
                  reasoning_effort: str, timeout: int):
    args = {
        "model": model, "messages": messages, "stream": False,
        "max_tokens": max_output, "timeout": timeout,
        "extra_body": {"thinking": {"type": "enabled" if thinking else "disabled"}},
    }
    if thinking:
        args["reasoning_effort"] = reasoning_effort
    else:
        args["temperature"] = temperature
    return client.chat.completions.create(**args)


# ---------------------------------------------------------------------------
# Estado Streamlit
# ---------------------------------------------------------------------------

def init_state():
    defaults = {
        "messages": [], "file_text": "", "file_name": "", "file_hash": "",
        "file_metadata": {}, "last_response": "", "selected_ranges": [],
    }
    for key, val in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = val


init_state()

st.title("🔎 Code Reviewer — económico y verificable")
st.caption(
    "Análisis local sin API, selección AST, auditoría global por bloques y "
    "control persistente de costes. La API solo se consulta al pulsar Enviar."
)

# ---------------------------------------------------------------------------
# Barra lateral
# ---------------------------------------------------------------------------

with st.sidebar:
    st.header("Configuración API")
    secret = ""
    try:
        secret = st.secrets.get("DEEPSEEK_API_KEY", "")
    except Exception:
        pass
    api_key = secret or st.text_input("DeepSeek API Key", type="password", key="deepseek_key")
    if secret:
        st.success("Clave cargada desde secrets.toml")
    st.caption("La clave no se guarda en SQLite ni en el historial.")

    model = st.selectbox(
        "Modelo", list(PRICES), index=0,
        help="Flash es el predeterminado económico. Verifica que el identificador siga habilitado en tu cuenta.",
    )
    thinking = st.toggle("Activar razonamiento (mayor coste)", value=False)
    reasoning_effort = st.selectbox(
        "Esfuerzo", ["low", "high", "max"], disabled=not thinking
    )
    temperature = st.slider(
        "Temperatura", 0.0, 1.0, DEFAULT_TEMPERATURE, 0.1, disabled=thinking
    )

    st.divider()
    st.subheader("Presupuesto")
    input_budget = st.number_input(
        "Tokens estimados máximos de entrada", 1000, 100000,
        DEFAULT_INPUT_BUDGET, 1000,
    )
    output_preset = st.selectbox(
        "Perfil de salida",
        ["Breve (1024)", "Normal (2048)", "Detallado (4096)", "Código completo (8192)", "Personalizado"],
        index=0,
    )
    if output_preset == "Personalizado":
        max_output = st.number_input("Tokens máximos de salida", 256, 16000, DEFAULT_OUTPUT, 256)
    else:
        max_output = {
            "Breve (1024)": 1024, "Normal (2048)": 2048,
            "Detallado (4096)": 4096, "Código completo (8192)": 8192,
        }[output_preset]
    max_file_chars = st.number_input(
        "Máximo de caracteres extraídos", 10000, 2_000_000, DEFAULT_MAX_FILE_CHARS, 10000
    )
    timeout = st.number_input("Timeout (segundos)", 15, 300, 120, 15)

    st.divider()
    st.subheader("Tarifas (USD por millón de tokens)")
    defaults = PRICES[model]
    base_input = st.number_input(
        "Entrada sin caché", min_value=0.0, value=float(defaults["input_uncached"]),
        step=0.01, format="%.4f", key=f"pin_{model}",
    )
    base_cached = st.number_input(
        "Entrada con caché", min_value=0.0, value=float(defaults["input_cached"]),
        step=0.001, format="%.4f", key=f"pcache_{model}",
    )
    base_output = st.number_input(
        "Salida", min_value=0.0, value=float(defaults["output"]),
        step=0.01, format="%.4f", key=f"pout_{model}",
    )
    price_profile = st.radio("Perfil de tarifa", ["Manual / valle", "Punta (x2)"], horizontal=True)
    multiplier = 2.0 if price_profile == "Punta (x2)" else 1.0
    price_input = base_input * multiplier
    price_cached = base_cached * multiplier
    price_output = base_output * multiplier
    st.caption(
        f"Tarifa efectiva ({price_profile}): in ${price_input:.4f} · "
        f"caché ${price_cached:.4f} · out ${price_output:.4f} / 1M tok"
    )

    per_call_cap = st.number_input(
        "Tope preventivo por llamada USD (0 = sin límite)",
        0.0, 100.0, 0.05, 0.01, format="%.4f",
    )
    daily_cap = st.number_input(
        "Tope diario persistente USD (0 = sin límite)",
        0.0, 1000.0, 1.00, 0.05, format="%.4f",
    )
    lifetime_cap = st.number_input(
        "Tope acumulado persistente USD (0 = sin límite)",
        0.0, 10000.0, 10.00, 0.10, format="%.4f",
    )
    if st.button("Limpiar conversación (no borra costes)", use_container_width=True):
        st.session_state.messages = []
        st.session_state.last_response = ""
        st.rerun()
    if st.button("Reiniciar progreso de auditoría de este archivo", use_container_width=True):
        if st.session_state.file_hash:
            reset_audit_progress(st.session_state.file_hash)
            st.success("Progreso reiniciado para este hash.")
            st.rerun()

# ---------------------------------------------------------------------------
# Carga de archivo
# ---------------------------------------------------------------------------

uploaded = st.file_uploader(
    "Sube código, manuscrito o documento",
    type=sorted(x.lstrip(".") for x in SUPPORTED_EXTENSIONS),
)
if uploaded is not None:
    try:
        raw = uploaded.getvalue()
        digest = sha256_bytes(raw)
        if digest != st.session_state.file_hash or uploaded.name != st.session_state.file_name:
            with st.spinner("Extrayendo texto y calculando estructura local..."):
                content, meta = extract_content(raw, uploaded.name)
                original_chars = len(content)
                if original_chars > int(max_file_chars):
                    content = content[:int(max_file_chars)]
                    meta["truncated"] = True
                else:
                    meta["truncated"] = False
                meta["original_characters"] = original_chars
                meta["sha256"] = digest
                st.session_state.file_text = content
                st.session_state.file_name = uploaded.name
                st.session_state.file_hash = digest
                st.session_state.file_metadata = meta
                st.session_state.messages = []
                st.session_state.selected_ranges = []
        st.success(
            f"{st.session_state.file_name} · "
            f"{st.session_state.file_metadata.get('characters', len(st.session_state.file_text)):,} caracteres extraídos"
        )
        if st.session_state.file_metadata.get("truncated"):
            st.warning("Archivo truncado por el límite de caracteres. Las partes omitidas no se han revisado.")
        if uploaded.name.lower().endswith(".pdf"):
            st.caption("PDF escaneados pueden requerir OCR externo; la extracción estándar no reconoce imágenes.")
    except Exception as exc:
        st.error(f"No se pudo leer el archivo: {exc}")

file_text = st.session_state.file_text
file_hash = st.session_state.file_hash
is_python = st.session_state.file_name.lower().endswith(".py")

if file_text and is_python:
    with st.expander("Inventario Python local (sin coste API)", expanded=False):
        report, symbols, parsed = python_analysis(file_hash, file_text)
        st.markdown(report)
        if not parsed:
            st.warning("AST no pudo analizar el archivo por un error de sintaxis.")

if file_text:
    with st.expander("Detalles del archivo", expanded=False):
        st.json(st.session_state.file_metadata)
        st.caption(f"SHA-256: {file_hash}")

# ---------------------------------------------------------------------------
# Consulta, selección y previsualización de contexto
# ---------------------------------------------------------------------------

st.subheader("Consulta")
question = st.text_area(
    "¿Qué quieres revisar?",
    height=110,
    placeholder="Ej.: Busca errores de lógica y coste; explica cada hallazgo y su corrección.",
)

c_opt1, c_opt2, c_opt3 = st.columns(3)
with c_opt1:
    include_context = st.checkbox("Incluir contexto del archivo", value=True)
with c_opt2:
    audit_mode = st.checkbox(
        "Auditoría global secuencial",
        value=False,
        disabled=not include_context,
        help="Revisa todo el archivo bloque a bloque con progreso en SQLite.",
    )
with c_opt3:
    manual_range = st.checkbox(
        "Elegir rango exacto de líneas",
        value=False,
        disabled=not include_context or audit_mode,
    )

range_start, range_end = 1, 1
if manual_range and include_context and not audit_mode and file_text:
    total = len(file_text.splitlines())
    c1, c2 = st.columns(2)
    with c1:
        range_start = st.number_input("Desde línea", 1, total, 1, 1)
    with c2:
        range_end = st.number_input("Hasta línea", 1, total, min(total, CHUNK_LINES), 1)

progress = None
if audit_mode and include_context and file_text:
    total_lines = len(file_text.splitlines())
    progress = get_audit_progress(file_hash, st.session_state.file_name, total_lines)
    reviewed_count = len(progress["reviewed_ranges"])
    lines_done = progress["next_chunk"]
    pct = min(1.0, lines_done / max(total_lines, 1))
    st.progress(pct)
    st.caption(
        f"Líneas auditadas: {lines_done}/{total_lines} ({pct*100:.0f}%) · "
        f"Bloques completados: {reviewed_count}"
    )
    if lines_done >= total_lines:
        st.success("Auditoría secuencial: todas las líneas han sido enviadas al modelo.")
    else:
        a = lines_done + 1
        b = min(total_lines, a + CHUNK_LINES - 1)
        st.info(f"El siguiente envío cubrirá hasta líneas {a}–{b} (ajustado al presupuesto de tokens).")


def prepare_context_and_messages(q_raw: str) -> tuple[list[dict], list[tuple[int, int]], str, str, dict | None]:
    selected_ranges: list[tuple[int, int]] = []
    file_context = ""
    inventory = ""
    audit_summary = ""
    local_progress = None
    effective_q = q_raw.strip()

    if include_context and file_text:
        if audit_mode:
            total_lines = len(file_text.splitlines())
            local_progress = get_audit_progress(file_hash, st.session_state.file_name, total_lines)
            chunk, span = audit_chunk(
                file_hash, file_text, local_progress["next_chunk"], CHUNK_LINES,
                max_tokens=max(300, int(input_budget * 0.55)),
            )
            if span is not None:
                file_context = chunk
                selected_ranges = [span]
            if is_python and local_progress["next_chunk"] == 0:
                report, _, _ = python_analysis(file_hash, file_text)
                inventory = "\n".join(report.splitlines()[:18])
            audit_summary = local_progress.get("findings_summary", "")
            if not effective_q:
                effective_q = "Audita exhaustivamente este bloque. Identifica errores demostrables, riesgos y mejoras. No supongas que has visto el resto del archivo."
            else:
                effective_q += "\n\nAplica esta instrucción al bloque indicado; no afirmes haber revisado el archivo completo."
        elif manual_range and range_end >= range_start:
            lines = file_text.splitlines()
            a, b = int(range_start), int(range_end)
            file_context = "\n".join(f"{i}: {lines[i-1]}" for i in range(a, b+1))
            file_context = f"--- LÍNEAS {a}-{b} ---\n{file_context}"
            selected_ranges = [(a, b)]
        elif is_python:
            inventory, _, _ = python_analysis(file_hash, file_text)
            file_context, selected_ranges = choose_python_context(
                file_hash, file_text, effective_q, max(300, int(input_budget * 0.62))
            )
        else:
            file_context, selected_ranges = choose_text_context(
                file_hash, file_text, effective_q, max(300, int(input_budget * 0.62))
            )

    if not effective_q:
        effective_q = "Analiza el contexto adjunto y presenta hallazgos concretos."

    # En auditoría secuencial ya inyectamos el resumen compacto acumulado; basta 1 turno reciente
    hist_slice = st.session_state.messages[-2:] if (audit_mode and include_context) else st.session_state.messages
    msgs = build_messages(
        effective_q, file_context, inventory,
        hist_slice, int(input_budget), include_context,
        audit_summary=audit_summary,
    )
    return msgs, selected_ranges, file_context, effective_q, local_progress


# Vista previa previa al gasto
if file_text and include_context:
    with st.expander("Previsualizar contexto exacto a enviar (0 tokens API)", expanded=False):
        prev_msgs, prev_ranges, prev_ctx, _, _ = prepare_context_and_messages(question)
        prev_tokens = estimate_messages_tokens(prev_msgs)
        st.caption(
            f"Entrada estimada total: {prev_tokens:,} tokens · "
            f"Rangos: {', '.join(f'{a}-{b}' for a, b in prev_ranges) if prev_ranges else '(ninguno)'}"
        )
        if prev_ctx:
            st.code(prev_ctx[:6000] + ("\n... [vista previa truncada]" if len(prev_ctx) > 6000 else ""), language="python" if is_python else None)
        else:
            st.info("No hay fragmento activo para este estado o rango.")

col_a, col_b = st.columns(2)
with col_a:
    send = st.button("Enviar a DeepSeek", type="primary", use_container_width=True)
with col_b:
    local_button = st.button("Solo análisis local", use_container_width=True)

if local_button:
    if is_python and file_text:
        local_report, _, _ = python_analysis(file_hash, file_text)
        st.markdown(local_report)
    else:
        st.info("El análisis AST solo está disponible para archivos Python cargados.")

if send:
    if not api_key:
        st.error("Introduce tu API key de DeepSeek.")
    elif not question.strip() and not (audit_mode and include_context):
        st.warning("Escribe una pregunta.")
    elif not file_text and not question.strip():
        st.warning("Carga un archivo o escribe una pregunta.")
    elif manual_range and include_context and not audit_mode and range_end < range_start:
        st.error("El rango final debe ser mayor o igual que el inicial.")
    else:
        messages, selected_ranges, file_context, effective_question, progress = prepare_context_and_messages(question)
        if audit_mode and include_context and file_text and not selected_ranges:
            st.error("No se pudo construir un bloque válido dentro del presupuesto actual. Aumenta el límite de entrada.")
            st.stop()

        estimated_input = estimate_messages_tokens(messages)
        projected = cost_usd(
            estimated_input, int(max_output), 0,
            price_input, price_cached, price_output,
        )
        totals = db_usage_totals()
        spent_today = float(totals["today"]["cost"])
        spent_lifetime = float(totals["all"]["cost"])

        if estimated_input > int(input_budget):
            st.error(
                f"Bloqueado: prompt estimado {estimated_input:,} tokens supera "
                f"el límite {int(input_budget):,}. Reduce contexto o aumenta el presupuesto."
            )
        elif per_call_cap > 0 and projected > per_call_cap:
            st.error(
                f"Bloqueado por tope por llamada: máximo estimado ${projected:.6f}, "
                f"límite ${per_call_cap:.6f}."
            )
        elif daily_cap > 0 and spent_today + projected > daily_cap:
            st.error(
                f"Bloqueado por tope diario: gasto UTC actual ${spent_today:.6f} + "
                f"${projected:.6f} proyectados > ${daily_cap:.6f}."
            )
        elif lifetime_cap > 0 and spent_lifetime + projected > lifetime_cap:
            st.error(
                f"Bloqueado por tope acumulado: ${spent_lifetime:.6f} + "
                f"${projected:.6f} proyectados > ${lifetime_cap:.6f}."
            )
        else:
            st.info(
                f"Entrada estimada: {estimated_input:,} · salida máxima: {int(max_output):,} · "
                f"coste preventivo máximo: ${projected:.6f} USD · "
                f"{model} · thinking {'ON' if thinking else 'OFF'}"
            )
            try:
                client = OpenAI(
                    api_key=api_key, base_url=BASE_URL,
                    max_retries=0, timeout=int(timeout),
                )
                with st.spinner("Consultando DeepSeek..."):
                    response = call_deepseek(
                        client, model, messages, int(max_output), float(temperature),
                        bool(thinking), reasoning_effort, int(timeout),
                    )
                answer = response.choices[0].message.content or ""
                reasoning = safe_get(response.choices[0].message, "reasoning_content", default="") or ""
                usage = extract_usage(response)
                actual_cost = cost_usd(
                    usage["prompt_tokens"], usage["completion_tokens"], usage["cached_tokens"],
                    price_input, price_cached, price_output,
                )
                entry = {
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                    "model": model, "thinking": bool(thinking),
                    **usage, "estimated_cost_usd": actual_cost,
                    "file": st.session_state.file_name,
                    "file_sha256": file_hash,
                    "selected_ranges": selected_ranges,
                    "price_profile": price_profile,
                }
                db_log_usage(entry)
                st.session_state.messages.extend([
                    {"role": "user", "content": effective_question},
                    {"role": "assistant", "content": answer},
                ])
                st.session_state.last_response = answer
                st.session_state.selected_ranges = selected_ranges

                if audit_mode and include_context and progress is not None and selected_ranges:
                    span = selected_ranges[0]
                    progress["reviewed_ranges"].append(list(span))
                    progress["next_chunk"] = span[1]
                    note = summarize_finding_compact(answer, span)
                    prev_sum = progress.get("findings_summary", "")
                    combined = (prev_sum + "\n" + note).strip()
                    # Limita el resumen acumulado a ~1500 caracteres recientes
                    progress["findings_summary"] = combined[-1500:]
                    save_audit_progress(progress)

                st.markdown("### Respuesta")
                st.markdown(answer)
                if reasoning:
                    with st.expander("Razonamiento reportado por el endpoint"):
                        st.text(reasoning[:12000])
                st.success(
                    f"Tokens API: {usage['prompt_tokens']:,} entrada · "
                    f"{usage['completion_tokens']:,} salida · "
                    f"{usage['cached_tokens']:,} entrada en caché · "
                    f"{usage['reasoning_tokens']:,} razonamiento reportado"
                )
                st.metric("Coste estimado de esta llamada", f"${actual_cost:.6f} USD")
                if selected_ranges:
                    st.caption("Rangos enviados: " + ", ".join(f"{a}-{b}" for a,b in selected_ranges))
                if audit_mode and include_context:
                    st.warning(
                        "Este envío cubre solo el bloque indicado. Pulsa Enviar de nuevo "
                        "para continuar; la cobertura y el resumen compacto se registran por hash."
                    )
            except AuthenticationError:
                st.error("La API key no es válida o no tiene permisos.")
            except RateLimitError as exc:
                st.error(f"Límite de la API alcanzado: {exc}")
            except APIError as exc:
                st.error(f"Error de API: {exc}")
            except Exception as exc:
                st.error(f"Error inesperado: {exc}")

# ---------------------------------------------------------------------------
# Historial, costes persistentes y exportación
# ---------------------------------------------------------------------------

if st.session_state.messages:
    with st.expander("Historial de esta conversación", expanded=False):
        for item in st.session_state.messages[-12:]:
            st.markdown("**Tú:**" if item["role"] == "user" else "**Asistente:**")
            st.markdown(item["content"])

st.divider()
st.subheader("Control persistente de consumo")
totals = db_usage_totals()
all_stats, day_stats = totals["all"], totals["today"]
m1, m2, m3, m4 = st.columns(4)
m1.metric("Coste acumulado", f"${all_stats['cost']:.6f} USD")
m2.metric("Coste hoy (UTC)", f"${day_stats['cost']:.6f} USD")
m3.metric("Tokens entrada", f"{all_stats['pin']:,}")
m4.metric("Tokens salida", f"{all_stats['pout']:,}")
st.caption(
    f"Llamadas registradas: {all_stats['n']} · Base de datos local: {DB_PATH.name}. "
    "Limpiar conversación no borra el registro de costes."
)

file_filter = st.text_input("Filtrar historial por nombre de archivo", value="")
usage_rows = db_usage_rows(file_filter=file_filter)
if usage_rows:
    display_rows = usage_rows[:200]
    st.dataframe(display_rows, use_container_width=True)
    out = io.StringIO()
    fields = [
        "id", "timestamp_utc", "model", "thinking", "prompt_tokens",
        "completion_tokens", "cached_tokens", "reasoning_tokens",
        "estimated_cost_usd", "file_name", "file_sha256", "selected_ranges", "price_profile",
    ]
    writer = csv.DictWriter(out, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for row in usage_rows:
        writer.writerow(row)
    st.download_button(
        "Descargar historial filtrado de costes (CSV)",
        out.getvalue().encode("utf-8"),
        "chat36_usage.csv",
        "text/csv",
    )
else:
    st.caption("No hay llamadas registradas que coincidan con el filtro.")

st.caption(
    "El análisis AST, la selección de fragmentos y la extracción local no consumen API. "
    "Los costes son estimaciones calculadas con tarifas configuradas y uso reportado por "
    "DeepSeek; no son una factura oficial. La estimación de tokens es aproximada."
)
