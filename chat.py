"""
chat37.py — Revisor económico de código/manuscritos con DeepSeek + Streamlit

Versión simplificada para uso sencillo y bajo consumo de tokens:
- Pocos botones y opciones ocultas bajo un desplegable de configuración.
- Selección local de fragmentos relevantes (y AST local en Python) sin gastar API.
- Historial acotado y resumen compacto en auditoría por bloques.
- Registro persistente de consumo en SQLite (chat37_usage.db).

Ejecución:
    streamlit run chat37.py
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
from openai import APIError, AuthenticationError, OpenAI, RateLimitError

# ---------------------------------------------------------------------------
# Configuración base
# ---------------------------------------------------------------------------

st.set_page_config(page_title="Code Reviewer Económico", page_icon="🔎", layout="wide")

BASE_URL = "https://api.deepseek.com"
DB_PATH = Path(__file__).with_name("chat37_usage.db")
DEFAULT_INPUT_BUDGET = 9000
DEFAULT_OUTPUT = 1024
DEFAULT_TEMPERATURE = 0.2
DEFAULT_MAX_FILE_CHARS = 400_000
CHUNK_LINES = 180
PROMPT_MARGIN = 1.08
MESSAGE_OVERHEAD = 10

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

SYSTEM_PROMPT = (
    "Revisor técnico conciso y riguroso. Usa solo el contexto proporcionado y el historial. "
    "Separa errores demostrables, riesgos y mejoras. Cita funciones/líneas cuando existan, "
    "explica causa, impacto y corrección mínima. No inventes ejecuciones ni datos omitidos. "
    "Evita relleno y responde en español."
)

# ---------------------------------------------------------------------------
# Base de datos local (consumo y progreso de auditoría)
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
                    next_chunk INTEGER NOT NULL DEFAULT 0,
                    findings_summary TEXT NOT NULL DEFAULT '',
                    updated_utc TEXT NOT NULL
                )
            """)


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
                entry.get("price_profile", "Valle / normal"),
            ))


def db_usage_rows(limit: int = 2000, file_filter: str = "") -> list[dict]:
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
            SELECT COUNT(*) n, COALESCE(SUM(estimated_cost_usd), 0) cost,
                   COALESCE(SUM(prompt_tokens), 0) pin,
                   COALESCE(SUM(completion_tokens), 0) pout
            FROM usage
        """).fetchone()
        day_row = con.execute("""
            SELECT COUNT(*) n, COALESCE(SUM(estimated_cost_usd), 0) cost
            FROM usage WHERE substr(timestamp_utc, 1, 10) = ?
        """, (today,)).fetchone()
    return {"all": dict(all_row), "today": dict(day_row)}


def get_audit_progress(file_hash: str, file_name: str, total_lines: int) -> dict:
    with db_connect() as con:
        row = con.execute(
            "SELECT * FROM audit_progress WHERE file_sha256 = ?", (file_hash,)
        ).fetchone()
        if row is None:
            progress = {
                "file_sha256": file_hash,
                "file_name": file_name,
                "total_lines": total_lines,
                "next_chunk": 0,
                "findings_summary": "",
            }
            with con:
                con.execute("""
                    INSERT INTO audit_progress
                    (file_sha256, file_name, total_lines, next_chunk, findings_summary, updated_utc)
                    VALUES (?, ?, ?, 0, '', ?)
                """, (file_hash, file_name, total_lines, datetime.now(timezone.utc).isoformat()))
            return progress
        return {
            "file_sha256": row["file_sha256"],
            "file_name": row["file_name"],
            "total_lines": row["total_lines"],
            "next_chunk": row["next_chunk"],
            "findings_summary": row["findings_summary"] or "",
        }


def save_audit_progress(progress: dict):
    with db_connect() as con:
        with con:
            con.execute("""
                UPDATE audit_progress
                SET next_chunk = ?, findings_summary = ?, updated_utc = ?
                WHERE file_sha256 = ?
            """, (
                progress["next_chunk"],
                progress.get("findings_summary", ""),
                datetime.now(timezone.utc).isoformat(),
                progress["file_sha256"],
            ))


def reset_audit_progress(file_hash: str):
    if not file_hash:
        return
    with db_connect() as con:
        with con:
            con.execute("DELETE FROM audit_progress WHERE file_sha256 = ?", (file_hash,))


# ---------------------------------------------------------------------------
# Conteo de tokens, costes y extracción de archivos
# ---------------------------------------------------------------------------


@st.cache_resource
def get_token_encoder():
    try:
        import tiktoken
        return tiktoken.get_encoding("cl100k_base")
    except Exception:
        return None


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    enc = get_token_encoder()
    if enc is not None:
        try:
            raw_len = len(enc.encode(text))
            return int(raw_len * PROMPT_MARGIN) + 1
        except Exception:
            pass
    return max(1, int(len(text) / 2.5 * PROMPT_MARGIN)) + 1


@st.cache_data(show_spinner=False, max_entries=8)
def precompute_line_tokens(file_hash: str, lines: tuple[str, ...]) -> list[int]:
    return [estimate_tokens(f"{i + 1}: {line}\n") for i, line in enumerate(lines)]


def trim_to_budget(text: str, budget: int) -> str:
    if budget <= 0 or not text:
        return ""
    if estimate_tokens(text) <= budget:
        return text
    enc = get_token_encoder()
    if enc is not None:
        try:
            ids = enc.encode(text)
            max_ids = max(0, int((budget - 1) / PROMPT_MARGIN))
            return enc.decode(ids[:max_ids]) if max_ids > 0 else ""
        except Exception:
            pass
    approx_chars = max(0, int(((budget - 1) / PROMPT_MARGIN) * 2.5))
    return text[:approx_chars]


def estimate_messages_tokens(messages: list[dict]) -> int:
    total = sum(estimate_tokens(str(m.get("content", ""))) + MESSAGE_OVERHEAD for m in messages)
    return total + 6


def cost_usd(prompt: int, completion: int, cached: int,
             price_input: float, price_cached: float, price_output: float) -> float:
    cached = min(max(int(cached), 0), max(int(prompt), 0))
    uncached = max(int(prompt) - cached, 0)
    return (
        uncached * price_input + cached * price_cached + max(int(completion), 0) * price_output
    ) / 1_000_000


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def normalize_whitespace(text: str) -> str:
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text)


def extract_content(raw: bytes, filename: str) -> tuple[str, dict]:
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
        "bytes": len(raw),
        "characters": len(content),
        "estimated_tokens": estimate_tokens(content),
        "extension": suffix,
    }
    return content, meta


# ---------------------------------------------------------------------------
# Análisis AST local (0 tokens) y selección económica de contexto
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
    def __init__(self):
        self.symbols: list[Symbol] = []
        self.imports: set[str] = set()
        self._call_stack: list[set[str]] = []

    def _visit_scoped(self, node: ast.AST, kind: str, name: str, sig: str):
        self._call_stack.append(set())
        self.generic_visit(node)
        calls = self._call_stack.pop()
        if self._call_stack:
            self._call_stack[-1].update(calls)
        self.symbols.append(
            Symbol(kind, name, node.lineno, getattr(node, "end_lineno", node.lineno), sig, calls)
        )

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


@st.cache_data(show_spinner=False, max_entries=12)
def python_analysis(file_hash: str, source: str) -> tuple[str, list[dict], bool]:
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return (
            f"AST: error de sintaxis en L{exc.lineno}: {exc.msg}",
            [],
            False,
        )

    visitor = _ASTSinglePassVisitor()
    visitor.visit(tree)
    symbols = sorted(visitor.symbols, key=lambda s: (s.start, s.name))
    lines = source.splitlines()
    report = [
        f"AST Python: {len(lines)} líneas | {sum(s.kind != 'class' for s in symbols)} funcs | "
        f"{sum(s.kind == 'class' for s in symbols)} clases",
        "Imports: " + (", ".join(sorted(visitor.imports)[:20]) or "ninguno"),
    ]
    report.extend(f"- {s.kind} `{s.signature}` L{s.start}-{s.end}" for s in symbols[:45])
    if len(symbols) > 45:
        report.append(f"- ... {len(symbols) - 45} símbolos más")
    symbol_dicts = [
        {
            "kind": s.kind, "name": s.name, "start": s.start, "end": s.end,
            "signature": s.signature, "calls": sorted(s.calls),
        }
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


def render_ranges(
    file_hash: str, lines: list[str], ranges: list[tuple[int, int]], budget: int
) -> tuple[str, list[tuple[int, int]]]:
    line_toks = precompute_line_tokens(file_hash, tuple(lines))
    parts, kept, used = [], [], 0
    for a, b in ranges:
        header = f"--- L{a}-{b} ---"
        block_toks = estimate_tokens(header) + sum(line_toks[a - 1:b])
        if used + block_toks <= budget:
            body = "\n".join(f"{i}: {lines[i - 1]}" for i in range(a, b + 1))
            parts.append(f"{header}\n{body}")
            kept.append((a, b))
            used += block_toks
    if parts:
        return "\n\n".join(parts), kept

    acc, best = 0, 0
    for i, tok in enumerate(line_toks, 1):
        if acc + tok <= budget:
            acc += tok
            best = i
        else:
            break
    if best == 0 and lines:
        snippet = trim_to_budget(f"1: {lines[0]}", budget)
        return (snippet + " [...]" if snippet else ""), ([(1, 1)] if snippet else [])
    if best == 0:
        return "", []
    return "\n".join(f"{i}: {lines[i - 1]}" for i in range(1, best + 1)), [(1, best)]


def choose_python_context(
    file_hash: str, source: str, question: str, budget: int
) -> tuple[str, list[tuple[int, int]]]:
    _, symbols, parsed = python_analysis(file_hash, source)
    lines = source.splitlines()
    if not lines:
        return "(archivo vacío)", []
    stop = {
        "porque", "como", "donde", "cuando", "error", "revisa", "analiza",
        "codigo", "archivo", "funcion", "lineas", "programa", "completo",
    }
    words = {w.lower() for w in re.findall(r"[A-Za-z_][A-Za-z_0-9]{2,}", question)} - stop
    if not parsed or not symbols or not words:
        return choose_text_context(file_hash, source, question, budget)

    scored = []
    for sym in symbols:
        hay = f"{sym['name']} {sym['signature']}".lower()
        score = sum(2 for w in words if w in hay)
        body = "\n".join(lines[sym["start"] - 1:sym["end"]]).lower()
        score += sum(1 for w in words if w in body)
        if score:
            scored.append((score, sym))
    if not scored:
        return choose_text_context(file_hash, source, question, budget)

    scored.sort(key=lambda x: x[0], reverse=True)
    chosen = [sym for _, sym in scored[:4]]
    called = set().union(*(set(s["calls"]) for s in chosen))
    by_name: dict[str, list[dict]] = {}
    for sym in symbols:
        by_name.setdefault(sym["name"], []).append(sym)
    for name in list(called)[:8]:
        for dep in by_name.get(name, [])[:1]:
            if dep not in chosen:
                chosen.append(dep)

    ranges = merge_ranges([
        (max(1, s["start"] - 1), min(len(lines), s["end"] + 1)) for s in chosen
    ])
    return render_ranges(file_hash, lines, ranges, budget)


def choose_text_context(
    file_hash: str, source: str, question: str, budget: int
) -> tuple[str, list[tuple[int, int]]]:
    lines = source.splitlines()
    if not lines:
        return "(archivo vacío)", []
    stop = {"porque", "como", "donde", "cuando", "error", "revisa", "analiza", "archivo"}
    words = {w.lower() for w in re.findall(r"[A-Za-z_][A-Za-z_0-9]{2,}", question)} - stop
    scored = []
    for i, line in enumerate(lines, 1):
        low = line.lower()
        score = sum(1 for w in words if w in low)
        if score:
            scored.append((score, i))
    if not scored:
        ranges = [(1, min(50, len(lines)))]
    else:
        ranges = merge_ranges([
            (max(1, line - 8), min(len(lines), line + 10))
            for _, line in sorted(scored, reverse=True)[:5]
        ])
    return render_ranges(file_hash, lines, ranges, budget)


def audit_chunk(
    file_hash: str, source: str, start_idx: int, chunk_lines: int = CHUNK_LINES, max_tokens: int = 5000
) -> tuple[str, tuple[int, int] | None]:
    lines = source.splitlines()
    if start_idx >= len(lines):
        return "", None
    line_toks = precompute_line_tokens(file_hash, tuple(lines))
    upper = min(start_idx + chunk_lines, len(lines))
    header_overhead = 18

    if header_overhead + line_toks[start_idx] > max_tokens:
        avail = max(80, max_tokens - header_overhead - 12)
        snippet = trim_to_budget(f"{start_idx + 1}: {lines[start_idx]}", avail)
        if not snippet:
            return "", None
        return f"--- L{start_idx + 1} (parcial) ---\n{snippet} [...]", (start_idx + 1, start_idx + 1)

    acc, best_end = header_overhead, start_idx
    for i in range(start_idx, upper):
        if acc + line_toks[i] <= max_tokens:
            acc += line_toks[i]
            best_end = i + 1
        else:
            break
    if best_end <= start_idx:
        return "", None
    body = "\n".join(f"{i + 1}: {lines[i]}" for i in range(start_idx, best_end))
    return f"--- L{start_idx + 1}-{best_end} ---\n{body}", (start_idx + 1, best_end)


# ---------------------------------------------------------------------------
# Mensajes compactos y llamada a DeepSeek
# ---------------------------------------------------------------------------


def summarize_finding(answer: str, span: tuple[int, int], max_chars: int = 180) -> str:
    clean = [
        ln.strip() for ln in answer.splitlines()
        if ln.strip() and not ln.strip().startswith("```")
    ]
    return f"[L{span[0]}-{span[1]}] " + " | ".join(clean)[:max_chars]


def compact_history(history: list[dict], max_messages: int = 2, max_chars: int = 550) -> list[dict]:
    out = []
    for m in history[-max_messages:]:
        role = m.get("role")
        if role not in {"user", "assistant"}:
            continue
        content = str(m.get("content", ""))
        if role == "assistant" and len(content) > max_chars:
            content = content[:max_chars] + " [...]"
        out.append({"role": role, "content": content})
    return out


def build_messages(
    question: str,
    file_context: str,
    inventory: str,
    history: list[dict],
    budget: int,
    include_file: bool,
    audit_summary: str = "",
) -> list[dict]:
    clean_q = normalize_whitespace(question.strip())
    fixed = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": clean_q}]
    remaining = max(0, budget - estimate_messages_tokens(fixed))

    selected_history: list[dict] = []
    hist_budget = min(500, int(remaining * 0.12))
    used = 0
    for msg in reversed(compact_history(history)):
        n = estimate_tokens(msg["content"]) + MESSAGE_OVERHEAD
        if used + n <= hist_budget:
            selected_history.insert(0, msg)
            used += n
    remaining -= used

    context_msg = None
    if include_file and (file_context or inventory or audit_summary):
        parts = [p for p in (file_context, inventory) if p]
        if audit_summary:
            parts.append("Resumen previo:\n" + audit_summary)
        ctx_budget = max(0, remaining - MESSAGE_OVERHEAD)
        ctx = trim_to_budget("\n\n".join(parts), ctx_budget)
        if ctx:
            context_msg = {"role": "user", "content": ctx}

    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    if context_msg:
        messages.append(context_msg)
    messages.extend(selected_history)
    messages.append({"role": "user", "content": clean_q})

    while estimate_messages_tokens(messages) > budget and context_msg:
        excess = estimate_messages_tokens(messages) - budget
        target = max(0, estimate_tokens(context_msg["content"]) - excess - 8)
        trimmed = trim_to_budget(context_msg["content"], target)
        if trimmed == context_msg["content"] or not trimmed:
            messages.remove(context_msg)
            context_msg = None
        else:
            context_msg["content"] = trimmed

    while estimate_messages_tokens(messages) > budget and selected_history:
        messages.remove(selected_history.pop(0))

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
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "cached_tokens": int(cached or 0),
        "reasoning_tokens": int(reasoning or 0),
    }


def call_deepseek(
    client: OpenAI,
    model: str,
    messages: list[dict],
    max_output: int,
    temperature: float,
    thinking: bool,
    reasoning_effort: str,
    timeout: int,
):
    args: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": False,
        "max_tokens": max_output,
        "timeout": timeout,
        "extra_body": {"thinking": {"type": "enabled" if thinking else "disabled"}},
    }
    if thinking:
        args["reasoning_effort"] = reasoning_effort
    else:
        args["temperature"] = temperature
    return client.chat.completions.create(**args)


# ---------------------------------------------------------------------------
# Estado inicial
# ---------------------------------------------------------------------------


def init_state():
    defaults = {
        "messages": [],
        "file_text": "",
        "file_name": "",
        "file_hash": "",
        "file_meta": {},
        "last_answer": "",
        "last_usage_msg": "",
    }
    for k, v in defaults.items():
        if k not in st.session_state:
            st.session_state[k] = v


init_state()

# ---------------------------------------------------------------------------
# Interfaz principal (mínima y directa)
# ---------------------------------------------------------------------------

st.title("🔎 Code Reviewer Económico")
st.caption("Consulta bajo demanda, selección local sin coste y control de consumo.")

secret_key = ""
try:
    secret_key = st.secrets.get("DEEPSEEK_API_KEY", "")
except Exception:
    pass

with st.expander("Configuración y límites", expanded=not bool(secret_key)):
    api_key = secret_key or st.text_input("DeepSeek API Key", type="password")
    c1, c2, c3 = st.columns(3)
    with c1:
        model = st.selectbox("Modelo", list(PRICES), index=0)
        thinking = st.toggle("Razonamiento (más coste)", value=False)
        reasoning_effort = st.selectbox("Esfuerzo", ["low", "high", "max"], disabled=not thinking)
    with c2:
        input_budget = st.number_input("Máx. tokens entrada", 1000, 100000, DEFAULT_INPUT_BUDGET, 1000)
        max_output = st.number_input("Máx. tokens salida", 256, 8192, DEFAULT_OUTPUT, 256)
        temperature = st.slider("Temperatura", 0.0, 1.0, DEFAULT_TEMPERATURE, 0.1, disabled=thinking)
    with c3:
        price_profile = st.selectbox("Tarifa", ["Valle / normal", "Punta (x2)"])
        mult = 2.0 if price_profile == "Punta (x2)" else 1.0
        per_call_cap = st.number_input("Tope llamada (USD)", 0.0, 100.0, 0.05, 0.01, format="%.4f")
        daily_cap = st.number_input("Tope diario (USD)", 0.0, 1000.0, 1.00, 0.05, format="%.4f")

    max_file_chars = DEFAULT_MAX_FILE_CHARS
    timeout = 120

p_info = PRICES[model]
price_input = p_info["input_uncached"] * mult
price_cached = p_info["input_cached"] * mult
price_output = p_info["output"] * mult

uploaded = st.file_uploader(
    "Archivo (opcional)",
    type=sorted(x.lstrip(".") for x in SUPPORTED_EXTENSIONS),
)
if uploaded is not None:
    try:
        raw = uploaded.getvalue()
        digest = sha256_bytes(raw)
        if digest != st.session_state.file_hash or uploaded.name != st.session_state.file_name:
            content, meta = extract_content(raw, uploaded.name)
            if len(content) > max_file_chars:
                content = content[:max_file_chars]
                meta["truncated"] = True
            else:
                meta["truncated"] = False
            st.session_state.file_text = content
            st.session_state.file_name = uploaded.name
            st.session_state.file_hash = digest
            st.session_state.file_meta = meta
            st.session_state.messages = []
        lines_n = len(st.session_state.file_text.splitlines())
        st.caption(
            f"Archivo: **{st.session_state.file_name}** · {lines_n} líneas · "
            f"~{estimate_tokens(st.session_state.file_text):,} tokens"
            + (" *(truncado)*" if st.session_state.file_meta.get("truncated") else "")
        )
    except Exception as exc:
        st.error(f"Error al leer archivo: {exc}")

file_text = st.session_state.file_text
file_hash = st.session_state.file_hash
is_python = st.session_state.file_name.lower().endswith(".py")

question = st.text_area(
    "Pregunta o instrucción",
    height=95,
    placeholder="Ej.: Revisa errores, seguridad o rendimiento en este código...",
)

o1, o2, o3 = st.columns(3)
with o1:
    include_file = st.checkbox("Incluir archivo", value=bool(file_text), disabled=not bool(file_text))
with o2:
    mode = st.selectbox(
        "Modo de lectura",
        ["Relevante (ahorra tokens)", "Por bloques", "Rango exacto"],
        disabled=not (include_file and bool(file_text)),
    )
with o3:
    if mode == "Rango exacto" and file_text:
        total_l = max(1, len(file_text.splitlines()))
        r_start = st.number_input("Desde línea", 1, total_l, 1, 1)
        r_end = st.number_input("Hasta línea", 1, total_l, min(total_l, CHUNK_LINES), 1)
    else:
        r_start, r_end = 1, 1

progress = None
if include_file and file_text and mode == "Por bloques":
    total_l = len(file_text.splitlines())
    progress = get_audit_progress(file_hash, st.session_state.file_name, total_l)
    pct = min(1.0, progress["next_chunk"] / max(total_l, 1))
    st.progress(pct, text=f"Progreso por bloques: {progress['next_chunk']}/{total_l} líneas")
    if st.button("Reiniciar progreso de bloques"):
        reset_audit_progress(file_hash)
        st.rerun()

b1, b2 = st.columns([2, 1])
with b1:
    send_clicked = st.button("Enviar", type="primary", use_container_width=True)
with b2:
    clear_clicked = st.button("Limpiar chat", use_container_width=True)

if clear_clicked:
    st.session_state.messages = []
    st.session_state.last_answer = ""
    st.session_state.last_usage_msg = ""
    st.rerun()

if send_clicked:
    if not api_key:
        st.error("Falta la clave de DeepSeek en Configuración y límites o en secrets.toml.")
    elif not question.strip() and not (include_file and file_text and mode == "Por bloques"):
        st.warning("Escribe una pregunta.")
    elif mode == "Rango exacto" and r_end < r_start:
        st.error("La línea final debe ser mayor o igual que la inicial.")
    else:
        selected_ranges: list[tuple[int, int]] = []
        file_context = ""
        inventory = ""
        audit_summary = ""
        effective_q = question.strip()

        if include_file and file_text:
            if mode == "Por bloques":
                total_l = len(file_text.splitlines())
                progress = get_audit_progress(file_hash, st.session_state.file_name, total_l)
                chunk, span = audit_chunk(
                    file_hash, file_text, progress["next_chunk"],
                    CHUNK_LINES, max_tokens=max(300, int(input_budget * 0.55)),
                )
                if span is not None:
                    file_context = chunk
                    selected_ranges = [span]
                if is_python and progress["next_chunk"] == 0:
                    inv, _, _ = python_analysis(file_hash, file_text)
                    inventory = "\n".join(inv.splitlines()[:12])
                audit_summary = progress.get("findings_summary", "")
                if not effective_q:
                    effective_q = "Audita este bloque: errores demostrables, riesgos y mejoras."
            elif mode == "Rango exacto":
                lines = file_text.splitlines()
                a, b = int(r_start), int(r_end)
                body = "\n".join(f"{i}: {lines[i - 1]}" for i in range(a, b + 1))
                file_context = f"--- L{a}-{b} ---\n{body}"
                selected_ranges = [(a, b)]
            elif is_python:
                inv, _, _ = python_analysis(file_hash, file_text)
                inventory = "\n".join(inv.splitlines()[:14])
                file_context, selected_ranges = choose_python_context(
                    file_hash, file_text, effective_q, max(300, int(input_budget * 0.60))
                )
            else:
                file_context, selected_ranges = choose_text_context(
                    file_hash, file_text, effective_q, max(300, int(input_budget * 0.60))
                )

        if not effective_q:
            effective_q = "Revisa el contexto enviado y da hallazgos concretos."

        hist_slice = st.session_state.messages[-2:] if mode == "Por bloques" else st.session_state.messages[-4:]
        messages = build_messages(
            effective_q, file_context, inventory, hist_slice,
            int(input_budget), bool(include_file and file_text), audit_summary=audit_summary,
        )

        est_in = estimate_messages_tokens(messages)
        projected = cost_usd(est_in, int(max_output), 0, price_input, price_cached, price_output)
        totals = db_usage_totals()

        if est_in > int(input_budget):
            st.error(f"Supera el límite de entrada estimado ({est_in:,} > {int(input_budget):,}).")
        elif per_call_cap > 0 and projected > per_call_cap:
            st.error(f"Supera el tope por llamada (${projected:.6f} > ${per_call_cap:.6f}).")
        elif daily_cap > 0 and float(totals["today"]["cost"]) + projected > daily_cap:
            st.error(f"Supera el tope diario (${float(totals['today']['cost']) + projected:.6f} > ${daily_cap:.6f}).")
        else:
            try:
                client = OpenAI(api_key=api_key, base_url=BASE_URL, max_retries=0, timeout=timeout)
                with st.spinner("Consultando..."):
                    resp = call_deepseek(
                        client, model, messages, int(max_output), float(temperature),
                        bool(thinking), reasoning_effort, timeout,
                    )
                answer = resp.choices[0].message.content or ""
                usage = extract_usage(resp)
                actual_cost = cost_usd(
                    usage["prompt_tokens"], usage["completion_tokens"], usage["cached_tokens"],
                    price_input, price_cached, price_output,
                )
                db_log_usage({
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                    "model": model,
                    "thinking": bool(thinking),
                    **usage,
                    "estimated_cost_usd": actual_cost,
                    "file": st.session_state.file_name,
                    "file_sha256": file_hash,
                    "selected_ranges": selected_ranges,
                    "price_profile": price_profile,
                })
                st.session_state.messages.extend([
                    {"role": "user", "content": effective_q},
                    {"role": "assistant", "content": answer},
                ])
                st.session_state.last_answer = answer
                st.session_state.last_usage_msg = (
                    f"Esta llamada: **${actual_cost:.6f} USD** · "
                    f"Entrada: {usage['prompt_tokens']:,} (caché: {usage['cached_tokens']:,}) · "
                    f"Salida: {usage['completion_tokens']:,}"
                )

                if include_file and file_text and mode == "Por bloques" and progress and selected_ranges:
                    span = selected_ranges[0]
                    progress["next_chunk"] = span[1]
                    note = summarize_finding(answer, span)
                    combined = (progress.get("findings_summary", "") + "\n" + note).strip()
                    progress["findings_summary"] = combined[-900:]
                    save_audit_progress(progress)

            except AuthenticationError:
                st.error("API key no válida.")
            except RateLimitError as exc:
                st.error(f"Límite de tasa alcanzado: {exc}")
            except APIError as exc:
                st.error(f"Error de API: {exc}")
            except Exception as exc:
                st.error(f"Error inesperado: {exc}")

if st.session_state.last_answer:
    st.markdown("### Respuesta")
    st.markdown(st.session_state.last_answer)
    if st.session_state.last_usage_msg:
        st.caption(st.session_state.last_usage_msg)

if len(st.session_state.messages) > 2:
    with st.expander("Conversación reciente", expanded=False):
        for m in st.session_state.messages[-6:]:
            st.markdown(f"**{'Tú' if m['role'] == 'user' else 'Asistente'}:** {m['content']}")

# ---------------------------------------------------------------------------
# Consumo persistente
# ---------------------------------------------------------------------------

st.divider()
st.subheader("Consumo")
totals = db_usage_totals()
m1, m2, m3, m4 = st.columns(4)
m1.metric("Acumulado (USD)", f"${totals['all']['cost']:.6f}")
m2.metric("Hoy UTC (USD)", f"${totals['today']['cost']:.6f}")
m3.metric("Tokens entrada", f"{totals['all']['pin']:,}")
m4.metric("Tokens salida", f"{totals['all']['pout']:,}")

file_filter = st.text_input("Filtrar por archivo", value="", placeholder="Nombre del archivo...")
rows = db_usage_rows(file_filter=file_filter)
if rows:
    st.dataframe(rows[:100], use_container_width=True)
    buf = io.StringIO()
    fields = [
        "id", "timestamp_utc", "model", "thinking", "prompt_tokens",
        "completion_tokens", "cached_tokens", "reasoning_tokens",
        "estimated_cost_usd", "file_name", "selected_ranges", "price_profile",
    ]
    writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    st.download_button("Exportar CSV", buf.getvalue().encode("utf-8"), "chat37_usage.csv", "text/csv")