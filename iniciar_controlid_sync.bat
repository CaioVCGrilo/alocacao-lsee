@echo off
cd /d "%~dp0"
echo Iniciando servico de sincronizacao Control iD...
python controlid_sync.py
pause
