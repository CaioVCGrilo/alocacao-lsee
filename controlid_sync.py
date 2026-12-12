"""Serviço local 24h de sincronização bidirecional entre MySQL e Control iD (iDFace Pro).

Executa na máquina local (mesma rede do Control iD) e conecta diretamente ao MySQL,
sem consumir requisições da Vercel.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from dotenv import load_dotenv

from app.config import BASE_DIR
from app.db import ensure_schema_initialized, get_connection

load_dotenv(BASE_DIR / ".env")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("controlid_sync")

_RUNNING = True


def _handle_stop(signum: int, _frame: Any) -> None:
    global _RUNNING
    log.info("Sinal %s recebido. Encerrando serviço...", signum)
    _RUNNING = False


signal.signal(signal.SIGINT, _handle_stop)
signal.signal(signal.SIGTERM, _handle_stop)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class ControlIDClient:
    """Cliente HTTP para a API REST da linha de acesso Control iD (modo Standalone)."""

    def __init__(self, base_url: str, login_user: str, password: str, timeout: int = 10) -> None:
        self.base_url = base_url.rstrip("/")
        self.login_user = login_user
        self.password = password
        self.timeout = timeout
        self.session: Optional[str] = None

    def _raw_request(
        self,
        path: str,
        data: Optional[bytes] = None,
        content_type: str = "application/json",
        method: str = "POST",
    ) -> bytes:
        url = f"{self.base_url}{path}"
        req = urllib.request.Request(url, data=data, method=method)
        if content_type:
            req.add_header("Content-Type", content_type)
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return resp.read()

    def login(self) -> str:
        payload = json.dumps({"login": self.login_user, "password": self.password}).encode("utf-8")
        raw = self._raw_request("/login.fcgi", data=payload)
        data = json.loads(raw.decode("utf-8"))
        token = data.get("session")
        if not token:
            raise RuntimeError(f"Falha no login Control iD: {data}")
        self.session = str(token)
        return self.session

    def _ensure_session(self) -> str:
        if not self.session:
            return self.login()
        return self.session

    def post_json(self, endpoint: str, body: Dict[str, Any], retry_auth: bool = True) -> Dict[str, Any]:
        session = self._ensure_session()
        sep = "&" if "?" in endpoint else "?"
        path = f"{endpoint}{sep}session={urllib.parse.quote(session)}"
        payload = json.dumps(body).encode("utf-8")
        try:
            raw = self._raw_request(path, data=payload, content_type="application/json")
            return json.loads(raw.decode("utf-8")) if raw else {}
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and retry_auth:
                self.session = None
                return self.post_json(endpoint, body, retry_auth=False)
            err_body = exc.read().decode("utf-8", errors="ignore")
            raise RuntimeError(f"HTTP {exc.code} em {endpoint}: {err_body}") from exc

    def create_user(self, name: str, registration: str = "") -> int:
        res = self.post_json(
            "/create_objects.fcgi",
            {
                "object": "users",
                "values": [{"name": name, "registration": registration or ""}],
            },
        )
        ids = res.get("ids") or []
        if not ids:
            raise RuntimeError(f"Control iD não retornou ID ao criar usuário: {res}")
        return int(ids[0])

    def modify_user(self, controlid_id: int, name: str, registration: str = "") -> None:
        self.post_json(
            "/modify_objects.fcgi",
            {
                "object": "users",
                "values": {"name": name, "registration": registration or ""},
                "where": {"users": {"id": int(controlid_id)}},
            },
        )

    def destroy_user(self, controlid_id: int) -> None:
        self.post_json(
            "/destroy_objects.fcgi",
            {
                "object": "users",
                "where": {"users": {"id": int(controlid_id)}},
            },
        )

    def get_user_groups(self, controlid_id: int) -> List[Dict[str, Any]]:
        res = self.post_json(
            "/load_objects.fcgi",
            {
                "object": "user_groups",
                "where": {"user_groups": {"user_id": int(controlid_id)}},
            },
        )
        return list(res.get("user_groups") or [])

    def remove_user_from_groups(self, controlid_id: int) -> None:
        self.post_json(
            "/destroy_objects.fcgi",
            {
                "object": "user_groups",
                "where": {"user_groups": {"user_id": int(controlid_id)}},
            },
        )

    def ensure_user_in_group(self, controlid_id: int, group_id: int = 1) -> None:
        existing = self.get_user_groups(controlid_id)
        if existing:
            return
        self.post_json(
            "/create_objects.fcgi",
            {
                "object": "user_groups",
                "values": [{"user_id": int(controlid_id), "group_id": int(group_id)}],
            },
        )

    def set_user_image(
        self,
        controlid_id: int,
        image_bytes: bytes,
        match: int = 1,
        retry_auth: bool = True,
    ) -> None:
        session = self._ensure_session()
        ts = int(time.time())
        path = (
            f"/user_set_image.fcgi?user_id={int(controlid_id)}"
            f"&timestamp={ts}&match={int(match)}&session={urllib.parse.quote(session)}"
        )
        try:
            raw = self._raw_request(path, data=image_bytes, content_type="application/octet-stream")
            if raw:
                res = json.loads(raw.decode("utf-8"))
                if isinstance(res, dict) and res.get("errors"):
                    raise RuntimeError(f"Erro ao gravar foto no Control iD: {res['errors']}")
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and retry_auth:
                self.session = None
                self.set_user_image(controlid_id, image_bytes, match=match, retry_auth=False)
                return
            err_body = exc.read().decode("utf-8", errors="ignore")
            raise RuntimeError(f"HTTP {exc.code} em user_set_image.fcgi: {err_body}") from exc

    def get_user_image(self, controlid_id: int, retry_auth: bool = True) -> Optional[bytes]:
        session = self._ensure_session()
        path = f"/user_get_image.fcgi?user_id={int(controlid_id)}&session={urllib.parse.quote(session)}"
        try:
            raw = self._raw_request(path, data=b"", content_type="application/json")
            if raw and (raw.startswith(b"\xff\xd8\xff") or raw.startswith(b"\x89PNG\r\n\x1a\n")):
                return raw
            return None
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and retry_auth:
                self.session = None
                return self.get_user_image(controlid_id, retry_auth=False)
            if exc.code == 404:
                return None
            return None

    def load_user(self, controlid_id: int) -> Optional[Dict[str, Any]]:
        res = self.post_json(
            "/load_objects.fcgi",
            {
                "object": "users",
                "where": {"users": {"id": int(controlid_id)}},
            },
        )
        users = res.get("users") or []
        return users[0] if users else None

    def load_all_users(self) -> List[Dict[str, Any]]:
        all_users: List[Dict[str, Any]] = []
        offset = 0
        limit = 200
        while True:
            res = self.post_json(
                "/load_objects.fcgi",
                {
                    "object": "users",
                    "order": ["id"],
                    "limit": limit,
                    "offset": offset,
                },
            )
            batch = list(res.get("users") or [])
            if not batch:
                break
            all_users.extend(batch)
            if len(batch) < limit:
                break
            offset += len(batch)
        return all_users

    def load_change_logs(self, after_id: int) -> List[Dict[str, Any]]:
        res = self.post_json(
            "/load_objects.fcgi",
            {
                "object": "change_logs",
                "where": {"change_logs": {"id": {">": int(after_id)}}},
                "order": ["id"],
                "limit": 100,
            },
        )
        return list(res.get("change_logs") or [])

    def export_objects_raw(self, objects: List[Dict[str, Any]], retry_auth: bool = True) -> bytes:
        session = self._ensure_session()
        path = f"/export_objects.fcgi?session={urllib.parse.quote(session)}"
        payload = json.dumps({"objects": objects}).encode("utf-8")
        try:
            return self._raw_request(path, data=payload, content_type="application/json")
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and retry_auth:
                self.session = None
                return self.export_objects_raw(objects, retry_auth=False)
            err_body = exc.read().decode("utf-8", errors="ignore")
            raise RuntimeError(f"HTTP {exc.code} em export_objects.fcgi: {err_body}") from exc

    def load_object_table(self, obj_name: str) -> List[Dict[str, Any]]:
        all_rows: List[Dict[str, Any]] = []
        offset = 0
        limit = 200
        while True:
            res = self.post_json(
                "/load_objects.fcgi",
                {"object": obj_name, "limit": limit, "offset": offset},
            )
            batch = list(res.get(obj_name) or [])
            if not batch:
                break
            all_rows.extend(batch)
            if len(batch) < limit:
                break
            offset += len(batch)
        return all_rows


def _push_pending_to_device(
    conn: Any,
    client: ControlIDClient,
    ignore_until: Dict[int, float],
    default_group_id: int = 1,
) -> None:
    pending = conn.execute(
        """
        SELECT id, controlid_id, nome, registration, ativo, photo_blob, sync_action
        FROM controlid_users
        WHERE sync_status = 'PENDING'
        ORDER BY updated_at ASC, id ASC
        LIMIT 20
        """
    ).fetchall()

    for row in pending:
        uid = row["id"]
        cid = row["controlid_id"]
        action = (row["sync_action"] or "UPSERT").upper()
        nome = row["nome"]
        reg = row["registration"] or ""
        try:
            if action == "DELETE":
                if cid is not None:
                    ignore_until[int(cid)] = time.monotonic() + 15.0
                    try:
                        client.destroy_user(int(cid))
                    except RuntimeError as exc:
                        if "not found" not in str(exc).lower():
                            raise
                conn.execute("DELETE FROM controlid_users WHERE id = ?", (uid,))
                conn.commit()
                log.info("Excluído definitivamente do Control iD e do MySQL: %s (cid=%s)", nome, cid)
            else:
                is_existing = cid is not None
                if cid is None:
                    new_cid = client.create_user(nome, reg)
                    cid = new_cid
                    ignore_until[int(cid)] = time.monotonic() + 15.0
                    # Persiste controlid_id imediatamente para não perder o vínculo se a foto falhar
                    conn.execute(
                        "UPDATE controlid_users SET controlid_id = ? WHERE id = ?",
                        (int(cid), uid),
                    )
                    conn.commit()
                else:
                    ignore_until[int(cid)] = time.monotonic() + 15.0
                    try:
                        client.modify_user(int(cid), nome, reg)
                    except RuntimeError:
                        cid = client.create_user(nome, reg)
                        ignore_until[int(cid)] = time.monotonic() + 15.0
                        conn.execute(
                            "UPDATE controlid_users SET controlid_id = ? WHERE id = ?",
                            (int(cid), uid),
                        )
                        conn.commit()

                if row["photo_blob"]:
                    client.set_user_image(int(cid), bytes(row["photo_blob"]), match=0 if is_existing else 1)

                if row["ativo"]:
                    client.ensure_user_in_group(int(cid), default_group_id)
                else:
                    client.remove_user_from_groups(int(cid))

                conn.execute(
                    """
                    UPDATE controlid_users
                    SET controlid_id = ?, sync_status = 'SYNCED', sync_error = '', last_synced_at = ?
                    WHERE id = ?
                    """,
                    (int(cid), _now_iso(), uid),
                )
                conn.commit()
                status_lbl = "liberado" if row["ativo"] else "bloqueado (sem grupo)"
                log.info("Sincronizado para Control iD [%s]: %s (cid=%s)", status_lbl, nome, cid)
        except Exception as exc:
            conn.rollback()
            conn.execute(
                """
                UPDATE controlid_users
                SET sync_status = 'ERROR', sync_error = ?
                WHERE id = ?
                """,
                (str(exc)[:500], uid),
            )
            conn.commit()
            log.error("Erro ao sincronizar usuário id=%s (%s): %s", uid, nome, exc)


def _pull_changes_from_device(
    conn: Any,
    client: ControlIDClient,
    ignore_until: Dict[int, float],
) -> None:
    state_row = conn.execute(
        "SELECT last_change_log_id FROM controlid_sync_state WHERE id = 1"
    ).fetchone()
    last_id = int(state_row["last_change_log_id"]) if state_row else 0

    changes = client.load_change_logs(last_id)
    if not changes:
        return

    max_id = last_id
    for ch in changes:
        ch_id = int(ch.get("id") or 0)
        if ch_id > max_id:
            max_id = ch_id

        obj_name = str(ch.get("object") or "").lower()
        ch_op = str(ch.get("operation") or ch.get("type") or "").lower()
        obj_id = ch.get("object_id")
        if obj_id is None or obj_name not in ("users", "face_templates", "templates"):
            continue
        cid = int(obj_id)

        exp = ignore_until.get(cid, 0.0)
        if time.monotonic() < exp:
            continue

        is_delete_op = obj_name == "users" and ch_op in ("deleted", "delete", "removed", "remove", "3")
        dev_user = None if is_delete_op else client.load_user(cid)

        if is_delete_op or (obj_name == "users" and dev_user is None):
            existing = conn.execute(
                "SELECT id, nome FROM controlid_users WHERE controlid_id = ?",
                (cid,),
            ).fetchone()
            if existing:
                conn.execute("DELETE FROM controlid_users WHERE id = ?", (existing["id"],))
                log.info("Usuário excluído no Control iD removido do MySQL: %s (cid=%s)", existing["nome"], cid)
            continue

        if obj_name == "users" and dev_user is not None:
            nome = (dev_user.get("name") or f"Usuário {cid}").strip()
            reg = (dev_user.get("registration") or "").strip()
            photo = client.get_user_image(cid)
            now = _now_iso()

            existing = conn.execute(
                "SELECT id, photo_blob FROM controlid_users WHERE controlid_id = ?",
                (cid,),
            ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE controlid_users
                    SET nome = ?, registration = ?, ativo = 1,
                        photo_blob = COALESCE(?, photo_blob),
                        photo_updated_at = CASE WHEN ? IS NOT NULL THEN ? ELSE photo_updated_at END,
                        sync_status = 'SYNCED', sync_action = 'UPSERT', sync_error = '',
                        last_synced_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (nome, reg, photo, photo, now, now, now, existing["id"]),
                )
                log.info("Usuário atualizado do Control iD -> MySQL: %s (cid=%s)", nome, cid)
            else:
                conn.execute(
                    """
                    INSERT INTO controlid_users(
                        controlid_id, nome, registration, ativo, photo_blob, photo_updated_at,
                        sync_status, sync_action, sync_error, last_synced_at, updated_at
                    ) VALUES (?, ?, ?, 1, ?, ?, 'SYNCED', 'UPSERT', '', ?, ?)
                    """,
                    (cid, nome, reg, photo, now if photo else "", now, now),
                )
                log.info("Novo usuário do Control iD -> MySQL: %s (cid=%s)", nome, cid)

    conn.execute(
        "UPDATE controlid_sync_state SET last_change_log_id = ? WHERE id = 1",
        (max_id,),
    )
    conn.commit()


def import_all_users_from_device(
    conn: Any,
    client: ControlIDClient,
) -> Dict[str, int]:
    """Importa todos os usuários e fotos do Control iD para o MySQL (carga inicial)."""
    users = client.load_all_users()
    inserted = 0
    updated = 0
    photos = 0
    now = _now_iso()

    for idx, dev_user in enumerate(users, start=1):
        cid = int(dev_user["id"])
        nome = (dev_user.get("name") or f"Usuário {cid}").strip()
        reg = (dev_user.get("registration") or "").strip()
        photo = client.get_user_image(cid)
        if photo:
            photos += 1

        existing = conn.execute(
            "SELECT id FROM controlid_users WHERE controlid_id = ?",
            (cid,),
        ).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE controlid_users
                SET nome = ?, registration = ?, ativo = 1,
                    photo_blob = COALESCE(?, photo_blob),
                    photo_updated_at = CASE WHEN ? IS NOT NULL THEN ? ELSE photo_updated_at END,
                    sync_status = 'SYNCED', sync_action = 'UPSERT', sync_error = '',
                    last_synced_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (nome, reg, photo, photo, now, now, now, existing["id"]),
            )
            updated += 1
        else:
            conn.execute(
                """
                INSERT INTO controlid_users(
                    controlid_id, nome, registration, ativo, photo_blob, photo_updated_at,
                    sync_status, sync_action, sync_error, last_synced_at, updated_at
                ) VALUES (?, ?, ?, 1, ?, ?, 'SYNCED', 'UPSERT', '', ?, ?)
                """,
                (cid, nome, reg, photo, now if photo else "", now, now),
            )
            inserted += 1

        if idx % 20 == 0:
            conn.commit()
            log.info("Importando usuários do Control iD: %d/%d...", idx, len(users))

    # Avança last_change_log_id para o último log atual para evitar reprocessamento antigo
    state_row = conn.execute(
        "SELECT last_change_log_id FROM controlid_sync_state WHERE id = 1"
    ).fetchone()
    max_id = int(state_row["last_change_log_id"]) if state_row else 0
    while True:
        changes = client.load_change_logs(max_id)
        if not changes:
            break
        batch_max = max(int(ch.get("id") or 0) for ch in changes)
        if batch_max <= max_id:
            break
        max_id = batch_max

    conn.execute(
        "UPDATE controlid_sync_state SET last_change_log_id = ? WHERE id = 1",
        (max_id,),
    )
    conn.commit()
    log.info(
        "Importação inicial concluída: total=%d, novos=%d, atualizados=%d, fotos=%d",
        len(users),
        inserted,
        updated,
        photos,
    )
    return {
        "total": len(users),
        "inserted": inserted,
        "updated": updated,
        "photos": photos,
    }


def export_users_backup(client: ControlIDClient, backup_dir: str | Path, retention_days: int = 30) -> Dict[str, Any]:
    """Gera backup .zip no formato 'Somente Usuários' e mantém os últimos 30 dias."""
    target_dir = Path(backup_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    ts_label = datetime.now().strftime("%Y%m%d_%H%M%S")
    zip_path = target_dir / f"controlid_somente_usuarios_{ts_label}.zip"

    users = client.load_all_users()
    cards: List[Dict[str, Any]] = []
    templates: List[Dict[str, Any]] = []
    try:
        cards = client.load_object_table("cards")
    except Exception:
        pass
    try:
        templates = client.load_object_table("templates")
    except Exception:
        pass

    native_export: Optional[bytes] = None
    try:
        native_export = client.export_objects_raw(
            [
                {"object": "users", "columns": ["id", "name", "registration"]},
                {"object": "cards", "columns": ["id", "user_id", "value"]},
                {"object": "templates", "columns": ["id", "user_id", "template"]},
            ]
        )
    except Exception:
        native_export = None

    photos_count = 0
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if native_export:
            ext = "zip" if native_export[:2] == b"PK" else "csv"
            zf.writestr(f"controlid_export_objects.{ext}", native_export)

        csv_buf = io.StringIO()
        writer = csv.writer(csv_buf, delimiter=";")
        writer.writerow(["id", "name", "registration"])
        for u in users:
            writer.writerow([u.get("id", ""), u.get("name", ""), u.get("registration", "")])
        zf.writestr("users.csv", csv_buf.getvalue().encode("utf-8-sig"))

        zf.writestr(
            "backup_data.json",
            json.dumps(
                {"exported_at": _now_iso(), "users": users, "cards": cards, "templates": templates},
                ensure_ascii=False,
                indent=2,
            ).encode("utf-8"),
        )

        for u in users:
            cid = int(u["id"])
            img = client.get_user_image(cid)
            if img:
                ext = "png" if img.startswith(b"\x89PNG\r\n\x1a\n") else "jpg"
                zf.writestr(f"user_images/{cid}.{ext}", img)
                photos_count += 1

    # Mantém backups dos últimos 30 dias e remove os mais antigos
    cutoff_ts = time.time() - (max(1, int(retention_days)) * 86400.0)
    for old_file in target_dir.glob("controlid_somente_usuarios_*.zip"):
        try:
            if old_file != zip_path and old_file.stat().st_mtime < cutoff_ts:
                old_file.unlink()
        except Exception:
            pass

    log.info(
        "Backup 'Somente Usuários' salvo em %s (usuários=%d, fotos=%d, cartões=%d)",
        zip_path.name,
        len(users),
        photos_count,
        len(cards),
    )
    return {
        "path": str(zip_path),
        "users": len(users),
        "photos": photos_count,
        "cards": len(cards),
    }


def sync_missing_device_users_on_startup(conn: Any, client: ControlIDClient) -> int:
    """Verifica na inicialização se há usuários no Control iD ausentes no MySQL e os importa."""
    device_users = client.load_all_users()
    existing_rows = conn.execute(
        "SELECT controlid_id FROM controlid_users WHERE controlid_id IS NOT NULL"
    ).fetchall()
    existing_ids = {int(r["controlid_id"]) for r in existing_rows}

    missing = [u for u in device_users if int(u["id"]) not in existing_ids]
    if not missing:
        log.info("Verificação inicial: todos os %d usuários do Control iD já estão no MySQL.", len(device_users))
        return 0

    log.info("Verificação inicial: encontrados %d usuário(s) no Control iD ausentes no MySQL. Importando...", len(missing))
    now = _now_iso()
    imported = 0
    for dev_user in missing:
        cid = int(dev_user["id"])
        nome = (dev_user.get("name") or f"Usuário {cid}").strip()
        reg = (dev_user.get("registration") or "").strip()
        photo = client.get_user_image(cid)
        conn.execute(
            """
            INSERT INTO controlid_users(
                controlid_id, nome, registration, ativo, photo_blob, photo_updated_at,
                sync_status, sync_action, sync_error, last_synced_at, updated_at
            ) VALUES (?, ?, ?, 1, ?, ?, 'SYNCED', 'UPSERT', '', ?, ?)
            """,
            (cid, nome, reg, photo, now if photo else "", now, now),
        )
        imported += 1
        if imported % 20 == 0:
            conn.commit()
    conn.commit()
    log.info("Verificação inicial concluída: %d usuário(s) importado(s) do Control iD.", imported)
    return imported


def _maybe_run_auto_backup(client: ControlIDClient) -> None:
    if os.environ.get("BACKUP_ENABLED", "0").strip() != "1":
        return
    backup_dir = os.environ.get("BACKUP_DIR", "").strip()
    if not backup_dir:
        return
    try:
        interval_hours = max(1.0, float(os.environ.get("BACKUP_INTERVAL_HOURS", "24")))
    except ValueError:
        interval_hours = 24.0

    target_dir = Path(backup_dir)
    if target_dir.exists():
        existing = sorted(
            target_dir.glob("controlid_somente_usuarios_*.zip"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if existing:
            age_seconds = time.time() - existing[0].stat().st_mtime
            if age_seconds < interval_hours * 3600.0:
                return
    export_users_backup(client, target_dir)


def _update_heartbeat(conn: Any, device_ip: str, last_error: str = "") -> None:
    conn.execute(
        """
        INSERT INTO controlid_sync_state(id, last_change_log_id, last_heartbeat, device_ip, last_error)
        VALUES (1, 0, ?, ?, ?)
        ON DUPLICATE KEY UPDATE last_heartbeat = VALUES(last_heartbeat),
                                device_ip = VALUES(device_ip),
                                last_error = VALUES(last_error)
        """,
        (_now_iso(), device_ip, last_error[:500]),
    )
    conn.commit()


def run_sync_loop(
    stop_event: Optional[threading.Event] = None,
    on_status: Optional[Callable[[str, str], None]] = None,
) -> int:
    device_url = os.environ.get("CONTROLID_URL", "").strip()
    if not device_url:
        msg = "Defina CONTROLID_URL (ex: http://192.168.0.129)"
        log.error(msg)
        if on_status:
            on_status("ERROR", msg)
        return 1

    if not device_url.startswith(("http://", "https://")):
        device_url = f"http://{device_url}"

    device_login = os.environ.get("CONTROLID_LOGIN", "admin").strip()
    device_password = os.environ.get("CONTROLID_PASSWORD", "admin")
    poll_interval = max(1.0, float(os.environ.get("CONTROLID_POLL_INTERVAL", "3")))
    device_poll_interval = max(2.0, float(os.environ.get("CONTROLID_DEVICE_POLL_INTERVAL", "5")))
    try:
        default_group_id = int(os.environ.get("CONTROLID_DEFAULT_GROUP_ID", "1"))
    except ValueError:
        default_group_id = 1
    device_host = urllib.parse.urlparse(device_url).hostname or device_url

    client = ControlIDClient(device_url, device_login, device_password)
    ignore_until: Dict[int, float] = {}

    log.info("Iniciando serviço Control iD Sync -> %s", device_url)
    if on_status:
        on_status("STARTING", f"Conectando a {device_host}...")

    conn = None
    startup_checked = False
    last_device_poll = 0.0
    last_hb = 0.0

    def _should_stop() -> bool:
        if stop_event is not None and stop_event.is_set():
            return True
        return not _RUNNING

    while not _should_stop():
        try:
            if conn is None:
                conn = get_connection()
                ensure_schema_initialized(conn)
                log.info("Conectado ao MySQL com sucesso.")

            if not startup_checked:
                sync_missing_device_users_on_startup(conn, client)
                startup_checked = True

            _push_pending_to_device(conn, client, ignore_until, default_group_id=default_group_id)

            now_mono = time.monotonic()
            if now_mono - last_device_poll >= device_poll_interval:
                _pull_changes_from_device(conn, client, ignore_until)
                last_device_poll = now_mono

            if now_mono - last_hb >= 10.0:
                _update_heartbeat(conn, device_host, "")
                _maybe_run_auto_backup(client)
                last_hb = now_mono
                if on_status:
                    on_status("RUNNING", f"Online · {device_host}")
        except Exception as exc:
            log.error("Erro no ciclo de sincronização: %s", exc)
            if on_status:
                on_status("ERROR", str(exc))
            if conn is not None:
                try:
                    _update_heartbeat(conn, device_host, str(exc))
                except Exception:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    conn = None
        for _ in range(int(poll_interval * 5)):
            if _should_stop():
                break
            time.sleep(0.2)

    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
    log.info("Serviço encerrado.")
    if on_status:
        on_status("STOPPED", "Serviço parado")
    return 0


def main() -> int:
    return run_sync_loop()


if __name__ == "__main__":
    sys.exit(main())
