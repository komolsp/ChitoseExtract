$ErrorActionPreference = 'Stop'
$build = Join-Path $PSScriptRoot 'build'
$source = Join-Path $build '7zip-pause-source'
$patch = Join-Path $PSScriptRoot '7zip-pause.patch'
$upstreamCommit = '5e96a8279489832924056b1fa82f29d5837c9469'
$exe = Join-Path $source 'CPP/7zip/UI/Console/x64/7z.exe'
if (!(Test-Path -LiteralPath $source)) {
    New-Item -ItemType Directory -Path $build -Force | Out-Null
    git -c core.autocrlf=false clone --depth 1 --branch 25.01 https://github.com/ip7z/7zip.git $source
    if ($LASTEXITCODE) { throw 'Failed to fetch 7-Zip 25.01 source' }
}
$head = git -C $source rev-parse HEAD
if ($LASTEXITCODE -ne 0 -or $head -ne $upstreamCommit) { throw "Unexpected 7-Zip source at $source" }
git -C $source apply --reverse --check $patch 2>$null
if ($LASTEXITCODE) {
    git -C $source apply $patch
    if ($LASTEXITCODE) { throw 'Failed to apply the 7-Zip pause patch' }
}
$vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio/Installer/vswhere.exe'
$vs = & $vswhere -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
if (!$vs) { throw 'MSVC x64 build tools are required' }
$vars = Join-Path $vs 'VC/Auxiliary/Build/vcvars64.bat'
Push-Location -LiteralPath (Split-Path -Parent (Split-Path -Parent $exe))
try {
    cmd.exe /d /c "`"$vars`" >nul && nmake /nologo NEW_COMPILER=1 MY_STATIC_LINK=1" | Out-Host
    if ($LASTEXITCODE -ne 0 -or !(Test-Path -LiteralPath $exe -PathType Leaf)) { throw '7-Zip pause build failed' }
} finally {
    Pop-Location
}
$pauseExe = Join-Path $build '7z-pause.exe'
Copy-Item -LiteralPath $exe -Destination $pauseExe -Force
$pauseExe
