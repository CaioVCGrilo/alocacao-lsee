"""Instalador Windows para LSEE Control iD Sync (Arquivos de Programas + Inicialização Automática)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tkinter as tk
import winreg
from pathlib import Path
from tkinter import messagebox, ttk

APP_NAME = "LSEE-ControlID-Sync"
DISPLAY_NAME = "LSEE Control iD Sync"
EXE_NAME = "LSEE-ControlID-Sync.exe"
UNINSTALL_EXE = "LSEE-ControlID-Sync-Setup.exe"
REG_RUN_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
REG_UNINSTALL_PATH = rf"Software\Microsoft\Windows\CurrentVersion\Uninstall\{APP_NAME}"


def get_install_dir() -> Path:
    prog_files = os.environ.get("ProgramFiles") or r"C:\Program Files"
    return Path(prog_files) / APP_NAME


def get_resource_path(rel: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / rel


def _create_shortcut(lnk_path: Path, target_exe: Path, work_dir: Path, desc: str) -> None:
    lnk_path.parent.mkdir(parents=True, exist_ok=True)
    ps_script = (
        f'$s = (New-Object -COM WScript.Shell).CreateShortcut("{lnk_path}"); '
        f'$s.TargetPath = "{target_exe}"; '
        f'$s.WorkingDirectory = "{work_dir}"; '
        f'$s.Description = "{desc}"; '
        f'$s.Save()'
    )
    subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def install_app(autostart: bool = True) -> Path:
    src_exe = get_resource_path(EXE_NAME)
    if not src_exe.exists():
        raise FileNotFoundError(f"Executável embutido não encontrado: {src_exe}")

    install_dir = get_install_dir()
    install_dir.mkdir(parents=True, exist_ok=True)
    dest_exe = install_dir / EXE_NAME
    dest_uninstaller = install_dir / UNINSTALL_EXE

    # Encerra instância em execução se existir
    subprocess.run(
        ["taskkill", "/F", "/IM", EXE_NAME],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    shutil.copy2(src_exe, dest_exe)
    if getattr(sys, "frozen", False) and Path(sys.executable).resolve() != dest_uninstaller.resolve():
        shutil.copy2(sys.executable, dest_uninstaller)

    # Atalho no Menu Iniciar e Área de Trabalho (não-fatal se falhar)
    start_menu = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    for lnk in (
        start_menu / f"{DISPLAY_NAME}.lnk",
        Path(os.environ.get("PUBLIC", r"C:\Users\Public")) / "Desktop" / f"{DISPLAY_NAME}.lnk",
        Path.home() / "Desktop" / f"{DISPLAY_NAME}.lnk",
    ):
        try:
            if lnk.parent.exists() or lnk.parent == start_menu:
                _create_shortcut(lnk, dest_exe, install_dir, DISPLAY_NAME)
        except Exception:
            pass

    # Inicialização automática com o Windows por padrão
    with winreg.CreateKey(winreg.HKEY_LOCAL_MACHINE, REG_RUN_PATH) as key:
        if autostart:
            winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, f'"{dest_exe}" --autostart')
        else:
            try:
                winreg.DeleteValue(key, APP_NAME)
            except FileNotFoundError:
                pass

    # Registro em Adicionar ou Remover Programas
    with winreg.CreateKey(winreg.HKEY_LOCAL_MACHINE, REG_UNINSTALL_PATH) as key:
        winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, DISPLAY_NAME)
        winreg.SetValueEx(key, "Publisher", 0, winreg.REG_SZ, "LSEE - USP")
        winreg.SetValueEx(key, "InstallLocation", 0, winreg.REG_SZ, str(install_dir))
        winreg.SetValueEx(key, "UninstallString", 0, winreg.REG_SZ, f'"{dest_uninstaller}" --uninstall')
        winreg.SetValueEx(key, "DisplayIcon", 0, winreg.REG_SZ, str(dest_exe))
        winreg.SetValueEx(key, "NoModify", 0, winreg.REG_DWORD, 1)
        winreg.SetValueEx(key, "NoRepair", 0, winreg.REG_DWORD, 1)

    return dest_exe


def uninstall_app() -> None:
    subprocess.run(
        ["taskkill", "/F", "/IM", EXE_NAME],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    for root_key in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(root_key, REG_RUN_PATH, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, APP_NAME)
        except Exception:
            pass

    try:
        winreg.DeleteKey(winreg.HKEY_LOCAL_MACHINE, REG_UNINSTALL_PATH)
    except Exception:
        pass

    start_menu = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    for lnk in (
        start_menu / f"{DISPLAY_NAME}.lnk",
        Path(os.environ.get("PUBLIC", r"C:\Users\Public")) / "Desktop" / f"{DISPLAY_NAME}.lnk",
    ):
        try:
            if lnk.exists():
                lnk.unlink()
        except Exception:
            pass

    install_dir = get_install_dir()
    exe_path = install_dir / EXE_NAME
    try:
        if exe_path.exists():
            exe_path.unlink()
    except Exception:
        pass


class InstallerUI:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(f"Instalador — {DISPLAY_NAME}")
        self.root.geometry("540x420")
        self.root.minsize(500, 380)
        self.root.configure(bg="#F3F6FA")

        logo_path = get_resource_path("static/img/etiqueta_logo.png")
        if logo_path.exists():
            try:
                img = tk.PhotoImage(file=str(logo_path))
                if img.height() > 40:
                    img = img.subsample(max(1, img.height() // 38), max(1, img.height() // 38))
                self.logo = img
                self.root.iconphoto(True, img)
            except Exception:
                self.logo = None
        else:
            self.logo = None

        header = tk.Frame(root, bg="#0F2744", height=64)
        header.pack(fill=tk.X)
        header.pack_propagate(False)
        h_inner = tk.Frame(header, bg="#0F2744")
        h_inner.pack(fill=tk.BOTH, expand=True, padx=16, pady=10)
        if self.logo is not None:
            lbox = tk.Frame(h_inner, bg="#FFFFFF", padx=6, pady=3)
            lbox.pack(side=tk.LEFT, padx=(0, 12))
            tk.Label(lbox, image=self.logo, bg="#FFFFFF").pack()
        tk.Label(
            h_inner,
            text=f"Instalador · {DISPLAY_NAME}",
            bg="#0F2744",
            fg="#FFFFFF",
            font=("Segoe UI", 12, "bold"),
        ).pack(side=tk.LEFT)

        body = tk.Frame(root, bg="#F3F6FA", padx=20, pady=16)
        body.pack(fill=tk.BOTH, expand=True)

        tk.Label(
            body,
            text="O aplicativo será instalado em:\n" + str(get_install_dir()),
            bg="#F3F6FA",
            fg="#0F172A",
            font=("Segoe UI", 9),
            justify=tk.LEFT,
        ).pack(anchor=tk.W, pady=(0, 12))

        self.autostart_var = tk.BooleanVar(value=True)
        self.launch_var = tk.BooleanVar(value=True)

        ttk.Checkbutton(
            body,
            text="Iniciar automaticamente com o Windows (recomendado para 24h)",
            variable=self.autostart_var,
        ).pack(anchor=tk.W, pady=4)
        ttk.Checkbutton(
            body,
            text="Abrir o aplicativo ao concluir a instalação",
            variable=self.launch_var,
        ).pack(anchor=tk.W, pady=4)

        self.status_lbl = tk.Label(
            body,
            text="",
            bg="#F3F6FA",
            fg="#1D4ED8",
            font=("Segoe UI", 9, "bold"),
            anchor=tk.W,
        )
        self.status_lbl.pack(anchor=tk.W, pady=(10, 0))

        btn_row = tk.Frame(body, bg="#F3F6FA")
        btn_row.pack(side=tk.BOTTOM, fill=tk.X, pady=(16, 0))

        self.btn_cancel = ttk.Button(btn_row, text="Cancelar", command=root.destroy)
        self.btn_cancel.pack(side=tk.RIGHT, padx=(8, 0))
        self.btn_install = tk.Button(
            btn_row,
            text="Instalar Agora",
            command=self._on_install,
            bg="#1D4ED8",
            fg="#FFFFFF",
            font=("Segoe UI", 9, "bold"),
            padx=16,
            pady=6,
            relief=tk.FLAT,
            cursor="hand2",
        )
        self.btn_install.pack(side=tk.RIGHT)
        if get_install_dir().exists():
            ttk.Button(btn_row, text="Desinstalar", command=self._on_uninstall).pack(side=tk.LEFT)

    def _on_install(self) -> None:
        import threading

        self.btn_install.config(state=tk.DISABLED)
        self.status_lbl.config(text="Instalando em Arquivos de Programas, aguarde...")
        autostart = self.autostart_var.get()
        launch = self.launch_var.get()

        def _worker() -> None:
            try:
                dest_exe = install_app(autostart=autostart)
                self.root.after(0, lambda: self._on_install_ok(dest_exe, launch))
            except Exception as exc:
                self.root.after(0, lambda: self._on_install_err(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_install_ok(self, dest_exe: Path, launch: bool) -> None:
        self.status_lbl.config(text="Instalação concluída!")
        messagebox.showinfo(
            "Instalação Concluída",
            f"{DISPLAY_NAME} instalado com sucesso em:\n{dest_exe.parent}",
        )
        if launch:
            subprocess.Popen([str(dest_exe)], cwd=str(dest_exe.parent))
        self.root.destroy()

    def _on_install_err(self, exc: Exception) -> None:
        self.btn_install.config(state=tk.NORMAL)
        self.status_lbl.config(text="")
        messagebox.showerror("Erro na Instalação", str(exc))

    def _on_uninstall(self) -> None:
        if not messagebox.askyesno("Desinstalar", f"Deseja remover o {DISPLAY_NAME}?"):
            return
        try:
            uninstall_app()
            messagebox.showinfo("Desinstalação", f"{DISPLAY_NAME} removido com sucesso.")
            self.root.destroy()
        except Exception as exc:
            messagebox.showerror("Erro na Desinstalação", str(exc))


def main() -> None:
    if "--uninstall" in sys.argv:
        uninstall_app()
        messagebox.showinfo("Desinstalação", f"{DISPLAY_NAME} removido com sucesso.")
        return
    root = tk.Tk()
    InstallerUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()
