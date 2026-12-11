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

import controlid_sync
from app.config import BASE_DIR
from app.db import ensure_schema_initialized, get_connection

APP_NAME = "LSEE-ControlID-Sync"
REG_RUN_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"

# Paleta moderna LSEE
BG_APP = "#F3F6FA"
BG_CARD = "#FFFFFF"
BG_HEADER = "#0F2744"
BORDER_CARD = "#DCE3EC"
TEXT_PRIMARY = "#0F172A"
TEXT_MUTED = "#475569"
ACCENT_BLUE = "#1D4ED8"
ACCENT_BLUE_HOVER = "#1E40AF"
SUCCESS_GREEN = "#15803D"
SUCCESS_GREEN_HOVER = "#166534"
DANGER_RED = "#B91C1C"
DANGER_RED_HOVER = "#991B1B"
LOG_BG = "#0F172A"
LOG_FG = "#E2E8F0"


def get_resource_path(rel_path: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", BASE_DIR))
    return base / rel_path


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
    import winreg

    for root_key in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(root_key, REG_RUN_PATH, 0, winreg.KEY_READ) as key:
                winreg.QueryValueEx(key, APP_NAME)
                return True
        except Exception:
            continue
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
        self.root.title("LSEE · Sincronização Control iD (iDFace Pro)")
        self.root.geometry("780x820")
        self.root.minsize(720, 740)
        self.root.configure(bg=BG_APP)

        self.logo_img: tk.PhotoImage | None = None
        logo_path = get_resource_path("static/img/etiqueta_logo.png")
        if logo_path.exists():
            try:
                img = tk.PhotoImage(file=str(logo_path))
                if img.height() > 44:
                    factor = max(1, img.height() // 40)
                    img = img.subsample(factor, factor)
                self.logo_img = img
                self.root.iconphoto(True, img)
            except Exception:
                self.logo_img = None

        self._setup_styles()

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
        self.status_var = tk.StringVar(value="● Parado")

        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._poll_queues()

        has_creds = bool(
            cfg.get("DB_HOST")
            and cfg.get("DB_NAME")
            and cfg.get("DB_USER")
            and cfg.get("CONTROLID_URL")
        )
        if has_creds:
            apply_config_to_env(cfg)
            self.root.after(400, self.start_sync)
        if autostart_mode:
            self.root.after(900, self.root.iconify)

    def _setup_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass

        style.configure("App.TFrame", background=BG_APP)
        style.configure("Card.TFrame", background=BG_CARD)
        style.configure("CardTitle.TLabel", background=BG_CARD, foreground=TEXT_PRIMARY, font=("Segoe UI", 10, "bold"))
        style.configure("Field.TLabel", background=BG_CARD, foreground=TEXT_MUTED, font=("Segoe UI", 9))
        style.configure("App.TCheckbutton", background=BG_APP, foreground=TEXT_PRIMARY, font=("Segoe UI", 9))
        style.configure("Card.TCheckbutton", background=BG_CARD, foreground=TEXT_PRIMARY, font=("Segoe UI", 9))
        style.configure("Modern.TEntry", padding=(6, 4))

        style.configure(
            "Primary.TButton",
            background=ACCENT_BLUE,
            foreground="#FFFFFF",
            font=("Segoe UI", 9, "bold"),
            padding=(12, 6),
            borderwidth=0,
        )
        style.map("Primary.TButton", background=[("active", ACCENT_BLUE_HOVER), ("disabled", "#94A3B8")])

        style.configure(
            "Success.TButton",
            background=SUCCESS_GREEN,
            foreground="#FFFFFF",
            font=("Segoe UI", 9, "bold"),
            padding=(12, 6),
            borderwidth=0,
        )
        style.map("Success.TButton", background=[("active", SUCCESS_GREEN_HOVER), ("disabled", "#94A3B8")])

        style.configure(
            "Danger.TButton",
            background=DANGER_RED,
            foreground="#FFFFFF",
            font=("Segoe UI", 9, "bold"),
            padding=(12, 6),
            borderwidth=0,
        )
        style.map("Danger.TButton", background=[("active", DANGER_RED_HOVER), ("disabled", "#94A3B8")])

        style.configure(
            "Secondary.TButton",
            background="#E2E8F0",
            foreground=TEXT_PRIMARY,
            font=("Segoe UI", 9),
            padding=(10, 5),
            borderwidth=0,
        )
        style.map("Secondary.TButton", background=[("active", "#CBD5E1"), ("disabled", "#F1F5F9")])

    def _create_card(self, parent: tk.Widget, title: str) -> ttk.Frame:
        outer = tk.Frame(parent, bg=BG_CARD, highlightbackground=BORDER_CARD, highlightthickness=1)
        outer.pack(fill=tk.X, pady=(0, 10))
        inner = ttk.Frame(outer, style="Card.TFrame", padding=(14, 10, 14, 12))
        inner.pack(fill=tk.BOTH, expand=True)
        ttk.Label(inner, text=title, style="CardTitle.TLabel").grid(
            row=0, column=0, columnspan=4, sticky=tk.W, pady=(0, 8)
        )
        return inner

    def _build_ui(self) -> None:
        # --- Header ---
        header = tk.Frame(self.root, bg=BG_HEADER, height=68)
        header.pack(fill=tk.X)
        header.pack_propagate(False)

        header_inner = tk.Frame(header, bg=BG_HEADER)
        header_inner.pack(fill=tk.BOTH, expand=True, padx=18, pady=10)

        if self.logo_img is not None:
            logo_box = tk.Frame(header_inner, bg="#FFFFFF", padx=6, pady=3)
            logo_box.pack(side=tk.LEFT, padx=(0, 12))
            tk.Label(logo_box, image=self.logo_img, bg="#FFFFFF").pack()

        title_box = tk.Frame(header_inner, bg=BG_HEADER)
        title_box.pack(side=tk.LEFT, fill=tk.Y)
        tk.Label(
            title_box,
            text="LSEE · Controle de Acesso",
            bg=BG_HEADER,
            fg="#FFFFFF",
            font=("Segoe UI", 13, "bold"),
            anchor=tk.W,
        ).pack(anchor=tk.W)
        tk.Label(
            title_box,
            text="Sincronização Control iD (iDFace Pro) ↔ MySQL",
            bg=BG_HEADER,
            fg="#CBD5E1",
            font=("Segoe UI", 9),
            anchor=tk.W,
        ).pack(anchor=tk.W)

        self.status_badge = tk.Label(
            header_inner,
            textvariable=self.status_var,
            bg="#1E293B",
            fg="#E2E8F0",
            font=("Segoe UI", 9, "bold"),
            padx=12,
            pady=5,
        )
        self.status_badge.pack(side=tk.RIGHT, pady=6)

        # --- Corpo ---
        container = ttk.Frame(self.root, style="App.TFrame", padding=(16, 14, 16, 14))
        container.pack(fill=tk.BOTH, expand=True)

        # Card 1: MySQL
        db_card = self._create_card(container, "Banco de Dados (MySQL)")
        db_card.columnconfigure(1, weight=1)
        db_card.columnconfigure(3, weight=1)
        self._add_field(db_card, "Host / Servidor:", "DB_HOST", 1, 0)
        self._add_field(db_card, "Porta:", "DB_PORT", 1, 2, width=10)
        self._add_field(db_card, "Banco (DB_NAME):", "DB_NAME", 2, 0)
        self._add_field(db_card, "Usuário:", "DB_USER", 2, 2)
        self._add_field(db_card, "Senha:", "DB_PASSWORD", 3, 0, show="*")
        ttk.Button(db_card, text="Testar MySQL", style="Secondary.TButton", command=self.test_mysql).grid(
            row=3, column=3, sticky=tk.E, pady=4
        )

        # Card 2: Control iD
        cid_card = self._create_card(container, "Equipamento Control iD (iDFace Pro)")
        cid_card.columnconfigure(1, weight=1)
        cid_card.columnconfigure(3, weight=1)
        self._add_field(cid_card, "IP ou URL:", "CONTROLID_URL", 1, 0)
        self._add_field(cid_card, "Intervalo (seg):", "CONTROLID_POLL_INTERVAL", 1, 2, width=10)
        self._add_field(cid_card, "Login:", "CONTROLID_LOGIN", 2, 0)
        self._add_field(cid_card, "Senha:", "CONTROLID_PASSWORD", 2, 2, show="*")
        ttk.Button(cid_card, text="Testar Control iD", style="Secondary.TButton", command=self.test_controlid).grid(
            row=3, column=3, sticky=tk.E, pady=4
        )

        # Card 3: Auto Backup
        bkp_card = self._create_card(container, "Auto Backup (Somente Usuários · Retenção 30 dias)")
        bkp_card.columnconfigure(1, weight=1)
        ttk.Label(bkp_card, text="Pasta de Backup:", style="Field.TLabel").grid(
            row=1, column=0, sticky=tk.W, padx=(2, 8), pady=4
        )
        ttk.Entry(bkp_card, textvariable=self.vars["BACKUP_DIR"], style="Modern.TEntry").grid(
            row=1, column=1, columnspan=2, sticky=tk.EW, padx=(0, 8), pady=4
        )
        ttk.Button(bkp_card, text="Escolher Pasta...", style="Secondary.TButton", command=self._choose_backup_dir).grid(
            row=1, column=3, sticky=tk.E, pady=4
        )

        bkp_row2 = ttk.Frame(bkp_card, style="Card.TFrame")
        bkp_row2.grid(row=2, column=0, columnspan=4, sticky=tk.EW, pady=(6, 0))
        ttk.Checkbutton(
            bkp_row2,
            text="Ativar Auto Backup periódico",
            variable=self.backup_enabled_var,
            style="Card.TCheckbutton",
        ).pack(side=tk.LEFT)
        ttk.Label(bkp_row2, text="Intervalo (horas):", style="Field.TLabel").pack(side=tk.LEFT, padx=(16, 6))
        ttk.Entry(bkp_row2, textvariable=self.vars["BACKUP_INTERVAL_HOURS"], width=6, style="Modern.TEntry").pack(
            side=tk.LEFT
        )
        self.btn_backup_now = ttk.Button(
            bkp_row2, text="Fazer Backup Agora", style="Secondary.TButton", command=self.run_backup_now
        )
        self.btn_backup_now.pack(side=tk.RIGHT)

        # --- Controles ---
        opt_row = ttk.Frame(container, style="App.TFrame")
        opt_row.pack(fill=tk.X, pady=(2, 8))
        ttk.Checkbutton(
            opt_row,
            text="Iniciar automaticamente com o Windows (24h)",
            variable=self.autostart_var,
            command=self._toggle_autostart,
            style="App.TCheckbutton",
        ).pack(side=tk.LEFT)

        btn_box = ttk.Frame(container, style="App.TFrame")
        btn_box.pack(fill=tk.X, pady=(0, 10))

        self.btn_save = ttk.Button(btn_box, text="Salvar Configurações", style="Secondary.TButton", command=self.save_config)
        self.btn_save.pack(side=tk.LEFT, padx=(0, 8))

        self.btn_start = ttk.Button(btn_box, text="▶ Iniciar Sincronização", style="Success.TButton", command=self.start_sync)
        self.btn_start.pack(side=tk.LEFT, padx=(0, 8))

        self.btn_stop = ttk.Button(btn_box, text="■ Parar", style="Danger.TButton", command=self.stop_sync, state=tk.DISABLED)
        self.btn_stop.pack(side=tk.LEFT, padx=(0, 8))

        self.btn_import = ttk.Button(
            btn_box, text="⬇ Importar Tudo do Control iD", style="Primary.TButton", command=self.import_all_from_device
        )
        self.btn_import.pack(side=tk.RIGHT)

        # --- Logs ---
        log_outer = tk.Frame(container, bg=LOG_BG, highlightbackground=BORDER_CARD, highlightthickness=1)
        log_outer.pack(fill=tk.BOTH, expand=True)
        tk.Label(
            log_outer,
            text="Logs de Sincronização em Tempo Real",
            bg="#1E293B",
            fg="#CBD5E1",
            font=("Segoe UI", 8, "bold"),
            anchor=tk.W,
            padx=10,
            pady=5,
        ).pack(fill=tk.X)

        self.log_text = scrolledtext.ScrolledText(
            log_outer,
            height=11,
            state=tk.DISABLED,
            font=("Consolas", 9),
            bg=LOG_BG,
            fg=LOG_FG,
            insertbackground="#FFFFFF",
            relief=tk.FLAT,
            padx=8,
            pady=6,
        )
        self.log_text.pack(fill=tk.BOTH, expand=True)

    def _set_status_badge(self, state: str, text: str) -> None:
        colors = {
            "RUNNING": ("#14532D", "#86EFAC"),
            "STARTING": ("#1E3A8A", "#93C5FD"),
            "ERROR": ("#7F1D1D", "#FCA5A5"),
            "STOPPED": ("#1E293B", "#E2E8F0"),
        }
        bg, fg = colors.get(state, ("#1E293B", "#E2E8F0"))
        self.status_var.set(f"● {text}")
        self.status_badge.configure(bg=bg, fg=fg)

    def _add_field(
        self,
        parent: ttk.Frame,
        label: str,
        key: str,
        row: int,
        col: int,
        show: str = "",
        width: int = 24,
    ) -> None:
        ttk.Label(parent, text=label, style="Field.TLabel").grid(
            row=row, column=col, sticky=tk.W, padx=(2, 8), pady=4
        )
        entry = ttk.Entry(parent, textvariable=self.vars[key], width=width, show=show, style="Modern.TEntry")
        entry.grid(row=row, column=col + 1, sticky=tk.EW, padx=(0, 12), pady=4)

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
        self.save_config(silent=True)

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

    def run_backup_now(self) -> None:
        cfg = self.save_config(silent=True)
        if not cfg["CONTROLID_URL"]:
            messagebox.showwarning("Atenção", "Preencha o IP do Control iD antes de fazer o backup.")
            return
        if not cfg["BACKUP_DIR"]:
            messagebox.showwarning("Atenção", "Escolha uma pasta para salvar o backup.")
            return

        self.btn_backup_now.config(state=tk.DISABLED)
        self._set_status_badge("STARTING", "Gerando backup...")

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
            self._set_status_badge("STOPPED", "Parado")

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
        self._set_status_badge("STARTING", "Importando usuários...")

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
            self._set_status_badge("STOPPED", "Parado")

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
        self._set_status_badge("STARTING", "Iniciando...")

        def _on_status(state: str, detail: str) -> None:
            self.root.after(0, lambda: self._set_status_badge(state, detail))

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
            self._set_status_badge("STOPPED", "Parando...")

    def _on_worker_stopped(self) -> None:
        self.btn_start.config(state=tk.NORMAL)
        self.btn_stop.config(state=tk.DISABLED)
        self._set_status_badge("STOPPED", "Parado")

    def _poll_queues(self) -> None:
        while not self.log_queue.empty():
            try:
                msg = self.log_queue.get_nowait()
                self.log_text.config(state=tk.NORMAL)
                self.log_text.insert(tk.END, msg + "\n")
                self.log_text.see(tk.END)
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
