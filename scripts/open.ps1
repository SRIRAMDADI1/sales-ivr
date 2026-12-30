# Bring https://sales.afterhoursquotes.net back after scripts/close.ps1.
# Recreates the Basic registry, builds and pushes the image, creates the free-tier
# AKS cluster, restores the OpenAI secret from .env, and applies the manifests.
# Cluster create is usually 5-10 minutes. Run this before the site needs to be up.
# Standard_B2s is not offered to this subscription; Standard_B2als_v2 (Basv2 quota: 4 vCPUs in eastus) is.

$ErrorActionPreference = "Stop"

$SubscriptionId = "756294f4-9775-4517-94cf-a3468570b633"
$Location       = "eastus"
$ResourceGroup  = "rg-firstpass"
$AcrName        = "firstpassacrsd1902"
$AksName        = "firstpass-aks"
$DnsLabel       = "firstpass-chat-756294"
$NodeVmSize     = "Standard_B2als_v2"
$RepoRoot       = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path

# $ErrorActionPreference does not stop on a failed az, kubectl or docker command.
function Assert-LastExit {
  param([string]$Step)
  if ($LASTEXITCODE -ne 0) { throw "$Step failed (exit $LASTEXITCODE)." }
}

function Import-DotEnv {
  param([string]$Path)
  if (-not (Test-Path $Path)) { return }
  foreach ($line in Get-Content $Path) {
    $trimmed = $line.Trim()
    if (-not $trimmed -or $trimmed.StartsWith("#")) { continue }
    $parts = $trimmed -split "=", 2
    if ($parts.Count -ne 2) { continue }
    $name = $parts[0].Trim()
    $value = $parts[1].Trim().Trim('"').Trim("'")
    if (-not (Test-Path "Env:$name") -or [string]::IsNullOrWhiteSpace((Get-Item "Env:$name").Value)) {
      Set-Item -Path "Env:$name" -Value $value
    }
  }
}

Import-DotEnv (Join-Path $RepoRoot ".env")

if ([string]::IsNullOrWhiteSpace($env:AZURE_OPENAI_API_KEY) -or $env:AZURE_OPENAI_API_KEY -eq "your-key-here") {
  throw "Set AZURE_OPENAI_API_KEY in .env before opening the site."
}
if ([string]::IsNullOrWhiteSpace($env:AZURE_OPENAI_ENDPOINT) -or $env:AZURE_OPENAI_ENDPOINT -match "your-resource") {
  throw "Set AZURE_OPENAI_ENDPOINT in .env before opening the site."
}

# Check Docker before creating anything that bills.
$ErrorActionPreference = "Continue"
docker info *> $null
$dockerExit = $LASTEXITCODE
$ErrorActionPreference = "Stop"
if ($dockerExit -ne 0) { throw "Docker is not running. Start Docker Desktop, then run this again." }

az account set --subscription $SubscriptionId
Assert-LastExit "az account set"
az group create --name $ResourceGroup --location $Location | Out-Null
Assert-LastExit "az group create"

$existing = @(az resource list --resource-group $ResourceGroup --query "[].name" -o tsv)
Assert-LastExit "az resource list"

if ($existing -notcontains $AcrName) {
  Write-Host "Creating registry $AcrName"
  az acr create --name $AcrName --resource-group $ResourceGroup --sku Basic --admin-enabled true | Out-Null
  Assert-LastExit "az acr create"
}

$image = "$AcrName.azurecr.io/firstpass-quotes:latest"
Write-Host "Building and pushing $image"
az acr login --name $AcrName
Assert-LastExit "az acr login"
docker build --tag $image $RepoRoot
Assert-LastExit "docker build"
docker push $image
Assert-LastExit "docker push"

if ($existing -notcontains $AksName) {
  Write-Host "Creating cluster $AksName ($NodeVmSize). This usually takes 5-10 minutes."
  az aks create `
    --name $AksName `
    --resource-group $ResourceGroup `
    --node-count 1 `
    --node-vm-size $NodeVmSize `
    --node-osdisk-size 32 `
    --tier free `
    --generate-ssh-keys `
    --attach-acr $AcrName
  Assert-LastExit "az aks create"
}

az aks get-credentials --resource-group $ResourceGroup --name $AksName --overwrite-existing
Assert-LastExit "az aks get-credentials"

kubectl create secret generic firstpass-openai `
  --from-literal=AZURE_OPENAI_API_KEY="$env:AZURE_OPENAI_API_KEY" `
  --from-literal=AZURE_OPENAI_ENDPOINT="$env:AZURE_OPENAI_ENDPOINT" `
  --dry-run=client -o yaml | kubectl apply -f -
Assert-LastExit "Applying the OpenAI secret"

if (-not [string]::IsNullOrWhiteSpace($env:PULSE_ADMIN_PASSWORD)) {
  kubectl create secret generic firstpass-pulse `
    --from-literal=password="$env:PULSE_ADMIN_PASSWORD" `
    --dry-run=client -o yaml | kubectl apply -f -
  Assert-LastExit "Applying the pulse secret"
}

kubectl apply -f (Join-Path $RepoRoot "k8s\redis.yaml")
Assert-LastExit "Applying redis.yaml"
kubectl rollout status deployment/firstpass-redis --timeout=120s
Assert-LastExit "Redis rollout"

(Get-Content (Join-Path $RepoRoot "k8s\deployment.yaml") -Raw) -replace "REPLACE_ACR", $AcrName |
  kubectl apply -f -
Assert-LastExit "Applying deployment.yaml"
(Get-Content (Join-Path $RepoRoot "k8s\service.yaml") -Raw) -replace "REPLACE_DNS_LABEL", $DnsLabel |
  kubectl apply -f -
Assert-LastExit "Applying service.yaml"

kubectl rollout status deployment/firstpass-quotes --timeout=180s
Assert-LastExit "App rollout"

$ip = $null
for ($i = 0; $i -lt 60 -and -not $ip; $i++) {
  Start-Sleep -Seconds 10
  $ip = kubectl get svc firstpass-quotes -o jsonpath="{.status.loadBalancer.ingress[0].ip}"
  Write-Host "LoadBalancer IP: $ip"
}
if (-not $ip) { throw "No public IP after 10 minutes. Check: kubectl describe svc firstpass-quotes" }

# The new DNS name can take a few minutes to resolve.
$url = "http://$DnsLabel.$Location.cloudapp.azure.com"
for ($i = 1; ; $i++) {
  try {
    Invoke-RestMethod "$url/api/ready" -TimeoutSec 15
    break
  } catch {
    if ($i -ge 30) { throw "The site did not answer at $url/api/ready. $($_.Exception.Message)" }
    Start-Sleep -Seconds 10
  }
}
Write-Host "Health: $url/api/ready"
Write-Host "Site:   https://sales.afterhoursquotes.net"
Write-Host "sales.afterhoursquotes.net works when it is a CNAME to $DnsLabel.$Location.cloudapp.azure.com."
if ($existing -notcontains $AksName -or $existing -notcontains $AcrName) {
  Write-Host ""
  Write-Host "GitHub deploys will fail until you refresh the secrets for the new resources:"
  if ($existing -notcontains $AksName) {
    Write-Host "  `$kc = az aks get-credentials -g $ResourceGroup -n $AksName -f -"
    Write-Host "  gh secret set KUBE_CONFIG --body ([Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes((`$kc -join `"``n`"))))"
  }
  if ($existing -notcontains $AcrName) {
    Write-Host "  gh secret set ACR_USERNAME --body (az acr credential show -n $AcrName --query username -o tsv)"
    Write-Host "  gh secret set ACR_PASSWORD --body (az acr credential show -n $AcrName --query `"passwords[0].value`" -o tsv)"
  }
}
