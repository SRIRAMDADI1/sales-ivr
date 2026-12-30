# Stop billing for the public site.
# Deletes the AKS cluster (node, disk, load balancer, public IP) and the Basic registry.
# Leaves the resource group, Azure OpenAI, and the sales.afterhoursquotes.net DNS record in place.
# Does not ask for confirmation. Run it only when the site should go dark.

$ErrorActionPreference = "Stop"

$SubscriptionId = "756294f4-9775-4517-94cf-a3468570b633"
$ResourceGroup  = "rg-firstpass"
$AcrName        = "firstpassacrsd1902"
$AksName        = "firstpass-aks"


# $ErrorActionPreference does not stop on a failed az, kubectl or docker command.
function Assert-LastExit {
  param([string]$Step)
  if ($LASTEXITCODE -ne 0) { throw "$Step failed (exit $LASTEXITCODE)." }
}

az account set --subscription $SubscriptionId
Assert-LastExit "az account set"

# A failed lookup must stop the script, not read as "already gone" while billing continues.
# Don't use "az ... show 2>$null": Windows PowerShell 5.1 turns that stderr into a fatal error.
$existing = @(az resource list --resource-group $ResourceGroup --query "[].name" -o tsv)
Assert-LastExit "az resource list"

if ($existing -contains $AksName) {
  Write-Host "Deleting cluster $AksName"
  az aks delete --resource-group $ResourceGroup --name $AksName --yes
  Assert-LastExit "az aks delete"
} else {
  Write-Host "Cluster $AksName is already gone."
}

if ($existing -contains $AcrName) {
  Write-Host "Deleting registry $AcrName"
  az acr delete --name $AcrName --resource-group $ResourceGroup --yes
  Assert-LastExit "az acr delete"
} else {
  Write-Host "Registry $AcrName is already gone."
}

Write-Host "Remaining resources in ${ResourceGroup}:"
az resource list --resource-group $ResourceGroup --query "[].{name:name, type:type}" -o table
