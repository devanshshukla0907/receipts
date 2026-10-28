<#
.SYNOPSIS
  Deploy any project that has a Dockerfile to an Ubuntu/Debian EC2 server over SSH.

.EXAMPLE
  .\deploy\docker-deploy.ps1 -Pem C:\keys\IDT.pem -Ip 52.59.83.144 -Project C:\code\myapp -AppPort 3000

.EXAMPLE
  # with HTTPS (needs ports 80+443 open) and a secrets file
  .\deploy\docker-deploy.ps1 -Pem .\IDT.pem -Ip 52.59.83.144 -Project .\myapp -AppPort 8000 `
      -Domain 52-59-83-144.sslip.io -EnvFile .\myapp\.env.production

  What it does: packs the project folder -> uploads it -> installs Docker if missing ->
  builds the image on the server -> (re)starts the container with auto-restart.
  Run it again after every code change; it replaces the old container.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Pem,                 # path to the .pem key
    [Parameter(Mandatory)][string]$Ip,                  # server public IP (use an Elastic IP)
    [Parameter(Mandatory)][string]$Project,             # folder that contains the Dockerfile
    [int]$AppPort = 8000,                               # port the app listens on INSIDE the container
    [string]$Name = "",                                 # container/image name (default: folder name)
    [string]$User = "ubuntu",                           # ubuntu for Ubuntu AMIs, ec2-user for Amazon Linux
    [string]$Dockerfile = "Dockerfile",                 # relative to -Project
    [string]$EnvFile = "",                              # optional KEY=value file, uploaded as root-only
    [string]$Domain = "",                               # optional: serve HTTPS for this domain via Caddy
    [int]$HostPort = 80                                 # public port when no -Domain is given
)

$ErrorActionPreference = "Stop"

function Fail($msg) { Write-Host "ERROR: $msg" -ForegroundColor Red; exit 1 }

# ---------------------------------------------------------------- checks
foreach ($tool in "ssh", "scp", "tar") {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) { Fail "'$tool' not found (install the Windows OpenSSH client / tar)." }
}
if (-not (Test-Path $Pem -PathType Leaf)) { Fail "Key file not found: $Pem" }
$Project = (Resolve-Path $Project).Path
if (-not (Test-Path (Join-Path $Project $Dockerfile))) { Fail "No $Dockerfile in $Project" }
if ($EnvFile -and -not (Test-Path $EnvFile)) { Fail "Env file not found: $EnvFile" }
if (-not $Name) { $Name = (Split-Path $Project -Leaf).ToLower() -replace "[^a-z0-9_.-]", "-" }
if ($User -notmatch "^[a-z_][a-z0-9_-]*$") { Fail "Bad -User" }
if ($Name -notmatch "^[a-z0-9][a-z0-9_.-]*$") { Fail "Bad -Name '$Name'" }

# Windows OpenSSH refuses keys that other users can read.
icacls $Pem /inheritance:r /grant:r "$($env:USERNAME):R" | Out-Null

$sshOpts = @("-i", $Pem, "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=15")
$target = "$User@$Ip"
function Remote([string]$cmd) {
    & ssh @sshOpts $target $cmd
    if ($LASTEXITCODE -ne 0) { Fail "Remote command failed: $cmd" }
}

# ---------------------------------------------------------------- pack
Write-Host "==> Packing $Project" -ForegroundColor Cyan
$archive = Join-Path $env:TEMP "$Name-deploy.tar.gz"
if (Test-Path $archive) { Remove-Item $archive }
tar -czf $archive -C $Project `
    --exclude=.git --exclude=node_modules --exclude=.venv --exclude=__pycache__ `
    --exclude=.env --exclude="*.pem" --exclude=.irtg .
if ($LASTEXITCODE -ne 0) { Fail "tar failed" }
"{0:N1} MB" -f ((Get-Item $archive).Length / 1MB) | Write-Host

# ---------------------------------------------------------------- upload
Write-Host "==> Uploading to $target" -ForegroundColor Cyan
& scp @sshOpts $archive "${target}:/tmp/$Name.tar.gz"
if ($LASTEXITCODE -ne 0) { Fail "Upload failed. Check the IP, the key, and that port 22 allows your current IP." }
Remove-Item $archive
if ($EnvFile) {
    & scp @sshOpts $EnvFile "${target}:/tmp/$Name.env"
    if ($LASTEXITCODE -ne 0) { Fail "Env upload failed" }
}

# ---------------------------------------------------------------- install + build + run (on the server)
$envSetup = if ($EnvFile) {
    "sudo install -m 600 -o root -g root /tmp/$Name.env /etc/$Name.env && rm /tmp/$Name.env; ENVARG=`"--env-file /etc/$Name.env`""
} else { "ENVARG=`"`"" }

$publish = if ($Domain) { "-p 127.0.0.1:${AppPort}:${AppPort}" } else { "-p ${HostPort}:${AppPort}" }

$caddy = if ($Domain) { @"
if ! command -v caddy >/dev/null; then
  sudo apt-get install -y debian-keyring debian-archive-keyring apt-transport-https curl gnupg
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/gpg.key | sudo gpg --dearmor -o /usr/share/keyrings/caddy.gpg
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt | sudo tee /etc/apt/sources.list.d/caddy.list >/dev/null
  sudo apt-get update -y && sudo apt-get install -y caddy
fi
printf '%s {\n  encode gzip\n  reverse_proxy 127.0.0.1:$AppPort {\n    flush_interval -1\n  }\n}\n' '$Domain' | sudo tee /etc/caddy/Caddyfile >/dev/null
sudo systemctl enable --now caddy && sudo systemctl reload caddy
"@ } else { "" }

$script = @"
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
if ! command -v docker >/dev/null; then
  echo '==> Installing Docker'
  sudo apt-get update -y
  (curl -fsSL https://get.docker.com | sudo sh) || sudo apt-get install -y docker.io
fi
sudo systemctl enable --now docker

echo '==> Unpacking'
sudo rm -rf /opt/$Name && sudo mkdir -p /opt/$Name
sudo tar -xzf /tmp/$Name.tar.gz -C /opt/$Name && rm /tmp/$Name.tar.gz

$envSetup

echo '==> Building image (first build can take a few minutes)'
sudo docker build -f /opt/$Name/$Dockerfile -t ${Name}:latest /opt/$Name

echo '==> Starting container'
sudo docker rm -f $Name >/dev/null 2>&1 || true
sudo docker run -d --name $Name --restart unless-stopped $publish `$ENVARG ${Name}:latest >/dev/null
sleep 3
sudo docker ps --filter name=^/${Name}`$ --format '{{.Names}}  {{.Status}}  {{.Ports}}'
if [ "`$(sudo docker inspect -f '{{.State.Running}}' $Name)" != "true" ]; then
  echo 'Container is not running. Last logs:'; sudo docker logs --tail 40 $Name; exit 1
fi
sudo docker image prune -f >/dev/null
$caddy
"@

Write-Host "==> Installing / building / starting on the server" -ForegroundColor Cyan
# Send the script base64-encoded: PowerShell would otherwise append a Windows line ending
# that bash chokes on. LF-only, no temp file on the server.
$b64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes(($script -replace "`r", "")))
& ssh @sshOpts $target "echo $b64 | base64 -d | bash"
if ($LASTEXITCODE -ne 0) { Fail "Deployment failed (see the output above)." }

# ---------------------------------------------------------------- done
$url = if ($Domain) { "https://$Domain" } elseif ($HostPort -eq 80) { "http://$Ip" } else { "http://${Ip}:$HostPort" }
Write-Host ""
Write-Host "Deployed: $url" -ForegroundColor Green
Write-Host "Logs:     ssh -i `"$Pem`" $target `"sudo docker logs -f $Name`""
Write-Host "Reminder: the security group must allow port $(if ($Domain) { '80 and 443' } else { $HostPort }) from the internet."
