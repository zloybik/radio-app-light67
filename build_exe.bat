@echo off
cd /d "%~dp0"
echo Building lightweight standalone RadioAppLight67.exe...
pyinstaller --noconfirm --clean --onefile --windowed ^
  --name "RadioAppLight67" ^
  --icon "light67.ico" ^
  --add-data "light67.ico;." ^
  --hidden-import "yt_dlp" ^
  --exclude-module "unittest" ^
  --exclude-module "pydoc" ^
  --exclude-module "doctest" ^
  --exclude-module "test" ^
  --exclude-module "xmlrpc" ^
  --exclude-module "lib2to3" ^
  --exclude-module "numpy" ^
  --exclude-module "scipy" ^
  --exclude-module "matplotlib" ^
  --exclude-module "PIL" ^
  --exclude-module "PyQt5" ^
  --exclude-module "PyQt6" ^
  --exclude-module "PySide6" ^
  Light67.pyw
if %errorlevel% neq 0 (
  echo Build failed!
  exit /b %errorlevel%
)
echo.
echo Done! Output: dist\RadioAppLight67.exe
