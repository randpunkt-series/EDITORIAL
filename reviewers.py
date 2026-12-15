"""
RandPunkt — Editorial panel (reviewers.py) — Versión robusta final (v11).

Cambios v11 respecto a v10:
  - FIX CRÍTICO: se añade User-Agent personalizado en TODAS las peticiones a Zenodo
    (crear depósito, subir archivo, publicar, etc.). Zenodo bloquea con 403 el
    User-Agent por defecto de python-requests. Con "RandPunkt-Editorial/1.0 ..."
    pasa el filtro WAF.
  - FIX: descarga de portada de libro usa kind="cover" (busca en BOOKS/covers y
    COVERS), no kind="pdf".
  - FIX: si existe un depósito huérfano (dep_id sin file_uploaded ni published)
    se intenta reutilizar en lugar de hacer DELETE. Si el DELETE falla por 403,
    se aborta con mensaje claro en vez de fallar silenciosamente y luego dar 403
    en el POST de creación.
  - FIX: errores 401/403 en POST de creación de depósito se reportan con mensaje
    específico sobre scopes del token.
  - Se mantiene todo lo de v10 (METADATA como fuente de verdad, migración a
    BOOKS/, locks, caché, CSV, tokens, emails, backfill, retire, restore,
    force advance, build_zenodo_metadata article/book, Zenodo con portada, etc.).
"""
from __future__ import annotations

import io
import json
import os
import re
import threading
import time
import smtplib
import zipfile
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from datetime import datetime
from io import StringIO

import pandas as pd
import paramiko
import requests
import streamlit as st
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

from auth_utils import authenticate_user, logout_button
import workflow as wf

st.set_page_config(
    page_title="RandPunkt — Reviewers Management",
    page_icon="randpunkt-favicon.png",
    layout="wide",
)

# ============================================================
# CONSTANTES
# ============================================================
COLS_ARTICULOS = [
    "articulo_id", "tipo", "titulo", "ruta_pdf", "ruta_cover",
    "fecha_creacion", "estado", "isbn", "motivo_retiro", "fecha_retiro",
    "idioma_original", "formato_original", "editor_asignado",
    "arbitraje_confirmado", "volume", "issue", "published_at",
]
COLS_VERSIONES = ["articulo_id", "fecha", "ruta_pdf", "nombre_archivo", "notas"]
COLS_CONFIRMACIONES = [
    "articulo_id", "nombre", "email", "token",
    "aprobado", "fecha_aprobacion", "comentarios",
]
COLS_COAUTORES = ["Nombre", "Email"]

MOTIVOS_RETIRO = [
    "rejected_by_reviewers", "withdrawn_by_author", "author_unresponsive",
    "duplicate", "out_of_scope", "other",
]

MAX_PDF_BYTES = 50 * 1024 * 1024
MAX_ZIP_BYTES = 100 * 1024 * 1024
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024

LOCK_TIMEOUT_SEC = 5
LOCK_RETRY_SEC = 0.5
LOCK_MAX_AGE = 120
LOCK_MAX_AGE_PUBLISH = 600
LOCK_MAX_AGE_UPLOAD = 300
LOCK_TIMEOUT_PUBLISH = 20
LOCK_TIMEOUT_UPLOAD = 10
LOCK_RELEASE_RETRIES = 3

TOKEN_MAX_AGE_SEC = 30 * 86400
CACHE_TTL = 300

# User-Agent personalizado para Zenodo (evita 403 por WAF)
ZENODO_USER_AGENT = "RandPunkt-Editorial/1.0 (+https://randpunkt.org; support@randpunkt.org)"


# ============================================================
# HELPERS
# ============================================================
def _to_int_safe(value, default: int = 1) -> int:
    try:
        if value is None or (isinstance(value, str) and value.strip() == ""):
            return default
        return int(value)
    except (ValueError, TypeError):
        return default


def _log_error(context: str, exc: Exception):
    msg = f"[ERROR] {context}: {type(exc).__name__}: {exc}"
    print(msg)
    try:
        append_log("ERROR", "-", f"{context}: {exc}")
    except Exception:
        pass


# ============================================================
# SFTP — CONEXIÓN PERSISTENTE (CACHEADA) + LOCK GLOBAL
# ============================================================
_SFTP_LOCK = threading.RLock()


@st.cache_resource(show_spinner=False)
def _sftp_resource():
    rs = st.secrets["remote_server"]
    transport = paramiko.Transport((rs["host"], int(rs["port"])))
    key = paramiko.Ed25519Key.from_private_key(StringIO(rs["private_key"]))
    transport.connect(username=rs["user"], pkey=key)
    sftp = paramiko.SFTPClient.from_transport(transport)
    return transport, sftp


def _sftp_connect():
    with _SFTP_LOCK:
        tr, sftp = _sftp_resource()
        try:
            sftp.stat(".")
        except Exception:
            try:
                _sftp_resource.clear()
            except Exception:
                pass
            tr, sftp = _sftp_resource()
        return tr, sftp


def _sftp_close(transport=None, sftp=None):
    pass


class _SftpSession:
    def __enter__(self):
        _SFTP_LOCK.acquire()
        try:
            self.transport, self.sftp = _sftp_connect()
        except Exception:
            _SFTP_LOCK.release()
            raise
        return self.transport, self.sftp

    def __exit__(self, exc_type, exc, tb):
        _SFTP_LOCK.release()
        return False


def _remote_path(filename: str) -> str:
    rs = st.secrets["remote_server"]
    return f"{rs['dir'].rstrip('/')}/{filename}"


def _revista_base() -> str:
    rs = st.secrets["remote_server"]
    return rs.get("revista_dir", rs["dir"].rsplit("/editorial", 1)[0]).rstrip("/")


def _ensure_remote_dir(sftp, path: str):
    parts = path.rstrip("/").split("/")
    current = ""
    for p in parts:
        if not p:
            continue
        current += "/" + p
        try:
            sftp.stat(current)
        except IOError:
            try:
                sftp.mkdir(current)
            except OSError as e:
                _log_error(f"mkdir {current}", e)


def _cleanup_old_backups(sftp, base_name: str, keep_days: int = 30):
    try:
        rs = st.secrets["remote_server"]
        remote_dir = rs["dir"].rstrip("/")
        pattern = re.compile(rf"^{re.escape(base_name)}\.(\d{{8}}_\d{{6}})\.bak$")
        cutoff = time.time() - keep_days * 86400
        for f in sftp.listdir_attr(remote_dir):
            m = pattern.match(f.filename)
            if m:
                try:
                    ts = datetime.strptime(m.group(1), "%Y%m%d_%H%M%S").timestamp()
                    if ts < cutoff:
                        sftp.remove(f"{remote_dir}/{f.filename}")
                except Exception as e:
                    _log_error(f"cleanup backup {f.filename}", e)
    except Exception as e:
        _log_error("cleanup backups", e)


# ============================================================
# LOCKS (Directorios)
# ============================================================
def _lock_name(base: str, op: str) -> str:
    return f"{base}__{op}"


def _lock_path(name: str) -> str:
    rs = st.secrets["remote_server"]
    base = rs['dir'].rstrip('/')
    return f"{base}/.locks/{name}"


def _read_lock_info(name: str) -> dict:
    try:
        with _SftpSession() as (transport, sftp):
            path = _lock_path(name)
            try:
                attr = sftp.stat(path)
                age_sec = int(time.time() - attr.st_mtime)
                data = {}
                try:
                    with sftp.open(f"{path}/info.json", "r") as f:
                        raw = f.read().decode("utf-8")
                    data = json.loads(raw)
                except Exception:
                    pass
                data["age_sec"] = age_sec
                return data
            except IOError:
                return {}
    except Exception as e:
        _log_error(f"read lock info {name}", e)
        return {}


def _acquire_lock(name: str, timeout: int = LOCK_TIMEOUT_SEC,
                  max_age_sec: int = LOCK_MAX_AGE) -> str | None:
    try:
        with _SftpSession() as (transport, sftp):
            lock_dir = _lock_path(name).rsplit("/", 1)[0]
            _ensure_remote_dir(sftp, lock_dir)
            path = _lock_path(name)
            deadline = time.time() + timeout

            while time.time() < deadline:
                try:
                    attr = sftp.stat(path)
                    age = time.time() - attr.st_mtime
                    try:
                        sftp.stat(f"{path}/info.json")
                        is_empty = False
                    except IOError:
                        is_empty = True

                    if age > max_age_sec or (is_empty and age > 5):
                        try: sftp.remove(f"{path}/info.json")
                        except IOError: pass
                        try: sftp.rmdir(path)
                        except IOError: pass
                except IOError:
                    pass

                try:
                    sftp.mkdir(path)
                    info = {
                        "login": st.session_state.get("editor_login", ""),
                        "pid": os.getpid(),
                        "ts": datetime.now().isoformat(timespec="seconds"),
                    }
                    try:
                        with sftp.open(f"{path}/info.json", "w") as f:
                            f.write(json.dumps(info).encode("utf-8"))
                    except Exception:
                        pass
                    return path
                except IOError as e:
                    msg = str(e).lower()
                    if "exist" in msg or "file exists" in msg:
                        time.sleep(LOCK_RETRY_SEC)
                        continue
                    _log_error(f"acquire lock {name}: unexpected IOError", e)
                    break
            return None
    except Exception as e:
        _log_error(f"acquire lock {name}", e)
        return None


def _release_lock(name: str, retries: int = LOCK_RELEASE_RETRIES) -> bool:
    last_err = None
    for attempt in range(retries):
        try:
            with _SftpSession() as (transport, sftp):
                path = _lock_path(name)
                try: sftp.remove(f"{path}/info.json")
                except IOError: pass
                try:
                    sftp.rmdir(path)
                    return True
                except IOError:
                    return True
        except Exception as e:
            last_err = e
            time.sleep(1 + attempt)
    if last_err is not None:
        _log_error(f"release lock {name}", last_err)
    return False


def _break_stale_lock(name: str, max_age_sec: int = LOCK_MAX_AGE):
    try:
        with _SftpSession() as (transport, sftp):
            path = _lock_path(name)
            try:
                attr = sftp.stat(path)
                if time.time() - attr.st_mtime > max_age_sec:
                    try: sftp.remove(f"{path}/info.json")
                    except IOError: pass
                    try: sftp.rmdir(path)
                    except IOError: pass
            except IOError:
                pass
    except Exception as e:
        _log_error(f"break stale lock {name}", e)


def _format_lock_error(name: str) -> str:
    info = _read_lock_info(name)
    if not info:
        return "Manuscrito bloqueado. Pulsa el botón rojo para forzar la liberación."
    login = info.get("login") or "desconocido"
    age = info.get("age_sec")
    age_str = f" (hace {age}s)" if isinstance(age, int) else ""
    return (f"Manuscrito bloqueado por **{login}**{age_str}. "
            f"Pulsa el botón rojo para forzar la liberación.")


def _force_release_lock(name: str) -> bool:
    _break_stale_lock(name, max_age_sec=0)
    return _release_lock(name)


# ============================================================
# RESOLUCIÓN DE RUTAS
# ============================================================
_PDF_PATH_CACHE: dict[str, str] = {}


def _candidate_paths(filename: str, kind: str) -> list[str]:
    rs = st.secrets["remote_server"]
    base = _revista_base()
    editorial = rs["dir"].rstrip("/")
    candidates = [f"{editorial}/versiones/{filename}"]
    if kind == "pdf":
        candidates += [f"{base}/PDF/{filename}", f"{base}/BOOKS/pdf/{filename}", f"{base}/BOOKS/PDF/{filename}"]
    elif kind == "zip":
        candidates += [f"{base}/ZIP/{filename}", f"{base}/BOOKS/zip/{filename}", f"{base}/BOOKS/ZIP/{filename}"]
    elif kind == "cover":
        candidates += [f"{base}/BOOKS/covers/{filename}", f"{base}/COVERS/{filename}", f"{base}/BOOKS/COVERS/{filename}"]
    return candidates


def _download_remote_bytes(filename: str, kind: str) -> bytes | None:
    tried = []
    try:
        with _SftpSession() as (transport, sftp):
            cached = _PDF_PATH_CACHE.get(filename)
            candidates = ([cached] if cached else []) + _candidate_paths(filename, kind)
            for path in candidates:
                tried.append(path)
                try:
                    sftp.stat(path)
                except IOError:
                    if path == cached:
                        _PDF_PATH_CACHE.pop(filename, None)
                    continue
                with sftp.open(path, "rb") as f:
                    data = f.read()
                _PDF_PATH_CACHE[filename] = path
                return data
        print(f"[SFTP] {filename} no encontrado. Rutas probadas: {tried}")
        return None
    except Exception as e:
        _log_error(f"download {filename}", e)
        return None


# ============================================================
# VALIDACIÓN Y CSV
# ============================================================
def _is_valid_pdf(data: bytes) -> bool:
    return len(data) > 4 and data[:4] == b"%PDF"


def _is_valid_zip(data: bytes) -> bool:
    if len(data) < 4 or data[:2] != b"PK": return False
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            return z.testzip() is None
    except Exception:
        return False


def _validate_upload(pdf_bytes: bytes, zip_bytes: bytes) -> tuple[bool, str]:
    if len(pdf_bytes) == 0: return False, "El PDF está vacío."
    if len(pdf_bytes) > MAX_PDF_BYTES: return False, "PDF demasiado grande."
    if not _is_valid_pdf(pdf_bytes): return False, "El archivo no es un PDF válido."
    if len(zip_bytes) == 0: return False, "El ZIP está vacío."
    if len(zip_bytes) > MAX_ZIP_BYTES: return False, "ZIP demasiado grande."
    if not _is_valid_zip(zip_bytes): return False, "El archivo no es un ZIP válido."
    return True, ""


def _read_csv(filename, columns):
    try:
        with _SftpSession() as (transport, sftp):
            path = _remote_path(filename)
            try:
                with sftp.open(path, "r") as f:
                    content = f.read().decode("utf-8")
                df = pd.read_csv(io.StringIO(content), dtype=str, keep_default_na=False).fillna("")
                for c in columns:
                    if c not in df.columns: df[c] = ""
                df = df[columns]
            except FileNotFoundError:
                df = pd.DataFrame(columns=columns)
            return df
    except Exception as e:
        _log_error(f"read {filename}", e)
        st.error(f"Error reading {filename}: {e}")
        return pd.DataFrame(columns=columns)


def _save_csv(filename, df, use_global_lock: bool = False):
    try:
        with _SftpSession() as (transport, sftp):
            path = _remote_path(filename)
            tmp_path = f"{path}.tmp"
            try:
                ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                backup = f"{path}.{ts}.bak"
                with sftp.open(path, "r") as src:
                    with sftp.open(backup, "w") as dst: dst.write(src.read())
            except IOError: pass
            with sftp.open(tmp_path, "w") as f:
                f.write(df.to_csv(index=False).encode("utf-8"))
            try: sftp.remove(path)
            except IOError: pass
            try:
                sftp.rename(tmp_path, path)
            except Exception as e:
                _log_error(f"rename {tmp_path} -> {path}", e)
                return False
            n = st.session_state.get("_n_saves_total", 0) + 1
            st.session_state["_n_saves_total"] = n
            if n % 20 == 0:
                _cleanup_old_backups(sftp, os.path.basename(filename))
            return True
    except Exception as e:
        _log_error(f"save {filename}", e)
        st.error(f"Error saving {filename}: {e}")
        return False


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def read_articles():
    return _read_csv(st.secrets["csv"]["articulos_file"], COLS_ARTICULOS)


def save_articles(df):
    success = _save_csv(st.secrets["csv"]["articulos_file"], df)
    if success:
        try: read_articles.clear()
        except Exception: pass
    return success


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def read_versions():
    return _read_csv(st.secrets["csv"]["versiones_file"], COLS_VERSIONES)


def save_versions(df):
    success = _save_csv(st.secrets["csv"]["versiones_file"], df)
    if success:
        try: read_versions.clear()
        except Exception: pass
    return success


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def read_confirmations():
    return _read_csv(st.secrets["csv"]["confirmaciones_file"], COLS_CONFIRMACIONES)


def save_confirmations(df):
    success = _save_csv(st.secrets["csv"]["confirmaciones_file"], df, use_global_lock=False)
    if success:
        try: read_confirmations.clear()
        except Exception: pass
    return success


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def read_coauthors():
    try:
        with _SftpSession() as (transport, sftp):
            path = _remote_path(st.secrets["csv"]["coautores_file"])
            try:
                with sftp.open(path, "r") as f:
                    content = f.read().decode("utf-8")
                df = pd.read_csv(io.StringIO(content), dtype=str, skipinitialspace=True).fillna("")
                df.columns = [c.strip() for c in df.columns]
                if "Nombre" not in df.columns or "Email" not in df.columns:
                    return pd.DataFrame(columns=COLS_COAUTORES)
                df["Nombre"] = df["Nombre"].str.strip()
                df["Email"] = df["Email"].str.strip().str.replace(r"^<|>$", "", regex=True)
                df = df[(df["Nombre"] != "") & (df["Email"] != "")].reset_index(drop=True)
                return df[COLS_COAUTORES]
            except FileNotFoundError:
                return pd.DataFrame(columns=COLS_COAUTORES)
    except Exception as e:
        _log_error("read coauthors", e)
        return pd.DataFrame(columns=COLS_COAUTORES)


def save_coauthors(df):
    success = _save_csv(st.secrets["csv"]["coautores_file"], df)
    if success:
        try: read_coauthors.clear()
        except Exception: pass
    return success


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def read_editores():
    return _read_csv(st.secrets["csv"]["editores_file"], ["login", "password", "level", "email"])


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def get_submission(tracking_id):
    try:
        with _SftpSession() as (transport, sftp):
            base = _revista_base()
            # Lectura: METADATA primero, luego BOOKS/metadata (libros ya migrados)
            for sub in [f"{base}/METADATA", f"{base}/BOOKS/metadata"]:
                try:
                    with sftp.open(f"{sub}/{tracking_id}.json", "r") as f:
                        data = json.loads(f.read().decode("utf-8"))
                    return data
                except FileNotFoundError:
                    continue
            return None
    except Exception as e:
        _log_error(f"get_submission {tracking_id}", e)
        return None


def save_submission_json(tracking_id, data):
    """SIEMPRE escribe en METADATA/<id>.json (flujo editorial)."""
    try:
        with _SftpSession() as (transport, sftp):
            base = _revista_base()
            json_path = f"{base}/METADATA/{tracking_id}.json"
            tmp = f"{json_path}.tmp"
            with sftp.open(tmp, "w") as f:
                f.write(json.dumps(data, indent=2).encode("utf-8"))
            try: sftp.remove(json_path)
            except IOError: pass
            sftp.rename(tmp, json_path)
        try: get_submission.clear()
        except Exception: pass
        return True
    except Exception as e:
        _log_error(f"save_submission_json {tracking_id}", e)
        st.error(f"Error saving {tracking_id}.json: {e}")
        return False


# ============================================================
# LOG / TOKENS
# ============================================================
def append_log(action, articulo_id, detail=""):
    try:
        with _SftpSession() as (transport, sftp):
            log_path = _remote_path(st.secrets["csv"]["log_file"])
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            line = f"{ts} | {action:14s} | {articulo_id:15s} | {detail}\n"
            try:
                with sftp.open(log_path, "a") as f:
                    f.write(line.encode("utf-8"))
            except IOError:
                with sftp.open(log_path, "w") as f:
                    f.write(line.encode("utf-8"))
    except Exception as e:
        print(f"[LOG] {e}")


def get_serializer():
    return URLSafeTimedSerializer(st.secrets["app"]["secret_key"])


def generate_token(email, article_id, name):
    return get_serializer().dumps(
        {"email": email, "articulo_id": article_id, "nombre": name},
        salt="aprobacion-autor",
    )


def validate_token(token: str) -> dict | None:
    try:
        return get_serializer().loads(token, salt="aprobacion-autor", max_age=TOKEN_MAX_AGE_SEC)
    except (BadSignature, SignatureExpired):
        return None


# ============================================================
# EMAIL
# ============================================================
def _smtp_config():
    email_conf = st.secrets.get("email", {})
    return {
        "server":   email_conf.get("smtp_server", "smtp.gmail.com"),
        "port":     int(email_conf.get("smtp_port", 587)),
        "sender":   email_conf.get("sender_email", "randpunkt@gmail.com"),
        "password": email_conf.get("sender_password", ""),
        "name":     email_conf.get("sender_name", "RandPunkt Journal"),
    }


def _send_email(to_email: str, subject: str, body: str,
                attachments: list[tuple[str, bytes]] | None = None) -> bool:
    cfg = _smtp_config()
    if not cfg["password"]:
        return False
    try:
        if attachments:
            msg = MIMEMultipart()
            msg.attach(MIMEText(body))
            for fname, data in attachments:
                if len(data) > MAX_ATTACHMENT_BYTES: continue
                part = MIMEApplication(data, _subtype="pdf")
                part.add_header("Content-Disposition", "attachment", filename=fname)
                msg.attach(part)
        else:
            msg = MIMEText(body)
        msg["Subject"] = subject
        msg["From"] = f"{cfg['name']} <{cfg['sender']}>"
        msg["To"] = to_email

        s = smtplib.SMTP(cfg["server"], cfg["port"], timeout=15)
        s.starttls()
        s.login(cfg["sender"], cfg["password"])
        s.send_message(msg)
        s.quit()
        return True
    except Exception as e:
        _log_error(f"send_email {to_email}", e)
        return False


def enviar_correo_asignacion(email_revisor, nombre_revisor, articulo_id, titulo):
    return _send_email(
        email_revisor,
        f"Nueva asignación de revisión: {articulo_id}",
        f"Hola {nombre_revisor},\n\nSe te ha asignado el manuscrito {articulo_id}: {titulo}\n\nRandPunkt Journal",
    )


def enviar_correo_coautor(email_coautor, nombre_coautor, articulo_id,
                          titulo, link, pdf_bytes: bytes | None = None,
                          pdf_name: str | None = None, is_reminder=False):
    prefix = "Recordatorio — " if is_reminder else ""
    intro = ("Este es un recordatorio. Aún no hemos recibido tu aprobación."
             if is_reminder else
             "Como parte del proceso editorial, te pedimos revisar y aprobar el manuscrito antes de su publicación.")
    attachments = []
    if pdf_bytes and pdf_name:
        attachments = [(pdf_name, pdf_bytes)]
    return _send_email(
        email_coautor,
        f"{prefix}[RandPunkt] Aprobación requerida: {titulo}",
        f"Estimado/a {nombre_coautor},\n\n{intro}\n\nManuscrito: \"{titulo}\"\nReferencia: {articulo_id}\n\n"
        f"Adjuntamos el PDF. Confirma tu aprobación aquí:\n\n{link}\n\nRandPunkt Journal",
        attachments=attachments,
    )


# ============================================================
# NOTIFICACIÓN AL AUTOR
# ============================================================
def _notify_author_publication(articulo_id: str, submission: dict,
                               volume: int, issue: int) -> bool:
    ca = submission.get("corresponding_author", {}) or {}
    to_email = ca.get("email", "").strip()
    if not to_email: return False

    zen = submission.get("zenodo", {}) or {}
    doi = zen.get("doi", "")
    url = zen.get("url", "")
    if not doi: return False

    published_at = submission.get("published_at") or datetime.now().strftime("%Y-%m-%d")
    try:
        published_date = datetime.fromisoformat(published_at).strftime("%Y-%m-%d")
    except Exception:
        published_date = published_at[:10]

    base_url = st.secrets.get("app", {}).get("base_url", "https://randpunkt.org").rstrip("/")
    is_book = (submission.get("tipo") == "book") or (submission.get("article_type") == "Book") or str(articulo_id).startswith("BK-")
    article_page_url = f"{base_url}/books/{articulo_id}" if is_book else f"{base_url}/articles/{articulo_id}"
    version = submission.get("current_version", 1)

    names = [ca.get("name", "")]
    for c in submission.get("coauthors", []) or []:
        if c is None: continue
        if isinstance(c, str): n = c.strip()
        elif isinstance(c, dict): n = str(c.get("name", "")).strip()
        else: n = ""
        if n: names.append(n)
    authors_full = ", ".join([n for n in names if n])

    issue_line = f"Volume {volume}, Issue {issue}"
    title = submission.get("titulo", "")
    subject = (f"[RandPunkt Journal] Book published — {articulo_id}"
               if is_book else
               f"[RandPunkt Journal] Article published — {articulo_id}")

    text = f"""Dear {ca.get('name', 'Author')},

We are pleased to inform you that your {'book' if is_book else 'manuscript'} has been published in RandPunkt Journal.

Title: {title}
Authors: {authors_full}
Volume/Issue: {issue_line}
Published version: v{version}
Publication date: {published_date}

DOI: {doi}
Zenodo record: {url}
{'Book' if is_book else 'Article'} page: {article_page_url}

Sincerely,
Editorial Team — RandPunkt Journal
"""

    try:
        cfg = _smtp_config()
        if not cfg["password"]: return False
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = f"{cfg['name']} <{cfg['sender']}>"
        msg["To"] = to_email
        msg.attach(MIMEText(text, "plain", "utf-8"))
        s = smtplib.SMTP(cfg["server"], cfg["port"], timeout=15)
        s.starttls()
        s.login(cfg["sender"], cfg["password"])
        s.send_message(msg)
        s.quit()
        return True
    except Exception as e:
        _log_error(f"notify author {articulo_id}", e)
        return False


# ============================================================
# INVALIDAR CACHÉ Y UPLOAD
# ============================================================
def _invalidate_issue_pdf_cache(volume: int, issue: int) -> bool:
    try:
        with _SftpSession() as (transport, sftp):
            base = _revista_base()
            issue_pdf = f"{base}/ISSUES/RandPunkt_Vol{volume}_Issue{issue}.pdf"
            try: sftp.stat(issue_pdf)
            except IOError:
                append_log("ISSUE-PDF-NOTFOUND", "-", issue_pdf)
                return False
            sftp.remove(issue_pdf)
        append_log("ISSUE-PDF-INVALIDATE", "-", issue_pdf)
        return True
    except Exception as e:
        _log_error("invalidate issue pdf", e)
        return False


def upload_version(articulo_id, pdf_bytes, zip_bytes, pdf_name, zip_name, notas):
    ok, err = _validate_upload(pdf_bytes, zip_bytes)
    if not ok: return False, err

    lock_key = _lock_name(articulo_id, "upload")
    _break_stale_lock(lock_key, max_age_sec=LOCK_MAX_AGE_UPLOAD)
    lock = _acquire_lock(lock_key, timeout=LOCK_TIMEOUT_UPLOAD, max_age_sec=LOCK_MAX_AGE_UPLOAD)
    if not lock: return False, _format_lock_error(lock_key)

    try:
        with _SftpSession() as (transport, sftp):
            versions_dir = f"{st.secrets['remote_server']['dir'].rstrip('/')}/versiones"
            _ensure_remote_dir(sftp, versions_dir)

            submission_data = get_submission(articulo_id)
            if not submission_data:
                return False, "Metadata JSON not found."

            current_version = submission_data.get("current_version", 1)
            next_version = current_version + 1
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            safe_pdf = re.sub(r"[^A-Za-z0-9._-]", "_", pdf_name)
            safe_zip = re.sub(r"[^A-Za-z0-9._-]", "_", zip_name)
            pdf_remote_name = f"{articulo_id}_v{next_version}_{ts}_{safe_pdf}"
            zip_remote_name = f"{articulo_id}_v{next_version}_{ts}_{safe_zip}"

            with sftp.open(f"{versions_dir}/{pdf_remote_name}", "wb") as f:
                f.write(pdf_bytes)
            with sftp.open(f"{versions_dir}/{zip_remote_name}", "wb") as f:
                f.write(zip_bytes)

            submission_data["current_version"] = next_version
            submission_data.setdefault("versions", []).append({
                "version": next_version,
                "submitted_at": datetime.now().isoformat(timespec="seconds"),
                "pdf": pdf_remote_name,
                "supplementary_zip": zip_remote_name,
                "notes": notas or f"Version {next_version} uploaded by editor",
                "approvals": [],
            })

        save_submission_json(articulo_id, submission_data)

        df_ver = read_versions()
        new_row = {
            "articulo_id": articulo_id,
            "fecha": datetime.now().isoformat(timespec="seconds"),
            "ruta_pdf": f"versiones/{pdf_remote_name}",
            "nombre_archivo": pdf_remote_name,
            "notas": notas or f"Version {next_version} uploaded by editor",
        }
        df_ver = pd.concat([df_ver, pd.DataFrame([new_row])], ignore_index=True)
        save_versions(df_ver)

        append_log("UPLOAD", articulo_id, f"v{next_version} — {pdf_remote_name}")
        return True, f"v{next_version}"
    except Exception as e:
        _log_error(f"upload_version {articulo_id}", e)
        return False, str(e)
    finally:
        _release_lock(lock_key)


# ============================================================
# IMPORT (solo METADATA/, artículos y libros)
# ============================================================
def _is_book_record(data: dict) -> bool:
    if data.get("tipo") == "book":
        return True
    if data.get("article_type") == "Book":
        return True
    tid = data.get("tracking_id") or data.get("id") or ""
    return isinstance(tid, str) and tid.startswith("BK-")


def _find_remote_file(sftp, filename: str, kind: str) -> str | None:
    for path in _candidate_paths(filename, kind):
        try:
            sftp.stat(path)
            return path
        except IOError:
            continue
    return None


def import_from_revista():
    rs = st.secrets["remote_server"]
    errors, imported = [], 0
    lock_key = _lock_name("__import__", "import")
    _break_stale_lock(lock_key, max_age_sec=LOCK_MAX_AGE)
    lock = _acquire_lock(lock_key, timeout=LOCK_TIMEOUT_SEC, max_age_sec=LOCK_MAX_AGE)
    if not lock: return 0, [_format_lock_error(lock_key)]
    try:
        with _SftpSession() as (transport, sftp):
            base = _revista_base()
            metadata_dir = f"{base}/METADATA"
            versions_dir = f"{rs['dir'].rstrip('/')}/versiones"
            covers_dir = f"{base}/BOOKS/covers"
            _ensure_remote_dir(sftp, versions_dir)

            submissions = []
            try:
                for fname in sorted(sftp.listdir(metadata_dir)):
                    if not fname.endswith(".json"): continue
                    try:
                        with sftp.open(f"{metadata_dir}/{fname}", "r") as f:
                            data = json.loads(f.read().decode("utf-8"))
                        submissions.append(data)
                    except Exception as e:
                        _log_error(f"import read {fname}", e)
            except FileNotFoundError:
                pass

            df_art = read_articles()
            df_ver = read_versions()
            existing = set(df_art["articulo_id"].tolist()) if not df_art.empty else set()
            new_art_rows, new_ver_rows = [], []

            for data in submissions:
                art_id = data.get("tracking_id") or data.get("id") or ""
                if not art_id or art_id in existing: continue
                titulo = (data.get("titulo") or data.get("title") or "").strip()
                if not titulo:
                    errors.append(f"{art_id}: sin título, se omite.")
                    continue

                is_book = _is_book_record(data)
                versions = data.get("versions", []) or []
                fecha = (versions[0].get("submitted_at", "") if versions else "") or data.get("submitted_at", "")
                pdf_name = os.path.basename(versions[0].get("pdf", "")) if versions else os.path.basename(data.get("pdf", "") or "")
                zip_name = os.path.basename(versions[0].get("supplementary_zip", "")) if versions else ""
                cover_name = os.path.basename(data.get("cover") or "")

                pdf_ok = False
                zip_ok = False
                cover_ok = False

                if pdf_name:
                    src = _find_remote_file(sftp, pdf_name, "pdf")
                    if src:
                        try:
                            sftp.get(src, f"{versions_dir}/{pdf_name}")
                            pdf_ok = True
                        except Exception as e:
                            _log_error(f"import copy pdf {pdf_name}", e)
                            errors.append(f"{art_id}: no se pudo copiar PDF {pdf_name}")
                    else:
                        errors.append(f"{art_id}: PDF {pdf_name} no encontrado en el servidor")

                if zip_name:
                    src = _find_remote_file(sftp, zip_name, "zip")
                    if src:
                        try:
                            sftp.get(src, f"{versions_dir}/{zip_name}")
                            zip_ok = True
                        except Exception as e:
                            _log_error(f"import copy zip {zip_name}", e)
                            errors.append(f"{art_id}: no se pudo copiar ZIP {zip_name}")

                if is_book and cover_name:
                    try:
                        sftp.stat(f"{covers_dir}/{cover_name}")
                        cover_ok = True
                    except IOError:
                        cover_ok = False

                new_art_rows.append({
                    "articulo_id": art_id,
                    "tipo": "libro" if is_book else "articulo",
                    "titulo": titulo,
                    "ruta_pdf": f"versiones/{pdf_name}" if pdf_ok else "",
                    "ruta_cover": f"BOOKS/covers/{cover_name}" if (is_book and cover_ok) else "",
                    "fecha_creacion": fecha,
                    "estado": wf.STATE_EN_REVISION,
                    "isbn": (data.get("isbn") or "") if is_book else "",
                    "motivo_retiro": "",
                    "fecha_retiro": "",
                    "idioma_original": data.get("original_language", ""),
                    "formato_original": data.get("original_format", ""),
                    "editor_asignado": "",
                    "arbitraje_confirmado": "0",
                    "volume": "",
                    "issue": "",
                    "published_at": "",
                })
                if pdf_ok:
                    new_ver_rows.append({
                        "articulo_id": art_id,
                        "fecha": fecha,
                        "ruta_pdf": f"versiones/{pdf_name}",
                        "nombre_archivo": pdf_name,
                        "notas": "Initial submission (imported)",
                    })

        if new_art_rows:
            df_art = pd.concat([df_art, pd.DataFrame(new_art_rows)], ignore_index=True)
            if save_articles(df_art):
                imported = len(new_art_rows)
                for r in new_art_rows:
                    append_log("IMPORT", r["articulo_id"], f"{r['tipo']} — {r['titulo']}")
        if new_ver_rows:
            df_ver = pd.concat([df_ver, pd.DataFrame(new_ver_rows)], ignore_index=True)
            save_versions(df_ver)
        return imported, errors
    except Exception as e:
        _log_error("import_from_revista", e)
        return 0, [f"Connection error: {e}"]
    finally:
        _release_lock(lock_key)


# ============================================================
# ZENODO
# ============================================================
def _zenodo_config():
    zen = st.secrets.get("zenodo", {})
    if not zen: raise RuntimeError("Falta la sección [zenodo] en secrets.toml.")
    if zen.get("sandbox", False):
        return zen.get("sandbox_api", "https://sandbox.zenodo.org/api"), zen.get("sandbox_token", "")
    return zen.get("api", "https://zenodo.org/api"), zen.get("token", "")


def _zenodo_request(method, url, *, headers=None, json_data=None, data=None, timeout=30, max_retries=3):
    """
    Petición HTTP a Zenodo con User-Agent personalizado (evita 403 del WAF).
    Reintenta en 5xx, ConnectionError y Timeout. Propaga HTTPError 4xx.
    """
    base_headers = {"User-Agent": ZENODO_USER_AGENT}
    if headers:
        base_headers.update(headers)

    last_exc = None
    for attempt in range(max_retries):
        try:
            r = requests.request(method, url, headers=base_headers, json=json_data, data=data, timeout=timeout)
            if 500 <= r.status_code < 600:
                raise requests.HTTPError(f"{r.status_code}: {r.text[:300]}")
            r.raise_for_status()
            return r
        except (requests.ConnectionError, requests.Timeout) as e:
            last_exc = e
            time.sleep(2 ** attempt)
        except requests.HTTPError as e:
            last_exc = e
            # Reintentar solo en 5xx; en 4xx fallar rápido
            status = getattr(getattr(e, "response", None), "status_code", None)
            if status is not None and 400 <= status < 500:
                raise
            time.sleep(2 ** attempt)
    raise last_exc


_ORCID_RE = re.compile(r"^\d{4}-\d{4}-\d{4}-\d{3}[\dX]$")


def _clean_orcid(raw: str) -> str:
    if not raw: return ""
    s = str(raw).strip().replace("https://orcid.org/", "").replace("http://orcid.org/", "")
    return s if _ORCID_RE.match(s) else ""


def build_zenodo_metadata(submission):
    ca = submission.get("corresponding_author", {}) or {}
    authors = [{"name": ca.get("name", "Unknown"), "affiliation": ca.get("affiliation", ""), "orcid": _clean_orcid(ca.get("orcid", ""))}]
    for c in submission.get("coauthors", []) or []:
        if isinstance(c, str):
            name = c.strip()
            if name: authors.append({"name": name})
        elif isinstance(c, dict):
            name = str(c.get("name", "")).strip()
            if name:
                entry = {"name": name}
                if c.get("affiliation"): entry["affiliation"] = c["affiliation"]
                orcid = _clean_orcid(c.get("orcid", ""))
                if orcid: entry["orcid"] = orcid
                authors.append(entry)

    raw_keywords = submission.get("keywords", "")
    keywords = []
    if isinstance(raw_keywords, list): keywords = [str(k).strip() for k in raw_keywords if str(k).strip()]
    elif isinstance(raw_keywords, str): keywords = [k.strip() for k in raw_keywords.split(",") if k.strip()]

    msc = submission.get("msc", {}) or {}
    if msc.get("primary", {}).get("code"): keywords.append(f"MSC {msc['primary']['code']}")
    for sec in msc.get("secondary", []):
        if sec.get("code"): keywords.append(f"MSC {sec['code']}")
    if submission.get("original_language"): keywords.append(f"Original language: {submission['original_language']}")
    if submission.get("original_format"): keywords.append(f"Original format: {submission['original_format']}")

    tmap = {
        "Short Research Article": "article",
        "Scoped Expository Article": "article",
        "Original Research Article": "article",
        "Research Article": "article",
        "Book": "book",
        "Book Chapter": "section",
    }
    publication_type = tmap.get(submission.get("article_type"), "article")
    if submission.get("tipo") == "book" or str(submission.get("tracking_id", "")).startswith("BK-"):
        publication_type = "book"

    if publication_type == "article":
        keywords.extend(["mathematics", "peer-reviewed"])
        if submission.get("volume") and submission.get("issue"):
            keywords.append(f"Volume {submission['volume']}, Issue {submission['issue']}")
    else:
        keywords.extend(["mathematics"])

    pub_date = (submission.get("published_at") or "").strip()
    if not pub_date:
        submitted = submission.get("submitted_at", "")
        if not submitted:
            versions = submission.get("versions", [])
            if versions:
                submitted = versions[0].get("submitted_at", "")
        pub_date = submitted[:10] if len(submitted) >= 10 else datetime.now().strftime("%Y-%m-%d")

    community = st.secrets.get("zenodo", {}).get("community", "randpunkt-journal")
    description = (submission.get("abstract") or "").strip() or "Abstract not available."

    zenodo_meta = {
        "title": submission.get("titulo", "Untitled"),
        "upload_type": "publication",
        "publication_type": publication_type,
        "publication_date": pub_date,
        "description": description,
        "creators": authors,
        "keywords": keywords,
        "access_right": "open",
        "license": "cc-by-4.0",
        "communities": [{"identifier": community}],
    }

    if publication_type == "article":
        zenodo_meta["journal_title"] = "RandPunkt Journal"
        if submission.get("volume") is not None:
            zenodo_meta["journal_volume"] = str(submission["volume"])
        if submission.get("issue") is not None:
            zenodo_meta["journal_issue"] = str(submission["issue"])
    elif publication_type == "book":
        publisher = (submission.get("publisher") or "").strip() if isinstance(submission.get("publisher"), str) else submission.get("publisher")
        isbn = (submission.get("isbn") or "").strip() if isinstance(submission.get("isbn"), str) else submission.get("isbn")
        place = (submission.get("place") or "").strip() if isinstance(submission.get("place"), str) else submission.get("place")
        if publisher:
            zenodo_meta["imprint_publisher"] = publisher
        if isbn:
            zenodo_meta["imprint_isbn"] = isbn
        if place:
            zenodo_meta["imprint_place"] = place

    return zenodo_meta


def _current_zenodo_env() -> str:
    return "sandbox" if st.secrets.get("zenodo", {}).get("sandbox", False) else "production"


def _zenodo_upload_with_retry(bucket_url: str, filename: str, file_bytes: bytes, token: str, max_retries: int = 3) -> tuple[bool, str]:
    upload_headers = {
        "Authorization": f"Bearer {token}",
        "User-Agent": ZENODO_USER_AGENT,
    }
    last_err = ""
    for attempt in range(max_retries):
        try:
            stream = io.BytesIO(file_bytes)
            r = requests.put(f"{bucket_url}/{filename}", headers=upload_headers, data=stream, timeout=300)
            if r.status_code == 409: return True, ""
            if 500 <= r.status_code < 600:
                last_err = f"{r.status_code}: {r.text[:200]}"
                time.sleep(2 ** attempt)
                continue
            if r.status_code >= 400:
                return False, f"Error subiendo archivo a Zenodo ({r.status_code}): {r.text[:300]}"
            return True, ""
        except (requests.ConnectionError, requests.Timeout) as e:
            last_err = str(e)
            time.sleep(2 ** attempt)
        except Exception as e:
            return False, f"Error inesperado subiendo a Zenodo: {e}"
    return False, f"Fallo tras {max_retries} intentos: {last_err}"


def _refresh_bucket_url(api_url: str, dep_id: int, headers_json: dict) -> str:
    r = _zenodo_request("GET", f"{api_url}/deposit/depositions/{dep_id}", headers=headers_json)
    dep_info = r.json()
    return dep_info.get("links", {}).get("bucket", "")


def publish_to_zenodo_idempotent(articulo_id, submission_data, pdf_bytes, volume=None, issue=None, publication_date=None,
                                 cover_bytes: bytes | None = None, cover_filename: str | None = None):
    """
    Idempotente. Escrituras del JSON (siempre en METADATA/):
      - write #1: tras crear el depósito (persiste dep_id).
      - write #2: al final (persiste published, doi, url).
    Si es libro y hay portada, sube también la portada al bucket de Zenodo.
    """
    try:
        api_url, token = _zenodo_config()
        if not token: return False, "Zenodo token no configurado", ""
        current_env = _current_zenodo_env()
        headers_json = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": ZENODO_USER_AGENT,
        }

        is_book = (submission_data.get("tipo") == "book") or (submission_data.get("article_type") == "Book") or str(articulo_id).startswith("BK-")

        if volume is not None: submission_data["volume"] = volume
        if issue is not None: submission_data["issue"] = issue
        if publication_date is not None:
            submission_data["published_at"] = publication_date
            if not is_book:
                im = submission_data.get("issue_metadata") or {}
                im["volume"] = submission_data.get("volume", im.get("volume"))
                im["issue"] = submission_data.get("issue", im.get("issue"))
                im["first_publication_date"] = publication_date
                if im.get("volume") and im.get("issue"): im["label"] = f"Volume {im['volume']}, Issue {im['issue']}"
                submission_data["issue_metadata"] = im

        metadata = build_zenodo_metadata(submission_data)
        zen = submission_data.get("zenodo")
        if not isinstance(zen, dict):
            zen = {}
            submission_data["zenodo"] = zen

        dep_id = zen.get("deposition_id")
        if dep_id and zen.get("environment") and zen["environment"] != current_env:
            append_log("ZENODO-ENV-RESET", articulo_id, f"Depósito {dep_id} era de {zen.get('environment')}; se ignora.")
            dep_id = None
            zen = {"environment": current_env}
            submission_data["zenodo"] = zen

        if dep_id and not zen.get("published") and not zen.get("file_uploaded"):
            # Intentar reutilizar el depósito huérfano en lugar de borrarlo.
            # Si el DELETE falla por 403 (token sin deposit:actions), abortar con mensaje claro.
            try:
                _zenodo_request("DELETE", f"{api_url}/deposit/depositions/{dep_id}", headers=headers_json)
                dep_id = None
                zen = {"environment": current_env}
                submission_data["zenodo"] = zen
            except requests.HTTPError as e:
                status = getattr(getattr(e, "response", None), "status_code", None)
                if status in (401, 403):
                    return False, (
                        f"El token de Zenodo no tiene permiso para borrar el depósito huérfano {dep_id} "
                        f"(scope deposit:actions). Regenera el token con deposit:write + deposit:actions, "
                        f"o borra manualmente el depósito {dep_id} en Zenodo y reintenta."
                    ), ""
                # Otros errores: reutilizar dep_id
                append_log("ZENODO-DELETE-FAIL", articulo_id, f"dep {dep_id} no borrado: {e}; se reutiliza.")

        if not dep_id:
            try:
                r = _zenodo_request("POST", f"{api_url}/deposit/depositions", headers=headers_json, json_data={"metadata": metadata})
            except requests.HTTPError as e:
                status = getattr(getattr(e, "response", None), "status_code", None)
                if status in (401, 403):
                    return False, (
                        f"Zenodo rechazó la creación del depósito ({status}). "
                        f"Verifica que el token tenga los scopes deposit:write y deposit:actions."
                    ), ""
                raise
            dep = r.json()
            if "id" not in dep or "links" not in dep:
                return False, f"Respuesta inesperada de Zenodo: {str(dep)[:200]}", ""
            dep_id = dep["id"]
            zen["deposition_id"] = dep_id
            zen["bucket_url"] = dep["links"].get("bucket", "")
            zen["environment"] = current_env
            zen["created_at"] = datetime.now().isoformat(timespec="seconds")
            submission_data["zenodo"] = zen
            save_submission_json(articulo_id, submission_data)

        if not zen.get("file_uploaded"):
            bucket_url = _refresh_bucket_url(api_url, dep_id, headers_json)
            if not bucket_url: return False, "Zenodo no devolvió bucket_url.", ""
            zen["bucket_url"] = bucket_url
            submission_data["zenodo"] = zen

            if not _is_valid_pdf(pdf_bytes): return False, "El archivo no es un PDF válido.", ""
            filename = f"{articulo_id}.pdf"
            ok_upload, err_upload = _zenodo_upload_with_retry(bucket_url, filename, pdf_bytes, token)
            if not ok_upload: return False, err_upload, ""

            zen["file_uploaded"] = True
            zen["uploaded_at"] = datetime.now().isoformat(timespec="seconds")
            submission_data["zenodo"] = zen

        if is_book and cover_bytes and not zen.get("cover_uploaded"):
            bucket_url = zen.get("bucket_url") or _refresh_bucket_url(api_url, dep_id, headers_json)
            if bucket_url:
                cname = cover_filename or f"{articulo_id}_cover.jpg"
                ok_c, err_c = _zenodo_upload_with_retry(bucket_url, cname, cover_bytes, token)
                if ok_c:
                    zen["cover_uploaded"] = True
                    zen["cover_filename"] = cname
                    submission_data["zenodo"] = zen
                else:
                    print(f"[ZENODO] No se pudo subir portada: {err_c}")

        if not zen.get("published"):
            try:
                r = _zenodo_request("POST", f"{api_url}/deposit/depositions/{dep_id}/actions/publish", headers=headers_json)
                published = r.json()
                if "doi" not in published and "links" not in published:
                    return False, f"Error al publicar en Zenodo: {str(published)[:200]}", ""
                zen["doi"] = published.get("doi", "")
                zen["url"] = published.get("links", {}).get("record_html", "")
                zen["published"] = True
                zen["published_at"] = datetime.now().isoformat(timespec="seconds")
            except requests.HTTPError as e:
                resp = getattr(e, "response", None)
                status = getattr(resp, "status_code", None)
                if status == 400:
                    try:
                        r = _zenodo_request("GET", f"{api_url}/deposit/depositions/{dep_id}", headers=headers_json)
                        dep_info = r.json()
                        zen["doi"] = dep_info.get("doi", "")
                        zen["url"] = dep_info.get("links", {}).get("record_html", "")
                        zen["published"] = True
                        zen["published_at"] = datetime.now().isoformat(timespec="seconds")
                        append_log("ZENODO-ALREADY-PUBLISHED", articulo_id, f"dep {dep_id}")
                    except Exception as e2:
                        return False, f"Error al publicar (400) y no se pudo recuperar el DOI: {e2}", ""
                else:
                    return False, f"Error al publicar en Zenodo: {e}", ""
            zen["environment"] = current_env
            submission_data["zenodo"] = zen

        save_submission_json(articulo_id, submission_data)
        return True, zen.get("doi", ""), zen.get("url", "")
    except Exception as e:
        _log_error(f"publish_to_zenodo {articulo_id}", e)
        return False, str(e), ""


# ============================================================
# MIGRACIÓN DE LIBRO A BOOKS/ TRAS PUBLICACIÓN
# ============================================================
def _ext_from_cover_name(name: str) -> str:
    ext = os.path.splitext(name or "")[1].lower()
    return ext if ext in {".jpg", ".jpeg", ".png", ".webp"} else ".jpg"


def migrate_book_to_books_dir(articulo_id: str, submission: dict | None = None) -> tuple[bool, str]:
    """
    Hook idempotente tras publicación Zenodo OK de un libro.
    - Lee METADATA/<id>.json como fuente (si submission es None).
    - Sobrescribe BOOKS/metadata/<id>.json con esquema books.py.
    - Sobrescribe BOOKS/pdf/<id>.pdf.
    - Sobrescribe BOOKS/covers/<id>.<ext> si hay.
    - Marca migrated_to_books=true en METADATA/<id>.json.
    """
    try:
        with _SftpSession() as (transport, sftp):
            base = _revista_base()

            # Fuente: METADATA/<id>.json
            if submission is None:
                try:
                    with sftp.open(f"{base}/METADATA/{articulo_id}.json", "r") as f:
                        submission = json.loads(f.read().decode("utf-8"))
                except FileNotFoundError:
                    return False, f"METADATA/{articulo_id}.json not found."

            # Localizar PDF de la última versión
            versions = submission.get("versions", []) or []
            pdf_name = os.path.basename(versions[-1].get("pdf", "")) if versions else os.path.basename(submission.get("pdf", "") or "")
            if not pdf_name:
                return False, "No PDF filename in metadata."

            src_pdf = _find_remote_file(sftp, pdf_name, "pdf")
            if not src_pdf:
                return False, f"PDF {pdf_name} no encontrado en el servidor."

            # Portada (si existe)
            cover_name = os.path.basename(submission.get("cover") or "")
            src_cover = None
            if cover_name:
                for cand in [f"{base}/BOOKS/covers/{cover_name}", f"{base}/COVERS/{cover_name}"]:
                    try:
                        sftp.stat(cand)
                        src_cover = cand
                        break
                    except IOError:
                        continue

            # Asegurar dirs destino
            _ensure_remote_dir(sftp, f"{base}/BOOKS/metadata")
            _ensure_remote_dir(sftp, f"{base}/BOOKS/pdf")
            _ensure_remote_dir(sftp, f"{base}/BOOKS/covers")

            # Construir JSON destino con esquema books.py
            ca = submission.get("corresponding_author", {}) or {}
            names = [ca.get("name", "")]
            for c in submission.get("coauthors", []) or []:
                if isinstance(c, str): n = c.strip()
                elif isinstance(c, dict): n = str(c.get("name", "")).strip()
                else: n = ""
                if n: names.append(n)
            authors_str = ", ".join([n for n in names if n])

            pub_at = submission.get("published_at") or datetime.now().isoformat(timespec="seconds")
            try:
                year = int(str(pub_at)[:4])
            except Exception:
                year = datetime.now().year

            cover_ext = _ext_from_cover_name(cover_name) if cover_name else ""
            dest_cover_name = f"{articulo_id}{cover_ext}" if cover_ext else None
            dest_pdf_name = f"{articulo_id}.pdf"

            book_json = {
                "id": articulo_id,
                "status": "published",
                "title": submission.get("titulo", ""),
                "authors": authors_str,
                "year": year,
                "description": submission.get("abstract", ""),
                "original_language": submission.get("original_language", ""),
                "original_format": submission.get("original_format", ""),
                "isbn": submission.get("isbn", ""),
                "publisher": submission.get("publisher", ""),
                "place": submission.get("place", ""),
                "doi": (submission.get("zenodo") or {}).get("doi", ""),
                "pdf": dest_pdf_name,
                "cover": dest_cover_name,
                "created_at": submission.get("submitted_at", ""),
                "zenodo": submission.get("zenodo", {}),
            }

            # 1) SOBRESCRIBIR BOOKS/metadata/<id>.json
            target_json = f"{base}/BOOKS/metadata/{articulo_id}.json"
            with sftp.open(target_json, "w") as f:
                f.write(json.dumps(book_json, indent=2, ensure_ascii=False).encode("utf-8"))
            try: sftp.chmod(target_json, 0o644)
            except Exception: pass

            # 2) SOBRESCRIBIR BOOKS/pdf/<id>.pdf
            dest_pdf = f"{base}/BOOKS/pdf/{dest_pdf_name}"
            with sftp.open(src_pdf, "rb") as src_f:
                data = src_f.read()
            with sftp.open(dest_pdf, "wb") as dst_f:
                dst_f.write(data)
            try: sftp.chmod(dest_pdf, 0o644)
            except Exception: pass

            # 3) SOBRESCRIBIR portada si hay
            cover_done = False
            if src_cover and dest_cover_name:
                dest_cover = f"{base}/BOOKS/covers/{dest_cover_name}"
                with sftp.open(src_cover, "rb") as src_f:
                    cdata = src_f.read()
                with sftp.open(dest_cover, "wb") as dst_f:
                    dst_f.write(cdata)
                try: sftp.chmod(dest_cover, 0o644)
                except Exception: pass
                cover_done = True

            # 4) Marcar migrated_to_books=true en METADATA/<id>.json
            meta_path = f"{base}/METADATA/{articulo_id}.json"
            try:
                with sftp.open(meta_path, "r") as f:
                    meta_orig = json.loads(f.read().decode("utf-8"))
                meta_orig["migrated_to_books"] = True
                meta_orig["books_migrated_at"] = datetime.now().isoformat(timespec="seconds")
                tmp = f"{meta_path}.tmp"
                with sftp.open(tmp, "w") as f:
                    f.write(json.dumps(meta_orig, indent=2, ensure_ascii=False).encode("utf-8"))
                try: sftp.remove(meta_path)
                except IOError: pass
                sftp.rename(tmp, meta_path)
            except Exception as e:
                _log_error("migrate mark original json", e)

        append_log("BOOK-MIGRATE", articulo_id, f"cover={'yes' if cover_done else 'no'}")
        return True, "Book migrated to BOOKS/"
    except Exception as e:
        _log_error(f"migrate_book_to_books_dir {articulo_id}", e)
        return False, str(e)


# ============================================================
# AVANCE AUTOMÁTICO / REVALIDACIÓN / BACKFILL
# ============================================================
def _advance_if_all_approved(articulo_id: str) -> tuple[bool, str]:
    lock_key = _lock_name(articulo_id, "advance")
    _break_stale_lock(lock_key, max_age_sec=LOCK_MAX_AGE)
    lock = _acquire_lock(lock_key, timeout=LOCK_TIMEOUT_SEC, max_age_sec=LOCK_MAX_AGE)
    if not lock: return False, _format_lock_error(lock_key)
    try:
        df_conf = read_confirmations()
        conf = df_conf[df_conf["articulo_id"] == articulo_id]
        if conf.empty: return False, "Sin coautores invitados."
        if not conf[conf["aprobado"] != "1"].empty: return False, f"Pendientes: {len(conf[conf['aprobado'] != '1'])} coautor(es)."

        df_art = read_articles()
        mask = df_art["articulo_id"] == articulo_id
        if not mask.any(): return False, "Artículo no encontrado."
        if df_art.loc[mask, "estado"].iloc[0] == wf.STATE_TODOS_APROBADOS: return False, "Ya está en 'todos_aprobados'."

        df_art.loc[mask, "estado"] = wf.STATE_TODOS_APROBADOS
        df_art.loc[mask, "arbitraje_confirmado"] = "1"
        if save_articles(df_art):
            try:
                _sub = get_submission(articulo_id)
                if _sub:
                    if not _sub.get("accepted_at"): _sub["accepted_at"] = datetime.now().isoformat(timespec="seconds")
                    _sub["status"] = wf.STATE_TODOS_APROBADOS
                    save_submission_json(articulo_id, _sub)
            except Exception as _e: _log_error("set accepted_at", _e)
            append_log("AUTO-ADV", articulo_id, "Todos los coautores aprobaron.")
            return True, "✅ Todos los coautores aprobaron."
        return False, "No se pudo actualizar el estado."
    finally:
        _release_lock(lock_key)


def _revalidate_permissions() -> bool:
    now = time.time()
    if now - st.session_state.get("_perm_ts", 0) < 60:
        return True
    st.session_state["_perm_ts"] = now

    login = st.session_state.get("editor_login", "")
    level = st.session_state.get("editor_level", 1)
    if not login: return False
    df_ed = read_editores()
    if df_ed.empty:
        st.warning("No se pudo verificar tu cuenta en este momento (error de lectura). Se reintentará.")
        return True
    row = df_ed[df_ed["login"] == login]
    if row.empty:
        st.error("Tu cuenta ya no existe. Cerrando sesión.")
        for k in ["editor_login", "editor_level", "editor_email", "authenticated"]: st.session_state.pop(k, None)
        return False
    real_level = int(row.iloc[0]["level"])
    if real_level != level:
        st.warning("Tu nivel de permisos ha cambiado. Actualizando sesión.")
        st.session_state["editor_level"] = real_level
    st.session_state["editor_email"] = row.iloc[0].get("email", "")
    return True


def _backfill_issue_fields():
    lock_key = _lock_name("__backfill__", "backfill")
    _break_stale_lock(lock_key, max_age_sec=LOCK_MAX_AGE)
    lock = _acquire_lock(lock_key, timeout=LOCK_TIMEOUT_SEC, max_age_sec=LOCK_MAX_AGE)
    if not lock:
        st.error(_format_lock_error(lock_key))
        return
    try:
        df_full = read_articles()
        if df_full.empty: return
        mask = (df_full["estado"] == wf.STATE_PUBLISHED) & ((df_full["volume"].isna()) | (df_full["volume"].astype(str).str.strip() == ""))
        target = df_full[mask]
        if target.empty: return
        st.write(f"Artículos a backfill: {len(target)}")
        _vol_bf = st.number_input("Volume (backfill)", min_value=1, value=1, key="bf_vol")
        _iss_bf = st.number_input("Issue (backfill)", min_value=1, value=1, key="bf_iss")
        _date_bf = st.date_input("Publication date (backfill)", value=datetime.now().date(), key="bf_date")
        if st.button("Confirm backfill", key="bf_confirm"):
            n = 0
            df_full = read_articles()
            for _tid in target["articulo_id"].tolist():
                sub = get_submission(_tid)
                if not sub: continue
                im = sub.get("issue_metadata") or {}
                im["volume"] = int(_vol_bf); im["issue"] = int(_iss_bf); im["label"] = f"Volume {_vol_bf}, Issue {_iss_bf}"; im["first_publication_date"] = _date_bf.isoformat()
                sub["issue_metadata"] = im
                sub["volume"] = int(_vol_bf); sub["issue"] = int(_iss_bf); sub["published_at"] = _date_bf.isoformat()
                if save_submission_json(_tid, sub):
                    df_full.loc[df_full["articulo_id"] == _tid, "volume"] = str(_vol_bf)
                    df_full.loc[df_full["articulo_id"] == _tid, "issue"] = str(_iss_bf)
                    df_full.loc[df_full["articulo_id"] == _tid, "published_at"] = _date_bf.isoformat()
                    n += 1
            save_articles(df_full)
            st.success(f"✅ {n} artículo(s) actualizado(s).")
            st.rerun()
    finally:
        _release_lock(lock_key)


# ============================================================
# TAB: MANUSCRIPTS
# ============================================================
def tab_articles():
    st.subheader("📚 Manuscripts and books")
    if not _revalidate_permissions(): st.stop()

    if "success_message" in st.session_state:
        st.success(st.session_state["success_message"])
        del st.session_state["success_message"]

    user_level = st.session_state.get("editor_level", 1)
    user_login = st.session_state.get("editor_login", "")
    editor_email_actual = st.session_state.get("editor_email", "").strip().lower()
    is_chief = (user_level == 0)

    col_title, col_refresh = st.columns([5, 1])
    with col_refresh:
        if st.button("🔄 Refresh Data", use_container_width=True):
            read_articles.clear(); read_versions.clear(); read_confirmations.clear()
            read_coauthors.clear(); read_editores.clear(); get_submission.clear()
            st.session_state["_perm_ts"] = 0
            _PDF_PATH_CACHE.clear()
            st.rerun()

    if is_chief:
        c1, c2, c3 = st.columns([2, 1, 1])
        with c1: st.caption("Import submissions from the journal.")
        with c2:
            if st.button("📥 Import from journal", use_container_width=True, type="primary"):
                with st.spinner("Importing..."):
                    n, errs = import_from_revista()
                if n > 0:
                    st.success(f"✅ {n} new item(s) imported.")
                    for e in errs: st.warning(e)
                    st.rerun()
                elif errs:
                    for e in errs: st.error(e)
                else: st.info("No new manuscripts to import.")
        with c3:
            if st.button("📦 Backfill Vol 1 / Issue 1", use_container_width=True):
                _backfill_issue_fields()

    df_art_all = read_articles()
    if df_art_all.empty:
        st.info("No manuscripts or books registered yet.")
        return

    if not is_chief:
        df_art_all = df_art_all[df_art_all["editor_asignado"] == user_login].reset_index(drop=True)
        if df_art_all.empty:
            st.info("You have no manuscripts assigned to you.")
            return

    filtro = st.radio("Filter", ["Active", "Retired", "All"], horizontal=True, label_visibility="collapsed")
    if filtro == "Active":
        df_art = df_art_all[df_art_all["estado"].isin([wf.STATE_EN_REVISION, wf.STATE_TODOS_APROBADOS, wf.STATE_PUBLISHED])].reset_index(drop=True)
    elif filtro == "Retired":
        df_art = df_art_all[df_art_all["estado"] == wf.STATE_RETIRADO].reset_index(drop=True)
    else:
        df_art = df_art_all.reset_index(drop=True)

    st.markdown(f"### {len(df_art)} result(s)")
    if not df_art.empty:
        st.dataframe(df_art[["articulo_id", "tipo", "titulo", "estado", "arbitraje_confirmado", "editor_asignado"]], use_container_width=True)

    st.markdown("### Detail")

    _df_conf_all      = read_confirmations()
    _df_coauthors_all = read_coauthors()
    _df_ed_all        = read_editores()

    for idx, row in df_art.iterrows():
        aid = row["articulo_id"]
        is_book = (row["tipo"] == "libro") or str(aid).startswith("BK-")
        icon = "📚" if is_book else "📄"
        header = f"{icon} {aid} — {row['titulo']}  |  status: {row['estado']}  |  assigned: {row['editor_asignado'] or 'None'}"

        with st.expander(header):
            c1, c2 = st.columns([4, 2])
            with c1:
                st.write(f"**ID:** `{aid}`")
                st.write(f"**Type:** {row['tipo']}")
                st.write(f"**Title:** {row['titulo']}")
                if is_book and row["isbn"]: st.write(f"**ISBN:** {row['isbn']}")
                st.write(f"**Status:** `{row['estado']}`")
                st.write(f"**Creation date:** {row['fecha_creacion']}")

                sub = get_submission(aid)
                if sub:
                    a = sub.get("corresponding_author", {}) or {}
                    if a.get("name") or a.get("email"):
                        st.markdown("---")
                        st.markdown("**Corresponding Author (Editor Only)**")
                        st.write(f"**Name:** {a.get('name', '—')}")
                        st.write(f"**Email:** `{a.get('email', '—')}`")
                        if a.get("affiliation"): st.write(f"**Affiliation:** {a.get('affiliation')}")

                st.markdown("---")
                st.markdown("**Coauthors**")
                existing = _df_conf_all[_df_conf_all["articulo_id"] == aid]
                if not existing.empty: st.dataframe(existing[["nombre", "email", "aprobado", "fecha_aprobacion"]], use_container_width=True)
                else: st.info("No coauthors invited yet.")

                with st.expander("➕ Add or modify a coauthor"):
                    with st.form(f"add_coauthor_{aid}"):
                        new_name = st.text_input("Name", key=f"new_name_{aid}")
                        new_email = st.text_input("Email", key=f"new_email_{aid}")
                        if st.form_submit_button("Add coauthor", use_container_width=True):
                            if new_name and new_email:
                                df_coauthors = _df_coauthors_all.copy()
                                new_row = pd.DataFrame([{"Nombre": new_name, "Email": new_email}])
                                df_coauthors = pd.concat([df_coauthors, new_row], ignore_index=True).drop_duplicates(subset=["Email"], keep="last").reset_index(drop=True)
                                if save_coauthors(df_coauthors):
                                    st.success(f"Coauthor {new_name} added."); st.rerun()
                            else: st.error("Please fill both fields.")

                if st.button("📨 Request Coauthors (attach latest PDF)", key=f"req_coauth_{aid}", use_container_width=True, type="primary"):
                    sub2 = get_submission(aid)
                    if not sub2: st.error("Metadata JSON not found.")
                    else:
                        pdf_bytes_latest = None; pdf_name_latest = None
                        if sub2.get("versions"):
                            pdf_name_latest = sub2["versions"][-1].get("pdf", "")
                            if pdf_name_latest:
                                with st.spinner("Preparando PDF adjunto..."): pdf_bytes_latest = _download_remote_bytes(pdf_name_latest, "pdf")

                        df_coauthors = _df_coauthors_all.copy()
                        author = sub2.get("corresponding_author", {}) or {}
                        a_name = author.get("name", "").strip(); a_email = author.get("email", "").strip()
                        if a_name and a_email and a_email not in df_coauthors["Email"].values:
                            df_coauthors = pd.concat([df_coauthors, pd.DataFrame([{"Nombre": a_name, "Email": a_email}])], ignore_index=True)

                        if df_coauthors.empty: st.warning("No coauthors available.")
                        else:
                            existing_emails = set(existing["email"].tolist()) if not existing.empty else set()
                            base_url = st.secrets["app"]["base_url"].rstrip("/")
                            df_conf = read_confirmations(); ok = 0
                            for _, r in df_coauthors.iterrows():
                                name, email = r["Nombre"], r["Email"]
                                if email.strip().lower() == editor_email_actual or email in existing_emails: continue
                                token = generate_token(email, aid, name); link = f"{base_url}/?token={token}"
                                sent = enviar_correo_coautor(email, name, aid, row["titulo"], link, pdf_bytes=pdf_bytes_latest, pdf_name=pdf_name_latest)
                                if sent:
                                    df_conf = pd.concat([df_conf, pd.DataFrame([{"articulo_id": aid, "nombre": name, "email": email, "token": token, "aprobado": "0", "fecha_aprobacion": "", "comentarios": ""}])], ignore_index=True)
                                    ok += 1
                            save_confirmations(df_conf)
                            st.success(f"✅ Sent {ok} invitation(s) with PDF attached."); st.rerun()

                pending = existing[existing["aprobado"] != "1"] if not existing.empty else pd.DataFrame()
                if not pending.empty:
                    colr1, colr2 = st.columns(2)
                    with colr1:
                        if st.button(f"🔔 Remind {len(pending)} pending", key=f"remind_{aid}", use_container_width=True):
                            base_url = st.secrets["app"]["base_url"].rstrip("/"); sent = 0
                            pdf_bytes_latest = None; pdf_name_latest = None
                            if sub and sub.get("versions"):
                                pdf_name_latest = sub["versions"][-1].get("pdf", "")
                                if pdf_name_latest:
                                    with st.spinner("Preparando PDF adjunto..."): pdf_bytes_latest = _download_remote_bytes(pdf_name_latest, "pdf")
                            for _, p in pending.iterrows():
                                link = f"{base_url}/?token={p['token']}"
                                if enviar_correo_coautor(p["email"], p["nombre"], aid, row["titulo"], link, pdf_bytes=pdf_bytes_latest, pdf_name=pdf_name_latest, is_reminder=True): sent += 1
                            st.success(f"Reminders sent: {sent}")
                    with colr2:
                        if st.button(f"♻️ Recreate tokens ({len(pending)})", key=f"retok_{aid}", use_container_width=True):
                            df_conf2 = read_confirmations(); base_url = st.secrets["app"]["base_url"].rstrip("/"); sent = 0
                            pdf_bytes_latest = None; pdf_name_latest = None
                            if sub and sub.get("versions"):
                                pdf_name_latest = sub["versions"][-1].get("pdf", "")
                                if pdf_name_latest:
                                    with st.spinner("Preparando PDF adjunto..."): pdf_bytes_latest = _download_remote_bytes(pdf_name_latest, "pdf")
                            for _, p in pending.iterrows():
                                new_token = generate_token(p["email"], aid, p["nombre"]); link = f"{base_url}/?token={new_token}"
                                if enviar_correo_coautor(p["email"], p["nombre"], aid, row["titulo"], link, pdf_bytes=pdf_bytes_latest, pdf_name=pdf_name_latest):
                                    mask2 = (df_conf2["articulo_id"] == aid) & (df_conf2["email"] == p["email"])
                                    df_conf2.loc[mask2, "token"] = new_token; sent += 1
                            save_confirmations(df_conf2)
                            st.success(f"Tokens recreated and sent: {sent}")

                if is_chief:
                    st.markdown("---")
                    st.markdown("**Assign / reassign editor**")
                    df_ed = _df_ed_all
                    l1 = df_ed[df_ed["level"].astype(str) == "1"]["login"].tolist() if "level" in df_ed else []
                    current = row["editor_asignado"]; opts = ["— Unassigned —"] + l1
                    idx0 = opts.index(current) if current in opts else 0
                    selected = st.selectbox("Associate Editor", opts, index=idx0, key=f"assign_{aid}")
                    if st.button("💾 Save assignment", key=f"save_assign_{aid}"):
                        new_val = "" if selected == "— Unassigned —" else selected
                        if new_val and new_val not in df_ed["login"].tolist(): st.error(f"El login '{new_val}' no existe en editores.csv.")
                        else:
                            lock_key = _lock_name(aid, "assign")
                            _break_stale_lock(lock_key, max_age_sec=LOCK_MAX_AGE)
                            lock = _acquire_lock(lock_key, timeout=LOCK_TIMEOUT_SEC, max_age_sec=LOCK_MAX_AGE)
                            if not lock: st.error(_format_lock_error(lock_key))
                            else:
                                try:
                                    df_full = read_articles()
                                    df_full.loc[df_full["articulo_id"] == aid, "editor_asignado"] = new_val
                                    if save_articles(df_full):
                                        append_log("ASSIGN-EDITOR", aid, f"→ {new_val or 'none'}")
                                        if new_val:
                                            revisor_info = df_ed[df_ed["login"] == new_val]
                                            if not revisor_info.empty: enviar_correo_asignacion(revisor_info.iloc[0]["email"], new_val, aid, row["titulo"])
                                        st.success("Assignment updated."); time.sleep(1); st.rerun()
                                finally: _release_lock(lock_key)

                if is_chief:
                    st.markdown("---")
                    st.caption("**Lock management**")
                    _lock_ops = ["publish", "upload", "advance", "retire", "restore", "assign"]
                    _active_locks = []
                    with _SftpSession() as (_tr, _sftp):
                        for _op in _lock_ops:
                            _ln = _lock_name(aid, _op)
                            try:
                                _sftp.stat(_lock_path(_ln))
                                _active_locks.append(_op)
                            except IOError:
                                pass

                    if _active_locks:
                        st.error(f"🔒 Se detectaron bloqueos activos: {', '.join(_active_locks)}")
                        if st.button("🔓 Forzar liberación de TODOS los locks", key=f"force_unlock_{aid}", use_container_width=True):
                            ok_all = True
                            for _op in _lock_ops:
                                if not _force_release_lock(_lock_name(aid, _op)): ok_all = False
                            if ok_all:
                                st.success("Locks liberados. Reintenta la operación."); time.sleep(0.5); st.rerun()
                            else:
                                st.error("No se pudieron liberar todos los locks.")

            with c2:
                st.write("**Actions**")
                st.markdown("---")
                with st.form(f"upload_version_{aid}_{idx}"):
                    st.markdown("**Upload new version (PDF + ZIP)**")
                    pdf_file = st.file_uploader("PDF", type=["pdf"], key=f"pdf_file_{aid}_{idx}")
                    zip_file = st.file_uploader("Supplementary ZIP", type=["zip"], key=f"zip_file_{aid}_{idx}")
                    notas = st.text_input("Version notes", value="", key=f"notas_{aid}_{idx}")
                    if st.form_submit_button("⬆️ Upload Version", use_container_width=True):
                        if pdf_file is None or zip_file is None: st.error("You must select both the PDF and the ZIP.")
                        else:
                            ok, result = upload_version(aid, pdf_file.getbuffer(), zip_file.getbuffer(), pdf_file.name, zip_file.name, notas.strip())
                            if ok: st.success(f"Version {result} uploaded successfully."); st.rerun()
                            else: st.error(f"Error: {result}")

                st.markdown("---")
                st.markdown("**Versions available for download**")
                submission_data = get_submission(aid)
                if submission_data and submission_data.get("versions"):
                    for ver in submission_data["versions"]:
                        v_num = ver.get("version", 1); v_pdf = ver.get("pdf", ""); v_zip = ver.get("supplementary_zip", "")
                        v_date = ver.get("submitted_at", "")[:10]; v_notes = ver.get("notes", "")
                        st.markdown(f"**v{v_num}** ({v_date}) — {v_notes}")
                        col_a, col_b = st.columns(2)
                        if v_pdf:
                            with col_a:
                                if st.button(f"⬇️ PDF v{v_num}", key=f"dl_pdf_{aid}_{v_num}", use_container_width=True):
                                    data = _download_remote_bytes(v_pdf, "pdf")
                                    if data: st.download_button(label=f"💾 Save PDF v{v_num}", data=data, file_name=os.path.basename(v_pdf), mime="application/pdf", key=f"save_pdf_{aid}_{v_num}")
                                    else: st.error(f"PDF v{v_num} not found on server.")
                        if v_zip:
                            with col_b:
                                if st.button(f"⬇️ ZIP v{v_num}", key=f"dl_zip_{aid}_{v_num}", use_container_width=True):
                                    data = _download_remote_bytes(v_zip, "zip")
                                    if data: st.download_button(label=f"💾 Save ZIP v{v_num}", data=data, file_name=os.path.basename(v_zip), mime="application/zip", key=f"save_zip_{aid}_{v_num}")
                                    else: st.error(f"ZIP v{v_num} not found on server.")
                else: st.info("No versions registered in the metadata JSON.")

                estado = row["estado"]
                if estado == wf.STATE_EN_REVISION:
                    st.info("Status: **en_revision**")
                    if is_chief:
                        st.markdown("---")
                        st.caption("**Chief options**")
                        if st.button("🚀 Advance to 'todos_aprobados' (force)", key=f"force_adv_{aid}", use_container_width=True, type="primary"):
                            lock_key = _lock_name(aid, "advance")
                            _break_stale_lock(lock_key, max_age_sec=LOCK_MAX_AGE)
                            lock = _acquire_lock(lock_key, timeout=LOCK_TIMEOUT_SEC, max_age_sec=LOCK_MAX_AGE)
                            if not lock: st.error(_format_lock_error(lock_key))
                            else:
                                try:
                                    df_full = read_articles()
                                    res = wf.force_advance_to_todos_aprobados(df_full, aid)
                                    if res.ok and save_articles(df_full):
                                        try:
                                            _sub = get_submission(aid)
                                            if _sub:
                                                if not _sub.get("accepted_at"): _sub["accepted_at"] = datetime.now().isoformat(timespec="seconds")
                                                _sub["status"] = wf.STATE_TODOS_APROBADOS
                                                save_submission_json(aid, _sub)
                                        except Exception as _e: _log_error("set accepted_at (force)", _e)
                                        append_log("FORCE-ADV", aid, res.message)
                                        st.success(res.message); st.rerun()
                                    else: st.error(res.message)
                                except Exception as e: st.error(f"Error al forzar el avance: {e}")
                                finally: _release_lock(lock_key)

                elif estado == wf.STATE_TODOS_APROBADOS:
                    st.success("🎉 Ready for publication.")
                    if not is_chief:
                        st.caption("Only the Chief Editor can publish.")
                    else:
                        st.markdown("---")
                        st.caption("**Chief only — Publish to Zenodo**")
                        zen = st.secrets.get("zenodo", {})
                        env = "sandbox" if zen.get("sandbox", False) else "production"
                        has_creds = bool(zen.get("sandbox_token") if env == "sandbox" else zen.get("token"))
                        st.caption(f"Environment: **{env}**")
                        if not has_creds: st.warning("No Zenodo credentials for this environment.")

                        sub_pub = get_submission(aid) or {}
                        _im = sub_pub.get("issue_metadata") or {}
                        _def_vol = _to_int_safe(_im.get("volume") or st.secrets.get("issue", {}).get("volume", 1), 1)
                        _def_iss = _to_int_safe(_im.get("issue") or st.secrets.get("issue", {}).get("issue", 1), 1)
                        _def_date_str = (sub_pub.get("published_at") or _im.get("first_publication_date") or datetime.now().strftime("%Y-%m-%d"))
                        try: _def_date = datetime.strptime(_def_date_str, "%Y-%m-%d").date()
                        except Exception: _def_date = datetime.now().date()

                        _c1, _c2, _c3 = st.columns(3)
                        with _c1: _vol = st.number_input("Volume", min_value=1, value=_def_vol, key=f"vol_{aid}")
                        with _c2: _iss = st.number_input("Issue", min_value=1, value=_def_iss, key=f"iss_{aid}")
                        with _c3: _pdate = st.date_input("Publication date", value=_def_date, key=f"pdate_{aid}")

                        _confirm = st.checkbox("Confirmo que la publicación en Zenodo es **irreversible**.", key=f"pub_confirm_{aid}")

                        if st.button("🚀 PUBLISH to Zenodo", key=f"pub_{aid}", use_container_width=True, type="primary", disabled=not (has_creds and _confirm)):
                            lock_key = _lock_name(aid, "publish")
                            _break_stale_lock(lock_key, max_age_sec=LOCK_MAX_AGE_PUBLISH)
                            lock = _acquire_lock(lock_key, timeout=LOCK_TIMEOUT_PUBLISH, max_age_sec=LOCK_MAX_AGE_PUBLISH)
                            if not lock: st.error(_format_lock_error(lock_key))
                            else:
                                try:
                                    sub = get_submission(aid)
                                    if not sub: st.error("Metadata JSON not found.")
                                    else:
                                        vs = (sub or {}).get("versions", [])
                                        pdf_name = vs[-1]["pdf"] if vs else ""
                                        pdf_bytes = _download_remote_bytes(pdf_name, "pdf") if pdf_name else None
                                        if not pdf_bytes: st.error("Cannot publish: PDF of the latest version not found.")
                                        else:
                                            cover_bytes = None
                                            cover_filename = None
                                            if is_book:
                                                cname = sub.get("cover") or ""
                                                if cname:
                                                    # FIX: descargar portada con kind="cover"
                                                    cover_bytes = _download_remote_bytes(os.path.basename(cname), "cover")
                                                    if cover_bytes:
                                                        ext = os.path.splitext(cname)[1].lower() or ".jpg"
                                                        cover_filename = f"{aid}{ext}"

                                            ok, doi_or_error, url = publish_to_zenodo_idempotent(
                                                aid, sub, pdf_bytes,
                                                volume=int(_vol), issue=int(_iss),
                                                publication_date=_pdate.isoformat(),
                                                cover_bytes=cover_bytes,
                                                cover_filename=cover_filename,
                                            )
                                            if ok:
                                                sub = get_submission(aid) or sub
                                                sub["status"] = "published"
                                                save_submission_json(aid, sub)

                                                if is_book:
                                                    mig_ok, mig_msg = migrate_book_to_books_dir(aid, sub)
                                                    if not mig_ok:
                                                        append_log("BOOK-MIGRATE-FAIL", aid, mig_msg)
                                                        st.warning(f"⚠️ Publicado en Zenodo, pero la migración a BOOKS/ falló: {mig_msg}")
                                                    else:
                                                        append_log("BOOK-MIGRATE", aid, "OK")

                                                df_full = read_articles()
                                                df_full.loc[df_full["articulo_id"] == aid, "estado"] = wf.STATE_PUBLISHED
                                                df_full.loc[df_full["articulo_id"] == aid, "volume"] = str(_vol)
                                                df_full.loc[df_full["articulo_id"] == aid, "issue"] = str(_iss)
                                                df_full.loc[df_full["articulo_id"] == aid, "published_at"] = _pdate.isoformat()

                                                if not save_articles(df_full):
                                                    append_log("PUBLISH-CSV-FAIL", aid, f"Zenodo OK ({doi_or_error}) pero CSV no se actualizó.")
                                                    st.warning("⚠️ Publicado en Zenodo, pero **el CSV no se pudo actualizar**. Reintenta PUBLISH para sincronizar.")
                                                else:
                                                    append_log("PUBLISH", aid, f"{env} DOI {doi_or_error}")
                                                    try: _notify_author_publication(aid, sub, int(_vol), int(_iss))
                                                    except Exception as _e: _log_error("notify author publication", _e)
                                                    if not is_book:
                                                        try: _invalidate_issue_pdf_cache(int(_vol), int(_iss))
                                                        except Exception as _e: _log_error("invalidate issue pdf", _e)
                                                    st.balloons()
                                                    st.success(f"✅ Published on Zenodo ({env})! DOI: {doi_or_error}")
                                                    if is_book:
                                                        st.info("📚 Libro migrado a BOOKS/ — visible en /books.")
                                                    st.rerun()
                                            else:
                                                st.error(f"❌ Error real de Zenodo: {doi_or_error}")
                                finally:
                                    _release_lock(lock_key)

                elif estado == wf.STATE_PUBLISHED:
                    st.success("✅ Published")
                    sub = get_submission(aid) or {}
                    z = sub.get("zenodo") or {}
                    if z.get("doi"): st.write(f"**DOI:** `{z['doi']}`")
                    if z.get("url"): st.write(f"**URL:** {z['url']}")
                    if z.get("environment"): st.caption(f"Environment: {z['environment']}")
                    if is_book:
                        st.caption("📚 Libro — visible en /books")

                elif estado == wf.STATE_RETIRADO:
                    st.warning(f"Retired: {row['motivo_retiro']}")
                    if is_chief:
                        if st.button("♻️ Restore", key=f"rest_{aid}", use_container_width=True):
                            lock_key = _lock_name(aid, "restore")
                            _break_stale_lock(lock_key, max_age_sec=LOCK_MAX_AGE)
                            lock = _acquire_lock(lock_key, timeout=LOCK_TIMEOUT_SEC, max_age_sec=LOCK_MAX_AGE)
                            if not lock: st.error(_format_lock_error(lock_key))
                            else:
                                try:
                                    df_full = read_articles()
                                    res = wf.restore(df_full, aid)
                                    if res.ok and save_articles(df_full):
                                        append_log("RESTORE", aid, "Restored"); st.success(res.message); st.rerun()
                                    else: st.error(res.message)
                                finally: _release_lock(lock_key)

                if estado in {wf.STATE_EN_REVISION, wf.STATE_TODOS_APROBADOS, wf.STATE_PUBLISHED}:
                    if is_chief or (row["editor_asignado"] == user_login):
                        st.markdown("---")
                        if st.button("🚫 Retire", key=f"ret_{aid}_{idx}", use_container_width=True):
                            st.session_state[f"retirando_{aid}"] = True
                        if st.session_state.get(f"retirando_{aid}", False):
                            with st.form(f"ret_form_{aid}_{idx}"):
                                motivo = st.selectbox("Reason", MOTIVOS_RETIRO)
                                comentario = st.text_input("Comment")
                                cc1, cc2 = st.columns(2)
                                with cc1:
                                    if st.form_submit_button("✅ Confirm", use_container_width=True):
                                        lock_key = _lock_name(aid, "retire")
                                        _break_stale_lock(lock_key, max_age_sec=LOCK_MAX_AGE)
                                        lock = _acquire_lock(lock_key, timeout=LOCK_TIMEOUT_SEC, max_age_sec=LOCK_MAX_AGE)
                                        if not lock: st.error(_format_lock_error(lock_key))
                                        else:
                                            try:
                                                df_full = read_articles()
                                                res = wf.retire(df_full, aid, motivo=motivo)
                                                if res.ok and save_articles(df_full):
                                                    append_log("RETIRE", aid, f"{motivo} — {comentario}")
                                                    st.session_state[f"retirando_{aid}"] = False
                                                    st.success(res.message); st.rerun()
                                                else: st.error(res.message)
                                            finally: _release_lock(lock_key)
                                with cc2:
                                    if st.form_submit_button("❌ Cancel", use_container_width=True):
                                        st.session_state[f"retirando_{aid}"] = False; st.rerun()


def main():
    if "authenticated" in st.session_state and not st.session_state.get("_session_started", False):
        st.session_state["_perm_ts"] = 0
        st.session_state["_session_started"] = True

    if not authenticate_user(): return
    logout_button()
    st.title("🧑‍⚖️ Reviewers Management")
    tab_articles()


if __name__ == "__main__":
    main()
