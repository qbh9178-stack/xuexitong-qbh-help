param(
    [Parameter(Mandatory=$true)][string]$PyInstallerPath
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$scratch = Join-Path $env:TEMP "xxt_v2_build"
New-Item -ItemType Directory -Path $scratch -Force | Out-Null

$commonArgs = @(
    "--noconfirm", "--clean", "--onefile",
    "--icon", (Join-Path $root "assets\app.ico"),
    "--paths", (Join-Path $root "src"),
    "--add-data", ((Join-Path $root "assets") + ";assets"),
    "--add-data", ((Join-Path $root "README.md") + ";."),
    "--collect-all", "tkinterdnd2",
    "--collect-all", "customtkinter",
    "--collect-all", "playwright",
    "--distpath", $root,
    "--workpath", (Join-Path $scratch "work"),
    "--specpath", (Join-Path $scratch "spec")
)

& $PyInstallerPath @commonArgs --windowed --name "学习通作业助手" (Join-Path $root "src\app.py")
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

& $PyInstallerPath @commonArgs --console --name "学习通作业助手-cli" (Join-Path $root "src\app.py")
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
