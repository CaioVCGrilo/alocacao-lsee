"""Servidor HTTP e API REST com separação estrita entre rotas públicas e administrativas."""

from __future__ import annotations

import base64
import contextvars
import hashlib
import json
import mimetypes
import os
import re
import secrets
import threading
import time
import traceback
import unicodedata
import webbrowser
from datetime import date, datetime, timedelta, timezone
from http import HTTPStatus
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

from flask import Flask, Response, request

from .access_term_doc import build_access_term_pdf
from .auth import (
    authenticate_admin_user,
    create_session_token,
    extract_session_from_headers,
    hash_password,
    is_secure_cookie_env,
    normalize_nusp,
    parse_session_token,
    set_admin_user_password,
    verify_admin_login,
    verify_admin_user_password,
    verify_session_token,
)
from .config import DEFAULT_XLSX_PATH, SESSION_COOKIE_NAME, SESSION_TTL_SECONDS, STATIC_DIR
from .db import DEFAULT_USAGE_RULES, db_session, ensure_default_map_stations
from .importer import import_xlsx_into_db
from .labels import build_labels_docx, build_labels_pdf, normalize_label_pages
from .network_excel import build_network_xlsx, parse_network_xlsx
from .patrimonies_io import (
    build_patrimonies_csv,
    diff_and_upsert_patrimonies,
    merge_patrimony_batches,
    parse_brl_currency,
    parse_date_to_iso,
    parse_patrimonies_csv,
)
from .requests_doc import (
    build_request_docx,
    build_request_pdf,
    incorporate_material_request,
    normalize_material_request,
)
from .scoring import build_score_summary, compute_state, simulate_upgrade


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _today_str() -> str:
    return date.today().strftime("%Y-%m-%d")


def _public_person_label(nome: str, id_pessoa: str, anonymize: bool) -> str:
    if not anonymize:
        return nome
    if id_pessoa:
        return id_pessoa
    parts = [p[0].upper() + "." for p in (nome or "").split() if p]
    return " ".join(parts) if parts else "Membro"


_CURRENT_ADMIN_ACTOR: contextvars.ContextVar[str] = contextvars.ContextVar("_CURRENT_ADMIN_ACTOR", default="")
ONLINE_SESSION_TTL_SECONDS = 75
SERVER_CACHE_TTL_SECONDS = 60.0
_SERVER_CACHE_LOCK = threading.Lock()
_SERVER_CACHE: Dict[str, Tuple[float, Any]] = {}
_DISMISSAL_CHECK_LOCK = threading.Lock()
_LAST_DISMISSAL_CHECK_TS = 0.0


class _RateLimitError(Exception):
    """Exceção lançada quando o limite de tentativas de autenticação é excedido."""


def _server_cache_get(key: str) -> Optional[Any]:
    now = time.monotonic()
    with _SERVER_CACHE_LOCK:
        entry = _SERVER_CACHE.get(key)
        if not entry:
            return None
        expires_at, val = entry
        if now >= expires_at:
            _SERVER_CACHE.pop(key, None)
            return None
        return val


def _server_cache_set(key: str, value: Any, ttl: float = SERVER_CACHE_TTL_SECONDS) -> None:
    with _SERVER_CACHE_LOCK:
        _SERVER_CACHE[key] = (time.monotonic() + ttl, value)


def _server_cache_clear() -> None:
    with _SERVER_CACHE_LOCK:
        _SERVER_CACHE.clear()


def _client_ip_hash() -> str:
    fwd = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    raw_ip = fwd or (request.remote_addr or "local")
    return hashlib.sha256(raw_ip.encode("utf-8")).hexdigest()[:16]


def _enforce_auth_rate_limit(conn: Any, ip_hash: str) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    row = conn.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM audit_log
        WHERE action IN ('ADMIN_LOGIN_FAILED', 'ADMIN_LOGIN_INACTIVE')
          AND timestamp >= ?
          AND details LIKE ?
        """,
        (cutoff, f"%[ip:{ip_hash}]%"),
    ).fetchone()
    if int((row["cnt"] if row else 0) or 0) >= 8:
        raise _RateLimitError("Muitas tentativas seguidas. Aguarde 5 minutos antes de tentar novamente.")
ALLOWED_ADMIN_TABS = {
    "dashboard",
    "computadores",
    "mapa",
    "simulador",
    "criterios",
    "pessoas",
    "alocacoes",
    "monitores",
    "patrimonios",
    "etiquetas",
    "rede",
    "controlid",
    "solicitacoes",
    "parametros",
}

PERMISSION_TABS = [
    ("computadores", "Computadores (Editar)"),
    ("mapa", "Mapa do LSEE (Editar)"),
    ("criterios", "Critérios"),
    ("pessoas", "Pessoas"),
    ("alocacoes", "Alocações / Simulador"),
    ("monitores", "Monitores"),
    ("patrimonios", "Patrimônios"),
    ("etiquetas", "Etiquetas"),
    ("rede", "Rede"),
    ("controlid", "Controle de Acesso (Control iD)"),
    ("solicitacoes", "Solicitações"),
    ("parametros", "Parâmetros & Log / ADMs"),
]
PERMISSION_TAB_KEYS = frozenset(k for k, _ in PERMISSION_TABS)


def _parse_permissions_json(raw: Any) -> Optional[list[str]]:
    """None = acesso total; lista = abas permitidas."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        parsed = json.loads(s)
    except Exception:
        return None
    if not isinstance(parsed, list):
        return None
    seen: set[str] = set()
    out: list[str] = []
    for item in parsed:
        k = str(item or "").strip()
        if k in PERMISSION_TAB_KEYS and k not in seen:
            seen.add(k)
            out.append(k)
    return out


def _serialize_permissions(val: Any) -> Optional[str]:
    if val is None or val == "*":
        return None
    if not isinstance(val, list):
        raise ValueError("Lista de permissões inválida.")
    cleaned = [str(x).strip() for x in val if str(x).strip() in PERMISSION_TAB_KEYS]
    if len(cleaned) == len(PERMISSION_TAB_KEYS):
        return None
    return json.dumps(cleaned, ensure_ascii=False)


def _required_tab_for_admin_route(method: str, path: str, current_uid: int) -> Optional[str]:
    """Retorna a aba necessária para acessar uma rota /api/admin/*, ou None se liberada a qualquer ADM."""
    if path.startswith("/api/admin/collab"):
        return None
    if path.startswith("/api/admin/dismissals/"):
        return None
    if path.startswith("/api/admin/users/") and path.endswith("/dismiss"):
        return None
    if method == "PUT" and path.startswith("/api/admin/users/"):
        try:
            target_uid = int(path.split("/")[4])
            if target_uid == current_uid:
                return None
        except Exception:
            pass
    if path.startswith("/api/admin/computers"):
        return "computadores"
    if path.startswith("/api/admin/map"):
        return "mapa"
    if path.startswith("/api/admin/categories") or path.startswith("/api/admin/processors"):
        return "criterios"
    if path.startswith("/api/admin/people"):
        return "pessoas"
    if (
        path.startswith("/api/admin/allocations")
        or path.startswith("/api/admin/simulator")
        or path.startswith("/api/admin/decisions")
        or path == "/api/admin/release-tutorial"
    ):
        return "alocacoes"
    if path.startswith("/api/admin/monitors"):
        return "monitores"
    if path.startswith("/api/admin/patrimonies"):
        return "patrimonios"
    if path.startswith("/api/admin/labels"):
        return "etiquetas"
    if path.startswith("/api/admin/network"):
        return "rede"
    if path.startswith("/api/admin/controlid"):
        return "controlid"
    if path.startswith("/api/admin/requests"):
        return "solicitacoes"
    if (
        path.startswith("/api/admin/params")
        or path.startswith("/api/admin/audit")
        or path.startswith("/api/admin/users")
        or path == "/api/admin/usage-rules"
        or path == "/api/admin/reimport"
    ):
        return "parametros"
    return "parametros"


def _log_audit(
    conn: Any,
    action: str,
    target: str = "",
    details: str = "",
    actor: Optional[str] = None,
) -> None:
    who = actor if actor is not None else (_CURRENT_ADMIN_ACTOR.get() or "")
    conn.execute(
        "INSERT INTO audit_log(timestamp, action, target, details, actor) VALUES (?, ?, ?, ?, ?)",
        (_now_iso(), action, target, details, who),
    )


def _needs_admin_bootstrap(conn: Any) -> bool:
    row = conn.execute("SELECT COUNT(*) AS cnt FROM admin_users").fetchone()
    return (int(row["cnt"] or 0) if row is not None else 0) == 0


def _get_public_responsibles(conn: Any) -> list[str]:
    rows = conn.execute(
        "SELECT nome FROM admin_users WHERE is_active = 1 ORDER BY nome ASC, id ASC"
    ).fetchall()
    return [str(r["nome"]).strip() for r in rows if (r["nome"] or "").strip()]


def _resolve_session_claims(conn: Any, claims: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not claims:
        return None
    uid = int(claims.get("uid") or 0)
    sid = str(claims.get("sid") or "").strip()
    if uid <= 0 or not sid:
        return None

    _expire_overdue_dismissals(conn)
    user_row = conn.execute(
        "SELECT id, numero_usp, nome, is_active, permissions_json FROM admin_users WHERE id = ?",
        (uid,),
    ).fetchone()
    if not user_row or not int(user_row["is_active"] or 0):
        return None
    sess_row = conn.execute(
        "SELECT logged_out_at FROM admin_sessions WHERE session_id = ? AND user_id = ?",
        (sid, uid),
    ).fetchone()
    if not sess_row or (sess_row["logged_out_at"] or "").strip():
        return None
    nusp = str(user_row["numero_usp"] or "")
    nome = str(user_row["nome"] or "")
    return {
        "uid": int(user_row["id"]),
        "nusp": nusp,
        "nome": nome,
        "sid": sid,
        "permissions": _parse_permissions_json(user_row["permissions_json"]),
        "actor_label": f"{nome} ({nusp})" if nusp else nome,
    }


def _touch_admin_session(conn: Any, admin_info: Dict[str, Any], active_tab: str = "") -> None:
    sid = str(admin_info.get("sid") or "")
    if not sid:
        return
    now = _now_iso()
    tab = active_tab.strip() if active_tab and active_tab.strip() in ALLOWED_ADMIN_TABS else ""
    if tab:
        conn.execute(
            """
            UPDATE admin_sessions
            SET last_seen_at = ?, active_tab = ?
            WHERE session_id = ? AND (logged_out_at IS NULL OR logged_out_at = '')
            """,
            (now, tab, sid),
        )
    else:
        conn.execute(
            """
            UPDATE admin_sessions
            SET last_seen_at = ?
            WHERE session_id = ? AND (logged_out_at IS NULL OR logged_out_at = '')
            """,
            (now, sid),
        )


def _perform_admin_login(
    conn: Any,
    body: Dict[str, Any],
    ip_hash: str = "",
) -> Tuple[int, Dict[str, Any], Optional[str]]:
    _expire_overdue_dismissals(conn)
    nusp_raw = body.get("numero_usp", "")
    bootstrap_name = str(body.get("nome") or "").strip()
    pw = str(body.get("password") or "")
    active_tab = str(body.get("active_tab") or "dashboard").strip()
    if active_tab not in ALLOWED_ADMIN_TABS:
        active_tab = "dashboard"

    ip_tag = f" [ip:{ip_hash}]" if ip_hash else ""
    user, err_msg, code = authenticate_admin_user(conn, nusp_raw, pw, bootstrap_name)
    if not user:
        clean_nusp = normalize_nusp(nusp_raw)
        if code == "INACTIVE_NUSP" and clean_nusp:
            inactive_u = conn.execute(
                "SELECT id, numero_usp, nome FROM admin_users WHERE numero_usp = ?",
                (clean_nusp,),
            ).fetchone()
            pending_ret = None
            if inactive_u:
                pending_ret = conn.execute(
                    """
                    SELECT id, target_user_id, target_numero_usp, target_nome,
                           requested_by_user_id, requested_by_nome, reason,
                           COALESCE(request_type, 'dismissal') AS request_type,
                           status, created_at, expires_at, responded_at
                    FROM admin_dismissal_requests
                    WHERE target_user_id = ?
                      AND COALESCE(request_type, 'dismissal') = 'reactivation'
                      AND status = 'pending'
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (int(inactive_u["id"]),),
                ).fetchone()
            _log_audit(
                conn,
                "ADMIN_LOGIN_INACTIVE",
                f"NUSP {clean_nusp}",
                f"Tentativa de login com conta administrativa desativada{ip_tag}",
                actor=f"{inactive_u['nome']} ({clean_nusp})" if inactive_u else clean_nusp,
            )
            return (
                HTTPStatus.FORBIDDEN,
                {
                    "error": err_msg,
                    "needs_bootstrap": False,
                    "code": "ADMIN_REACTIVATION_REQUIRED",
                    "numero_usp": clean_nusp,
                    "nome": inactive_u["nome"] if inactive_u else "",
                    "pending_return": _format_dismissal_row(pending_ret) if pending_ret else None,
                },
                None,
            )
        actor = clean_nusp or "Não identificado"
        _log_audit(conn, "ADMIN_LOGIN_FAILED", clean_nusp or "auth", f"{code}: {err_msg}{ip_tag}", actor=actor)
        return (
            HTTPStatus.UNAUTHORIZED,
            {"error": err_msg, "needs_bootstrap": _needs_admin_bootstrap(conn), "code": code},
            None,
        )

    sid = secrets.token_hex(16)
    now = _now_iso()
    conn.execute(
        """
        INSERT INTO admin_sessions(
            session_id, user_id, numero_usp, nome, active_tab, logged_in_at, last_seen_at, logged_out_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, '')
        """,
        (sid, user["id"], user["numero_usp"], user["nome"], active_tab, now, now),
    )
    actor_label = f"{user['nome']} ({user['numero_usp']})"
    login_note = "1º administrador cadastrado no bootstrap" if code == "BOOTSTRAP_OK" else "Sessão administrativa iniciada"
    _log_audit(conn, "ADMIN_LOGIN", f"NUSP {user['numero_usp']}", login_note, actor=actor_label)
    admin_info = {"uid": int(user["id"]), "nusp": user["numero_usp"], "nome": user["nome"], "sid": sid}
    token = create_session_token(admin_info)
    pending_dismissals = _get_pending_dismissals_for_user(conn, int(user["id"]))
    collab_payload = _get_collab_payload(conn, admin_info)
    responsibles = _get_public_responsibles(conn)
    return (
        HTTPStatus.OK,
        {
            "is_admin": True,
            "needs_bootstrap": False,
            "user": {
                "id": int(user["id"]),
                "numero_usp": user["numero_usp"],
                "nome": user["nome"],
                "session_id": sid,
            },
            "pending_dismissals": pending_dismissals,
            "collab": collab_payload,
            "responsibles": responsibles,
        },
        token,
    )


def _perform_admin_logout(conn: Any, raw_claims: Optional[Dict[str, Any]]) -> None:
    resolved = _resolve_session_claims(conn, raw_claims)
    sid = str((raw_claims or {}).get("sid") or "")
    if sid:
        conn.execute(
            "UPDATE admin_sessions SET logged_out_at = ? WHERE session_id = ?",
            (_now_iso(), sid),
        )
    if resolved:
        _log_audit(
            conn,
            "ADMIN_LOGOUT",
            f"NUSP {resolved['nusp']}" if resolved.get("nusp") else "auth",
            "Sessão administrativa encerrada",
            actor=resolved.get("actor_label") or "",
        )


def _get_collab_payload(conn: Any, admin_info: Dict[str, Any]) -> Dict[str, Any]:
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=ONLINE_SESSION_TTL_SECONDS)).isoformat()
    sess_rows = conn.execute(
        """
        SELECT session_id, user_id, numero_usp, nome, active_tab, last_seen_at
        FROM admin_sessions
        WHERE (logged_out_at IS NULL OR logged_out_at = '')
          AND last_seen_at >= ?
        ORDER BY last_seen_at DESC
        """,
        (cutoff,),
    ).fetchall()

    my_uid = int(admin_info.get("uid") or 0)
    my_sid = str(admin_info.get("sid") or "")
    seen_uids: set[int] = set()
    online_admins = []
    for r in sess_rows:
        uid = int(r["user_id"] or 0)
        if uid in seen_uids:
            continue
        seen_uids.add(uid)
        is_self = (bool(my_sid) and r["session_id"] == my_sid) or (my_uid > 0 and uid == my_uid)
        online_admins.append(
            {
                "user_id": uid,
                "numero_usp": r["numero_usp"] or "",
                "nome": r["nome"] or "",
                "active_tab": r["active_tab"] or "dashboard",
                "last_seen_at": r["last_seen_at"] or "",
                "is_self": is_self,
            }
        )

    other_online_count = sum(1 for item in online_admins if not item["is_self"])
    msg_rows = conn.execute(
        """
        SELECT id, user_id, numero_usp, author_name, message, created_at
        FROM admin_chat_messages
        ORDER BY id DESC
        LIMIT 60
        """
    ).fetchall()
    messages = [
        {
            "id": int(m["id"]),
            "user_id": int(m["user_id"] or 0),
            "numero_usp": m["numero_usp"] or "",
            "author_name": m["author_name"] or "",
            "message": m["message"] or "",
            "created_at": m["created_at"] or "",
            "is_self": (my_uid > 0 and int(m["user_id"] or 0) == my_uid),
        }
        for m in reversed(msg_rows)
    ]
    return {
        "online_admins": online_admins,
        "other_online_count": other_online_count,
        "messages": messages,
        "latest_message_id": int(messages[-1]["id"]) if messages else 0,
        "pending_dismissals": _get_pending_dismissals_for_user(conn, my_uid) if my_uid > 0 else [],
    }


def _expire_overdue_dismissals(conn: Any, force: bool = False) -> None:
    global _LAST_DISMISSAL_CHECK_TS
    now_mono = time.monotonic()
    if not force and (now_mono - _LAST_DISMISSAL_CHECK_TS) < 60.0:
        return
    with _DISMISSAL_CHECK_LOCK:
        now_mono = time.monotonic()
        if not force and (now_mono - _LAST_DISMISSAL_CHECK_TS) < 60.0:
            return
        _LAST_DISMISSAL_CHECK_TS = now_mono
    now = _now_iso()
    overdue = conn.execute(
        """
        SELECT id, target_user_id, target_numero_usp, target_nome,
               requested_by_user_id, requested_by_nome, reason,
               COALESCE(request_type, 'dismissal') AS request_type,
               expires_at
        FROM admin_dismissal_requests
        WHERE status = 'pending' AND expires_at != '' AND expires_at < ?
        ORDER BY id ASC
        """,
        (now,),
    ).fetchall()
    for r in overdue:
        d_id = int(r["id"])
        target_uid = int(r["target_user_id"])
        rtype = str(r["request_type"] or "dismissal").strip().lower()
        conn.execute(
            "UPDATE admin_dismissal_requests SET status = 'expired', responded_at = ? WHERE id = ?",
            (now, d_id),
        )
        if rtype == "dismissal":
            other_cnt = conn.execute(
                "SELECT COUNT(*) AS cnt FROM admin_users WHERE is_active = 1 AND id != ?",
                (target_uid,),
            ).fetchone()
            if int((other_cnt["cnt"] if other_cnt else 0) or 0) > 0:
                conn.execute("UPDATE admin_users SET is_active = 0 WHERE id = ?", (target_uid,))
                conn.execute(
                    "UPDATE admin_sessions SET logged_out_at = ? WHERE user_id = ? AND (logged_out_at IS NULL OR logged_out_at = '')",
                    (now, target_uid),
                )
                _log_audit(
                    conn,
                    "EXPIRE_DISMISSAL_DEACTIVATED",
                    f"NUSP {r['target_numero_usp']}",
                    f"7 dias sem resposta; {r['target_nome']} desativado automaticamente — Motivo: {r['reason']}",
                    actor="Sistema (7 dias)",
                )
            else:
                _log_audit(
                    conn,
                    "EXPIRE_ADMIN_DISMISSAL",
                    f"NUSP {r['target_numero_usp']}",
                    f"Expirada após 7 dias sem outro administrador ativo para manter o sistema ({r['target_nome']})",
                    actor="Sistema (7 dias)",
                )
        elif rtype == "resignation":
            _log_audit(
                conn,
                "EXPIRE_ADMIN_RESIGNATION",
                f"NUSP {r['target_numero_usp']}",
                f"Pedido voluntário de demissão de {r['target_nome']} expirou após 7 dias sem aprovação; acesso mantido",
                actor="Sistema (7 dias)",
            )


def _format_dismissal_row(r: Any) -> Dict[str, Any]:
    return {
        "id": int(r["id"]),
        "target_user_id": int(r["target_user_id"]),
        "target_numero_usp": r["target_numero_usp"] or "",
        "target_nome": r["target_nome"] or "",
        "requested_by_user_id": int(r["requested_by_user_id"] or 0),
        "requested_by_nome": r["requested_by_nome"] or "",
        "reason": r["reason"] or "",
        "request_type": str(r["request_type"] or "dismissal"),
        "status": r["status"] or "pending",
        "created_at": r["created_at"] or "",
        "expires_at": r["expires_at"] or "",
        "responded_at": r["responded_at"] or "",
    }


def _get_pending_dismissals_for_user(conn: Any, user_id: int) -> list[Dict[str, Any]]:
    if user_id <= 0:
        return []
    _expire_overdue_dismissals(conn)
    rows = conn.execute(
        """
        SELECT id, target_user_id, target_numero_usp, target_nome,
               requested_by_user_id, requested_by_nome, reason,
               COALESCE(request_type, 'dismissal') AS request_type,
               status, created_at, expires_at, responded_at
        FROM admin_dismissal_requests
        WHERE status = 'pending'
        ORDER BY id DESC
        """
    ).fetchall()
    out = []
    for r in rows:
        rtype = str(r["request_type"] or "dismissal").strip().lower()
        tid = int(r["target_user_id"])
        if rtype == "dismissal" and tid == user_id:
            out.append(_format_dismissal_row(r))
        elif rtype in ("resignation", "reactivation") and tid != user_id:
            out.append(_format_dismissal_row(r))
    return out


def _get_admin_users_payload(conn: Any) -> Dict[str, Any]:
    _expire_overdue_dismissals(conn, force=True)
    rows = conn.execute(
        """
        SELECT id, numero_usp, nome, is_active, permissions_json, created_at, created_by
        FROM admin_users
        ORDER BY is_active DESC, nome ASC, id ASC
        """
    ).fetchall()
    d_rows = conn.execute(
        """
        SELECT id, target_user_id, target_numero_usp, target_nome,
               requested_by_user_id, requested_by_nome, reason,
               COALESCE(request_type, 'dismissal') AS request_type,
               status, created_at, expires_at, responded_at
        FROM admin_dismissal_requests
        ORDER BY id DESC
        LIMIT 60
        """
    ).fetchall()
    dismissals = [_format_dismissal_row(r) for r in d_rows]
    pending_dismissal_by_target: Dict[int, Dict[str, Any]] = {}
    pending_resignation_by_target: Dict[int, Dict[str, Any]] = {}
    pending_reactivation_by_target: Dict[int, Dict[str, Any]] = {}
    for d in dismissals:
        if d["status"] != "pending":
            continue
        tid = d["target_user_id"]
        rtype = d["request_type"]
        if rtype == "dismissal" and tid not in pending_dismissal_by_target:
            pending_dismissal_by_target[tid] = d
        elif rtype == "resignation" and tid not in pending_resignation_by_target:
            pending_resignation_by_target[tid] = d
        elif rtype == "reactivation" and tid not in pending_reactivation_by_target:
            pending_reactivation_by_target[tid] = d
    return {
        "items": [
            {
                "id": int(r["id"]),
                "numero_usp": r["numero_usp"],
                "nome": r["nome"],
                "is_active": bool(int(r["is_active"] or 0)),
                "permissions": _parse_permissions_json(r["permissions_json"]),
                "created_at": r["created_at"] or "",
                "created_by": r["created_by"] or "",
                "pending_dismissal": pending_dismissal_by_target.get(int(r["id"])),
                "pending_resignation": pending_resignation_by_target.get(int(r["id"])),
                "pending_reactivation": pending_reactivation_by_target.get(int(r["id"])),
            }
            for r in rows
        ],
        "dismissals": dismissals,
        "permission_tabs": [{"key": k, "label": lbl} for k, lbl in PERMISSION_TABS],
    }


def _create_admin_user_record(conn: Any, body: Dict[str, Any], creator_label: str) -> Dict[str, Any]:
    nusp = normalize_nusp(body.get("numero_usp"))
    nome = " ".join(str(body.get("nome") or "").split())
    pw = str(body.get("password") or "")
    if len(nusp) < 4 or len(nusp) > 15:
        raise ValueError("Número USP inválido (informe de 4 a 15 dígitos).")
    if len(nome) < 2:
        raise ValueError("Informe o nome do administrador (ex.: Cleiton).")
    if len(pw) < 6:
        raise ValueError("Defina uma senha inicial com pelo menos 6 caracteres.")
    existing = conn.execute(
        "SELECT id FROM admin_users WHERE numero_usp = ?",
        (nusp,),
    ).fetchone()
    if existing:
        raise ValueError("Este Número USP já está cadastrado como administrador.")
    now = _now_iso()
    pw_hash = hash_password(pw)
    perms_json = _serialize_permissions(body.get("permissions"))
    cur = conn.execute(
        """
        INSERT INTO admin_users(numero_usp, nome, password_hash, password_updated_at, permissions_json, is_active, created_at, created_by)
        VALUES (?, ?, ?, ?, ?, 1, ?, ?)
        """,
        (nusp, nome, pw_hash, now, perms_json, now, creator_label),
    )
    _log_audit(conn, "CREATE_ADMIN_USER", f"NUSP {nusp}", nome)
    return {
        "ok": True,
        "item": {
            "id": int(cur.lastrowid),
            "numero_usp": nusp,
            "nome": nome,
            "is_active": True,
            "permissions": _parse_permissions_json(perms_json),
            "created_at": now,
            "created_by": creator_label,
        },
    }


def _update_admin_user_record(
    conn: Any,
    user_id: int,
    body: Dict[str, Any],
    current_uid: int = 0,
    can_manage_permissions: bool = False,
) -> Dict[str, Any]:
    row = conn.execute(
        "SELECT id, numero_usp, nome, COALESCE(password_hash, '') AS password_hash, permissions_json, is_active, created_at, created_by FROM admin_users WHERE id = ?",
        (user_id,),
    ).fetchone()
    if not row:
        raise LookupError("Administrador não encontrado.")

    if "is_active" in body:
        raise PermissionError("Alterações de acesso de administradores devem ser feitas via solicitação de demissão.")

    only_permissions = set(body.keys()) == {"permissions"}
    if only_permissions:
        if not can_manage_permissions:
            raise PermissionError("Sem permissão para gerenciar permissões de administradores.")
        perms_json = _serialize_permissions(body.get("permissions"))
        conn.execute(
            "UPDATE admin_users SET permissions_json = ? WHERE id = ?",
            (perms_json, user_id),
        )
        _log_audit(conn, "UPDATE_ADMIN_PERMISSIONS", f"NUSP {row['numero_usp']}", row["nome"])
        return {
            "ok": True,
            "item": {
                "id": user_id,
                "numero_usp": row["numero_usp"],
                "nome": row["nome"],
                "is_active": bool(int(row["is_active"] or 0)),
                "permissions": _parse_permissions_json(perms_json),
                "created_at": row["created_at"] or "",
                "created_by": row["created_by"] or "",
            },
        }

    if current_uid <= 0 or user_id != current_uid:
        raise PermissionError("Apenas o próprio administrador pode editar seu Número USP e nome.")

    new_nusp = normalize_nusp(body["numero_usp"]) if "numero_usp" in body else str(row["numero_usp"] or "")
    if len(new_nusp) < 4 or len(new_nusp) > 15:
        raise ValueError("Número USP inválido (informe de 4 a 15 dígitos).")
    if new_nusp != row["numero_usp"]:
        dup = conn.execute(
            "SELECT id FROM admin_users WHERE numero_usp = ? AND id != ?",
            (new_nusp, user_id),
        ).fetchone()
        if dup:
            raise ValueError("Este Número USP já está cadastrado para outro administrador.")

    nome = " ".join(str(body["nome"]).split()) if "nome" in body else str(row["nome"] or "")
    if len(nome) < 2:
        raise ValueError("Informe um nome válido para o administrador (mínimo 2 caracteres).")

    conn.execute(
        "UPDATE admin_users SET numero_usp = ?, nome = ? WHERE id = ?",
        (new_nusp, nome, user_id),
    )
    conn.execute(
        "UPDATE admin_sessions SET numero_usp = ?, nome = ? WHERE user_id = ? AND (logged_out_at IS NULL OR logged_out_at = '')",
        (new_nusp, nome, user_id),
    )

    new_password = str(body.get("new_password") or "")
    if new_password:
        current_password = str(body.get("current_password") or "")
        if not verify_admin_user_password(conn, row, current_password):
            raise PermissionError("Senha atual incorreta para alterar a senha.")
        set_admin_user_password(conn, user_id, new_password)
        _log_audit(conn, "CHANGE_ADMIN_PASSWORD", f"NUSP {new_nusp}", "Senha individual alterada")

    _log_audit(conn, "UPDATE_ADMIN_USER", f"NUSP {new_nusp}", nome)
    return {
        "ok": True,
        "item": {
            "id": user_id,
            "numero_usp": new_nusp,
            "nome": nome,
            "is_active": bool(int(row["is_active"] or 0)),
            "created_at": row["created_at"] or "",
            "created_by": row["created_by"] or "",
        },
        "user": {"id": user_id, "numero_usp": new_nusp, "nome": nome},
    }


def _create_admin_dismissal_record(
    conn: Any,
    target_uid: int,
    body: Dict[str, Any],
    requester: Dict[str, Any],
) -> Dict[str, Any]:
    _expire_overdue_dismissals(conn, force=True)
    req_uid = int(requester.get("uid") or 0)
    req_nome = str(requester.get("nome") or requester.get("actor_label") or "Administrador")
    if req_uid > 0 and target_uid == req_uid:
        raise ValueError("Você não pode solicitar a demissão de si mesmo.")

    target = conn.execute(
        "SELECT id, numero_usp, nome, is_active FROM admin_users WHERE id = ?",
        (target_uid,),
    ).fetchone()
    if not target:
        raise LookupError("Administrador não encontrado.")
    if not int(target["is_active"] or 0):
        raise ValueError("Este administrador já está inativo.")

    reason = " ".join(str(body.get("reason") or "").split())
    if len(reason) < 5:
        raise ValueError("Informe o motivo da demissão (mínimo de 5 caracteres).")

    existing_pending = conn.execute(
        """
        SELECT id FROM admin_dismissal_requests
        WHERE target_user_id = ? AND status = 'pending'
          AND COALESCE(request_type, 'dismissal') IN ('dismissal', 'resignation')
        """,
        (target_uid,),
    ).fetchone()
    if existing_pending:
        raise ValueError("Já existe uma solicitação de desligamento pendente para este administrador.")

    created_dt = datetime.now(timezone.utc)
    created_at = created_dt.isoformat()
    expires_at = (created_dt + timedelta(days=7)).isoformat()
    cur = conn.execute(
        """
        INSERT INTO admin_dismissal_requests(
            target_user_id, target_numero_usp, target_nome,
            requested_by_user_id, requested_by_nome, reason,
            request_type, status, created_at, expires_at, responded_at
        ) VALUES (?, ?, ?, ?, ?, ?, 'dismissal', 'pending', ?, ?, '')
        """,
        (
            target_uid,
            target["numero_usp"],
            target["nome"],
            req_uid,
            req_nome,
            reason,
            created_at,
            expires_at,
        ),
    )
    _log_audit(
        conn,
        "REQUEST_ADMIN_DISMISSAL",
        f"NUSP {target['numero_usp']}",
        f"{target['nome']} — Motivo: {reason}",
    )
    row = conn.execute(
        """
        SELECT id, target_user_id, target_numero_usp, target_nome,
               requested_by_user_id, requested_by_nome, reason,
               COALESCE(request_type, 'dismissal') AS request_type,
               status, created_at, expires_at, responded_at
        FROM admin_dismissal_requests
        WHERE id = ?
        """,
        (int(cur.lastrowid),),
    ).fetchone()
    return {"ok": True, "dismissal": _format_dismissal_row(row)}


def _create_admin_resignation_record(
    conn: Any,
    body: Dict[str, Any],
    requester: Dict[str, Any],
) -> Dict[str, Any]:
    _expire_overdue_dismissals(conn, force=True)
    req_uid = int(requester.get("uid") or 0)
    if req_uid <= 0:
        raise ValueError("Sessão administrativa não identificada.")
    target = conn.execute(
        "SELECT id, numero_usp, nome, is_active FROM admin_users WHERE id = ?",
        (req_uid,),
    ).fetchone()
    if not target or not int(target["is_active"] or 0):
        raise ValueError("Conta administrativa não está ativa.")

    other_cnt = conn.execute(
        "SELECT COUNT(*) AS cnt FROM admin_users WHERE is_active = 1 AND id != ?",
        (req_uid,),
    ).fetchone()
    if int((other_cnt["cnt"] if other_cnt else 0) or 0) == 0:
        raise ValueError("Cadastre outro administrador ativo antes de pedir demissão.")

    existing_pending = conn.execute(
        """
        SELECT id FROM admin_dismissal_requests
        WHERE target_user_id = ? AND status = 'pending'
          AND COALESCE(request_type, 'dismissal') IN ('dismissal', 'resignation')
        """,
        (req_uid,),
    ).fetchone()
    if existing_pending:
        raise ValueError("Já existe uma solicitação de desligamento pendente para sua conta.")

    reason = " ".join(str(body.get("reason") or "").split()) or "Pedido voluntário de demissão"
    created_dt = datetime.now(timezone.utc)
    created_at = created_dt.isoformat()
    expires_at = (created_dt + timedelta(days=7)).isoformat()
    cur = conn.execute(
        """
        INSERT INTO admin_dismissal_requests(
            target_user_id, target_numero_usp, target_nome,
            requested_by_user_id, requested_by_nome, reason,
            request_type, status, created_at, expires_at, responded_at
        ) VALUES (?, ?, ?, ?, ?, ?, 'resignation', 'pending', ?, ?, '')
        """,
        (
            req_uid,
            target["numero_usp"],
            target["nome"],
            req_uid,
            target["nome"],
            reason,
            created_at,
            expires_at,
        ),
    )
    _log_audit(
        conn,
        "REQUEST_ADMIN_RESIGNATION",
        f"NUSP {target['numero_usp']}",
        f"{target['nome']} pediu demissão (prazo de 7 dias p/ aprovação) — Motivo: {reason}",
    )
    row = conn.execute(
        """
        SELECT id, target_user_id, target_numero_usp, target_nome,
               requested_by_user_id, requested_by_nome, reason,
               COALESCE(request_type, 'dismissal') AS request_type,
               status, created_at, expires_at, responded_at
        FROM admin_dismissal_requests
        WHERE id = ?
        """,
        (int(cur.lastrowid),),
    ).fetchone()
    return {"ok": True, "dismissal": _format_dismissal_row(row)}


def _perform_admin_return_request(
    conn: Any,
    body: Dict[str, Any],
    ip_hash: str = "",
) -> Tuple[int, Dict[str, Any]]:
    _expire_overdue_dismissals(conn, force=True)
    pw = str(body.get("password") or "")
    nusp = normalize_nusp(body.get("numero_usp"))
    ip_tag = f" [ip:{ip_hash}]" if ip_hash else ""
    if len(nusp) < 4 or len(nusp) > 15:
        raise ValueError("Informe um Número USP válido (4 a 15 dígitos).")

    user_row = conn.execute(
        "SELECT id, numero_usp, nome, is_active, COALESCE(password_hash, '') AS password_hash FROM admin_users WHERE numero_usp = ?",
        (nusp,),
    ).fetchone()
    if user_row is None:
        raise PermissionError("Este Número USP não está cadastrado no sistema.")
    if not verify_admin_user_password(conn, user_row, pw):
        _log_audit(
            conn,
            "ADMIN_LOGIN_FAILED",
            nusp or "auth",
            f"RETURN_BAD_PASSWORD: Senha incorreta ao solicitar retorno{ip_tag}",
            actor=nusp or "Não identificado",
        )
        return HTTPStatus.FORBIDDEN, {"error": "Número USP não autorizado ou senha incorreta."}
    if int(user_row["is_active"] or 0):
        raise ValueError("Sua conta administrativa já está ativa. Faça o login normalmente.")

    reason = " ".join(str(body.get("reason") or "").split())
    if len(reason) < 5:
        raise ValueError("Informe o motivo para retornar (mínimo de 5 caracteres).")

    uid = int(user_row["id"])
    now = _now_iso()
    actor_label = f"{user_row['nome']} ({user_row['numero_usp']})"
    existing = conn.execute(
        """
        SELECT id FROM admin_dismissal_requests
        WHERE target_user_id = ?
          AND COALESCE(request_type, 'dismissal') = 'reactivation'
          AND status = 'pending'
        ORDER BY id DESC
        LIMIT 1
        """,
        (uid,),
    ).fetchone()
    if existing:
        req_id = int(existing["id"])
        conn.execute(
            "UPDATE admin_dismissal_requests SET reason = ?, created_at = ? WHERE id = ?",
            (reason, now, req_id),
        )
    else:
        cur = conn.execute(
            """
            INSERT INTO admin_dismissal_requests(
                target_user_id, target_numero_usp, target_nome,
                requested_by_user_id, requested_by_nome, reason,
                request_type, status, created_at, expires_at, responded_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'reactivation', 'pending', ?, '', '')
            """,
            (
                uid,
                user_row["numero_usp"],
                user_row["nome"],
                uid,
                user_row["nome"],
                reason,
                now,
            ),
        )
        req_id = int(cur.lastrowid)

    _log_audit(
        conn,
        "REQUEST_ADMIN_RETURN",
        f"NUSP {user_row['numero_usp']}",
        f"{user_row['nome']} solicitou retorno — Motivo: {reason}",
        actor=actor_label,
    )
    row = conn.execute(
        """
        SELECT id, target_user_id, target_numero_usp, target_nome,
               requested_by_user_id, requested_by_nome, reason,
               COALESCE(request_type, 'dismissal') AS request_type,
               status, created_at, expires_at, responded_at
        FROM admin_dismissal_requests
        WHERE id = ?
        """,
        (req_id,),
    ).fetchone()
    return (
        HTTPStatus.CREATED,
        {
            "ok": True,
            "request": _format_dismissal_row(row),
            "message": "Solicitação de retorno enviada. Aguarde a aprovação de um administrador ativo.",
        },
    )


def _respond_admin_dismissal_record(
    conn: Any,
    dismissal_id: int,
    body: Dict[str, Any],
    current_uid: int,
) -> Dict[str, Any]:
    _expire_overdue_dismissals(conn, force=True)
    row = conn.execute(
        """
        SELECT id, target_user_id, target_numero_usp, target_nome,
               requested_by_user_id, requested_by_nome, reason,
               COALESCE(request_type, 'dismissal') AS request_type,
               status, created_at, expires_at, responded_at
        FROM admin_dismissal_requests
        WHERE id = ?
        """,
        (dismissal_id,),
    ).fetchone()
    if not row:
        raise LookupError("Solicitação não encontrada.")

    rtype = str(row["request_type"] or "dismissal").strip().lower()
    target_uid = int(row["target_user_id"])
    if current_uid <= 0:
        raise PermissionError("Sessão administrativa inválida.")
    if rtype == "dismissal" and target_uid != current_uid:
        raise PermissionError("Apenas o administrador destinatário pode aceitar ou recusar esta demissão.")
    if rtype in ("resignation", "reactivation") and target_uid == current_uid:
        raise PermissionError("Outro administrador ativo precisa aprovar ou recusar esta solicitação.")
    if row["status"] != "pending":
        raise ValueError(f"Esta solicitação já foi encerrada ({row['status']}).")

    decision = str(body.get("decision") or "").strip().lower()
    if decision not in ("accept", "reject"):
        raise ValueError("Decisão inválida: informe 'accept' ou 'reject'.")

    now = _now_iso()
    if rtype == "reactivation":
        if decision == "accept":
            conn.execute(
                "UPDATE admin_dismissal_requests SET status = 'accepted', responded_at = ? WHERE id = ?",
                (now, dismissal_id),
            )
            conn.execute("UPDATE admin_users SET is_active = 1 WHERE id = ?", (target_uid,))
            _log_audit(
                conn,
                "APPROVE_ADMIN_RETURN",
                f"NUSP {row['target_numero_usp']}",
                f"Retorno aprovado para {row['target_nome']} — Motivo: {row['reason']}",
            )
            return {"ok": True, "status": "accepted", "logged_out": False, "request_type": rtype}
        conn.execute(
            "UPDATE admin_dismissal_requests SET status = 'rejected', responded_at = ? WHERE id = ?",
            (now, dismissal_id),
        )
        _log_audit(
            conn,
            "REJECT_ADMIN_RETURN",
            f"NUSP {row['target_numero_usp']}",
            f"Retorno recusado para {row['target_nome']}",
        )
        return {"ok": True, "status": "rejected", "logged_out": False, "request_type": rtype}

    if decision == "accept":
        other_cnt = conn.execute(
            "SELECT COUNT(*) AS cnt FROM admin_users WHERE is_active = 1 AND id != ?",
            (target_uid,),
        ).fetchone()
        if int((other_cnt["cnt"] if other_cnt else 0) or 0) == 0:
            raise ValueError("Não há outro administrador ativo para manter o acesso ao sistema.")
        conn.execute(
            "UPDATE admin_dismissal_requests SET status = 'accepted', responded_at = ? WHERE id = ?",
            (now, dismissal_id),
        )
        conn.execute("UPDATE admin_users SET is_active = 0 WHERE id = ?", (target_uid,))
        conn.execute(
            "UPDATE admin_sessions SET logged_out_at = ? WHERE user_id = ? AND (logged_out_at IS NULL OR logged_out_at = '')",
            (now, target_uid),
        )
        action_name = "ACCEPT_ADMIN_DISMISSAL" if rtype == "dismissal" else "APPROVE_ADMIN_RESIGNATION"
        detail_msg = (
            f"Aceita por {row['target_nome']} — Motivo: {row['reason']}"
            if rtype == "dismissal"
            else f"Pedido de demissão de {row['target_nome']} aprovado — Motivo: {row['reason']}"
        )
        _log_audit(conn, action_name, f"NUSP {row['target_numero_usp']}", detail_msg)
        return {
            "ok": True,
            "status": "accepted",
            "logged_out": current_uid == target_uid,
            "request_type": rtype,
        }

    conn.execute(
        "UPDATE admin_dismissal_requests SET status = 'rejected', responded_at = ? WHERE id = ?",
        (now, dismissal_id),
    )
    action_rej = "REJECT_ADMIN_DISMISSAL" if rtype == "dismissal" else "REJECT_ADMIN_RESIGNATION"
    detail_rej = (
        f"Recusada por {row['target_nome']}"
        if rtype == "dismissal"
        else f"Pedido de demissão de {row['target_nome']} recusado"
    )
    _log_audit(conn, action_rej, f"NUSP {row['target_numero_usp']}", detail_rej)
    return {"ok": True, "status": "rejected", "logged_out": False, "request_type": rtype}


def _to_opt_float(val: Any) -> Optional[float]:
    if val is None or str(val).strip() == "":
        return None
    return float(val)


def _to_opt_int(val: Any) -> Optional[int]:
    if val is None or str(val).strip() == "":
        return None
    return int(float(val))


ALLOWED_LOCATIONS = (
    "Mestrado",
    "Doutorado",
    "Doc. P. e D.",
    "Sala do Servidor",
    "Sala de Reuniões",
)


def _validate_localizacao(val: Any) -> str:
    loc = (str(val) if val is not None else "").strip()
    if loc and loc not in ALLOWED_LOCATIONS:
        raise ValueError(
            "Localização inválida. Escolha uma das opções: " + ", ".join(ALLOWED_LOCATIONS) + "."
        )
    return loc


def _validate_semestre(val: Any) -> Optional[int]:
    sem = _to_opt_int(val)
    if sem is not None and sem not in (1, 2):
        raise ValueError("Semestre de entrada deve ser 1 ou 2.")
    return sem


ALLOWED_MAP_MODES = ("person", "livre", "pc_ic", "servidor", "vazio")
PUBLIC_VISIBLE_PC_STATUSES = ("Em uso", "Livre")


def _normalize_pc_key(pc_id: Any) -> str:
    return "".join(str(pc_id or "").strip().split()).upper()


def _serialize_map_pc(pc_obj: Optional[Dict[str, Any]], source: str, admin_mode: bool) -> Optional[Dict[str, Any]]:
    if not pc_obj:
        return None
    if not admin_mode and pc_obj.get("status") not in PUBLIC_VISIBLE_PC_STATUSES:
        return None
    return {
        "id_pc": pc_obj["id_pc"],
        "processador": pc_obj["processador"],
        "ram_gb": pc_obj["ram_gb"],
        "ssd_gb": pc_obj["ssd_gb"],
        "hd_gb": pc_obj["hd_gb"],
        "possui_gpu": pc_obj["possui_gpu"],
        "tipo_de_uso": pc_obj["tipo_de_uso"],
        "status": pc_obj["status"],
        "localizacao": pc_obj["localizacao"],
        "score_total": pc_obj["score_total_fmt"],
        "source": source,
    }


def _build_map_payload(conn: Any, state: Dict[str, Any], admin_mode: bool) -> Dict[str, Any]:
    rows = conn.execute(
        """
        SELECT station_code, room, station_kind, occupant_mode, id_pessoa,
               custom_label, pc_id_pc, observacoes, updated_at
        FROM map_stations
        """
    ).fetchall()
    if not rows:
        ensure_default_map_stations(conn)
        rows = conn.execute(
            """
            SELECT station_code, room, station_kind, occupant_mode, id_pessoa,
                   custom_label, pc_id_pc, observacoes, updated_at
            FROM map_stations
            """
        ).fetchall()

    anon = bool(state["rules"]["public_anonymize_names"]) and not admin_mode
    people_by_id = {p["id_pessoa"]: p for p in state["people"] if p.get("id_pessoa")}
    comp_by_norm = {
        _normalize_pc_key(c["id_pc"]): c for c in state["computers"] if c.get("id_pc")
    }

    assigned_station_by_person: Dict[str, str] = {}
    for r in rows:
        pid = (r["id_pessoa"] or "").strip()
        if r["occupant_mode"] == "person" and pid and pid not in assigned_station_by_person:
            assigned_station_by_person[pid] = r["station_code"]

    stations = []
    summary = {
        "total": len(rows),
        "person": 0,
        "livre": 0,
        "pc_ic": 0,
        "servidor": 0,
        "vazio": 0,
        "pessoas_ativos_alocados": 0,
        "pessoas_ativas_sem_posto": 0,
    }

    for r in rows:
        mode = r["occupant_mode"] or "vazio"
        if mode in summary:
            summary[mode] += 1

        pid = (r["id_pessoa"] or "").strip()
        custom_label = (r["custom_label"] or "").strip()
        explicit_pc = (r["pc_id_pc"] or "").strip()
        person_obj = people_by_id.get(pid) if mode == "person" and pid else None

        person_payload = None
        if mode == "person" and pid:
            if person_obj:
                nome_publico = _public_person_label(person_obj["nome"], person_obj["id_pessoa"], anon)
                short_or_name = person_obj["id_pessoa"] if anon else (custom_label or person_obj["nome"])
                linked_pc_obj = comp_by_norm.get(_normalize_pc_key(person_obj.get("pc_principal")))
                show_principal = admin_mode or (
                    linked_pc_obj is not None and linked_pc_obj.get("status") in PUBLIC_VISIBLE_PC_STATUSES
                )
                person_payload = {
                    "id_pessoa": person_obj["id_pessoa"],
                    "display_name": short_or_name,
                    "full_name": nome_publico,
                    "categoria": person_obj["categoria"],
                    "entrada": (
                        f"{person_obj['ano_entrada']}/{person_obj['semestre_entrada']}"
                        if person_obj.get("ano_entrada")
                        else ""
                    ),
                    "situacao": person_obj["situacao"],
                    "pc_principal": person_obj["pc_principal"] if show_principal else "",
                    "score_pc_principal": person_obj["score_pc_principal_fmt"] if show_principal else "",
                    "quantidade_pcs": person_obj["quantidade_pcs"] if show_principal else 0,
                }
            else:
                person_payload = {
                    "id_pessoa": pid,
                    "display_name": pid if anon else (custom_label or pid),
                    "full_name": pid if anon else (custom_label or pid),
                    "categoria": "",
                    "entrada": "",
                    "situacao": "Desconhecido",
                    "pc_principal": "",
                    "score_pc_principal": "",
                    "quantidade_pcs": 0,
                }

        pc_obj = None
        pc_source = ""
        if explicit_pc:
            pc_obj = comp_by_norm.get(_normalize_pc_key(explicit_pc))
            if pc_obj:
                pc_source = "direct"
        if pc_obj is None and person_obj and person_obj.get("pc_principal"):
            pc_obj = comp_by_norm.get(_normalize_pc_key(person_obj["pc_principal"]))
            if pc_obj:
                pc_source = "allocation"

        pc_payload = _serialize_map_pc(pc_obj, pc_source, admin_mode)

        if mode == "person":
            if anon:
                display_label = pid or r["station_code"]
            else:
                display_label = custom_label or (person_obj["nome"] if person_obj else pid) or r["station_code"]
        elif mode == "livre":
            display_label = "Livre"
        elif mode == "pc_ic":
            display_label = custom_label or (pc_payload["id_pc"] if pc_payload else "PC IC")
        elif mode == "servidor":
            display_label = custom_label or r["station_code"]
        else:
            display_label = custom_label or ""

        if mode == "person" and person_payload:
            secondary_label = (pc_payload["id_pc"] if pc_payload else "") or (
                "" if anon else person_payload["id_pessoa"]
            )
        elif pc_payload:
            secondary_label = pc_payload["id_pc"]
        elif explicit_pc and admin_mode:
            secondary_label = explicit_pc
        else:
            secondary_label = ""

        station_item: Dict[str, Any] = {
            "station_code": r["station_code"],
            "room": r["room"],
            "station_kind": r["station_kind"],
            "occupant_mode": mode,
            "display_label": display_label,
            "secondary_label": secondary_label,
            "person": person_payload,
            "pc": pc_payload,
        }
        if admin_mode:
            station_item["raw_id_pessoa"] = pid
            station_item["raw_custom_label"] = custom_label
            station_item["raw_pc_id_pc"] = explicit_pc
            station_item["observacoes"] = (r["observacoes"] or "").strip()
            station_item["updated_at"] = (r["updated_at"] or "").strip()
        stations.append(station_item)

    unplaced_active_people = []
    for p in state["people"]:
        if p.get("situacao") != "Ativo":
            continue
        if p["id_pessoa"] in assigned_station_by_person:
            summary["pessoas_ativos_alocados"] += 1
            continue
        summary["pessoas_ativas_sem_posto"] += 1
        unplaced_active_people.append(
            {
                "id_pessoa": p["id_pessoa"],
                "nome": _public_person_label(p["nome"], p["id_pessoa"], anon),
                "categoria": p["categoria"],
                "entrada": f"{p['ano_entrada']}/{p['semestre_entrada']}" if p.get("ano_entrada") else "",
                "pc_principal": p["pc_principal"],
                "score_pc_principal": p["score_pc_principal_fmt"],
            }
        )

    payload: Dict[str, Any] = {
        "anonymized": anon,
        "admin": admin_mode,
        "svg_base_url": "/static/img/layout_lsee_base.svg",
        "summary": summary,
        "stations": stations,
        "unplaced_active_people": unplaced_active_people,
    }

    if admin_mode:
        payload["people_options"] = [
            {
                "id_pessoa": p["id_pessoa"],
                "nome": p["nome"],
                "situacao": p["situacao"],
                "categoria": p["categoria"],
                "pc_principal": p["pc_principal"],
                "assigned_station": assigned_station_by_person.get(p["id_pessoa"], ""),
            }
            for p in sorted(
                state["people"],
                key=lambda item: (0 if item.get("situacao") == "Ativo" else 1, item.get("nome", "").lower()),
            )
        ]
        payload["computer_options"] = [
            {
                "id_pc": c["id_pc"],
                "status": c["status"],
                "tipo_de_uso": c["tipo_de_uso"],
                "localizacao": c["localizacao"],
                "processador": c["processador"],
                "score_total": c["score_total_fmt"],
                "usuario_atual": c["usuario_atual"],
            }
            for c in sorted(state["computers"], key=lambda item: item.get("id_pc", ""))
            if c.get("id_pc")
        ]

    return payload


def _resolve_pc_in_db(conn: Any, raw_pc_id: str) -> str:
    clean = raw_pc_id.strip()
    if not clean:
        return ""
    target_norm = _normalize_pc_key(clean)
    rows = conn.execute("SELECT id_pc FROM computers").fetchall()
    for r in rows:
        if _normalize_pc_key(r["id_pc"]) == target_norm:
            return r["id_pc"]
    raise ValueError(f"Computador '{clean}' não encontrado no cadastro.")


def _update_map_station(conn: Any, station_code: str, body: Dict[str, Any]) -> Dict[str, Any]:
    existing = conn.execute(
        "SELECT station_code, occupant_mode FROM map_stations WHERE station_code = ?",
        (station_code,),
    ).fetchone()
    if not existing:
        raise ValueError(f"Estação '{station_code}' não encontrada no mapa.")

    mode = str(body.get("occupant_mode") or existing["occupant_mode"] or "vazio").strip()
    if mode not in ALLOWED_MAP_MODES:
        raise ValueError(f"Modo inválido '{mode}'. Use: {', '.join(ALLOWED_MAP_MODES)}.")

    id_pessoa = str(body.get("id_pessoa") or "").strip()
    custom_label = str(body.get("custom_label") or "").strip()
    raw_pc = str(body.get("pc_id_pc") or "").strip()
    observacoes = str(body.get("observacoes") or "").strip()
    move_from_previous = bool(body.get("move_from_previous", True))

    moved_from = []
    now = _now_iso()

    if mode == "person":
        if not id_pessoa:
            raise ValueError("Selecione uma pessoa para o modo 'Pessoa alocada'.")
        person_row = conn.execute(
            "SELECT id_pessoa, nome FROM people WHERE id_pessoa = ?",
            (id_pessoa,),
        ).fetchone()
        if not person_row:
            raise ValueError(f"Pessoa '{id_pessoa}' não encontrada no cadastro.")

        previous_rows = conn.execute(
            "SELECT station_code FROM map_stations WHERE id_pessoa = ? AND station_code != ?",
            (id_pessoa, station_code),
        ).fetchall()
        if previous_rows:
            moved_from = [r["station_code"] for r in previous_rows]
            if not move_from_previous:
                raise ValueError(
                    f"Pessoa '{id_pessoa}' já está alocada em {', '.join(moved_from)}."
                )
            conn.execute(
                """
                UPDATE map_stations
                SET occupant_mode = 'livre', id_pessoa = '', custom_label = '', updated_at = ?
                WHERE id_pessoa = ? AND station_code != ?
                """,
                (now, id_pessoa, station_code),
            )
    else:
        id_pessoa = ""
        if mode in ("livre", "vazio"):
            custom_label = ""

    pc_id_pc = _resolve_pc_in_db(conn, raw_pc) if raw_pc else ""

    conn.execute(
        """
        UPDATE map_stations
        SET occupant_mode = ?, id_pessoa = ?, custom_label = ?, pc_id_pc = ?, observacoes = ?, updated_at = ?
        WHERE station_code = ?
        """,
        (mode, id_pessoa, custom_label, pc_id_pc, observacoes, now, station_code),
    )
    details = f"mode={mode}, pessoa={id_pessoa or '-'}, pc={pc_id_pc or '-'}"
    if moved_from:
        details += f", movido_de={','.join(moved_from)}"
    _log_audit(conn, "UPDATE_MAP_STATION", station_code, details)
    return {"station_code": station_code, "moved_from": moved_from}


def _swap_map_stations(conn: Any, body: Dict[str, Any]) -> Dict[str, Any]:
    source = str(body.get("source") or "").strip()
    target = str(body.get("target") or "").strip()
    if not source or not target or source == target:
        raise ValueError("Selecione duas estações distintas para realizar a troca.")

    row_a = conn.execute(
        """
        SELECT station_code, occupant_mode, id_pessoa, custom_label, pc_id_pc, observacoes
        FROM map_stations WHERE station_code = ?
        """,
        (source,),
    ).fetchone()
    row_b = conn.execute(
        """
        SELECT station_code, occupant_mode, id_pessoa, custom_label, pc_id_pc, observacoes
        FROM map_stations WHERE station_code = ?
        """,
        (target,),
    ).fetchone()
    if not row_a:
        raise ValueError(f"Estação de origem '{source}' não encontrada no mapa.")
    if not row_b:
        raise ValueError(f"Estação de destino '{target}' não encontrada no mapa.")

    now = _now_iso()
    conn.execute(
        """
        UPDATE map_stations
        SET occupant_mode = ?, id_pessoa = ?, custom_label = ?, pc_id_pc = ?, observacoes = ?, updated_at = ?
        WHERE station_code = ?
        """,
        (
            row_b["occupant_mode"],
            row_b["id_pessoa"] or "",
            row_b["custom_label"] or "",
            row_b["pc_id_pc"] or "",
            row_b["observacoes"] or "",
            now,
            source,
        ),
    )
    conn.execute(
        """
        UPDATE map_stations
        SET occupant_mode = ?, id_pessoa = ?, custom_label = ?, pc_id_pc = ?, observacoes = ?, updated_at = ?
        WHERE station_code = ?
        """,
        (
            row_a["occupant_mode"],
            row_a["id_pessoa"] or "",
            row_a["custom_label"] or "",
            row_a["pc_id_pc"] or "",
            row_a["observacoes"] or "",
            now,
            target,
        ),
    )
    _log_audit(conn, "SWAP_MAP_STATIONS", f"{source} <-> {target}", "Troca de ocupantes entre estações do mapa")
    return {"source": source, "target": target}


ADMIN_PC_STATUS_ORDER = {
    "": 0,
    "Em uso": 0,
    "Livre": 0,
    "Manutenção": 1,
    "Indisponível": 2,
    "Despatrimoniado": 3,
}


def _admin_pc_status_rank(pc: Dict[str, Any]) -> Tuple[int, int]:
    """Ordena PCs no modo admin: Automático -> Manutenção -> Indisponível -> Despatrimoniado."""
    manual = (pc.get("status_manual") or "").strip()
    eff = (pc.get("status") or "").strip()
    key = manual if manual and manual in ADMIN_PC_STATUS_ORDER else eff
    return (ADMIN_PC_STATUS_ORDER.get(key, 0), int(pc.get("id") or 0))


def _update_rules(conn: Any, body: Dict[str, Any]) -> None:
    """Atualiza faixas de RAM e prioridades por categoria (e pesos/regras quando informados)."""
    has_weights = "pesos" in body
    parsed_weights: Dict[str, float] = {}
    diff_min = 3.0
    peso_hd = 0.25
    escala_log = 60.0

    if has_weights:
        pesos = body.get("pesos")
        if not isinstance(pesos, dict):
            raise ValueError("Campo 'pesos' inválido.")
        w_keys = {
            "cpu": ("peso_cpu", "Peso CPU", "pesos"),
            "ram": ("peso_ram", "Peso RAM", "pesos"),
            "armazenamento": ("peso_armazenamento", "Peso Armazenamento", "pesos"),
            "gpu": ("peso_gpu", "Peso GPU", "pesos"),
        }
        for k, (db_key, _, _) in w_keys.items():
            try:
                v = float(pesos[k])
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"Peso '{k}' inválido.") from exc
            if v < 0.0 or v > 1.0:
                raise ValueError(f"Peso '{k}' deve estar entre 0% e 100%.")
            parsed_weights[db_key] = round(v, 6)

        weight_sum = sum(parsed_weights.values())
        if abs(weight_sum - 1.0) > 0.002:
            raise ValueError(f"A soma dos 4 pesos deve ser 100% (atual: {weight_sum * 100:.1f}%).")

        try:
            diff_min = float(body.get("diferenca_minima_upgrade", 3.0))
            peso_hd = float(body.get("armaz_peso_hd", 0.25))
            escala_log = float(body.get("armaz_escala_log", 60.0))
            score_max = float(body.get("score_maximo", 10.0))
        except (TypeError, ValueError) as exc:
            raise ValueError("Parâmetros numéricos inválidos.") from exc

        if diff_min < 0:
            raise ValueError("Diferença mínima para upgrade deve ser maior ou igual a zero.")
        if peso_hd < 0 or peso_hd > 2.0:
            raise ValueError("Peso relativo do HD deve estar entre 0 e 2.")
        if escala_log <= 0:
            raise ValueError("Fator de suavização log deve ser maior que zero.")
        if score_max <= 0 or score_max > 100:
            raise ValueError("Score máximo componente deve ser maior que zero (até 100).")
    else:
        sm_row = conn.execute("SELECT `value` FROM system_params WHERE `key` = 'score_maximo'").fetchone()
        try:
            score_max = float(sm_row["value"]) if sm_row else 10.0
        except (TypeError, ValueError):
            score_max = 10.0
        if score_max <= 0 or score_max > 100:
            score_max = 10.0

    raw_ram = body.get("ram_thresholds")
    if not isinstance(raw_ram, list) or not raw_ram:
        raise ValueError("Informe ao menos uma faixa de RAM mínima.")
    ram_entries: list[tuple[float, float]] = []
    seen_ram: set[float] = set()
    for row in raw_ram:
        if not isinstance(row, dict):
            raise ValueError("Faixa de RAM inválida.")
        try:
            mv = float(row["min_value"])
            sc = float(row["score"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("Valores inválidos na faixa de RAM.") from exc
        if mv < 0:
            raise ValueError("RAM mínima não pode ser negativa.")
        if sc < 0 or sc > score_max:
            raise ValueError(f"Score da faixa de RAM ({mv:g} GB) deve estar entre 0 e {score_max:g}.")
        if mv in seen_ram:
            raise ValueError(f"Faixa de RAM duplicada: {mv:g} GB.")
        seen_ram.add(mv)
        ram_entries.append((mv, sc))
    ram_entries.sort(key=lambda item: item[0])

    raw_cats = body.get("categories")
    if not isinstance(raw_cats, list) or not raw_cats:
        raise ValueError("Lista de categorias inválida.")
    existing_cats = {r["name"] for r in conn.execute("SELECT name FROM categories").fetchall()}
    cat_entries: list[tuple[Optional[int], int, int, str]] = []
    for cat in raw_cats:
        if not isinstance(cat, dict):
            raise ValueError("Categoria inválida.")
        name = str(cat.get("name") or "").strip()
        if not name:
            raise ValueError("Nome da categoria é obrigatório.")
        if name not in existing_cats:
            raise ValueError(f"Categoria desconhecida: '{name}'.")
        raw_grp = cat.get("priority_group")
        if raw_grp in (None, ""):
            grp: Optional[int] = None
        else:
            try:
                grp = int(raw_grp)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Grupo inválido para '{name}'.") from exc
            if grp < 1 or grp > 9:
                raise ValueError(f"Grupo de prioridade para '{name}' deve ser entre 1 e 9 ou vazio.")
        part_up = 1 if cat.get("participa_upgrade") else 0
        prec_pc = 1 if cat.get("precisa_pc") else 0
        cat_entries.append((grp, part_up, prec_pc, name))

    if has_weights:
        w_keys = {
            "cpu": ("peso_cpu", "Peso CPU", "pesos"),
            "ram": ("peso_ram", "Peso RAM", "pesos"),
            "armazenamento": ("peso_armazenamento", "Peso Armazenamento", "pesos"),
            "gpu": ("peso_gpu", "Peso GPU", "pesos"),
        }
        param_rows = [
            *[
                (db_key, lbl, f"{parsed_weights[db_key]:g}", cat)
                for db_key, lbl, cat in w_keys.values()
            ],
            ("diferenca_minima_upgrade", "Diferença mínima para upgrade", f"{diff_min:g}", "regras"),
            ("armaz_peso_hd", "Peso relativo do HD (Armazenamento)", f"{peso_hd:g}", "armazenamento"),
            ("armaz_escala_log", "Fator de suavização log (GB_eq)", f"{escala_log:g}", "armazenamento"),
            ("score_maximo", "Score máximo componente", f"{score_max:g}", "armazenamento"),
        ]
        for key, lbl, val, cat in param_rows:
            conn.execute(
                """
                INSERT INTO system_params(`key`, label, `value`, category)
                VALUES (?, ?, ?, ?)
                ON DUPLICATE KEY UPDATE `value` = VALUES(`value`)
                """,
                (key, lbl, val, cat),
            )

    conn.execute("DELETE FROM score_thresholds WHERE metric = 'ram'")
    conn.executemany(
        "INSERT INTO score_thresholds(metric, min_value, score) VALUES ('ram', ?, ?)",
        ram_entries,
    )
    conn.executemany(
        "UPDATE categories SET priority_group = ?, participa_upgrade = ?, precisa_pc = ? WHERE name = ?",
        cat_entries,
    )
    audit_detail = (
        (
            f"Pesos CPU={parsed_weights['peso_cpu']*100:.1f}% RAM={parsed_weights['peso_ram']*100:.1f}% "
            f"Arm={parsed_weights['peso_armazenamento']*100:.1f}% GPU={parsed_weights['peso_gpu']*100:.1f}%; "
            f"{len(ram_entries)} faixas RAM; {len(cat_entries)} categorias"
        )
        if has_weights
        else f"{len(ram_entries)} faixas RAM; {len(cat_entries)} categorias"
    )
    _log_audit(conn, "UPDATE_CRITERIA", "rules", audit_detail)


def _update_system_params(conn: Any, updates: Dict[str, Any]) -> None:
    """Atualiza parâmetros numéricos e privacidade com validação consistente."""
    if not isinstance(updates, dict) or not updates:
        raise ValueError("Campo 'params' deve ser um objeto chave-valor não vazio.")

    current_rows = conn.execute("SELECT `key`, `value` FROM system_params").fetchall()
    current = {r["key"]: r["value"] for r in current_rows}
    weight_keys = ("peso_cpu", "peso_ram", "peso_armazenamento", "peso_gpu")
    normalized_updates: Dict[str, str] = {}

    if any(k in updates for k in weight_keys):
        w_vals: Dict[str, float] = {}
        for k in weight_keys:
            raw_v = updates.get(k, current.get(k, "0"))
            try:
                v = float(str(raw_v).replace(",", "."))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Valor inválido para '{k}'.") from exc
            if v < 0.0 or v > 1.0:
                raise ValueError(f"O peso '{k}' deve estar entre 0% e 100%.")
            w_vals[k] = round(v, 6)
            if k in updates:
                normalized_updates[k] = f"{w_vals[k]:g}"
        w_sum = sum(w_vals.values())
        if abs(w_sum - 1.0) > 0.002:
            raise ValueError(f"A soma dos 4 pesos deve ser 100% (atual: {w_sum * 100:.1f}%).")

    numeric_bounds = {
        "diferenca_minima_upgrade": (0.0, 100.0, True, "Diferença mínima para upgrade"),
        "armaz_peso_hd": (0.0, 2.0, True, "Peso relativo do HD"),
        "armaz_escala_log": (0.0, 10000.0, False, "Fator de suavização log"),
        "score_maximo": (0.0, 100.0, False, "Score máximo componente"),
    }
    for k, val in updates.items():
        if k in weight_keys:
            continue
        sval = str(val).strip()
        if k in numeric_bounds:
            lo, hi, allow_lo, label = numeric_bounds[k]
            try:
                nv = float(sval.replace(",", "."))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Valor numérico inválido para {label}.") from exc
            if (nv < lo if allow_lo else nv <= lo) or nv > hi:
                raise ValueError(f"{label} fora do intervalo permitido.")
            normalized_updates[k] = f"{round(nv, 6):g}"
        elif k == "public_anonymize_names":
            if sval not in ("Sim", "Não"):
                raise ValueError("Valor inválido para anonimização pública.")
            normalized_updates[k] = sval
        else:
            normalized_updates[k] = sval

    for k, v in normalized_updates.items():
        conn.execute("UPDATE system_params SET `value` = ? WHERE `key` = ?", (v, k))
    _log_audit(conn, "UPDATE_PARAMS", "system_params", f"Chaves atualizadas: {list(normalized_updates.keys())}")


def _handle_network_import_xlsx(conn: Any, body: Dict[str, Any]) -> Dict[str, Any]:
    """Pré-visualiza ou importa lista de IPs a partir de um arquivo .xlsx enviado em base64."""
    b64 = str(body.get("content_base64") or "").strip()
    if not b64:
        raise ValueError("Envie o arquivo .xlsx para importação.")
    if "," in b64 and b64.startswith("data:"):
        b64 = b64.split(",", 1)[1]
    try:
        raw_bytes = base64.b64decode(b64, validate=True)
    except Exception as exc:
        raise ValueError("Conteúdo do arquivo .xlsx inválido.") from exc
    if len(raw_bytes) > 5_000_000:
        raise ValueError("Arquivo .xlsx muito grande (limite: 5 MB).")

    parsed = parse_network_xlsx(raw_bytes)
    new_records = parsed["records"]

    def _norm_key(cat: str, eq: str) -> tuple[str, str]:
        return (" ".join((cat or "").lower().split()), " ".join((eq or "").lower().split()))

    existing_rows = conn.execute(
        "SELECT categoria, equipamento, ip, mac, observacoes FROM network_devices"
    ).fetchall()
    old_map = {_norm_key(r["categoria"], r["equipamento"]): dict(r) for r in existing_rows}
    new_map = {_norm_key(r["categoria"], r["equipamento"]): r for r in new_records}

    added = [r["equipamento"] for k, r in new_map.items() if k not in old_map]
    removed = [r["equipamento"] for k, r in old_map.items() if k not in new_map]
    updated = []
    unchanged = 0
    for k, nr in new_map.items():
        if k not in old_map:
            continue
        orow = old_map[k]
        if (
            (orow.get("ip") or "") != nr["ip"]
            or (orow.get("mac") or "").lower() != nr["mac"].lower()
            or (orow.get("observacoes") or "") != nr["observacoes"]
        ):
            updated.append(nr["equipamento"])
        else:
            unchanged += 1

    preview_only = bool(body.get("preview_only"))
    if not preview_only:
        conn.execute("DELETE FROM network_devices")
        conn.executemany(
            "INSERT INTO network_devices(categoria, equipamento, ip, mac, observacoes) VALUES (?, ?, ?, ?, ?)",
            [
                (r["categoria"], r["equipamento"], r["ip"], r["mac"], r["observacoes"])
                for r in new_records
            ],
        )
        filename = str(body.get("filename") or "Lista de IPs.xlsx").strip()
        _log_audit(
            conn,
            "IMPORT_NETWORK_XLSX",
            filename,
            f"Aba '{parsed['sheet_name']}': {len(new_records)} registros ({len(added)} novos, {len(updated)} atualizados, {len(removed)} removidos)",
        )

    return {
        "ok": True,
        "applied": not preview_only,
        "sheet_name": parsed["sheet_name"],
        "total": len(new_records),
        "counts_by_cat": parsed["counts_by_cat"],
        "added": added,
        "updated": updated,
        "removed": removed,
        "unchanged": unchanged,
        "preview": new_records[:120],
    }


def _normalize_patrimony_payload(body: Dict[str, Any]) -> Dict[str, Any]:
    """Valida e normaliza os campos de um item de patrimônio."""
    numero = " ".join(str(body.get("numero_patrimonio") or "").split())
    nome_item = " ".join(str(body.get("nome_item") or "").split())
    if not numero:
        raise ValueError("Número do patrimônio é obrigatório.")
    if not nome_item:
        raise ValueError("Nome do item é obrigatório.")

    raw_val = body.get("valor_pago")
    valor_pago = parse_brl_currency(raw_val) if str(raw_val or "").strip() != "" else None

    return {
        "numero_patrimonio": numero,
        "nome_item": nome_item,
        "descricao": " ".join(str(body.get("descricao") or "").split()),
        "responsavel": " ".join(str(body.get("responsavel") or "").split()),
        "data_incorporacao": parse_date_to_iso(body.get("data_incorporacao")),
        "fim_garantia": parse_date_to_iso(body.get("fim_garantia")),
        "valor_pago": valor_pago,
        "origem": " ".join(str(body.get("origem") or "").split()),
        "local_item": " ".join(str(body.get("local_item") or "").split()),
    }


def _handle_patrimonies_import_csv(conn: Any, body: Dict[str, Any]) -> Dict[str, Any]:
    """Pré-visualiza ou importa um ou mais arquivos CSV de patrimônios (USP/Mercúrio ou exportado)."""
    raw_files = body.get("files")
    file_entries: list[Dict[str, Any]] = []
    if isinstance(raw_files, list) and raw_files:
        file_entries = [f for f in raw_files if isinstance(f, dict)]
    elif body.get("content_base64"):
        file_entries = [
            {
                "filename": body.get("filename") or "patrimonios.csv",
                "content_base64": body.get("content_base64"),
            }
        ]
    if not file_entries:
        raise ValueError("Envie ao menos um arquivo .csv para importação.")

    batches: list[list[Dict[str, Any]]] = []
    file_summaries: list[Dict[str, Any]] = []
    for entry in file_entries:
        fname = str(entry.get("filename") or "patrimonios.csv").strip()
        b64 = str(entry.get("content_base64") or "").strip()
        if not b64:
            raise ValueError(f"Arquivo '{fname}' sem conteúdo.")
        if "," in b64 and b64.startswith("data:"):
            b64 = b64.split(",", 1)[1]
        try:
            raw_bytes = base64.b64decode(b64, validate=True)
        except Exception as exc:
            raise ValueError(f"Conteúdo inválido no arquivo '{fname}'.") from exc
        parsed = parse_patrimonies_csv(raw_bytes, source_name=fname)
        batches.append(parsed)
        file_summaries.append({"filename": fname, "count": len(parsed)})

    merged = merge_patrimony_batches(batches, source_names=[fs["filename"] for fs in file_summaries])
    preview_only = bool(body.get("preview_only"))
    res = diff_and_upsert_patrimonies(conn, merged, _now_iso(), apply_changes=not preview_only)

    if not preview_only:
        names_label = ", ".join(fs["filename"] for fs in file_summaries)
        _log_audit(
            conn,
            "IMPORT_PATRIMONIES_CSV",
            names_label[:250],
            f"{res['total']} itens ({len(res['added'])} novos, {len(res['updated'])} atualizados, {res['unchanged']} sem alteração)",
        )

    return {
        "ok": True,
        "applied": not preview_only,
        "files": file_summaries,
        "total": res["total"],
        "counts_by_responsavel": res["counts_by_responsavel"],
        "added": res["added"],
        "updated": res["updated"],
        "unchanged": res["unchanged"],
        "preview": merged[:30],
    }


def _format_material_request_row(r: Any) -> Dict[str, Any]:
    d = dict(r)
    fallback_date = str(d.get("created_at") or "")[:10]
    try:
        raw_items = json.loads(d.get("items_json") or "[]")
    except Exception:
        raw_items = []
    items = []
    if isinstance(raw_items, list):
        for it in raw_items:
            if not isinstance(it, dict):
                continue
            item_copy = dict(it)
            if not item_copy.get("adicionado_em") and fallback_date:
                item_copy["adicionado_em"] = fallback_date
            items.append(item_copy)
    return {
        "id": d["id"],
        "created_at": d["created_at"],
        "orientador": d.get("orientador") or "",
        "laboratorio": d.get("laboratorio") or "",
        "data_solicitacao": d.get("data_solicitacao") or "",
        "items": items,
        "total_valor": d.get("total_valor"),
        "justificativa": d.get("justificativa") or "",
    }


def _fetch_material_request_row(conn: Any, req_id: int) -> Any:
    return conn.execute(
        """
        SELECT id, created_at, orientador, laboratorio, data_solicitacao,
               items_json, total_valor, justificativa
        FROM material_requests
        WHERE id = ?
        """,
        (req_id,),
    ).fetchone()


def _get_requests_payload(conn: Any) -> Dict[str, Any]:
    rows = conn.execute(
        """
        SELECT id, created_at, orientador, laboratorio, data_solicitacao,
               items_json, total_valor, justificativa
        FROM material_requests
        ORDER BY id DESC
        LIMIT 50
        """
    ).fetchall()
    history = [_format_material_request_row(r) for r in rows]

    pc_opts = conn.execute(
        "SELECT id_pc, patrimonio, tipo_de_uso, localizacao FROM computers WHERE id_pc IS NOT NULL ORDER BY id_pc"
    ).fetchall()
    mon_opts = conn.execute(
        "SELECT id_monitor, patrimonio, marca_modelo FROM monitors ORDER BY id_monitor"
    ).fetchall()
    equipments = [
        {
            "label": f"{r['id_pc']} ({r['tipo_de_uso'] or 'PC'}) — Patr. {r['patrimonio']}",
            "patrimonio": (r["patrimonio"] or "").strip(),
            "tipo": "PC",
        }
        for r in pc_opts
        if (r["patrimonio"] or "").strip()
    ] + [
        {
            "label": f"{r['id_monitor']} ({r['marca_modelo'] or 'Monitor'}) — Patr. {r['patrimonio']}",
            "patrimonio": (r["patrimonio"] or "").strip(),
            "tipo": "Monitor",
        }
        for r in mon_opts
        if (r["patrimonio"] or "").strip()
    ]
    return {"items": history, "equipment_options": equipments}


def _free_simulator_pcs(state: Dict[str, Any]) -> list[Dict[str, Any]]:
    """Retorna apenas PCs com status 'Livre' ordenados por score decrescente."""
    pcs = [
        {
            "id_pc": c["id_pc"],
            "processador": c["processador"],
            "status": c["status"],
            "tipo_de_uso": c["tipo_de_uso"],
            "score_total": c["score_total_fmt"],
        }
        for c in state["computers"]
        if c["id_pc"] and c["status"] == "Livre"
    ]
    pcs.sort(
        key=lambda c: (-(c["score_total"] if c["score_total"] is not None else -1.0), c["id_pc"])
    )
    return pcs


def _resolve_free_pc_id(
    state: Dict[str, Any],
    requested_pc_id: str,
    available_pcs: list[Dict[str, Any]],
) -> str:
    free_ids = {c["id_pc"] for c in available_pcs}
    if requested_pc_id and requested_pc_id in free_ids:
        return requested_pc_id
    for top_pc in state["dashboard"]["top_pcs_livres"]:
        if top_pc["id_pc"] in free_ids:
            return top_pc["id_pc"]
    return available_pcs[0]["id_pc"] if available_pcs else ""


def _decode_controlid_photo(photo_b64: str) -> bytes:
    """Decodifica imagem base64 (JPEG/PNG) enviada pelo painel para gravação no MySQL."""
    raw = (photo_b64 or "").strip()
    if not raw:
        raise ValueError("Foto vazia.")
    if "," in raw and raw.lower().startswith("data:"):
        raw = raw.split(",", 1)[1].strip()
    try:
        data = base64.b64decode(raw, validate=True)
    except Exception as exc:
        raise ValueError("Formato base64 inválido para a foto.") from exc
    if not data:
        raise ValueError("Foto vazia.")
    if len(data) > 2_000_000:
        raise ValueError("A foto deve ter no máximo 2 MB.")
    is_jpeg = data.startswith(b"\xff\xd8\xff")
    is_png = data.startswith(b"\x89PNG\r\n\x1a\n")
    if not (is_jpeg or is_png):
        raise ValueError("A foto deve estar em formato JPEG ou PNG.")
    return data


def _sync_person_to_controlid(
    conn: Any,
    id_pessoa: str,
    nome: str,
    situacao: str,
    data_saida: str,
) -> None:
    """Propaga alterações de status/nome de people para usuário vinculado no Control iD."""
    if not id_pessoa:
        return
    linked = conn.execute(
        "SELECT id, nome, ativo, controlid_id FROM controlid_users WHERE id_pessoa = ?",
        (id_pessoa,),
    ).fetchone()
    if not linked:
        return
    is_active = (situacao == "Ativo") and not bool((data_saida or "").strip())
    now = _now_iso()
    if is_active:
        conn.execute(
            """
            UPDATE controlid_users
            SET nome = ?, ativo = 1, sync_action = 'UPSERT', sync_status = 'PENDING',
                sync_error = '', updated_at = ?
            WHERE id = ?
            """,
            (nome, now, linked["id"]),
        )
    else:
        if linked["controlid_id"] is not None or linked["ativo"]:
            conn.execute(
                """
                UPDATE controlid_users
                SET nome = ?, ativo = 0, sync_action = 'UPSERT', sync_status = 'PENDING',
                    sync_error = '', updated_at = ?
                WHERE id = ?
                """,
                (nome, now, linked["id"]),
            )


def _is_advisor_category(categoria: str, priority_group: Optional[int] = None) -> bool:
    """Verifica se a categoria é elegível como orientador (mínimo Pós-Doc ou Docente)."""
    norm = unicodedata.normalize("NFKD", str(categoria or ""))
    ascii_cat = "".join(ch for ch in norm if not unicodedata.combining(ch)).lower()
    compact = re.sub(r"[^a-z]", "", ascii_cat)
    if any(tok in compact for tok in ("docente", "professor", "posdoc", "pesquisador")):
        return True
    if priority_group is not None and int(priority_group) <= 1:
        return True
    return False


def _get_controlid_payload(
    conn: Any,
    page: int = 1,
    page_size: int = 50,
    search: str = "",
    status: str = "",
) -> Dict[str, Any]:
    """Monta listagem paginada de usuários do Control iD, status do serviço local e pessoas vinculáveis."""
    allowed_sizes = (10, 50, 100, 500)
    if page_size not in allowed_sizes:
        page_size = 50
    page = max(1, int(page or 1))

    where_clauses: list[str] = []
    params: list[Any] = []
    q = (search or "").strip()
    if q:
        like_q = f"%{q}%"
        where_clauses.append(
            "("
            "cu.nome LIKE ? OR COALESCE(cu.nome_completo, '') LIKE ? OR COALESCE(cu.registration, '') LIKE ? "
            "OR COALESCE(cu.id_pessoa, '') LIKE ? OR COALESCE(cu.cpf, '') LIKE ? "
            "OR COALESCE(cu.email, '') LIKE ? OR COALESCE(cu.telefone, '') LIKE ? "
            "OR COALESCE(o.nome, '') LIKE ?"
            ")"
        )
        params.extend([like_q, like_q, like_q, like_q, like_q, like_q, like_q, like_q])
    st = (status or "").strip().upper()
    if st == "ACTIVE":
        where_clauses.append("cu.ativo = 1")
    elif st == "INACTIVE":
        where_clauses.append("cu.ativo = 0")
    elif st == "PENDING":
        where_clauses.append("cu.sync_status = 'PENDING'")
    elif st == "ERROR":
        where_clauses.append("cu.sync_status = 'ERROR'")

    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
    total_row = conn.execute(
        f"""
        SELECT COUNT(*) AS cnt
        FROM controlid_users cu
        LEFT JOIN people o ON o.id_pessoa = cu.orientador_id_pessoa
        {where_sql}
        """,
        params,
    ).fetchone()
    total = int(total_row["cnt"]) if total_row else 0
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = min(page, total_pages)
    offset = (page - 1) * page_size

    rows = conn.execute(
        f"""
        SELECT
            cu.id,
            cu.id_pessoa,
            COALESCE(cu.orientador_id_pessoa, '') AS orientador_id_pessoa,
            COALESCE(
                (
                    SELECT NULLIF(TRIM(ocu.nome_completo), '')
                    FROM controlid_users ocu
                    WHERE ocu.id_pessoa = cu.orientador_id_pessoa
                    ORDER BY ocu.id ASC
                    LIMIT 1
                ),
                o.nome,
                ''
            ) AS orientador_nome,
            COALESCE(o.categoria, '') AS orientador_categoria,
            cu.controlid_id,
            cu.nome,
            COALESCE(cu.nome_completo, '') AS nome_completo,
            cu.registration,
            COALESCE(cu.cpf, '') AS cpf,
            COALESCE(cu.telefone, '') AS telefone,
            COALESCE(cu.data_nascimento, '') AS data_nascimento,
            COALESCE(cu.email, '') AS email,
            cu.ativo,
            (cu.photo_blob IS NOT NULL AND OCTET_LENGTH(cu.photo_blob) > 0) AS has_photo,
            cu.photo_updated_at,
            cu.sync_status,
            cu.sync_action,
            COALESCE(cu.sync_error, '') AS sync_error,
            COALESCE(cu.last_synced_at, '') AS last_synced_at,
            cu.updated_at,
            COALESCE(p.situacao, '') AS pessoa_situacao,
            COALESCE(p.categoria, '') AS pessoa_categoria
        FROM controlid_users cu
        LEFT JOIN people p ON p.id_pessoa = cu.id_pessoa
        LEFT JOIN people o ON o.id_pessoa = cu.orientador_id_pessoa
        {where_sql}
        ORDER BY cu.ativo DESC, cu.nome ASC, cu.id ASC
        LIMIT ? OFFSET ?
        """,
        [*params, page_size, offset],
    ).fetchall()
    items = []
    for r in rows:
        item = dict(r)
        item["ativo"] = bool(item.get("ativo"))
        item["has_photo"] = bool(item.get("has_photo"))
        items.append(item)

    sync_row = conn.execute(
        """
        SELECT last_change_log_id, COALESCE(last_heartbeat, '') AS last_heartbeat,
               COALESCE(device_ip, '') AS device_ip, COALESCE(last_error, '') AS last_error
        FROM controlid_sync_state WHERE id = 1
        """
    ).fetchone()
    sync_state = dict(sync_row) if sync_row else {
        "last_change_log_id": 0,
        "last_heartbeat": "",
        "device_ip": "",
        "last_error": "",
    }
    worker_online = False
    hb = (sync_state.get("last_heartbeat") or "").strip()
    if hb:
        try:
            hb_dt = datetime.fromisoformat(hb)
            if hb_dt.tzinfo is None:
                hb_dt = hb_dt.replace(tzinfo=timezone.utc)
            worker_online = (datetime.now(timezone.utc) - hb_dt).total_seconds() <= 35
        except Exception:
            worker_online = False
    sync_state["worker_online"] = worker_online

    cat_prio = {
        str(c["name"]): c["priority_group"]
        for c in conn.execute("SELECT name, priority_group FROM categories").fetchall()
    }
    people = [
        dict(p)
        for p in conn.execute(
            "SELECT id_pessoa, nome, situacao, categoria FROM people ORDER BY nome ASC"
        ).fetchall()
    ]
    advisors = [
        p
        for p in people
        if p.get("situacao") == "Ativo"
        and _is_advisor_category(p.get("categoria") or "", cat_prio.get(p.get("categoria") or ""))
    ]
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "sync_state": sync_state,
        "people": people,
        "advisors": advisors,
    }


class LSEEController:
    """Controlador HTTP agnóstico para páginas estáticas e endpoints REST."""

    def __init__(self) -> None:
        self._response: Optional[Response] = None

    def _extract_raw_claims(self) -> Optional[Dict[str, Any]]:
        token = request.cookies.get(SESSION_COOKIE_NAME) or extract_session_from_headers(
            request.headers.get("Cookie")
        )
        return parse_session_token(token or "")

    def _resolve_request_admin(self, touch: bool = False) -> Optional[Dict[str, Any]]:
        claims = self._extract_raw_claims()
        if not claims:
            self._admin_user = None
            return None
        with db_session() as conn:
            resolved = _resolve_session_claims(conn, claims)
            if resolved and touch:
                _touch_admin_session(conn, resolved)
        self._admin_user = resolved
        return resolved

    def _is_admin(self) -> bool:
        return self._resolve_request_admin(touch=False) is not None

    def _apply_security_headers(self, resp: Response, secure: bool) -> None:
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        resp.headers["Permissions-Policy"] = "camera=(self), microphone=(), geolocation=()"
        if secure:
            resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

    def _verify_same_origin(self) -> bool:
        origin = (request.headers.get("Origin") or "").strip()
        referer = (request.headers.get("Referer") or "").strip()
        candidate = origin or referer
        if not candidate:
            return True
        parsed = urlparse(candidate)
        netloc = (parsed.netloc or "").lower()
        if not netloc:
            return True
        allowed_hosts = {
            (request.host or "").lower(),
            (request.headers.get("X-Forwarded-Host") or "").split(",")[0].strip().lower(),
        } - {""}
        if netloc in allowed_hosts:
            return True
        self._send_json(
            {"error": "Origem da requisição não autorizada."},
            status=HTTPStatus.FORBIDDEN,
        )
        return False

    def _send_json(
        self,
        payload: Any,
        status: int = HTTPStatus.OK,
        cookie_token: Optional[str] = None,
        clear_cookie: bool = False,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False)
        resp = Response(body, status=int(status), mimetype="application/json")
        resp.headers["Content-Type"] = "application/json; charset=utf-8"
        resp.headers["Cache-Control"] = "no-store"
        secure = request.is_secure or is_secure_cookie_env()
        self._apply_security_headers(resp, secure)
        if cookie_token is not None:
            resp.set_cookie(
                SESSION_COOKIE_NAME,
                cookie_token,
                max_age=SESSION_TTL_SECONDS,
                httponly=True,
                samesite="Lax",
                path="/",
                secure=secure,
            )
        elif clear_cookie:
            resp.set_cookie(
                SESSION_COOKIE_NAME,
                "",
                max_age=0,
                httponly=True,
                samesite="Lax",
                path="/",
                secure=secure,
            )
        self._response = resp

    def _send_binary(
        self,
        content: bytes,
        content_type: str,
        filename: str,
        status: int = HTTPStatus.OK,
    ) -> None:
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", filename or "download")
        resp = Response(content, status=int(status), mimetype=content_type)
        resp.headers["Content-Disposition"] = f'attachment; filename="{safe_name}"'
        resp.headers["Cache-Control"] = "no-store"
        secure = request.is_secure or is_secure_cookie_env()
        self._apply_security_headers(resp, secure)
        self._response = resp

    def _read_json_body(self) -> Dict[str, Any]:
        raw = request.get_data(cache=True)
        if not raw or len(raw) > 7_000_000:
            return {}
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Corpo JSON deve ser um objeto.")
        return data

    def _require_admin(self, method: str = "", path: str = "") -> bool:
        resolved = self._resolve_request_admin(touch=True)
        if not resolved:
            self._send_json(
                {"error": "Acesso restrito. Autentique-se como administrador."},
                status=HTTPStatus.UNAUTHORIZED,
            )
            return False
        if path.startswith("/api/admin/"):
            req_tab = _required_tab_for_admin_route(method, path, int(resolved.get("uid") or 0))
            perms = resolved.get("permissions")
            if req_tab is not None and perms is not None and req_tab not in perms:
                self._send_json(
                    {"error": f"Sem permissão para acessar o módulo '{req_tab}'."},
                    status=HTTPStatus.FORBIDDEN,
                )
                return False
        return True

    def _serve_static(self, rel_path: str) -> Response:
        clean = rel_path.lstrip("/") or "index.html"
        target = (STATIC_DIR / clean).resolve()
        static_root = STATIC_DIR.resolve()
        if not target.is_relative_to(static_root) or not target.is_file():
            self._send_json({"error": "Arquivo não encontrado."}, status=HTTPStatus.NOT_FOUND)
            return self._response  # type: ignore[return-value]
        ctype, _ = mimetypes.guess_type(str(target))
        if target.suffix.lower() == ".svg":
            ctype = "image/svg+xml"
        ctype = ctype or "application/octet-stream"
        content_type = f"{ctype}; charset=utf-8" if ctype.startswith(("text/", "application/javascript")) else ctype
        resp = Response(target.read_bytes(), status=HTTPStatus.OK, mimetype=ctype)
        resp.headers["Content-Type"] = content_type
        if clean == "index.html":
            resp.headers["Cache-Control"] = "public, max-age=60, s-maxage=60, stale-while-revalidate=600"
        else:
            resp.headers["Cache-Control"] = "public, max-age=300, s-maxage=86400, stale-while-revalidate=604800"
        secure = request.is_secure or is_secure_cookie_env()
        self._apply_security_headers(resp, secure)
        return resp

    def _with_public_cache(self, resp: Response) -> Response:
        if resp.status_code == HTTPStatus.OK:
            resp.headers["Cache-Control"] = "public, max-age=60, s-maxage=60, stale-while-revalidate=120"
        return resp

    # ---------------- GET ----------------
    def handle_get(self, path: str, qs: Dict[str, list[str]]) -> Response:
        if not path.startswith("/api/"):
            if path in ("/", "/index.html"):
                return self._serve_static("index.html")
            if path.startswith("/static/"):
                return self._serve_static(path[len("/static/"):])
            return self._serve_static("index.html")

        try:
            if path == "/api/auth/status":
                claims = self._extract_raw_claims()
                if not claims:
                    cached_meta = _server_cache_get("auth:anon_meta")
                    if cached_meta is None:
                        with db_session() as conn:
                            _expire_overdue_dismissals(conn)
                            cached_meta = {
                                "needs_bootstrap": _needs_admin_bootstrap(conn),
                                "responsibles": _get_public_responsibles(conn),
                            }
                        _server_cache_set("auth:anon_meta", cached_meta)
                    self._send_json(
                        {
                            "is_admin": False,
                            "needs_bootstrap": cached_meta["needs_bootstrap"],
                            "user": None,
                            "pending_dismissals": [],
                            "responsibles": cached_meta["responsibles"],
                        }
                    )
                    if self._response is not None:
                        self._response.headers["Cache-Control"] = "public, max-age=0, s-maxage=60, stale-while-revalidate=120"
                        self._response.headers["Vary"] = "Cookie"
                    return self._response  # type: ignore[return-value]

                with db_session() as conn:
                    _expire_overdue_dismissals(conn)
                    needs_bootstrap = _needs_admin_bootstrap(conn)
                    resolved = _resolve_session_claims(conn, claims)
                    if resolved:
                        _touch_admin_session(conn, resolved)
                        pending_dismissals = _get_pending_dismissals_for_user(conn, resolved["uid"])
                        collab_payload = _get_collab_payload(conn, resolved)
                    else:
                        pending_dismissals = []
                        collab_payload = None
                    responsibles = _get_public_responsibles(conn)
                user_out = (
                    {
                        "id": resolved["uid"],
                        "numero_usp": resolved["nusp"],
                        "nome": resolved["nome"],
                        "session_id": resolved["sid"],
                        "permissions": resolved["permissions"],
                    }
                    if resolved
                    else None
                )
                payload_out: Dict[str, Any] = {
                    "is_admin": resolved is not None,
                    "needs_bootstrap": needs_bootstrap,
                    "user": user_out,
                    "pending_dismissals": pending_dismissals,
                    "responsibles": responsibles,
                }
                if collab_payload is not None:
                    payload_out["collab"] = collab_payload
                self._send_json(payload_out)
                return self._response  # type: ignore[return-value]

            if path == "/api/public/dashboard":
                self._handle_public_dashboard()
                return self._with_public_cache(self._response)  # type: ignore[arg-type]

            if path == "/api/public/computers":
                self._handle_public_computers()
                return self._with_public_cache(self._response)  # type: ignore[arg-type]

            if path == "/api/public/simulator":
                pc_id = (qs.get("pc", [""])[0] or "").strip()
                self._handle_public_simulator(pc_id)
                return self._with_public_cache(self._response)  # type: ignore[arg-type]

            if path == "/api/public/score-info":
                self._handle_public_score_info()
                return self._with_public_cache(self._response)  # type: ignore[arg-type]
            if path == "/api/public/map":
                self._handle_public_map()
                return self._with_public_cache(self._response)  # type: ignore[arg-type]

            if path == "/api/public/usage-rules":
                cached_rules = _server_cache_get("pub:usage_rules")
                if cached_rules is None:
                    with db_session() as conn:
                        row = conn.execute(
                            "SELECT content, updated_at FROM site_contents WHERE `key` = 'usage_rules'"
                        ).fetchone()
                    cached_rules = {
                        "content": row["content"] if row else DEFAULT_USAGE_RULES,
                        "updated_at": (row["updated_at"] or "") if row else "",
                    }
                    _server_cache_set("pub:usage_rules", cached_rules)
                self._send_json(cached_rules)
                return self._with_public_cache(self._response)  # type: ignore[arg-type]

            # Rotas administrativas (exigem sessão válida)
            if path.startswith("/api/admin/"):
                if not self._require_admin("GET", path):
                    return self._response  # type: ignore[return-value]
                tok = _CURRENT_ADMIN_ACTOR.set((getattr(self, "_admin_user", None) or {}).get("actor_label") or "")
                try:
                    self._route_admin_get(path, qs)
                finally:
                    _CURRENT_ADMIN_ACTOR.reset(tok)
                return self._response  # type: ignore[return-value]

            self._send_json({"error": "Endpoint não encontrado."}, status=HTTPStatus.NOT_FOUND)
        except Exception:
            traceback.print_exc()
            self._send_json({"error": "Erro interno ao processar a solicitação."}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
        return self._response  # type: ignore[return-value]

    # ---------------- POST ----------------
    def handle_post(self, path: str) -> Response:
        if not self._verify_same_origin():
            return self._response  # type: ignore[return-value]
        try:
            if path == "/api/auth/login":
                body = self._read_json_body()
                ip_hash = _client_ip_hash()
                with db_session() as conn:
                    _enforce_auth_rate_limit(conn, ip_hash)
                    status, payload, token = _perform_admin_login(conn, body, ip_hash=ip_hash)
                if status == HTTPStatus.OK:
                    _server_cache_clear()
                self._send_json(payload, status=status, cookie_token=token)
                return self._response  # type: ignore[return-value]

            if path == "/api/auth/request-return":
                body = self._read_json_body()
                ip_hash = _client_ip_hash()
                with db_session() as conn:
                    _enforce_auth_rate_limit(conn, ip_hash)
                    status, res = _perform_admin_return_request(conn, body, ip_hash=ip_hash)
                if status < HTTPStatus.BAD_REQUEST:
                    _server_cache_clear()
                self._send_json(res, status=status)
                return self._response  # type: ignore[return-value]

            if path == "/api/auth/logout":
                claims = self._extract_raw_claims()
                with db_session() as conn:
                    _perform_admin_logout(conn, claims)
                    responsibles = _get_public_responsibles(conn)
                _server_cache_clear()
                self._send_json({"is_admin": False, "responsibles": responsibles}, clear_cookie=True)
                return self._response  # type: ignore[return-value]

            if path.startswith("/api/admin/"):
                if not self._require_admin("POST", path):
                    return self._response  # type: ignore[return-value]
                body = self._read_json_body()
                tok = _CURRENT_ADMIN_ACTOR.set((getattr(self, "_admin_user", None) or {}).get("actor_label") or "")
                try:
                    self._route_admin_post(path, body)
                finally:
                    _CURRENT_ADMIN_ACTOR.reset(tok)
                if not (
                    path.startswith("/api/admin/collab/")
                    or path.startswith("/api/admin/labels/")
                    or path in ("/api/admin/requests/docx", "/api/admin/requests/pdf")
                ):
                    _server_cache_clear()
                return self._response  # type: ignore[return-value]

            self._send_json({"error": "Endpoint não encontrado."}, status=HTTPStatus.NOT_FOUND)
        except _RateLimitError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.TOO_MANY_REQUESTS)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
        except PermissionError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
        except LookupError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
        except Exception:
            traceback.print_exc()
            self._send_json({"error": "Erro interno ao processar a solicitação."}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
        return self._response  # type: ignore[return-value]

    # ---------------- PUT ----------------
    def handle_put(self, path: str) -> Response:
        if not self._verify_same_origin():
            return self._response  # type: ignore[return-value]
        try:
            if path.startswith("/api/admin/"):
                if not self._require_admin("PUT", path):
                    return self._response  # type: ignore[return-value]
                body = self._read_json_body()
                tok = _CURRENT_ADMIN_ACTOR.set((getattr(self, "_admin_user", None) or {}).get("actor_label") or "")
                try:
                    self._route_admin_put(path, body)
                finally:
                    _CURRENT_ADMIN_ACTOR.reset(tok)
                _server_cache_clear()
                return self._response  # type: ignore[return-value]
            self._send_json({"error": "Endpoint não encontrado."}, status=HTTPStatus.NOT_FOUND)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
        except PermissionError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
        except LookupError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
        except Exception:
            traceback.print_exc()
            self._send_json({"error": "Erro interno ao processar a solicitação."}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
        return self._response  # type: ignore[return-value]

    # ---------------- DELETE ----------------
    def handle_delete(self, path: str) -> Response:
        if not self._verify_same_origin():
            return self._response  # type: ignore[return-value]
        try:
            if path.startswith("/api/admin/"):
                if not self._require_admin("DELETE", path):
                    return self._response  # type: ignore[return-value]
                tok = _CURRENT_ADMIN_ACTOR.set((getattr(self, "_admin_user", None) or {}).get("actor_label") or "")
                try:
                    self._route_admin_delete(path)
                finally:
                    _CURRENT_ADMIN_ACTOR.reset(tok)
                _server_cache_clear()
                return self._response  # type: ignore[return-value]
            self._send_json({"error": "Endpoint não encontrado."}, status=HTTPStatus.NOT_FOUND)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
        except PermissionError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
        except LookupError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
        except Exception:
            traceback.print_exc()
            self._send_json({"error": "Erro interno ao processar a solicitação."}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
        return self._response  # type: ignore[return-value]

    # ---------------- PUBLIC HANDLERS ----------------
    def _handle_public_dashboard(self) -> None:
        cached = _server_cache_get("pub:dashboard")
        if cached is not None:
            self._send_json(cached)
            return
        with db_session() as conn:
            state = compute_state(conn)
            responsibles = _get_public_responsibles(conn)
        dash = state["dashboard"]
        anon = state["rules"]["public_anonymize_names"]

        sem_pc = [
            {
                "ordem": i + 1,
                "id_pessoa": p["id_pessoa"],
                "nome": _public_person_label(p["nome"], p["id_pessoa"], anon),
                "categoria": p["categoria"],
                "entrada": f"{p['ano_entrada']}/{p['semestre_entrada']}" if p["ano_entrada"] else "",
                "situacao": p["situacao"],
            }
            for i, p in enumerate(dash["pessoas_sem_pc_lista"])
        ]

        fila = [
            {
                "ordem": p["ordem_prioridade"],
                "empate": p["empate_prioridade"],
                "id_pessoa": p["id_pessoa"],
                "nome": _public_person_label(p["nome"], p["id_pessoa"], anon),
                "categoria": p["categoria"],
                "entrada": f"{p['ano_entrada']}/{p['semestre_entrada']}" if p["ano_entrada"] else "",
                "pc_principal": p["pc_principal"],
                "score_pc_principal": p["score_pc_principal_fmt"],
            }
            for p in dash["fila_prioridade"]
        ]

        payload = {
            "anonymized": anon,
            "responsibles": responsibles,
            "cards": {
                "pcs_individuais": dash["pcs_individuais"],
                "em_uso": dash["em_uso"],
                "livres": dash["livres"],
                "manutencao": dash["manutencao"],
                "pessoas_sem_pc": dash["pessoas_sem_pc"],
            },
            "top_pcs_livres": dash["top_pcs_livres"],
            "pessoas_sem_pc_lista": sem_pc,
            "fila_prioridade": fila,
        }
        _server_cache_set("pub:dashboard", payload)
        self._send_json(payload)

    def _handle_public_computers(self) -> None:
        cached = _server_cache_get("pub:computers")
        if cached is not None:
            self._send_json(cached)
            return
        with db_session() as conn:
            state = compute_state(conn)
        anon = state["rules"]["public_anonymize_names"]
        public_pcs = []
        for c in state["computers"]:
            if not c["id_pc"] or c["status"] not in ("Em uso", "Livre"):
                continue
            public_pcs.append(
                {
                    "id_pc": c["id_pc"],
                    "processador": c["processador"],
                    "ram_gb": c["ram_gb"],
                    "ssd_gb": c["ssd_gb"],
                    "hd_gb": c["hd_gb"],
                    "possui_gpu": c["possui_gpu"],
                    "tipo_de_uso": c["tipo_de_uso"],
                    "status": c["status"],
                    "localizacao": c["localizacao"],
                    "score_total": c["score_total_fmt"],
                    "usuario_atual": (
                        _public_person_label(c["usuario_atual"], c["usuario_atual_id"], anon)
                        if c["usuario_atual"]
                        else ""
                    ),
                }
            )
        payload = {"anonymized": anon, "items": public_pcs}
        _server_cache_set("pub:computers", payload)
        self._send_json(payload)

    def _handle_public_simulator(self, pc_id: str) -> None:
        cache_key = f"pub:sim:{pc_id}"
        cached = _server_cache_get(cache_key)
        if cached is not None:
            self._send_json(cached)
            return
        with db_session() as conn:
            state = compute_state(conn)
        anon = state["rules"]["public_anonymize_names"]
        available_pcs = _free_simulator_pcs(state)
        pc_id = _resolve_free_pc_id(state, pc_id, available_pcs)

        sim = simulate_upgrade(state, pc_id) if pc_id else {"pc": None, "rows": []}
        public_rows = []
        for r in sim["rows"]:
            if r["situacao"] != "Ativo":
                continue
            public_rows.append(
                {
                    "ordem": r["ordem"],
                    "id_pessoa": r["id_pessoa"],
                    "pessoa": _public_person_label(r["pessoa"], r["id_pessoa"], anon),
                    "categoria": r["categoria"],
                    "entrada": r["entrada"],
                    "pc_principal": r["pc_principal"],
                    "score_atual": r["score_atual_fmt"],
                    "score_oferecido": r["score_oferecido_fmt"],
                    "ganho": r["ganho_fmt"],
                    "resultado": r["resultado"],
                    "ultimo_upgrade": r["ultimo_upgrade"],
                }
            )
        payload = {
            "anonymized": anon,
            "available_pcs": available_pcs,
            "pc": sim.get("pc"),
            "diff_min_upgrade": state["rules"]["diff_min_upgrade"],
            "rows": public_rows,
        }
        _server_cache_set(cache_key, payload)
        self._send_json(payload)

    def _handle_public_score_info(self) -> None:
        cached = _server_cache_get("pub:score_info")
        if cached is not None:
            self._send_json(cached)
            return
        with db_session() as conn:
            state = compute_state(conn)
        payload = build_score_summary(state)
        _server_cache_set("pub:score_info", payload)
        self._send_json(payload)

    def _handle_public_map(self) -> None:
        cached = _server_cache_get("pub:map")
        if cached is not None:
            self._send_json(cached)
            return
        with db_session() as conn:
            state = compute_state(conn)
            payload = _build_map_payload(conn, state, admin_mode=False)
        _server_cache_set("pub:map", payload)
        self._send_json(payload)

    def _handle_admin_rules(self, conn: Any) -> None:
        state = compute_state(conn)
        r = state["rules"]
        summary = build_score_summary(state)
        self._send_json(
            {
                **summary,
                "diferenca_minima_upgrade": r["diff_min_upgrade"],
                "cpu_ref": state["dashboard"]["cpu_ref"],
                "thresholds": {
                    k: [{"min_value": mv, "score": sc} for mv, sc in v]
                    for k, v in r["thresholds"].items()
                    if k == "ram"
                },
                "categories": list(r["categories"].values()),
            }
        )

    # ---------------- ADMIN ROUTING ----------------
    def _route_admin_get(self, path: str, qs: Dict[str, Any]) -> None:
        with db_session() as conn:
            if path == "/api/admin/rules":
                self._handle_admin_rules(conn)
                return

            if path == "/api/admin/overview":
                state = compute_state(conn)
                logs = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT id, timestamp, action, target, details, COALESCE(actor, '') AS actor FROM audit_log ORDER BY id DESC LIMIT 15"
                    ).fetchall()
                ]
                self._send_json(
                    {
                        "dashboard": state["dashboard"],
                        "recent_logs": logs,
                    }
                )
                return

            if path == "/api/admin/computers":
                state = compute_state(conn)
                ordered_pcs = sorted(state["computers"], key=_admin_pc_status_rank)
                self._send_json(
                    {
                        "items": ordered_pcs,
                        "processors": [p["name"] for p in state["processors"]],
                    }
                )
                return

            if path == "/api/admin/people":
                state = compute_state(conn)
                self._send_json(
                    {
                        "items": state["people"],
                        "categories": list(state["rules"]["categories"].keys()),
                    }
                )
                return

            if path == "/api/admin/allocations":
                state = compute_state(conn)
                self._send_json(
                    {
                        "items": state["allocations"],
                        "people": [{"id_pessoa": p["id_pessoa"], "nome": p["nome"]} for p in state["people"]],
                        "pcs": [
                            {"id_pc": c["id_pc"], "status": c["status"], "tipo_de_uso": c["tipo_de_uso"]}
                            for c in state["computers"]
                            if c["id_pc"]
                        ],
                    }
                )
                return

            if path == "/api/admin/simulator":
                pc_id = (qs.get("pc", [""])[0] or "").strip()
                state = compute_state(conn)
                pcs = _free_simulator_pcs(state)
                pc_id = _resolve_free_pc_id(state, pc_id, pcs)
                sim = simulate_upgrade(state, pc_id) if pc_id else {"pc": None, "rows": [], "diff_min_upgrade": state["rules"]["diff_min_upgrade"]}
                sim.setdefault("diff_min_upgrade", state["rules"]["diff_min_upgrade"])
                decisions = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT id, pc_oferta, id_pessoa, decisao, observacoes, created_at FROM upgrade_decisions ORDER BY id DESC LIMIT 30"
                    ).fetchall()
                ]
                sim["available_pcs"] = pcs
                sim["decisions"] = decisions
                self._send_json(sim)
                return

            if path == "/api/admin/monitors":
                state = compute_state(conn)
                pc_users = {c["id_pc"]: c["usuario_atual"] for c in state["computers"] if c["id_pc"]}
                rows = [
                    dict(r)
                    for r in conn.execute(
                        """
                        SELECT id, id_monitor, patrimonio, marca_modelo, tipo, tamanho,
                               status, localizacao, associado_pc, projeto, observacoes
                        FROM monitors
                        ORDER BY id
                        """
                    ).fetchall()
                ]
                for r in rows:
                    r["usuario_associado"] = pc_users.get(r["associado_pc"] or "", "")
                self._send_json({"items": rows, "pcs": sorted(pc_users.keys())})
                return

            if path == "/api/admin/patrimonies":
                rows = [
                    dict(r)
                    for r in conn.execute(
                        """
                        SELECT id, numero_patrimonio, nome_item, descricao, responsavel,
                               data_incorporacao, fim_garantia, valor_pago, origem, local_item, updated_at
                        FROM patrimonies
                        ORDER BY numero_patrimonio ASC, id ASC
                        """
                    ).fetchall()
                ]
                self._send_json({"items": rows})
                return

            if path == "/api/admin/patrimonies/export-csv":
                rows = [
                    dict(r)
                    for r in conn.execute(
                        """
                        SELECT numero_patrimonio, nome_item, descricao, responsavel,
                               data_incorporacao, fim_garantia, valor_pago, origem, local_item
                        FROM patrimonies
                        ORDER BY numero_patrimonio ASC, id ASC
                        """
                    ).fetchall()
                ]
                content = build_patrimonies_csv(rows)
                _log_audit(conn, "EXPORT_PATRIMONIES_CSV", f"{len(rows)} itens", "Patrimônios exportados em CSV")
                self._send_binary(
                    content,
                    "text/csv; charset=utf-8",
                    f"Patrimonios_LSEE_{_today_str()}.csv",
                )
                return

            if path == "/api/admin/processors":
                state = compute_state(conn)
                self._send_json({"items": state["processors"]})
                return

            if path == "/api/admin/network":
                rows = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT id, categoria, equipamento, ip, mac, observacoes FROM network_devices ORDER BY categoria, equipamento"
                    ).fetchall()
                ]
                self._send_json({"items": rows})
                return

            if path == "/api/admin/network/export-xlsx":
                rows = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT categoria, equipamento, ip, mac, observacoes FROM network_devices ORDER BY id"
                    ).fetchall()
                ]
                content = build_network_xlsx(rows)
                _log_audit(conn, "EXPORT_NETWORK_XLSX", f"{len(rows)} equips", "Lista de IPs exportada em Excel (.xlsx)")
                self._send_binary(
                    content,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    f"Lista_de_IPs_LSEE_{_today_str()}.xlsx",
                )
                return

            if path == "/api/admin/requests":
                self._send_json(_get_requests_payload(conn))
                return

            if path == "/api/admin/params":
                state = compute_state(conn)
                self._send_json(
                    {
                        "params": state["rules"]["params_meta"],
                        "thresholds": state["rules"]["thresholds_rows"],
                        "categories": list(state["rules"]["categories"].values()),
                    }
                )
                return

            if path == "/api/admin/map":
                state = compute_state(conn)
                self._send_json(_build_map_payload(conn, state, admin_mode=True))
                return

            if path == "/api/admin/audit":
                rows = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT id, timestamp, action, target, details, COALESCE(actor, '') AS actor FROM audit_log ORDER BY id DESC LIMIT 100"
                    ).fetchall()
                ]
                self._send_json({"items": rows})
                return

            if path == "/api/admin/collab":
                admin_info = getattr(self, "_admin_user", None) or {}
                tab_arg = (qs.get("tab", [""])[0] or "").strip()
                if tab_arg:
                    _touch_admin_session(conn, admin_info, active_tab=tab_arg)
                self._send_json(_get_collab_payload(conn, admin_info))
                return

            if path == "/api/admin/users":
                self._send_json(_get_admin_users_payload(conn))
                return

            if path == "/api/admin/controlid/users":
                try:
                    page = int((qs.get("page", ["1"])[0] or "1"))
                except ValueError:
                    page = 1
                try:
                    page_size = int((qs.get("page_size", ["50"])[0] or "50"))
                except ValueError:
                    page_size = 50
                search = (qs.get("search", [""])[0] or "").strip()
                status = (qs.get("status", [""])[0] or "").strip()
                self._send_json(
                    _get_controlid_payload(
                        conn,
                        page=page,
                        page_size=page_size,
                        search=search,
                        status=status,
                    )
                )
                return

            if path.startswith("/api/admin/controlid/users/") and path.endswith("/photo"):
                cid_pk = int(path.split("/")[5])
                row = conn.execute(
                    "SELECT photo_blob FROM controlid_users WHERE id = ?",
                    (cid_pk,),
                ).fetchone()
                if not row or not row["photo_blob"]:
                    raise LookupError("Foto não encontrada.")
                blob = bytes(row["photo_blob"])
                ctype = "image/png" if blob.startswith(b"\x89PNG\r\n\x1a\n") else "image/jpeg"
                resp = Response(blob, status=int(HTTPStatus.OK), mimetype=ctype)
                resp.headers["Cache-Control"] = "private, max-age=60"
                secure = request.is_secure or is_secure_cookie_env()
                self._apply_security_headers(resp, secure)
                self._response = resp
                return

            if path.startswith("/api/admin/controlid/users/") and path.endswith("/term.pdf"):
                cid_pk = int(path.split("/")[5])
                row = conn.execute(
                    """
                    SELECT cu.id, cu.nome,
                           COALESCE(cu.nome_completo, '') AS nome_completo,
                           cu.registration,
                           COALESCE(cu.cpf, '') AS cpf,
                           COALESCE(cu.telefone, '') AS telefone,
                           COALESCE(cu.data_nascimento, '') AS data_nascimento,
                           COALESCE(cu.email, '') AS email,
                           COALESCE(
                               (
                                   SELECT NULLIF(TRIM(ocu.nome_completo), '')
                                   FROM controlid_users ocu
                                   WHERE ocu.id_pessoa = cu.orientador_id_pessoa
                                   ORDER BY ocu.id ASC
                                   LIMIT 1
                               ),
                               o.nome,
                               ''
                           ) AS orientador_nome
                    FROM controlid_users cu
                    LEFT JOIN people o ON o.id_pessoa = cu.orientador_id_pessoa
                    WHERE cu.id = ?
                    """,
                    (cid_pk,),
                ).fetchone()
                if not row:
                    raise LookupError("Usuário Control iD não encontrado.")
                user_dict = dict(row)
                base_name = user_dict["nome_completo"] or user_dict["nome"] or "usuario"
                safe_user = re.sub(r"[^A-Za-z0-9_-]", "_", base_name).strip("_") or "usuario"
                content = build_access_term_pdf(user_dict)
                _log_audit(conn, "EXPORT_ACCESS_TERM_PDF", f"cid#{cid_pk}", base_name)
                self._send_binary(content, "application/pdf", f"Termo_Acesso_{safe_user}.pdf")
                return

            if path == "/api/admin/release-tutorial":
                steps = [
                    {
                        "title": "Passo 1: Fazer login como administrador",
                        "details": [
                            "Acesse a conta Administrador do Windows utilizando a senha padrão interna do laboratório (consulte a equipe responsável pela alocação).",
                        ],
                    },
                    {
                        "title": "Passo 2: Excluir o Usuário LSEE antigo",
                        "details": [
                            "Pressione Windows + X e selecione Gerenciamento do Computador.",
                            "Vá em Usuários e Grupos Locais > Usuários.",
                            "Clique com o botão direito em LSEE e selecione Excluir.",
                        ],
                    },
                    {
                        "title": "Passo 3: Excluir os dados antigos e limpar o D:",
                        "details": [
                            "Navegue até C:\\Users e exclua a pasta LSEE com Shift + Del.",
                            "Formate o disco D: caso ele exista.",
                            "Reinicie o computador.",
                        ],
                    },
                    {
                        "title": "Passo 4: Criar o novo Usuário LSEE (Administrador)",
                        "details": [
                            "Abra novamente Gerenciamento do Computador > Usuários e Grupos Locais > Usuários.",
                            "Clique com o botão direito e escolha Novo Usuário (usuário LSEE; configure senha nunca expira / sem troca obrigatória).",
                            "Clique em Criar e feche a janela.",
                            "Vá em Grupos > Administradores > Adicionar, digite LSEE, clique em Verificar Nomes, OK, Aplicar e OK.",
                            "Reinicie o computador.",
                        ],
                    },
                    {
                        "title": "Passo 5: Fazer login no novo usuário LSEE",
                        "details": [
                            "Entre na conta LSEE recém-criada e desinstale softwares não padrões instalados pelo usuário anterior.",
                        ],
                    },
                    {
                        "title": "Passo 6: Executar Limpeza de Disco",
                        "details": [
                            "Abra Limpeza de Disco no Menu Iniciar > OK.",
                            "Clique em Limpar arquivos do sistema > OK, marque todas as opções e confirme em OK.",
                        ],
                    },
                    {
                        "title": "Passo 7: Criar 2 pontos de restauração",
                        "details": [
                            "No Menu Iniciar, abra Criar ponto de restauração.",
                            "Selecione o Disco C > Configurar > marque Ativar > Aplicar > OK.",
                            "Clique em Criar e gere 2 pontos com os nomes: \"PC limpo\" e \"PC limpo 2\".",
                        ],
                    },
                    {
                        "title": "Passo 8: Desativar modo de recuperação após falta de energia",
                        "details": [
                            "Abra o Prompt de Comandos (CMD) como Administrador e execute o comando abaixo:",
                        ],
                        "command": "bcdedit /set {current} recoveryenabled no",
                    },
                ]
                self._send_json({"steps": steps})
                return

            self._send_json({"error": "Rota administrativa não encontrada."}, status=HTTPStatus.NOT_FOUND)

    def _route_admin_post(self, path: str, body: Dict[str, Any]) -> None:
        with db_session() as conn:
            if path in ("/api/admin/labels/pdf", "/api/admin/labels/docx"):
                pages = normalize_label_pages(body)
                total_labels = sum(len(p) for p in pages)
                if path.endswith("/pdf"):
                    content = build_labels_pdf(pages)
                    _log_audit(conn, "GENERATE_LABELS_PDF", f"{len(pages)}p/{total_labels}etq", "Etiquetas geradas em PDF 1:1")
                    self._send_binary(content, "application/pdf", f"etiquetas_lsee_{_today_str()}.pdf")
                else:
                    content = build_labels_docx(pages)
                    _log_audit(conn, "GENERATE_LABELS_DOCX", f"{len(pages)}p/{total_labels}etq", "Etiquetas geradas em Word (.docx)")
                    self._send_binary(
                        content,
                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                        f"etiquetas_lsee_{_today_str()}.docx",
                    )
                return

            if path == "/api/admin/computers":
                id_pc = (body.get("id_pc") or "").strip() or None
                if id_pc:
                    dup = conn.execute("SELECT id FROM computers WHERE id_pc = ?", (id_pc,)).fetchone()
                    if dup:
                        raise ValueError(f"Já existe um computador com ID_PC '{id_pc}'.")
                cur = conn.execute(
                    """
                    INSERT INTO computers(
                        id_pc, patrimonio, processor_name, ram_gb, ssd_gb, hd_gb,
                        possui_gpu, tipo_de_uso, status_manual, localizacao, projeto, observacoes,
                        score_cpu_legado, score_armaz_legado
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        id_pc,
                        (body.get("patrimonio") or "").strip(),
                        (body.get("processador") or "").strip(),
                        _to_opt_float(body.get("ram_gb")),
                        _to_opt_float(body.get("ssd_gb")),
                        _to_opt_float(body.get("hd_gb")),
                        (body.get("possui_gpu") or "").strip(),
                        (body.get("tipo_de_uso") or "").strip(),
                        (body.get("status_manual") or "").strip(),
                        _validate_localizacao(body.get("localizacao")),
                        (body.get("projeto") or "").strip(),
                        (body.get("observacoes") or "").strip(),
                        _to_opt_float(body.get("score_cpu_legado")),
                        _to_opt_float(body.get("score_armaz_legado")),
                    ),
                )
                _log_audit(conn, "CREATE_COMPUTER", id_pc or f"row#{cur.lastrowid}", "Computador cadastrado")
                self._send_json({"id": cur.lastrowid}, status=HTTPStatus.CREATED)
                return

            if path == "/api/admin/people":
                id_pessoa = (body.get("id_pessoa") or "").strip()
                nome = (body.get("nome") or "").strip()
                if not id_pessoa or not nome:
                    raise ValueError("ID_Pessoa e Nome são obrigatórios.")
                cur = conn.execute(
                    """
                    INSERT INTO people(
                        id_pessoa, nome, categoria, ano_entrada, semestre_entrada,
                        situacao, data_saida, observacoes, data_ultimo_upgrade
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        id_pessoa,
                        nome,
                        (body.get("categoria") or "Mestrado").strip(),
                        _to_opt_int(body.get("ano_entrada")),
                        _validate_semestre(body.get("semestre_entrada")),
                        (body.get("situacao") or "Ativo").strip(),
                        (body.get("data_saida") or "").strip(),
                        (body.get("observacoes") or "").strip(),
                        (body.get("data_ultimo_upgrade") or "").strip(),
                    ),
                )
                _log_audit(conn, "CREATE_PERSON", id_pessoa, f"Pessoa cadastrada: {nome}")
                self._send_json({"id": cur.lastrowid}, status=HTTPStatus.CREATED)
                return

            if path == "/api/admin/allocations":
                id_pessoa = (body.get("id_pessoa") or "").strip()
                pc_id_pc = (body.get("pc_id_pc") or "").strip()
                tipo = (body.get("tipo") or "Principal").strip()
                if not id_pessoa or not pc_id_pc:
                    raise ValueError("Pessoa e PC são obrigatórios.")

                person = conn.execute("SELECT id_pessoa, nome FROM people WHERE id_pessoa = ?", (id_pessoa,)).fetchone()
                if not person:
                    raise ValueError("Pessoa não encontrada.")
                pc = conn.execute("SELECT id_pc FROM computers WHERE id_pc = ?", (pc_id_pc,)).fetchone()
                if not pc:
                    raise ValueError("PC não encontrado.")
                active_on_pc = conn.execute(
                    "SELECT id_alocacao, pessoa_nome FROM allocations WHERE pc_id_pc = ? AND (data_fim IS NULL OR data_fim = '')",
                    (pc_id_pc,),
                ).fetchone()
                if active_on_pc:
                    raise ValueError(
                        f"O PC {pc_id_pc} já está em uso por {active_on_pc['pessoa_nome']} ({active_on_pc['id_alocacao']})."
                    )

                next_num = (conn.execute("SELECT COUNT(*) FROM allocations").fetchone()[0] or 0) + 1
                id_aloc = f"ALO{next_num:04d}"
                while conn.execute("SELECT 1 FROM allocations WHERE id_alocacao = ?", (id_aloc,)).fetchone():
                    next_num += 1
                    id_aloc = f"ALO{next_num:04d}"

                cur = conn.execute(
                    """
                    INSERT INTO allocations(
                        id_alocacao, pessoa_nome, id_pessoa, pc_id_pc,
                        data_inicio, data_fim, tipo, motivo_inicio, motivo_fim,
                        observacoes, origem
                    ) VALUES (?, ?, ?, ?, ?, '', ?, ?, '', ?, 'Sistema Web')
                    """,
                    (
                        id_aloc,
                        person["nome"],
                        person["id_pessoa"],
                        pc_id_pc,
                        (body.get("data_inicio") or _today_str()).strip(),
                        tipo,
                        (body.get("motivo_inicio") or "Alocação manual").strip(),
                        (body.get("observacoes") or "").strip(),
                    ),
                )
                _log_audit(conn, "CREATE_ALLOCATION", id_aloc, f"{person['nome']} -> {pc_id_pc} ({tipo})")
                self._send_json({"id": cur.lastrowid, "id_alocacao": id_aloc}, status=HTTPStatus.CREATED)
                return

            if path.startswith("/api/admin/allocations/") and path.endswith("/close"):
                aloc_id = int(path.split("/")[4])
                al = conn.execute("SELECT id_alocacao, pessoa_nome, pc_id_pc, data_fim FROM allocations WHERE id = ?", (aloc_id,)).fetchone()
                if not al:
                    raise ValueError("Alocação não encontrada.")
                if (al["data_fim"] or "").strip():
                    raise ValueError("Alocação já está encerrada.")
                data_fim = (body.get("data_fim") or _today_str()).strip()
                motivo_fim = (body.get("motivo_fim") or "Encerramento pelo administrador").strip()
                conn.execute(
                    "UPDATE allocations SET data_fim = ?, motivo_fim = ? WHERE id = ?",
                    (data_fim, motivo_fim, aloc_id),
                )
                _log_audit(conn, "CLOSE_ALLOCATION", al["id_alocacao"], f"{al['pessoa_nome']} liberou {al['pc_id_pc']}")
                self._send_json({"ok": True})
                return

            if path == "/api/admin/simulator/commit":
                pc_oferta = (body.get("pc_oferta") or "").strip()
                id_pessoa = (body.get("id_pessoa") or "").strip()
                decisao = (body.get("decisao") or "").strip()
                efetivar = bool(body.get("efetivar", False))
                obs = (body.get("observacoes") or "").strip()
                if decisao not in ("Pendente", "Aceitou", "Recusou", "Desistiu"):
                    raise ValueError("Decisão inválida.")
                if not pc_oferta or not id_pessoa:
                    raise ValueError("PC e Pessoa são obrigatórios.")

                conn.execute(
                    """
                    INSERT INTO upgrade_decisions(pc_oferta, id_pessoa, decisao, observacoes, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (pc_oferta, id_pessoa, decisao, obs, _now_iso()),
                )

                freed_pc = ""
                if decisao == "Aceitou" and efetivar:
                    person = conn.execute(
                        "SELECT id_pessoa, nome FROM people WHERE id_pessoa = ?", (id_pessoa,)
                    ).fetchone()
                    if not person:
                        raise ValueError("Pessoa não encontrada.")
                    busy = conn.execute(
                        "SELECT id_alocacao, pessoa_nome FROM allocations WHERE pc_id_pc = ? AND (data_fim IS NULL OR data_fim = '')",
                        (pc_oferta,),
                    ).fetchone()
                    if busy:
                        raise ValueError(f"O PC {pc_oferta} já possui alocação ativa ({busy['pessoa_nome']}).")

                    today = _today_str()
                    prev = conn.execute(
                        """
                        SELECT id, id_alocacao, pc_id_pc FROM allocations
                        WHERE (id_pessoa = ? OR pessoa_nome = ?)
                          AND tipo = 'Principal'
                          AND (data_fim IS NULL OR data_fim = '')
                        """,
                        (person["id_pessoa"], person["nome"]),
                    ).fetchone()
                    if prev:
                        freed_pc = prev["pc_id_pc"]
                        conn.execute(
                            "UPDATE allocations SET data_fim = ?, motivo_fim = ? WHERE id = ?",
                            (today, f"Upgrade para {pc_oferta}", prev["id"]),
                        )

                    next_num = (conn.execute("SELECT COUNT(*) FROM allocations").fetchone()[0] or 0) + 1
                    id_aloc = f"ALO{next_num:04d}"
                    while conn.execute("SELECT 1 FROM allocations WHERE id_alocacao = ?", (id_aloc,)).fetchone():
                        next_num += 1
                        id_aloc = f"ALO{next_num:04d}"

                    conn.execute(
                        """
                        INSERT INTO allocations(
                            id_alocacao, pessoa_nome, id_pessoa, pc_id_pc,
                            data_inicio, data_fim, tipo, motivo_inicio, motivo_fim,
                            observacoes, origem
                        ) VALUES (?, ?, ?, ?, ?, '', 'Principal', ?, '', ?, 'Simulador Web')
                        """,
                        (id_aloc, person["nome"], person["id_pessoa"], pc_oferta, today, "Upgrade / Cascata", obs),
                    )
                    conn.execute(
                        "UPDATE people SET data_ultimo_upgrade = ? WHERE id_pessoa = ?",
                        (today, person["id_pessoa"]),
                    )
                    _log_audit(
                        conn,
                        "UPGRADE_COMMIT",
                        pc_oferta,
                        f"{person['nome']} aceitou {pc_oferta}" + (f" (liberou {freed_pc})" if freed_pc else ""),
                    )
                else:
                    _log_audit(conn, "UPGRADE_DECISION", pc_oferta, f"{id_pessoa}: {decisao}")

                self._send_json({"ok": True, "freed_pc": freed_pc})
                return

            if path == "/api/admin/monitors":
                id_mon = (body.get("id_monitor") or "").strip()
                if not id_mon:
                    raise ValueError("ID_Monitor é obrigatório.")
                cur = conn.execute(
                    """
                    INSERT INTO monitors(
                        id_monitor, patrimonio, marca_modelo, tipo, tamanho,
                        status, localizacao, associado_pc, projeto, observacoes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        id_mon,
                        (body.get("patrimonio") or "").strip(),
                        (body.get("marca_modelo") or "").strip(),
                        (body.get("tipo") or "").strip(),
                        (body.get("tamanho") or "").strip(),
                        (body.get("status") or "Em uso").strip(),
                        _validate_localizacao(body.get("localizacao")),
                        (body.get("associado_pc") or "").strip(),
                        (body.get("projeto") or "").strip(),
                        (body.get("observacoes") or "").strip(),
                    ),
                )
                _log_audit(conn, "CREATE_MONITOR", id_mon, "Monitor cadastrado")
                self._send_json({"id": cur.lastrowid}, status=HTTPStatus.CREATED)
                return

            if path == "/api/admin/patrimonies":
                pat = _normalize_patrimony_payload(body)
                dup = conn.execute(
                    "SELECT id FROM patrimonies WHERE LOWER(TRIM(numero_patrimonio)) = LOWER(?)",
                    (pat["numero_patrimonio"],),
                ).fetchone()
                if dup:
                    raise ValueError(
                        f"Não é permitido haver dois patrimônios com o mesmo número: '{pat['numero_patrimonio']}' já está cadastrado."
                    )
                try:
                    cur = conn.execute(
                        """
                        INSERT INTO patrimonies(
                            numero_patrimonio, nome_item, descricao, responsavel,
                            data_incorporacao, fim_garantia, valor_pago, origem, local_item, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            pat["numero_patrimonio"],
                            pat["nome_item"],
                            pat["descricao"],
                            pat["responsavel"],
                            pat["data_incorporacao"],
                            pat["fim_garantia"],
                            pat["valor_pago"],
                            pat["origem"],
                            pat["local_item"],
                            _now_iso(),
                        ),
                    )
                except Exception as exc:
                    if "duplicate" in str(exc).lower() or "1062" in str(exc):
                        raise ValueError(
                            f"Não é permitido haver dois patrimônios com o mesmo número: '{pat['numero_patrimonio']}' já está cadastrado."
                        ) from exc
                    raise
                _log_audit(conn, "CREATE_PATRIMONY", pat["numero_patrimonio"], pat["nome_item"])
                self._send_json({"id": cur.lastrowid}, status=HTTPStatus.CREATED)
                return

            if path == "/api/admin/patrimonies/import-csv":
                res = _handle_patrimonies_import_csv(conn, body)
                self._send_json(res)
                return

            if path == "/api/admin/processors":
                name = (body.get("name") or "").strip()
                threads = _to_opt_int(body.get("threads"))
                multi = _to_opt_float(body.get("multi"))
                single = _to_opt_float(body.get("single"))
                if not name or not threads or multi is None or single is None:
                    raise ValueError("Nome, Threads, Multi e Single são obrigatórios.")
                indice_cpu = multi + single * threads
                cur = conn.execute(
                    """
                    INSERT INTO processors(name, threads, multi, single, indice_cpu, fonte, data_referencia, observacoes)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        name,
                        threads,
                        multi,
                        single,
                        indice_cpu,
                        (body.get("fonte") or "Cadastro manual").strip(),
                        (body.get("data_referencia") or _today_str()).strip(),
                        (body.get("observacoes") or "").strip(),
                    ),
                )
                _log_audit(conn, "CREATE_PROCESSOR", name, f"Índice_CPU={indice_cpu}")
                self._send_json({"id": cur.lastrowid}, status=HTTPStatus.CREATED)
                return

            if path == "/api/admin/network":
                cat = (body.get("categoria") or "").strip()
                eq = (body.get("equipamento") or "").strip()
                if not cat or not eq:
                    raise ValueError("Categoria e Equipamento são obrigatórios.")
                cur = conn.execute(
                    "INSERT INTO network_devices(categoria, equipamento, ip, mac, observacoes) VALUES (?, ?, ?, ?, ?)",
                    (
                        cat,
                        eq,
                        (body.get("ip") or "").strip(),
                        (body.get("mac") or "").strip(),
                        (body.get("observacoes") or "").strip(),
                    ),
                )
                _log_audit(conn, "CREATE_NETWORK", eq, f"{cat} - {body.get('ip', '')}")
                self._send_json({"id": cur.lastrowid}, status=HTTPStatus.CREATED)
                return

            if path == "/api/admin/network/import-xlsx":
                res = _handle_network_import_xlsx(conn, body)
                self._send_json(res)
                return

            if path == "/api/admin/collab/heartbeat":
                admin_info = getattr(self, "_admin_user", None) or {}
                _touch_admin_session(conn, admin_info, active_tab=str(body.get("active_tab") or ""))
                self._send_json(_get_collab_payload(conn, admin_info))
                return

            if path == "/api/admin/collab/chat":
                admin_info = getattr(self, "_admin_user", None) or {}
                msg = " ".join(str(body.get("message") or "").split())
                if not msg:
                    raise ValueError("Digite uma mensagem para enviar.")
                if len(msg) > 1000:
                    raise ValueError("Mensagem muito longa (máximo de 1000 caracteres).")
                _touch_admin_session(conn, admin_info, active_tab=str(body.get("active_tab") or ""))
                conn.execute(
                    """
                    INSERT INTO admin_chat_messages(user_id, numero_usp, author_name, message, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        int(admin_info.get("uid") or 0),
                        str(admin_info.get("nusp") or ""),
                        str(admin_info.get("nome") or "Administrador"),
                        msg,
                        _now_iso(),
                    ),
                )
                self._send_json(_get_collab_payload(conn, admin_info), status=HTTPStatus.CREATED)
                return

            if path == "/api/admin/users":
                creator = (getattr(self, "_admin_user", None) or {}).get("actor_label") or "Administrador"
                res = _create_admin_user_record(conn, body, creator)
                self._send_json(res, status=HTTPStatus.CREATED)
                return

            if path.startswith("/api/admin/users/") and path.endswith("/dismiss"):
                target_uid = int(path.split("/")[4])
                res = _create_admin_dismissal_record(
                    conn,
                    target_uid,
                    body,
                    getattr(self, "_admin_user", None) or {},
                )
                self._send_json(res, status=HTTPStatus.CREATED)
                return

            if path == "/api/admin/resignations":
                res = _create_admin_resignation_record(
                    conn,
                    body,
                    getattr(self, "_admin_user", None) or {},
                )
                self._send_json(res, status=HTTPStatus.CREATED)
                return

            if path.startswith("/api/admin/dismissals/") and path.endswith("/respond"):
                dismissal_id = int(path.split("/")[4])
                current_uid = int((getattr(self, "_admin_user", None) or {}).get("uid") or 0)
                res = _respond_admin_dismissal_record(conn, dismissal_id, body, current_uid)
                self._send_json(res, clear_cookie=bool(res.get("logged_out")))
                return

            if path == "/api/admin/requests":
                payload = body
                if body.get("reset_item_dates") and isinstance(body.get("items"), list):
                    payload = {
                        **body,
                        "items": [
                            {k: v for k, v in it.items() if k != "adicionado_em"}
                            if isinstance(it, dict)
                            else it
                            for it in body["items"]
                        ],
                    }
                req = normalize_material_request(payload, default_item_date=_today_str())
                now = _now_iso()
                cur = conn.execute(
                    """
                    INSERT INTO material_requests(
                        created_at, orientador, laboratorio, data_solicitacao,
                        items_json, total_valor, justificativa
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        now,
                        req["orientador"],
                        req["laboratorio"],
                        req["data_solicitacao"],
                        json.dumps(req["items"], ensure_ascii=False),
                        req["total_valor"],
                        req["justificativa"],
                    ),
                )
                _log_audit(
                    conn,
                    "CREATE_MATERIAL_REQUEST",
                    f"req#{cur.lastrowid}",
                    f"{len(req['items'])} itens · Total={req['total_fmt'] or '-'}",
                )
                saved = _fetch_material_request_row(conn, int(cur.lastrowid))
                self._send_json(
                    {"ok": True, "id": cur.lastrowid, "request": _format_material_request_row(saved)},
                    status=HTTPStatus.CREATED,
                )
                return

            if path in ("/api/admin/requests/pdf", "/api/admin/requests/docx"):
                req = normalize_material_request(body)
                if path.endswith("/pdf"):
                    content = build_request_pdf(req)
                    _log_audit(conn, "EXPORT_REQUEST_PDF", f"{len(req['items'])} itens", "Solicitação exportada em PDF")
                    self._send_binary(content, "application/pdf", f"Solicitacao_Auxilio_LSEE_{_today_str()}.pdf")
                else:
                    content = build_request_docx(req)
                    _log_audit(conn, "EXPORT_REQUEST_DOCX", f"{len(req['items'])} itens", "Solicitação exportada em Word (.docx)")
                    self._send_binary(
                        content,
                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                        f"Solicitacao_Auxilio_LSEE_{_today_str()}.docx",
                    )
                return

            if path == "/api/admin/map/swap":
                info = _swap_map_stations(conn, body)
                state = compute_state(conn)
                self._send_json({"ok": True, **info, "map": _build_map_payload(conn, state, admin_mode=True)})
                return

            if path == "/api/admin/reimport":
                if os.environ.get("VERCEL") == "1":
                    raise PermissionError("Reimportação por caminho local desativada no ambiente em nuvem.")
                counts = import_xlsx_into_db(conn, DEFAULT_XLSX_PATH)
                self._send_json({"ok": True, "counts": counts})
                return

            if path == "/api/admin/controlid/users":
                nome = (body.get("nome") or "").strip()
                if not nome:
                    raise ValueError("Nome é obrigatório.")
                nome_completo = (body.get("nome_completo") or "").strip()
                registration = (body.get("registration") or "").strip()
                id_pessoa = (body.get("id_pessoa") or "").strip() or None
                orientador_id_pessoa = (body.get("orientador_id_pessoa") or "").strip() or None
                cpf = (body.get("cpf") or "").strip()
                telefone = (body.get("telefone") or "").strip()
                data_nascimento = (body.get("data_nascimento") or "").strip()
                email = (body.get("email") or "").strip()
                ativo = bool(body.get("ativo", True))
                if id_pessoa:
                    person = conn.execute(
                        "SELECT id_pessoa FROM people WHERE id_pessoa = ?",
                        (id_pessoa,),
                    ).fetchone()
                    if not person:
                        raise ValueError("Pessoa vinculada não encontrada na tabela de pessoas.")
                    existing_link = conn.execute(
                        "SELECT id FROM controlid_users WHERE id_pessoa = ?",
                        (id_pessoa,),
                    ).fetchone()
                    if existing_link:
                        raise ValueError("Esta pessoa já possui um cadastro no Control iD.")
                if orientador_id_pessoa:
                    adv = conn.execute(
                        """
                        SELECT p.id_pessoa, p.categoria, c.priority_group
                        FROM people p
                        LEFT JOIN categories c ON c.name = p.categoria
                        WHERE p.id_pessoa = ?
                        """,
                        (orientador_id_pessoa,),
                    ).fetchone()
                    if not adv:
                        raise ValueError("Orientador selecionado não encontrado na tabela de pessoas.")
                    if not _is_advisor_category(adv["categoria"], adv["priority_group"]):
                        raise ValueError("O orientador deve ter categoria mínima de Pós-Doc ou Docente.")
                photo_blob = None
                photo_updated_at = ""
                if body.get("photo_base64"):
                    photo_blob = _decode_controlid_photo(str(body.get("photo_base64")))
                    photo_updated_at = _now_iso()
                now = _now_iso()
                sync_action = "UPSERT"
                cur = conn.execute(
                    """
                    INSERT INTO controlid_users(
                        id_pessoa, orientador_id_pessoa, nome, nome_completo, registration,
                        cpf, telefone, data_nascimento, email,
                        ativo, photo_blob, photo_updated_at,
                        sync_status, sync_action, sync_error, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, '', ?)
                    """,
                    (
                        id_pessoa,
                        orientador_id_pessoa,
                        nome,
                        nome_completo,
                        registration,
                        cpf,
                        telefone,
                        data_nascimento,
                        email,
                        1 if ativo else 0,
                        photo_blob,
                        photo_updated_at,
                        sync_action,
                        now,
                    ),
                )
                _log_audit(conn, "CREATE_CONTROLID_USER", f"cid#{cur.lastrowid}", f"Usuário Control iD: {nome}")
                self._send_json({"id": cur.lastrowid}, status=HTTPStatus.CREATED)
                return

            if path.startswith("/api/admin/controlid/users/") and path.endswith("/resync"):
                cid_pk = int(path.split("/")[5])
                row = conn.execute(
                    "SELECT id, nome, ativo FROM controlid_users WHERE id = ?",
                    (cid_pk,),
                ).fetchone()
                if not row:
                    raise LookupError("Usuário Control iD não encontrado.")
                sync_action = "UPSERT"
                conn.execute(
                    """
                    UPDATE controlid_users
                    SET sync_status = 'PENDING', sync_action = ?, sync_error = '', updated_at = ?
                    WHERE id = ?
                    """,
                    (sync_action, _now_iso(), cid_pk),
                )
                self._send_json({"ok": True})
                return

            if path.startswith("/api/admin/controlid/users/") and path.endswith("/dismiss-error"):
                cid_pk = int(path.split("/")[5])
                row = conn.execute(
                    "SELECT id, sync_status FROM controlid_users WHERE id = ?",
                    (cid_pk,),
                ).fetchone()
                if not row:
                    raise LookupError("Usuário Control iD não encontrado.")
                new_status = "SYNCED" if row["sync_status"] == "ERROR" else row["sync_status"]
                conn.execute(
                    "UPDATE controlid_users SET sync_status = ?, sync_error = '' WHERE id = ?",
                    (new_status, cid_pk),
                )
                self._send_json({"ok": True})
                return

            if path == "/api/admin/controlid/dismiss-error":
                conn.execute("UPDATE controlid_sync_state SET last_error = '' WHERE id = 1")
                self._send_json({"ok": True})
                return

            self._send_json({"error": "Rota POST administrativa não encontrada."}, status=HTTPStatus.NOT_FOUND)

    def _route_admin_put(self, path: str, body: Dict[str, Any]) -> None:
        with db_session() as conn:
            if path.startswith("/api/admin/computers/"):
                pc_pk = int(path.split("/")[4])
                id_pc = (body.get("id_pc") or "").strip() or None
                conn.execute(
                    """
                    UPDATE computers
                    SET id_pc = ?, patrimonio = ?, processor_name = ?, ram_gb = ?, ssd_gb = ?, hd_gb = ?,
                        possui_gpu = ?, tipo_de_uso = ?, status_manual = ?, localizacao = ?, projeto = ?, observacoes = ?
                    WHERE id = ?
                    """,
                    (
                        id_pc,
                        (body.get("patrimonio") or "").strip(),
                        (body.get("processador") or "").strip(),
                        _to_opt_float(body.get("ram_gb")),
                        _to_opt_float(body.get("ssd_gb")),
                        _to_opt_float(body.get("hd_gb")),
                        (body.get("possui_gpu") or "").strip(),
                        (body.get("tipo_de_uso") or "").strip(),
                        (body.get("status_manual") or "").strip(),
                        _validate_localizacao(body.get("localizacao")),
                        (body.get("projeto") or "").strip(),
                        (body.get("observacoes") or "").strip(),
                        pc_pk,
                    ),
                )
                _log_audit(conn, "UPDATE_COMPUTER", id_pc or f"row#{pc_pk}", "Dados atualizados")
                self._send_json({"ok": True})
                return

            if path.startswith("/api/admin/people/"):
                p_pk = int(path.split("/")[4])
                person_row = conn.execute("SELECT id_pessoa FROM people WHERE id = ?", (p_pk,)).fetchone()
                nome_val = (body.get("nome") or "").strip()
                situacao_val = (body.get("situacao") or "").strip()
                data_saida_val = (body.get("data_saida") or "").strip()
                conn.execute(
                    """
                    UPDATE people
                    SET nome = ?, categoria = ?, ano_entrada = ?, semestre_entrada = ?,
                        situacao = ?, data_saida = ?, observacoes = ?, data_ultimo_upgrade = ?
                    WHERE id = ?
                    """,
                    (
                        nome_val,
                        (body.get("categoria") or "").strip(),
                        _to_opt_int(body.get("ano_entrada")),
                        _validate_semestre(body.get("semestre_entrada")),
                        situacao_val,
                        data_saida_val,
                        (body.get("observacoes") or "").strip(),
                        (body.get("data_ultimo_upgrade") or "").strip(),
                        p_pk,
                    ),
                )
                if person_row:
                    _sync_person_to_controlid(
                        conn,
                        person_row["id_pessoa"],
                        nome_val,
                        situacao_val,
                        data_saida_val,
                    )
                _log_audit(conn, "UPDATE_PERSON", f"row#{p_pk}", f"Atualizado: {nome_val}")
                self._send_json({"ok": True})
                return

            if path.startswith("/api/admin/allocations/"):
                aloc_pk = int(path.split("/")[4])
                al = conn.execute(
                    "SELECT id, id_alocacao, pessoa_nome, pc_id_pc FROM allocations WHERE id = ?",
                    (aloc_pk,),
                ).fetchone()
                if not al:
                    raise LookupError("Alocação não encontrada.")
                obs = (body.get("observacoes") or "").strip()
                conn.execute("UPDATE allocations SET observacoes = ? WHERE id = ?", (obs, aloc_pk))
                _log_audit(
                    conn,
                    "UPDATE_ALLOCATION_OBS",
                    al["id_alocacao"],
                    f"{al['pessoa_nome']} ({al['pc_id_pc']}) · Obs={obs or '(vazia)'}",
                )
                self._send_json({"ok": True, "observacoes": obs})
                return

            if path.startswith("/api/admin/monitors/"):
                m_pk = int(path.split("/")[4])
                conn.execute(
                    """
                    UPDATE monitors
                    SET patrimonio = ?, marca_modelo = ?, tipo = ?, tamanho = ?, status = ?,
                        localizacao = ?, associado_pc = ?, projeto = ?, observacoes = ?
                    WHERE id = ?
                    """,
                    (
                        (body.get("patrimonio") or "").strip(),
                        (body.get("marca_modelo") or "").strip(),
                        (body.get("tipo") or "").strip(),
                        (body.get("tamanho") or "").strip(),
                        (body.get("status") or "").strip(),
                        _validate_localizacao(body.get("localizacao")),
                        (body.get("associado_pc") or "").strip(),
                        (body.get("projeto") or "").strip(),
                        (body.get("observacoes") or "").strip(),
                        m_pk,
                    ),
                )
                _log_audit(conn, "UPDATE_MONITOR", f"row#{m_pk}", "Monitor atualizado")
                self._send_json({"ok": True})
                return

            if path.startswith("/api/admin/patrimonies/"):
                pat_pk = int(path.split("/")[4])
                existing = conn.execute("SELECT id FROM patrimonies WHERE id = ?", (pat_pk,)).fetchone()
                if not existing:
                    raise LookupError("Patrimônio não encontrado.")
                pat = _normalize_patrimony_payload(body)
                dup = conn.execute(
                    "SELECT id FROM patrimonies WHERE LOWER(TRIM(numero_patrimonio)) = LOWER(?) AND id != ?",
                    (pat["numero_patrimonio"], pat_pk),
                ).fetchone()
                if dup:
                    raise ValueError(
                        f"Não é permitido haver dois patrimônios com o mesmo número: '{pat['numero_patrimonio']}' já pertence a outro registro."
                    )
                try:
                    conn.execute(
                        """
                        UPDATE patrimonies
                        SET numero_patrimonio = ?, nome_item = ?, descricao = ?, responsavel = ?,
                            data_incorporacao = ?, fim_garantia = ?, valor_pago = ?, origem = ?,
                            local_item = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            pat["numero_patrimonio"],
                            pat["nome_item"],
                            pat["descricao"],
                            pat["responsavel"],
                            pat["data_incorporacao"],
                            pat["fim_garantia"],
                            pat["valor_pago"],
                            pat["origem"],
                            pat["local_item"],
                            _now_iso(),
                            pat_pk,
                        ),
                    )
                except Exception as exc:
                    if "duplicate" in str(exc).lower() or "1062" in str(exc):
                        raise ValueError(
                            f"Não é permitido haver dois patrimônios com o mesmo número: '{pat['numero_patrimonio']}' já pertence a outro registro."
                        ) from exc
                    raise
                _log_audit(conn, "UPDATE_PATRIMONY", pat["numero_patrimonio"], pat["nome_item"])
                self._send_json({"ok": True})
                return

            if path.startswith("/api/admin/processors/"):
                pr_pk = int(path.split("/")[4])
                threads = _to_opt_int(body.get("threads")) or 1
                multi = _to_opt_float(body.get("multi")) or 0.0
                single = _to_opt_float(body.get("single")) or 0.0
                indice_cpu = multi + single * threads
                conn.execute(
                    """
                    UPDATE processors
                    SET threads = ?, multi = ?, single = ?, indice_cpu = ?,
                        fonte = ?, data_referencia = ?, observacoes = ?
                    WHERE id = ?
                    """,
                    (
                        threads,
                        multi,
                        single,
                        indice_cpu,
                        (body.get("fonte") or "").strip(),
                        (body.get("data_referencia") or "").strip(),
                        (body.get("observacoes") or "").strip(),
                        pr_pk,
                    ),
                )
                _log_audit(conn, "UPDATE_PROCESSOR", f"row#{pr_pk}", f"Índice_CPU={indice_cpu}")
                self._send_json({"ok": True})
                return

            if path.startswith("/api/admin/network/"):
                net_pk = int(path.split("/")[4])
                conn.execute(
                    "UPDATE network_devices SET categoria = ?, equipamento = ?, ip = ?, mac = ?, observacoes = ? WHERE id = ?",
                    (
                        (body.get("categoria") or "").strip(),
                        (body.get("equipamento") or "").strip(),
                        (body.get("ip") or "").strip(),
                        (body.get("mac") or "").strip(),
                        (body.get("observacoes") or "").strip(),
                        net_pk,
                    ),
                )
                _log_audit(conn, "UPDATE_NETWORK", f"row#{net_pk}", "Registro de rede atualizado")
                self._send_json({"ok": True})
                return

            if path.startswith("/api/admin/requests/"):
                req_pk = int(path.split("/")[4])
                existing = _fetch_material_request_row(conn, req_pk)
                if not existing:
                    self._send_json({"error": "Solicitação não encontrada."}, status=HTTPStatus.NOT_FOUND)
                    return
                req = incorporate_material_request(dict(existing), body, _today_str())
                conn.execute(
                    """
                    UPDATE material_requests
                    SET orientador = ?, laboratorio = ?, data_solicitacao = ?,
                        items_json = ?, total_valor = ?, justificativa = ?
                    WHERE id = ?
                    """,
                    (
                        req["orientador"],
                        req["laboratorio"],
                        req["data_solicitacao"],
                        json.dumps(req["items"], ensure_ascii=False),
                        req["total_valor"],
                        req["justificativa"],
                        req_pk,
                    ),
                )
                _log_audit(
                    conn,
                    "UPDATE_MATERIAL_REQUEST",
                    f"req#{req_pk}",
                    f"{len(req['items'])} itens · Total={req['total_fmt'] or '-'}",
                )
                updated = _fetch_material_request_row(conn, req_pk)
                self._send_json({"ok": True, "id": req_pk, "request": _format_material_request_row(updated)})
                return

            if path.startswith("/api/admin/map/stations/"):
                station_code = unquote(path[len("/api/admin/map/stations/"):]).strip()
                info = _update_map_station(conn, station_code, body)
                state = compute_state(conn)
                self._send_json({"ok": True, **info, "map": _build_map_payload(conn, state, admin_mode=True)})
                return

            if path == "/api/admin/rules":
                _update_rules(conn, body)
                self._send_json({"ok": True})
                return

            if path == "/api/admin/params":
                _update_system_params(conn, body.get("params") or {})
                self._send_json({"ok": True})
                return

            if path == "/api/admin/usage-rules":
                content = str(body.get("content") or "").strip()
                if not content:
                    raise ValueError("O texto das regras de uso não pode ficar vazio.")
                now = _now_iso()
                conn.execute(
                    """
                    INSERT INTO site_contents(`key`, content, updated_at) VALUES ('usage_rules', ?, ?)
                    ON DUPLICATE KEY UPDATE content = VALUES(content), updated_at = VALUES(updated_at)
                    """,
                    (content, now),
                )
                _log_audit(conn, "UPDATE_USAGE_RULES", "usage_rules", "Regras de uso atualizadas")
                self._send_json({"ok": True, "content": content, "updated_at": now})
                return

            if path.startswith("/api/admin/users/"):
                user_pk = int(path.split("/")[4])
                adm = getattr(self, "_admin_user", None) or {}
                current_uid = int(adm.get("uid") or 0)
                perms = adm.get("permissions")
                can_manage = perms is None or ("parametros" in perms)
                res = _update_admin_user_record(
                    conn,
                    user_pk,
                    body,
                    current_uid=current_uid,
                    can_manage_permissions=can_manage,
                )
                self._send_json(res)
                return

            if path.startswith("/api/admin/controlid/users/"):
                cid_pk = int(path.split("/")[5])
                existing = conn.execute(
                    """
                    SELECT id, nome, registration, ativo, sync_status, sync_action, sync_error,
                           photo_blob, photo_updated_at
                    FROM controlid_users WHERE id = ?
                    """,
                    (cid_pk,),
                ).fetchone()
                if not existing:
                    raise LookupError("Usuário Control iD não encontrado.")
                nome = (body.get("nome") or "").strip()
                if not nome:
                    raise ValueError("Nome é obrigatório.")
                nome_completo = (body.get("nome_completo") or "").strip()
                registration = (body.get("registration") or "").strip()
                id_pessoa = (body.get("id_pessoa") or "").strip() or None
                orientador_id_pessoa = (body.get("orientador_id_pessoa") or "").strip() or None
                cpf = (body.get("cpf") or "").strip()
                telefone = (body.get("telefone") or "").strip()
                data_nascimento = (body.get("data_nascimento") or "").strip()
                email = (body.get("email") or "").strip()
                ativo = bool(body.get("ativo", True))
                if id_pessoa:
                    person = conn.execute(
                        "SELECT id_pessoa FROM people WHERE id_pessoa = ?",
                        (id_pessoa,),
                    ).fetchone()
                    if not person:
                        raise ValueError("Pessoa vinculada não encontrada na tabela de pessoas.")
                    other = conn.execute(
                        "SELECT id FROM controlid_users WHERE id_pessoa = ? AND id <> ?",
                        (id_pessoa, cid_pk),
                    ).fetchone()
                    if other:
                        raise ValueError("Esta pessoa já está vinculada a outro usuário do Control iD.")
                if orientador_id_pessoa:
                    adv = conn.execute(
                        """
                        SELECT p.id_pessoa, p.categoria, c.priority_group
                        FROM people p
                        LEFT JOIN categories c ON c.name = p.categoria
                        WHERE p.id_pessoa = ?
                        """,
                        (orientador_id_pessoa,),
                    ).fetchone()
                    if not adv:
                        raise ValueError("Orientador selecionado não encontrado na tabela de pessoas.")
                    if not _is_advisor_category(adv["categoria"], adv["priority_group"]):
                        raise ValueError("O orientador deve ter categoria mínima de Pós-Doc ou Docente.")

                now = _now_iso()
                photo_blob = existing["photo_blob"]
                photo_updated_at = existing["photo_updated_at"] or ""
                photo_changed = False
                if body.get("remove_photo"):
                    photo_blob = None
                    photo_updated_at = ""
                    photo_changed = True
                elif body.get("photo_base64"):
                    photo_blob = _decode_controlid_photo(str(body.get("photo_base64")))
                    photo_updated_at = now
                    photo_changed = True

                device_fields_changed = (
                    nome != (existing["nome"] or "")
                    or registration != (existing["registration"] or "")
                    or (1 if ativo else 0) != int(existing["ativo"] or 0)
                    or photo_changed
                )
                new_sync_status = "PENDING" if device_fields_changed else existing["sync_status"]
                new_sync_action = "UPSERT" if device_fields_changed else existing["sync_action"]
                new_sync_error = "" if device_fields_changed else (existing["sync_error"] or "")

                conn.execute(
                    """
                    UPDATE controlid_users
                    SET id_pessoa = ?, orientador_id_pessoa = ?, nome = ?, nome_completo = ?, registration = ?,
                        cpf = ?, telefone = ?, data_nascimento = ?, email = ?,
                        ativo = ?, photo_blob = ?, photo_updated_at = ?,
                        sync_status = ?, sync_action = ?, sync_error = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        id_pessoa,
                        orientador_id_pessoa,
                        nome,
                        nome_completo,
                        registration,
                        cpf,
                        telefone,
                        data_nascimento,
                        email,
                        1 if ativo else 0,
                        photo_blob,
                        photo_updated_at,
                        new_sync_status,
                        new_sync_action,
                        new_sync_error,
                        now,
                        cid_pk,
                    ),
                )
                _log_audit(conn, "UPDATE_CONTROLID_USER", f"cid#{cid_pk}", f"Atualizado: {nome} (ativo={ativo})")
                self._send_json({"ok": True})
                return

            self._send_json({"error": "Rota PUT administrativa não encontrada."}, status=HTTPStatus.NOT_FOUND)

    def _route_admin_delete(self, path: str) -> None:
        with db_session() as conn:
            if path.startswith("/api/admin/users/"):
                raise PermissionError(
                    "A exclusão unilateral foi substituída pela solicitação de demissão com prazo de 7 dias."
                )
            if path.startswith("/api/admin/monitors/"):
                m_pk = int(path.split("/")[4])
                conn.execute("DELETE FROM monitors WHERE id = ?", (m_pk,))
                _log_audit(conn, "DELETE_MONITOR", f"row#{m_pk}", "Monitor removido")
                self._send_json({"ok": True})
                return
            if path.startswith("/api/admin/patrimonies/"):
                pat_pk = int(path.split("/")[4])
                existing = conn.execute(
                    "SELECT numero_patrimonio, nome_item FROM patrimonies WHERE id = ?",
                    (pat_pk,),
                ).fetchone()
                if not existing:
                    raise LookupError("Patrimônio não encontrado.")
                conn.execute("DELETE FROM patrimonies WHERE id = ?", (pat_pk,))
                _log_audit(
                    conn,
                    "DELETE_PATRIMONY",
                    existing["numero_patrimonio"] or f"row#{pat_pk}",
                    existing["nome_item"] or "Patrimônio removido",
                )
                self._send_json({"ok": True})
                return
            if path.startswith("/api/admin/network/"):
                net_pk = int(path.split("/")[4])
                conn.execute("DELETE FROM network_devices WHERE id = ?", (net_pk,))
                _log_audit(conn, "DELETE_NETWORK", f"row#{net_pk}", "Dispositivo de rede removido")
                self._send_json({"ok": True})
                return
            if path.startswith("/api/admin/requests/"):
                req_pk = int(path.split("/")[4])
                conn.execute("DELETE FROM material_requests WHERE id = ?", (req_pk,))
                _log_audit(conn, "DELETE_MATERIAL_REQUEST", f"req#{req_pk}", "Solicitação removida")
                self._send_json({"ok": True})
                return
            if path.startswith("/api/admin/controlid/users/"):
                cid_pk = int(path.split("/")[5])
                row = conn.execute(
                    "SELECT id, nome, controlid_id, ativo, sync_status FROM controlid_users WHERE id = ?",
                    (cid_pk,),
                ).fetchone()
                if not row:
                    raise LookupError("Usuário Control iD não encontrado.")
                if row["ativo"]:
                    conn.execute(
                        """
                        UPDATE controlid_users
                        SET ativo = 0, sync_action = 'UPSERT', sync_status = 'PENDING',
                            sync_error = '', updated_at = ?
                        WHERE id = ?
                        """,
                        (_now_iso(), cid_pk),
                    )
                    _log_audit(conn, "DEACTIVATE_CONTROLID_USER", f"cid#{cid_pk}", f"Acesso bloqueado (sem grupo): {row['nome']}")
                elif row["controlid_id"] is None:
                    conn.execute("DELETE FROM controlid_users WHERE id = ?", (cid_pk,))
                    _log_audit(conn, "DELETE_CONTROLID_USER", f"cid#{cid_pk}", f"Removido: {row['nome']}")
                else:
                    conn.execute(
                        """
                        UPDATE controlid_users
                        SET ativo = 0, sync_action = 'DELETE', sync_status = 'PENDING',
                            sync_error = '', updated_at = ?
                        WHERE id = ?
                        """,
                        (_now_iso(), cid_pk),
                    )
                    _log_audit(conn, "DELETE_CONTROLID_USER", f"cid#{cid_pk}", f"Exclusão definitiva enfileirada: {row['nome']}")
                self._send_json({"ok": True})
                return
            self._send_json({"error": "Rota DELETE administrativa não encontrada."}, status=HTTPStatus.NOT_FOUND)


app = Flask(__name__, static_folder=None)


@app.route("/", defaults={"req_path": ""}, methods=["GET", "POST", "PUT", "DELETE"])
@app.route("/<path:req_path>", methods=["GET", "POST", "PUT", "DELETE"])
def dispatch(req_path: str) -> Response:
    """Roteador WSGI único compatível com Vercel Serverless e execução local."""
    ctrl = LSEEController()
    path = "/" + req_path if req_path else "/"
    method = request.method.upper()
    if method == "GET":
        qs = {k: request.args.getlist(k) for k in request.args.keys()}
        return ctrl.handle_get(path, qs)
    if method == "POST":
        return ctrl.handle_post(path)
    if method == "PUT":
        return ctrl.handle_put(path)
    if method == "DELETE":
        return ctrl.handle_delete(path)
    ctrl._send_json({"error": "Método não permitido."}, status=HTTPStatus.METHOD_NOT_ALLOWED)
    return ctrl._response  # type: ignore[return-value]


def run_server(host: str, port: int, open_browser: bool = False) -> None:
    """Inicia o servidor HTTP Flask/Werkzeug localmente."""
    from werkzeug.serving import make_server

    try:
        server = make_server(host, port, app, threaded=True)
    except OSError as exc:
        raise SystemExit(
            f"Erro ao abrir {host}:{port} ({exc}). "
            "Já existe outro servidor rodando nessa porta. Execute com --restart para substituir."
        ) from exc

    open_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
    url = f"http://{open_host}:{port}"
    print(f"Servidor LSEE Alocação de Recursos rodando em {url}")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nEncerrando servidor...")
    finally:
        server.server_close()
