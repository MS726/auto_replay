$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
& .\install.ps1
$python = '.\.venv\Scripts\python.exe'
& $python -m pip install "PyInstaller>=6.11,<7"
if ($LASTEXITCODE) { throw 'PyInstaller 설치 실패' }
& $python -m unittest discover -s tests -v
if ($LASTEXITCODE) { throw '테스트 실패' }
& $python -m PyInstaller --noconfirm --windowed --onedir --name 'CHZZK Auto Archive' --collect-all streamlink --hidden-import keyring.backends.Windows main.py
if ($LASTEXITCODE) { throw 'EXE 빌드 실패' }
Copy-Item -Path '.\docs\windows\*' -Destination '.\dist\CHZZK Auto Archive'
