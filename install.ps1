# Prism installer for Windows - sets up the AI server.
#
# Usage (run in PowerShell):
#   git clone https://github.com/MrTech59/Prism.git; cd Prism
#   .\install.ps1              # interactive setup
#   .\install.ps1 -Yes         # defaults, no prompts
#   .\install.ps1 -Update      # pull latest + reinstall deps
param(
  [switch]$Yes,
  [switch]$Update
)

$ErrorActionPreference = 'Stop'
$RepoUrl = 'https://github.com/MrTech59/Prism.git'

function Say($msg)  { Write-Host "==> $msg" -ForegroundColor Cyan }
function Warn($msg) { Write-Host "WARN: $msg" -ForegroundColor Yellow }
function Die($msg)  { Write-Host "ERROR: $msg" -ForegroundColor Red; exit 1 }

function Ask($prompt, $default) {
  if ($Yes) { return $default }
  if ($default) { $r = Read-Host "$prompt [$default]"; if (-not $r) { return $default }; return $r }
  return Read-Host $prompt
}

function Ask-Secret($prompt) {
  if ($Yes) { return '' }
  $sec = Read-Host $prompt -AsSecureString
  return [Runtime.InteropServices.Marshal]::PtrToStringAuto(
    [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec))
}

# ---------- locate repo (supports irm | iex piping) ----------
if (-not (Test-Path 'app\main.py')) {
  $Dest = Join-Path $env:USERPROFILE 'Prism'
  if (Get-Command git -ErrorAction SilentlyContinue) {
    Say "Cloning Prism into $Dest"
    git clone $RepoUrl $Dest
  } else {
    Say "Downloading Prism to $Dest"
    New-Item -ItemType Directory -Force $Dest | Out-Null
    $zip = Join-Path $env:TEMP 'prism.zip'
    Invoke-WebRequest "$RepoUrl/archive/refs/heads/main.zip" -OutFile $zip
    Expand-Archive $zip -DestinationPath $Dest -Force
    $inner = Get-ChildItem $Dest -Directory | Select-Object -First 1
    Get-ChildItem $inner.FullName | Move-Item -Destination $Dest -Force
    Remove-Item $zip -Force
  }
  Set-Location $Dest
}
if (-not (Test-Path 'app\main.py')) { Die "Could not locate Prism sources" }
$SrcDir = (Get-Location).Path

# ---------- python ----------
$py = $null   # command + args array, e.g. @('py','-3') or @('python')
$pyArgs = @()
foreach ($cand in @(@('py','-3'), @('python'), @('python3'))) {
  $candArgs = @()
  if ($cand.Count -gt 1) { $candArgs = @($cand[1..($cand.Count-1)]) }
  try {
    & $cand[0] @candArgs --version 2>$null | Out-Null
    if ($LASTEXITCODE -eq 0) { $py = $cand[0]; $pyArgs = $candArgs; break }
  } catch {}
}
if (-not $py) { Die "Python 3.10+ not found - install from https://python.org (tick 'Add to PATH')" }
$ver = & $py @pyArgs -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"
$major, $minor = $ver.Split('.') | ForEach-Object { [int]$_ }
if ($major -lt 3 -or ($major -eq 3 -and $minor -lt 10)) { Die "Python >= 3.10 required (found $ver)" }
Say "Python $ver found"

if ($Update) {
  Say "Updating Prism"
  # back up config before pulling (.env + sqlite DBs: chats, memory, settings)
  $ts = Get-Date -Format 'yyyyMMdd-HHmmss'
  $bdir = Join-Path $SrcDir "backups\$ts"
  New-Item -ItemType Directory -Force -Path $bdir | Out-Null
  if (Test-Path (Join-Path $SrcDir '.env')) { Copy-Item (Join-Path $SrcDir '.env') $bdir }
  Get-ChildItem (Join-Path $SrcDir 'data') -Filter '*.db' -ErrorAction SilentlyContinue | Copy-Item -Destination $bdir
  Say "Config backed up to $bdir"
  git pull --ff-only 2>$null
  if ($LASTEXITCODE -ne 0) { Warn 'git pull failed - continuing with local files' }
}

# ---------- venv + deps ----------
Say "Creating virtualenv"
if (-not (Test-Path 'venv')) { & $py @pyArgs -m venv venv }
$VenvPy = Join-Path $SrcDir 'venv\Scripts\python.exe'
Say "Installing Python dependencies"
& $VenvPy -m pip install -q --upgrade pip
& $VenvPy -m pip install -q -r requirements.txt

# ---------- configuration ----------
$EnvFile = Join-Path $SrcDir '.env'
if (-not (Test-Path $EnvFile)) {
  Say "Configuring Prism"
  Write-Host ""
  Write-Host "  NVIDIA Developer Program API access is for prototyping and testing; production use requires the applicable NVIDIA subscription/licence."
  Write-Host "  Review https://docs.api.nvidia.com/nim/docs/product before serving real users."
  Write-Host "  Get API access at https://build.nvidia.com"
  $NimKey  = Ask 'NVIDIA API key (nvapi-...)' ''
  if (-not $NimKey) { Warn 'No NIM key - chat will not work until you add one in Settings or .env' }
  $bytes = New-Object byte[] 18; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
  $DefaultToken = [Convert]::ToBase64String($bytes) -replace '[^a-zA-Z0-9]', '' | ForEach-Object { $_.Substring(0, [Math]::Min(24, $_.Length)) }
  $Token = Ask 'Dashboard password / API token (blank = auto-generate)' ''
  if (-not $Token) { $Token = $DefaultToken }
  $TgOn = Ask 'Enable Telegram bot notifications? [y/N]' 'n'
  $TgToken = ''; $TgChat = ''
  if ($TgOn -match '^[yY]') {
    $TgToken = Ask-Secret 'Telegram bot token (from @BotFather)'
    $TgChat  = Ask 'Your Telegram chat ID (message @userinfobot)' ''
  }

  Copy-Item .env.example $EnvFile
  $envText = Get-Content $EnvFile -Raw
  function Set-EnvVal($text, $key, $val) {
    return [regex]::Replace($text, "(?m)^$key=.*$", "$key=$val")
  }
  $envText = Set-EnvVal $envText 'NIM_API_KEY' $NimKey
  $envText = Set-EnvVal $envText 'API_TOKEN' $Token
  $envText = Set-EnvVal $envText 'TELEGRAM_ENABLED' ($(if ($TgOn -match '^[yY]') { 'true' } else { 'false' }))
  if ($TgToken) { $envText = Set-EnvVal $envText 'TELEGRAM_BOT_TOKEN' $TgToken }
  if ($TgChat)  { $envText = Set-EnvVal $envText 'TELEGRAM_CHAT_ID' $TgChat }
  Set-Content $EnvFile $envText -NoNewline
  Say "Wrote $EnvFile"
} else {
  Say '.env already exists - leaving it unchanged (edit it to reconfigure)'
}

# ---------- voice model ----------
if ((Get-Content $EnvFile -Raw) -match '(?m)^TTS_ENABLED=true') {
  $VoiceDir = Join-Path $SrcDir 'data\voices'
  $VoiceOnnx = Join-Path $VoiceDir 'en_US-lessac-medium.onnx'
  if (-not (Test-Path $VoiceOnnx)) {
    Say 'Downloading Piper voice model'
    New-Item -ItemType Directory -Force $VoiceDir | Out-Null
    $Base = 'https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/medium'
    try {
      Invoke-WebRequest "$Base/en_US-lessac-medium.onnx" -OutFile $VoiceOnnx
      Invoke-WebRequest "$Base/en_US-lessac-medium.onnx.json" -OutFile "$VoiceOnnx.json" -ErrorAction SilentlyContinue
    } catch { Warn 'Voice download failed - TTS will error until the file exists' }
  }
}

# ---------- embedding model (RAG) ----------
Say 'Downloading local embedding model for document search (~100MB, one-time)'
Push-Location $SrcDir
try {
  & $VenvPy -c "from app.services import rag; rag._embed(['warmup']); print('embedding model ready')" 2>$null
  if ($LASTEXITCODE -ne 0) { Warn 'Embedding model download failed - it will retry on first use' }
} finally { Pop-Location }

# ---------- seed app settings ----------
Say 'Seeding default settings'
Push-Location $SrcDir
try {
  & $VenvPy -c "from app.db import init_db; from app.settings_store import get_app_setting, set_app_setting; init_db(); defaults={'coding_mode':'0','code_exec_backend':'docker','code_exec_network':'none'}; [set_app_setting(k,v) for k,v in defaults.items() if get_app_setting(k) is None]; print('security defaults seeded')" 2>$null
  if ($LASTEXITCODE -ne 0) { Warn 'settings seed failed (non-fatal)' }
} finally { Pop-Location }

# ---------- summary ----------
$EnvLines = Get-Content $EnvFile
$PortVal  = ($EnvLines | Where-Object { $_ -match '^PORT=' }) -replace '^PORT=', ''
if (-not $PortVal) { $PortVal = '8080' }

Write-Host ""
Write-Host '============================================================' -ForegroundColor Green
Write-Host ' Prism is installed!' -ForegroundColor Green
Write-Host ''
Write-Host " Dashboard : http://localhost:$PortVal"
Write-Host ' Password  : stored in .env (API_TOKEN); not printed here.'
Write-Host ''
Write-Host ' Change the password later in Settings -> Advanced -> Dashboard access.'
Write-Host ' To start:   venv\Scripts\uvicorn app.main:app --host 0.0.0.0 --port 8080'
Write-Host '============================================================' -ForegroundColor Green
