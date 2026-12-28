$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$exe = Join-Path $root "学习通作业助手.exe"
if (-not (Test-Path -LiteralPath $exe)) {
    throw "未找到 $exe"
}
$temp = Join-Path $root "data\temp"
New-Item -ItemType Directory -Path $temp -Force | Out-Null
$env:TEMP = $temp
$env:TMP = $temp
& $exe
