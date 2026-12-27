@echo off
rem Rebuild gpuwatch.exe (portable desktop app, asks for admin via UAC manifest).
rem Needs: Python 3.13 or 3.14 with nvidia-ml-py, psutil, rich, pyinstaller  (pip install nvidia-ml-py psutil rich pyinstaller)
cd /d "%~dp0"
python -m PyInstaller --noconfirm --clean --onefile --windowed --uac-admin --name gpuwatch ^
  --icon "%~dp0gpuwatch.ico" --add-data "%~dp0gpuwatch.ico;." ^
  --workpath build --distpath dist --specpath build gpuwatch.py
if errorlevel 1 exit /b 1
if /i "%~1"=="--verify-only" (
  echo verified build in "%~dp0dist\gpuwatch.exe"
  exit /b 0
)
copy /y dist\gpuwatch.exe gpuwatch.exe >nul
if errorlevel 1 exit /b 1
echo built %~dp0gpuwatch.exe
