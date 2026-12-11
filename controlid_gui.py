"""Aplicativo Desktop (Windows) para configurar e executar a sincronização Control iD <-> MySQL."""

from __future__ import annotations

import json
import logging
import os
import queue
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk
from typing import Dict

import pymysql

import controlid_sync
from app.db import ensure_schema_initialized, get_connection

APP_NAME = "LSEE-ControlID-Sync"
REG_RUN_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"


def get_config_path() -> Path:
    appdata = os.environ.get("APPDATA") or str(Path.home())
    cfg_dir = Path(appdata) / APP_NAME
    cfg_dir.mkdir(parents=True, exist_ok=True)
    return cfg_dir / "config.json"


def load_saved_config() -> Dict[str, str]:
    defaults = {
        "DB_HOST": os.environ.get("DB_HOST", ""),
        "DB_PORT": os.environ.get("DB_PORT", "3306"),
        "DB_NAME": os.environ.get("DB_NAME", ""),
        "DB_USER": os.environ.get("DB_USER", ""),
        "DB_PASSWORD": os.environ.get("DB_PASSWORD", ""),
        "CONTROLID_URL": os.environ.get("CONTROLID_URL", "http://192.168.0.129"),
        "CONTROLID_LOGIN": os.environ.get("CONTROLID_LOGIN", "admin"),
        "CONTROLID_PASSWORD": os.environ.get("CONTROLID_PASSWORD", "admin"),
        "CONTROLID_POLL_INTERVAL": os.environ.get("CONTROLID_POLL_INTERVAL", "3"),
        "CONTROLID_DEVICE_POLL_INTERVAL": os.environ.get("CONTROLID_DEVICE_POLL_INTERVAL", "5"),
        "BACKUP_ENABLED": os.environ.get("BACKUP_ENABLED", "1"),
        "BACKUP_DIR": os.environ.get("BACKUP_DIR", str(Path.home() / "Documents" / "LSEE-ControlID-Backups")),
        "BACKUP_INTERVAL_HOURS": os.environ.get("BACKUP_INTERVAL_HOURS", "24"),
    }
    cfg_path = get_config_path()
    if cfg_path.exists():
        try:
            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                for k, v in saved.items():
                    if k in defaults and v is not None:
                        defaults[k] = str(v)
        except Exception:
            pass
    return defaults


def apply_config_to_env(cfg: Dict[str, str]) -> None:
    for k, v in cfg.items():
        os.environ[k] = str(v)


def is_autostart_enabled() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_RUN_PATH, 0, winreg.KEY_READ) as key:
            winreg.QueryValueEx(key, APP_NAME)
            return True
    except Exception:
        return False


def set_autostart(enabled: bool) -> None:
    if sys.platform != "win32":
        return
    import winreg

    if getattr(sys, "frozen", False):
        cmd = f'"{sys.executable}" --autostart'
    else:
        cmd = f'"{sys.executable}" "{Path(__file__).resolve()}" --autostart'

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_RUN_PATH, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, cmd)
        else:
            try:
                winreg.DeleteValue(key, APP_NAME)
            except FileNotFoundError:
                pass


class QueueLogHandler(logging.Handler):
    def __init__(self, log_queue: queue.Queue[str]) -> None:
        super().__init__()
        self.log_queue = log_queue

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self.log_queue.put_nowait(msg)
        except Exception:
            pass


class ControlIDApp:
    def __init__(self, root: tk.Tk, autostart_mode: bool = False) -> None:
        self.root = root
        self.root.title("LSEE — Sincronização Control iD (iDFace Pro)")
        self.root.geometry("720x780")
        self.root.minsize(660, 700)

        self.log_queue: queue.Queue[str] = queue.Queue()
        self.stop_event: threading.Event | None = None
        self.worker_thread: threading.Thread | None = None

        handler = QueueLogHandler(self.log_queue)
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S"))
        logging.getLogger().addHandler(handler)
        logging.getLogger().setLevel(logging.INFO)

        self.vars: Dict[str, tk.StringVar] = {}
        cfg = load_saved_config()
        for k, v in cfg.items():
            self.vars[k] = tk.StringVar(value=v)

        self.autostart_var = tk.BooleanVar(value=is_autostart_enabled())
        self.backup_enabled_var = tk.BooleanVar(value=self.vars["BACKUP_ENABLED"].get() == "1")
        self.status_var = tk.StringVar(value="Parado")

        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._poll_queues()

        if autostart_mode:
            self.root.after(400, self.start_sync)
            self.root.after(800, self.root.iconify)

    def _build_ui(self) -> None:
        pad = {"padx": 10, "pady": 6}
        container = ttk.Frame(self.root, padding=12)
        container.pack(fill=tk.BOTH, expand=True)

        # --- Banco de Dados MySQL ---
        db_frame = ttk.LabelFrame(container, text="Banco de Dados (MySQL)", padding=10)
        db_frame.pack(fill=tk.X, pady=(0, 10))
        db_frame.columnconfigure(1, weight=1)
        db_frame.columnconfigure(3, weight=1)

        self._add_field(db_frame, "Host / Servidor:", "DB_HOST", 0, 0)
        self._add_field(db_frame, "Porta:", "DB_PORT", 0, 2, width=10)
        self._add_field(db_frame, "Banco (DB_NAME):", "DB_NAME", 1, 0)
        self._add_field(db_frame, "Usuário:", "DB_USER", 1, 2)
        self._add_field(db_frame, "Senha:", "DB_PASSWORD", 2, 0, show="*")

        btn_test_db = ttk.Button(db_frame, text="Testar MySQL", command=self.test_mysql)
        btn_test_db.grid(row=2, column=3, sticky=tk.E, **pad)

        # --- Control iD ---
        cid_frame = ttk.LabelFrame(container, text="Equipamento Control iD (iDFace Pro)", padding=10)
        cid_frame.pack(fill=tk.X, pady=(0, 10))
        cid_frame.columnconfigure(1, weight=1)
        cid_frame.columnconfigure(3, weight=1)

        self._add_field(cid_frame, "IP ou URL:", "CONTROLID_URL", 0, 0)
        self._add_field(cid_frame, "Intervalo (seg):", "CONTROLID_POLL_INTERVAL", 0, 2, width=10)
        self._add_field(cid_frame, "Login:", "CONTROLID_LOGIN", 1, 0)
        self._add_field(cid_frame, "Senha:", "CONTROLID_PASSWORD", 1, 2, show="*")

        btn_test_cid = ttk.Button(cid_frame, text="Testar Control iD", command=self.test_controlid)
        btn_test_cid.grid(row=2, column=3, sticky=tk.E, **pad)

        # --- Auto Backup (Somente Usuários) ---
        bkp_frame = ttk.LabelFrame(container, text="Auto Backup (Somente Usuários — CSV + Cartões + Templates + Fotos)", padding=10)
        bkp_frame.pack(fill=tk.X, pady=(0, 10))
        bkp_frame.columnconfigure(1, weight=1)

        ttk.Label(bkp_frame, text="Pasta de Backup:").grid(row=0, column=0, sticky=tk.W, padx=(4, 6), pady=4)
        ttk.Entry(bkp_frame, textvariable=self.vars["BACKUP_DIR"]).grid(row=0, column=1, sticky=tk.EW, padx=(0, 6), pady=4)
        ttk.Button(bkp_frame, text="Pasta...", command=self._choose_backup_dir).grid(row=0, column=2, padx=(0, 6), pady=4)

        bkp_row2 = ttk.Frame(bkp_frame)
        bkp_row2.grid(row=1, column=0, columnspan=3, sticky=tk.EW, pady=(4, 0))
        ttk.Checkbutton(
            bkp_row2,
            text="Ativar Auto Backup periódico",
            variable=self.backup_enabled_var,
        ).pack(side=tk.LEFT)
        ttk.Label(bkp_row2, text="Intervalo (horas):").pack(side=tk.LEFT, padx=(16, 6))
        ttk.Entry(bkp_row2, textvariable=self.vars["BACKUP_INTERVAL_HOURS"], width=6).pack(side=tk.LEFT)
        self.btn_backup_now = ttk.Button(bkp_row2, text="💾 Fazer Backup Agora", command=self.run_backup_now)
        self.btn_backup_now.pack(side=tk.RIGHT)

        # --- Opções e Controles ---
        ctrl_frame = ttk.Frame(container)
        ctrl_frame.pack(fill=tk.X, pady=(0, 10))

        chk_auto = ttk.Checkbutton(
            ctrl_frame,
            text="Iniciar automaticamente com o Windows (24h)",
            variable=self.autostart_var,
            command=self._toggle_autostart,
        )
        chk_auto.pack(side=tk.LEFT)

        btn_box = ttk.Frame(container)
        btn_box.pack(fill=tk.X, pady=(0, 10))

        self.btn_save = ttk.Button(btn_box, text="Salvar Configurações", command=self.save_config)
        self.btn_save.pack(side=tk.LEFT, padx=(0, 8))

        self.btn_start = ttk.Button(btn_box, text="▶ Iniciar Sincronização", command=self.start_sync)
        self.btn_start.pack(side=tk.LEFT, padx=(0, 8))

        self.btn_stop = ttk.Button(btn_box, text="■ Parar", command=self.stop_sync, state=tk.DISABLED)
        self.btn_stop.pack(side=tk.LEFT, padx=(0, 8))

        self.btn_import = ttk.Button(btn_box, text="⬇ Importar Tudo do Control iD", command=self.import_all_from_device)
        self.btn_import.pack(side=tk.LEFT)

        ttk.Label(btn_box, textvariable=self.status_var, font=("Segoe UI", 9, "bold")).pack(side=tk.RIGHT)

        # --- Logs ---
        log_frame = ttk.LabelFrame(container, text="Logs de Sincronização", padding=8)
        log_frame.pack(fill=tk.BOTH, expand=True)

        self.log_text = scrolledtext.ScrolledText(log_frame, height=14, state=tk.DISABLED, font=("Consolas", 9))
        self.log_text.pack(fill=tk.BOTH, expand=True)

    def _add_field(
        self,
        parent: ttk.LabelFrame,
        label: str,
        key: str,
        row: int,
        col: int,
        show: str = "",
        width: int = 24,
    ) -> None:
        ttk.Label(parent, text=label).grid(row=row, column=col, sticky=tk.W, padx=(4, 6), pady=4)
        entry = ttk.Entry(parent, textvariable=self.vars[key], width=width, show=show)
        entry.grid(row=row, column=col + 1, sticky=tk.EW, padx=(0, 10), pady=4)

    def _collect_config(self) -> Dict[str, str]:
        cfg = {k: v.get().strip() for k, v in self.vars.items()}
        cfg["BACKUP_ENABLED"] = "1" if self.backup_enabled_var.get() else "0"
        url = cfg["CONTROLID_URL"]
        if url and not url.startswith(("http://", "https://")):
            url = f"http://{url}"
            cfg["CONTROLID_URL"] = url
            self.vars["CONTROLID_URL"].set(url)
        if not cfg["DB_PORT"]:
            cfg["DB_PORT"] = "3306"
        if not cfg["CONTROLID_POLL_INTERVAL"]:
            cfg["CONTROLID_POLL_INTERVAL"] = "3"
        if not cfg["BACKUP_INTERVAL_HOURS"]:
            cfg["BACKUP_INTERVAL_HOURS"] = "24"
        return cfg

    def _choose_backup_dir(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.vars["BACKUP_DIR"].get() or str(Path.home()))
        if chosen:
            self.vars["BACKUP_DIR"].set(chosen)

    def run_backup_now(self) -> None:
        cfg = self.save_config(silent=True)
        if not cfg["CONTROLID_URL"]:
            messagebox.showwarning("Atenção", "Preencha o IP do Control iD antes de fazer o backup.")
            return
        if not cfg["BACKUP_DIR"]:
            messagebox.showwarning("Atenção", "Escolha uma pasta para salvar o backup.")
            return

        self.btn_backup_now.config(state=tk.DISABLED)
        self.status_var.set("Gerando backup...")

        def _run() -> None:
            try:
                client = controlid_sync.ControlIDClient(
                    cfg["CONTROLID_URL"],
                    cfg["CONTROLID_LOGIN"],
                    cfg["CONTROLID_PASSWORD"],
                )
                res = controlid_sync.export_users_backup(client, cfg["BACKUP_DIR"])
                msg = (
                    f"Backup 'Somente Usuários' gerado!\n\n"
                    f"Arquivo: {res['path']}\n"
                    f"Usuários: {res['users']}\n"
                    f"Fotos: {res['photos']}\n"
                    f"Cartões: {res['cards']}"
                )
                self.root.after(0, lambda: messagebox.showinfo("Backup Control iD", msg))
            except Exception as exc:
                self.root.after(0, lambda: messagebox.showerror("Erro no Backup", str(exc)))
            finally:
                self.root.after(0, self._on_backup_finished)

        threading.Thread(target=_run, daemon=True).start()

    def _on_backup_finished(self) -> None:
        self.btn_backup_now.config(state=tk.NORMAL)
        if not (self.worker_thread and self.worker_thread.is_alive()):
            self.status_var.set("Parado")

    def save_config(self, silent: bool = False) -> Dict[str, str]:
        cfg = self._collect_config()
        get_config_path().write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        apply_config_to_env(cfg)
        if not silent:
            messagebox.showinfo("Configurações", "Configurações salvas com sucesso!")
        return cfg

    def _toggle_autostart(self) -> None:
        try:
            set_autostart(self.autostart_var.get())
        except Exception as exc:
            messagebox.showerror("Inicialização", f"Não foi possível configurar inicialização: {exc}")

    def test_mysql(self) -> None:
        cfg = self.save_config(silent=True)

        def _run() -> None:
            try:
                conn = get_connection()
                ensure_schema_initialized(conn)
                conn.close()
                self.root.after(0, lambda: messagebox.showinfo("MySQL", "Conexão com MySQL OK e tabelas verificadas!"))
            except Exception as exc:
                self.root.after(0, lambda: messagebox.showerror("Erro MySQL", str(exc)))

        threading.Thread(target=_run, daemon=True).start()

    def test_controlid(self) -> None:
        cfg = self.save_config(silent=True)

        def _run() -> None:
            try:
                client = controlid_sync.ControlIDClient(
                    cfg["CONTROLID_URL"],
                    cfg["CONTROLID_LOGIN"],
                    cfg["CONTROLID_PASSWORD"],
                )
                client.login()
                self.root.after(0, lambda: messagebox.showinfo("Control iD", "Login no iDFace Pro realizado com sucesso!"))
            except Exception as exc:
                self.root.after(0, lambda: messagebox.showerror("Erro Control iD", str(exc)))

        threading.Thread(target=_run, daemon=True).start()

    def import_all_from_device(self) -> None:
        cfg = self.save_config(silent=True)
        if not cfg["DB_HOST"] or not cfg["DB_NAME"] or not cfg["DB_USER"] or not cfg["CONTROLID_URL"]:
            messagebox.showwarning("Atenção", "Preencha os dados do MySQL e o IP do Control iD antes de importar.")
            return
        if not messagebox.askyesno(
            "Importar Tudo do Control iD",
            "Deseja importar todos os usuários e fotos já cadastrados no Control iD para o MySQL?",
        ):
            return

        self.btn_import.config(state=tk.DISABLED)
        self.status_var.set("Importando usuários...")

        def _run() -> None:
            conn = None
            try:
                conn = get_connection()
                ensure_schema_initialized(conn)
                client = controlid_sync.ControlIDClient(
                    cfg["CONTROLID_URL"],
                    cfg["CONTROLID_LOGIN"],
                    cfg["CONTROLID_PASSWORD"],
                )
                counts = controlid_sync.import_all_users_from_device(conn, client)
                msg = (
                    f"Importação concluída!\n\n"
                    f"Total no equipamento: {counts['total']}\n"
                    f"Novos no MySQL: {counts['inserted']}\n"
                    f"Atualizados: {counts['updated']}\n"
                    f"Fotos importadas: {counts['photos']}"
                )
                self.root.after(0, lambda: messagebox.showinfo("Importação Control iD", msg))
            except Exception as exc:
                self.root.after(0, lambda: messagebox.showerror("Erro na Importação", str(exc)))
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                self.root.after(0, self._on_import_finished)

        threading.Thread(target=_run, daemon=True).start()

    def _on_import_finished(self) -> None:
        self.btn_import.config(state=tk.NORMAL)
        if not (self.worker_thread and self.worker_thread.is_alive()):
            self.status_var.set("Parado")

    def start_sync(self) -> None:
        if self.worker_thread and self.worker_thread.is_alive():
            return
        cfg = self.save_config(silent=True)
        if not cfg["DB_HOST"] or not cfg["DB_NAME"] or not cfg["DB_USER"] or not cfg["CONTROLID_URL"]:
            messagebox.showwarning("Atenção", "Preencha os dados do MySQL e o IP do Control iD antes de iniciar.")
            return

        self.stop_event = threading.Event()
        self.btn_start.config(state=tk.DISABLED)
        self.btn_stop.config(state=tk.NORMAL)
        self.status_var.set("Iniciando...")

        def _on_status(state: str, detail: str) -> None:
            self.root.after(0, lambda: self.status_var.set(detail))

        def _target() -> None:
            try:
                controlid_sync.run_sync_loop(stop_event=self.stop_event, on_status=_on_status)
            finally:
                self.root.after(0, self._on_worker_stopped)

        self.worker_thread = threading.Thread(target=_target, daemon=True)
        self.worker_thread.start()

    def stop_sync(self) -> None:
        if self.stop_event:
            self.stop_event.set()
            self.status_var.set("Parando...")

    def _on_worker_stopped(self) -> None:
        self.btn_start.config(state=tk.NORMAL)
        self.btn_stop.config(state=tk.DISABLED)
        self.status_var.set("Parado")

    def _poll_queues(self) -> None:
        while not self.log_queue.empty():
            try:
                msg = self.log_queue.get_nowait()
                self.log_text.config(state=tk.NORMAL)
                self.log_text.insert(tk.END, msg + "\n")
                self.log_text.see(tk.END)
                # Mantém no máximo 500 linhas no painel
                lines = int(self.log_text.index("end-1c").split(".")[0])
                if lines > 500:
                    self.log_text.delete("1.0", f"{lines - 500}.0")
                self.log_text.config(state=tk.DISABLED)
            except queue.Empty:
                break
        self.root.after(250, self._poll_queues)

    def _on_close(self) -> None:
        if self.worker_thread and self.worker_thread.is_alive():
            if messagebox.askyesno(
                "Sincronização ativa",
                "A sincronização está rodando.\nDeseja realmente encerrar o aplicativo?",
            ):
                self.stop_sync()
                self.root.after(300, self.root.destroy)
        else:
            self.root.destroy()


def main() -> None:
    autostart_mode = "--autostart" in sys.argv
    root = tk.Tk()
    ControlIDApp(root, autostart_mode=autostart_mode)
    root.mainloop()


if __name__ == "__main__":
    main()
