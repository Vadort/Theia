# Construit dist\theia-ingest-VERSION-windows-x64-setup.exe, sous Windows.
# Prerequis : pip install -r packaging\requirements.txt, et Inno Setup 6 (https://jrsoftware.org/isinfo.php).
$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..\..")
$version = python -c "import theia_ingest; print(theia_ingest.__version__)"
if ($LASTEXITCODE) { throw "Python introuvable" }
python -m PyInstaller --noconfirm --clean --distpath build\pyinstaller --workpath build\work packaging\theia-ingest.spec
if ($LASTEXITCODE) { throw "PyInstaller a echoue" }
& build\pyinstaller\theia-ingest\theia-ingest.exe --version
if ($LASTEXITCODE) { throw "le programme construit ne demarre pas" }
$iscc = @("${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe", "$env:ProgramFiles\Inno Setup 6\ISCC.exe", "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe") |
    Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $iscc) { throw "Inno Setup 6 introuvable" }
& $iscc "/DAppVersion=$version" packaging\windows\installer.iss
if ($LASTEXITCODE) { throw "Inno Setup a echoue" }
