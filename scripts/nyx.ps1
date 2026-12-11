<#
  NEURONYX one-click installer + runner (Windows PowerShell 5.1+).

    NEURONYX.cmd                       install what is missing, start everything, open the browser
    NEURONYX.cmd -Background           same, but run the app hidden (logs in .logs\app.log)
    scripts\nyx.ps1 stop               stop the app and the docker services (data is kept)
    scripts\nyx.ps1 status             show what is running and the URLs
    scripts\nyx.ps1 logs               follow the app log (background mode)

  Idempotent: run it as often as you like. Uses string methods only (no regular expressions).
#>
param(
    [ValidateSet("start", "install", "stop", "status", "logs")]
    [string]$Command = "start",
    [switch]$Background,
    [switch]$NoBrowser
)

# native tools (docker, uv, curl) write progress to stderr; with "Stop" PowerShell 5.1 would treat that as fatal
$ErrorActionPreference = "Continue"
$ProgressPreference = "SilentlyContinue"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root
$EnvFile = Join-Path $Root ".env"
$Logs = Join-Path $Root ".logs"
$Python = Join-Path $Root ".venv\Scripts\python.exe"
$EmbedUrl = "https://huggingface.co/ggml-org/embeddinggemma-300M-GGUF/resolve/main/embeddinggemma-300M-Q8_0.gguf"
New-Item -ItemType Directory -Force -Path $Logs | Out-Null

# ----------------------------------------------------------------- output
function Write-Banner {
    Write-Host ""
    Write-Host "   _   _ _____ _   _ ____   ___  _   ___   ____  __" -ForegroundColor Cyan
    Write-Host "  | \ | | ____| | | |  _ \ / _ \| \ | \ \ / /\ \/ /" -ForegroundColor Cyan
    Write-Host "  |  \| |  _| | | | | |_) | | | |  \| |\ V /  \  / " -ForegroundColor Cyan
    Write-Host "  | |\  | |___| |_| |  _ <| |_| | |\  | | |   /  \ " -ForegroundColor Cyan
    Write-Host "  |_| \_|_____|\___/|_| \_\\___/|_| \_| |_|  /_/\_\" -ForegroundColor Cyan
    Write-Host "  neural companion kernel  -  one-click launcher" -ForegroundColor DarkGray
    Write-Host ""
}
function Step([string]$Text) { Write-Host ""; Write-Host ":: $Text" -ForegroundColor Cyan }
function Ok([string]$Text) { Write-Host "   [ok] $Text" -ForegroundColor Green }
function Info([string]$Text) { Write-Host "   $Text" -ForegroundColor Gray }
function Warn([string]$Text) { Write-Host "   [!] $Text" -ForegroundColor Yellow }
function Fail([string]$Text) { Write-Host ""; Write-Host "   [x] $Text" -ForegroundColor Red; exit 1 }

# ----------------------------------------------------------------- .env
function Read-DotEnv {
    $values = @{}
    if (Test-Path $EnvFile) {
        foreach ($line in [System.IO.File]::ReadAllLines($EnvFile)) {
            $trimmed = $line.Trim()
            if ($trimmed.Length -eq 0 -or $trimmed.StartsWith("#")) { continue }
            $at = $trimmed.IndexOf("=")
            if ($at -lt 1) { continue }
            $values[$trimmed.Substring(0, $at).Trim()] = $trimmed.Substring($at + 1).Trim()
        }
    }
    return $values
}
function Get-Setting($Values, [string]$Name, [string]$Default) {
    if ($Values.ContainsKey($Name) -and $Values[$Name].Length -gt 0) { return $Values[$Name] }
    return $Default
}
function Resolve-ProjectPath([string]$PathValue) {
    $clean = $PathValue.Replace("/", "\")
    if ([System.IO.Path]::IsPathRooted($clean)) { return $clean }
    return [System.IO.Path]::GetFullPath((Join-Path $Root $clean))
}

# ----------------------------------------------------------------- helpers
function Test-Command([string]$Name) { return $null -ne (Get-Command $Name -ErrorAction SilentlyContinue) }
function Test-DockerUp {
    try { docker info --format "{{.ServerVersion}}" 2>$null | Out-Null; return $LASTEXITCODE -eq 0 } catch { return $false }
}
function Test-Healthy([int]$Port) {
    try {
        $resp = Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 -Uri "http://127.0.0.1:$Port/healthz"
        return $resp.StatusCode -eq 200
    } catch { return $false }
}
function Get-ContainerHealth([string]$Name) {
    try { $state = docker inspect --format "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}" $Name 2>$null } catch { return "missing" }
    if ($LASTEXITCODE -ne 0 -or -not $state) { return "missing" }
    return "$state".Trim()
}
function Get-LanUrls([int]$Port) {
    $urls = @()
    foreach ($ip in (Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue)) {
        $addr = $ip.IPAddress
        $alias = "$($ip.InterfaceAlias)"
        if ($addr.StartsWith("127.") -or $addr.StartsWith("169.254.") -or $alias.Contains("vEthernet") -or $alias.Contains("Loopback")) { continue }
        $urls += "http://${addr}:$Port"
    }
    return $urls
}
function Get-AppPort { return [int](Get-Setting (Read-DotEnv) "NYX_PORT" "8770") }

# ----------------------------------------------------------------- install steps
function Install-Docker {
    Step "Docker"
    if (-not (Test-Command "docker")) {
        Warn "Docker Desktop is not installed - it runs PostgreSQL, Redis and the local AI services."
        if (Test-Command "winget") {
            Info "Installing Docker Desktop with winget (Windows will ask for permission)..."
            winget install -e --id Docker.DockerDesktop --accept-package-agreements --accept-source-agreements
            Fail "Docker Desktop installed. Restart Windows (or sign out and in), start Docker Desktop once, then run NEURONYX again."
        }
        Start-Process "https://www.docker.com/products/docker-desktop/"
        Fail "Install Docker Desktop from the page that just opened, then run NEURONYX again."
    }
    if (-not (Test-DockerUp)) {
        $exe = Join-Path $env:ProgramFiles "Docker\Docker\Docker Desktop.exe"
        if (Test-Path $exe) {
            Info "Starting Docker Desktop..."
            Start-Process $exe | Out-Null
        }
        $deadline = (Get-Date).AddMinutes(4)
        while (-not (Test-DockerUp)) {
            if ((Get-Date) -gt $deadline) { Fail "Docker did not start within 4 minutes. Open Docker Desktop, wait for 'Engine running', and try again." }
            Start-Sleep -Seconds 3
        }
    }
    Ok "Docker engine is running"
}

function Install-Uv {
    Step "Python toolchain (uv)"
    $localBin = Join-Path $env:USERPROFILE ".local\bin"
    if (-not ($env:Path.Contains($localBin))) { $env:Path = "$localBin;$env:Path" }
    if (-not (Test-Command "uv")) {
        Info "Installing uv (fast Python package manager) from astral.sh..."
        powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex"
        if (-not (Test-Command "uv")) { Fail "uv installation failed - see https://docs.astral.sh/uv/ and try again." }
    }
    Ok "$((uv --version) -join '')"
}

function Install-PythonDeps {
    Step "Python environment"
    Info "Syncing dependencies (first run downloads Python 3.13 and the packages)..."
    uv sync --python 3.13 2>&1 | ForEach-Object { if ("$_".Contains("error")) { Write-Host "   $_" -ForegroundColor Red } }
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $Python)) { Fail "uv sync failed - run 'uv sync' in this folder to see the full error." }
    Ok "virtual environment ready (.venv)"
}

function Install-EnvFile {
    Step "Configuration (.env)"
    if (Test-Path $EnvFile) { Ok ".env found - keeping your settings"; return }
    Info "Creating .env with fresh random secrets..."
    $output = & $Python scripts/init_env.py --models-dir "./models" 2>&1
    $output | ForEach-Object { Info "$_" }
    if (-not (Test-Path $EnvFile)) { Fail "could not create .env" }
    $user = ""; $pass = ""
    foreach ($line in $output) {
        $text = "$line"
        if ($text.Contains("admin user")) { $user = $text.Substring($text.IndexOf(":") + 1).Trim() }
        if ($text.Contains("admin password")) { $pass = $text.Substring($text.IndexOf(":") + 1).Trim().Split(" ")[0] }
    }
    Write-Host ""
    Write-Host "   >>> Your login:  $user  /  $pass   (saved in .env as NYX_ADMIN_USERNAME / NYX_ADMIN_PASSWORD)" -ForegroundColor Magenta
    Ok ".env created"
}

function Install-Models([hashtable]$Values) {
    Step "Local models"
    $dir = Resolve-ProjectPath (Get-Setting $Values "NYX_MODELS_DIR" "./models")
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    $embed = Join-Path $dir (Get-Setting $Values "NYX_EMBED_GGUF" "embeddinggemma-300M-Q8_0.gguf")
    if (Test-Path $embed) {
        Ok "EmbeddingGemma found ($([math]::Round((Get-Item $embed).Length / 1MB)) MB)"
    } else {
        Info "Downloading EmbeddingGemma 300M (about 320 MB) for semantic memory..."
        $part = "$embed.part"
        & curl.exe -L --fail --retry 3 -o $part $EmbedUrl
        if ($LASTEXITCODE -ne 0) { Remove-Item -ErrorAction SilentlyContinue $part; Warn "download failed - search falls back to full-text until the model is in $dir" }
        else { Move-Item -Force $part $embed; Ok "EmbeddingGemma downloaded" }
    }
    $qwen = Join-Path $dir (Get-Setting $Values "NYX_QWEN_GGUF" "Qwen3-Coder-30B-A3B-Instruct-UD-Q3_K_XL.gguf")
    $script:HasQwen = Test-Path $qwen
    if ($script:HasQwen) { Ok "Qwen3-Coder found - coding requests run locally" }
    else { Warn "Qwen3-Coder GGUF not in $dir - coding requests fall back to Gemma (put the file there to enable it)" }
}

function Install-Assets {
    Step "Web assets"
    $manifest = Join-Path $Root "neuronyx\static\dist\manifest.json"
    if (-not (Test-Path (Join-Path $Root "neuronyx\static\vendor\three\three.module.min.js"))) {
        Info "Fetching three.js + fonts..."
        & $Python scripts/vendor_assets.py | Out-Null
    }
    & $Python scripts/build_assets.py 2>&1 | ForEach-Object { Info "$_" }
    if (-not (Test-Path $manifest)) { Fail "asset build failed" }
    Ok "Tailwind CSS compiled + JS minified"
}

function Get-Profiles([hashtable]$Values) {
    $wanted = Get-Setting $Values "COMPOSE_PROFILES" "tts,av"
    if (-not $Values.ContainsKey("COMPOSE_PROFILES") -and $script:HasQwen) { $wanted = "qwen,$wanted" }
    $profiles = @()
    foreach ($name in $wanted.Split(",")) {
        $item = $name.Trim()
        if ($item.Length -eq 0) { continue }
        if ($item -eq "qwen" -and -not $script:HasQwen) { continue }
        if ($item -eq "app") { continue }  # the app runs natively here
        $profiles += $item
    }
    return $profiles
}

function Start-Services([hashtable]$Values) {
    Step "Services (PostgreSQL + pgvector, Redis, EmbeddingGemma, ...)"
    $profiles = Get-Profiles $Values
    $env:COMPOSE_PROFILES = ($profiles -join ",")
    Info "optional profiles: $(if ($profiles.Count) { $profiles -join ', ' } else { 'none' })  (first start of tts/av/stt downloads their images - can take a while)"
    docker compose up -d 2>&1 | ForEach-Object {
        $text = "$_"
        if ($text.Contains("Error") -or $text.Contains("error")) { Write-Host "   $text" -ForegroundColor Red }
    }
    if ($LASTEXITCODE -ne 0) { Fail "docker compose up failed - run 'docker compose up -d' here to see why." }
    $deadline = (Get-Date).AddMinutes(3)
    foreach ($name in @("neuronyx-db-1", "neuronyx-redis-1")) {
        while ((Get-ContainerHealth $name) -ne "healthy") {
            if ((Get-Date) -gt $deadline) { Fail "$name did not become healthy" }
            Start-Sleep -Seconds 2
        }
    }
    Ok "database + cache healthy"
    foreach ($svc in @("embeddings", "qwen", "kokoro", "clamav", "stt")) {
        $state = Get-ContainerHealth "neuronyx-$svc-1"
        if ($state -ne "missing") { Info ("{0,-11} {1}" -f $svc, $state) }
    }
}

function New-Shortcuts {
    $desktop = [Environment]::GetFolderPath("Desktop")
    $link = Join-Path $desktop "NEURONYX.lnk"
    if (Test-Path $link) { return }
    try {
        $shell = New-Object -ComObject WScript.Shell
        $shortcut = $shell.CreateShortcut($link)
        $shortcut.TargetPath = Join-Path $Root "NEURONYX.cmd"
        $shortcut.WorkingDirectory = $Root
        $shortcut.IconLocation = (Join-Path $Root "neuronyx\static\img\neuronyx.ico") + ",0"
        $shortcut.Description = "Start NEURONYX // tty"
        $shortcut.Save()
        $stop = $shell.CreateShortcut((Join-Path $desktop "Stop NEURONYX.lnk"))
        $stop.TargetPath = Join-Path $Root "Stop-NEURONYX.cmd"
        $stop.WorkingDirectory = $Root
        $stop.IconLocation = (Join-Path $Root "neuronyx\static\img\neuronyx.ico") + ",0"
        $stop.Description = "Stop NEURONYX and its services"
        $stop.Save()
        Ok "desktop shortcuts created (NEURONYX, Stop NEURONYX)"
    } catch { Warn "could not create desktop shortcuts: $($_.Exception.Message)" }
}

function Install-BrowserEngine([hashtable]$Values) {
    Step "Built-in browser engine (Chromium)"
    if ((Get-Setting $Values "NYX_BROWSER_ENGINE" "chromium") -ne "chromium") { Info "NYX_BROWSER_ENGINE=reader - reader mode only, no Chromium needed"; return }
    $probe = & $Python -c "from playwright.sync_api import sync_playwright`nwith sync_playwright() as p: print(p.chromium.executable_path)" 2>$null
    $exe = if ($probe) { "$($probe | Select-Object -Last 1)".Trim() } else { "" }
    if ($LASTEXITCODE -eq 0 -and $exe -and (Test-Path $exe)) { Ok "Chromium is installed"; return }
    Info "Downloading Chromium for the built-in browser (about 150 MB, only once)..."
    & $Python -m playwright install chromium 2>&1 | ForEach-Object { if ("$_".Contains("rror")) { Write-Host "   $_" -ForegroundColor Red } }
    if ($LASTEXITCODE -ne 0) { Warn "Chromium could not be installed - the browser falls back to reader mode (retry: .venv\Scripts\python -m playwright install chromium)" }
    else { Ok "Chromium installed" }
}

function Invoke-Install {
    Install-Docker | Out-Null
    Install-Uv | Out-Null
    Install-PythonDeps | Out-Null
    Install-EnvFile | Out-Null
    Install-BrowserEngine (Read-DotEnv) | Out-Null
    Install-Models (Read-DotEnv) | Out-Null
    Install-Assets | Out-Null
    New-Shortcuts | Out-Null
}

# ----------------------------------------------------------------- run
function Show-Urls([int]$Port) {
    Write-Host ""
    Write-Host "   NEURONYX is running:" -ForegroundColor Green
    Write-Host "     this PC      http://localhost:$Port" -ForegroundColor White
    foreach ($url in (Get-LanUrls $Port)) { Write-Host "     your network $url   (phone / Meta Quest; VR needs HTTPS, see README)" -ForegroundColor Gray }
}

function Start-App([hashtable]$Values) {
    Step "NEURONYX"
    $port = Get-AppPort
    if (Test-Healthy $port) {
        Ok "already running"
        Show-Urls $port
        if (-not $NoBrowser) { Start-Process "http://localhost:$port" }
        return
    }
    $log = Join-Path $Logs "app.log"
    if ($Background) {
        $proc = Start-Process -FilePath $Python -ArgumentList "-m", "neuronyx" -WorkingDirectory $Root -WindowStyle Hidden -PassThru `
            -RedirectStandardOutput $log -RedirectStandardError (Join-Path $Logs "app.err.log")
    } else {
        $proc = Start-Process -FilePath $Python -ArgumentList "-m", "neuronyx" -WorkingDirectory $Root -NoNewWindow -PassThru
    }
    Set-Content -Path (Join-Path $Logs "app.pid") -Value $proc.Id -Encoding ascii
    $deadline = (Get-Date).AddMinutes(2)
    while (-not (Test-Healthy $port)) {
        if ($proc.HasExited) { Fail "the app stopped during startup - see the messages above (or .logs\app.err.log)" }
        if ((Get-Date) -gt $deadline) { Fail "the app did not answer on port $port within 2 minutes" }
        Start-Sleep -Milliseconds 700
    }
    Show-Urls $port
    if (-not $NoBrowser) { Start-Process "http://localhost:$port" }
    if ($Background) {
        Info "running in the background (logs: .logs\app.log). Stop it with Stop-NEURONYX.cmd"
        return
    }
    Write-Host ""
    Write-Host "   Close this window (or press Ctrl+C) to stop the app. Services keep running; Stop-NEURONYX.cmd stops everything." -ForegroundColor DarkGray
    Write-Host ""
    Wait-Process -Id $proc.Id
}

function Stop-All {
    Write-Banner
    Step "Stopping NEURONYX"
    $port = Get-AppPort
    $conns = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
    $stopped = $false
    foreach ($conn in $conns) {
        Stop-Process -Id $conn.OwningProcess -Force -ErrorAction SilentlyContinue
        $stopped = $true
    }
    if ($stopped) { Ok "app stopped" } else { Info "app was not running" }
    Remove-Item -ErrorAction SilentlyContinue (Join-Path $Logs "app.pid")
    # the FLUX image server is a child of the app; a forced stop leaves it holding GPU memory
    $sdPidFile = Join-Path $Logs "sd-server.pid"
    if (Test-Path $sdPidFile) {
        $sdPid = 0
        [int]::TryParse((Get-Content $sdPidFile -Raw).Trim(), [ref]$sdPid) | Out-Null
        $sd = if ($sdPid -gt 0) { Get-Process -Id $sdPid -ErrorAction SilentlyContinue } else { $null }
        if ($sd -and $sd.ProcessName -eq "sd-server") {
            Stop-Process -Id $sdPid -Force -ErrorAction SilentlyContinue
            Ok "FLUX image server stopped (GPU memory freed)"
        }
        Remove-Item -ErrorAction SilentlyContinue $sdPidFile
    }
    if (Test-DockerUp) {
        docker compose --profile qwen --profile tts --profile av --profile stt --profile voiceclone --profile app stop 2>&1 | Out-Null
        Ok "docker services stopped (your data is kept; nothing was deleted)"
    }
}

function Show-Status {
    Write-Banner
    $port = Get-AppPort
    if (Test-Healthy $port) { Show-Urls $port } else { Warn "the app is not running (start it with NEURONYX.cmd)" }
    Step "Services"
    if (Test-DockerUp) {
        foreach ($svc in @("db", "redis", "embeddings", "qwen", "kokoro", "clamav", "stt", "clone-tts")) {
            $state = Get-ContainerHealth "neuronyx-$svc-1"
            if ($state -ne "missing") { Info ("{0,-11} {1}" -f $svc, $state) }
        }
    } else { Warn "Docker is not running" }
}

switch ($Command) {
    "start" {
        Write-Banner
        Invoke-Install
        $values = Read-DotEnv
        Start-Services $values
        Start-App $values
    }
    "install" {
        Write-Banner
        Invoke-Install
        Start-Services (Read-DotEnv)
        Ok "installed - start with NEURONYX.cmd"
    }
    "stop" { Stop-All }
    "status" { Show-Status }
    "logs" { Get-Content -Path (Join-Path $Logs "app.log") -Wait -Tail 40 }
}
