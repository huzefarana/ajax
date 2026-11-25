@echo off
cd /d "%~dp0"
".venv\Scripts\python.exe" -c "import PyInstaller" >nul 2>&1
if errorlevel 1 (
  echo The build component is missing. Install the project's build extra first.
  exit /b 1
)
".venv\Scripts\python.exe" -m PyInstaller --noconfirm --clean "packaging\SalesfloQuickBooks.spec"
if errorlevel 1 exit /b 1
echo Built dist\SalesfloQuickBooks.exe
