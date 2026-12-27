param(
    [string]$Python,
    [string]$SevenZipDir,
    [string]$OutputDir,
    [switch]$EngineOnly
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
if (-not $Python) { $Python = Join-Path $root '.venv\Scripts\python.exe' }
if (-not $SevenZipDir) { $SevenZipDir = Join-Path $root '7zip' }
foreach ($item in @($Python, (Join-Path $SevenZipDir '7z.exe'), (Join-Path $SevenZipDir '7z.dll'))) {
    if (-not (Test-Path -LiteralPath $item -PathType Leaf)) { throw "Missing build input: $item" }
}

$dist = if ($OutputDir) { $OutputDir } else { Join-Path $PSScriptRoot 'dist' }
$build = Join-Path $PSScriptRoot 'build'
New-Item -ItemType Directory -Path $build,$dist -Force | Out-Null
$toolRoot = Split-Path -Parent $SevenZipDir
$tools = @('--add-data', "$SevenZipDir;7zip")
$sevenZipVersion = (Get-Item -LiteralPath (Join-Path $SevenZipDir '7z.dll')).VersionInfo.ProductVersion
if ($sevenZipVersion -eq '25.01') {
    $pauseExe = & (Join-Path $PSScriptRoot 'build-7zip-pause.ps1')
    $tools += '--add-binary', "$pauseExe;7zip"
}
foreach ($name in @('flac', 'ffmpeg-minimal')) {
    $directory = Join-Path $toolRoot $name
    if (Test-Path -LiteralPath $directory -PathType Container) {
        $tools += @('--add-data', "$directory;$name")
    }
}
& $Python -m PyInstaller --noconfirm --onedir --console --name chitose-engine `
    --workpath $build --specpath $build --distpath $dist --paths $root `
    --exclude-module tkinter --exclude-module _tkinter --exclude-module windnd @tools `
    --collect-submodules scraper --collect-submodules volume --collect-data opencc `
    (Join-Path $PSScriptRoot 'engine.py')
if ($LASTEXITCODE -ne 0) { throw 'Engine packaging failed' }
if ($EngineOnly) { return }

cargo build --locked --release --manifest-path (Join-Path $PSScriptRoot 'Cargo.toml')
if ($LASTEXITCODE -ne 0) { throw 'GPUI build failed' }
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'target\release\chitose-gpui.exe') -Destination (Join-Path $dist '千岁解压.exe')
