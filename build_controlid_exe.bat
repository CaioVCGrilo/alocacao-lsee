@echo off
cd /d "%~dp0"
echo Verificando PyInstaller...
python -m PyInstaller --version >nul 2>&1
if errorlevel 1 (
    echo Instalando PyInstaller...
    pip install pyinstaller
)

echo Gerando executavel LSEE-ControlID-Sync.exe...
python -m PyInstaller --noconfirm --onefile --windowed --name "LSEE-ControlID-Sync" --add-data "static/img/etiqueta_logo.png;static/img" controlid_gui.py
if errorlevel 1 (
    echo Falha ao gerar executavel.
    pause
    exit /b 1
)

echo Gerando instalador LSEE-ControlID-Sync-Setup.exe...
python -m PyInstaller --noconfirm --onefile --windowed --uac-admin --name "LSEE-ControlID-Sync-Setup" --add-data "dist/LSEE-ControlID-Sync.exe;." --add-data "static/img/etiqueta_logo.png;static/img" installer.py
if errorlevel 1 (
    echo Falha ao gerar instalador.
    pause
    exit /b 1
)

echo.
echo Gerados com sucesso:
echo - dist\LSEE-ControlID-Sync.exe
echo - dist\LSEE-ControlID-Sync-Setup.exe
pause
