$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
py -3.12 -m venv .venv
if ($LASTEXITCODE) { throw 'Python 3.12 가상 환경 생성 실패' }
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt
if ($LASTEXITCODE) { throw '의존성 설치 실패' }
Get-Command ffmpeg, ffprobe -ErrorAction Stop | Out-Null
