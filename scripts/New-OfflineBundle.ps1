<#
.SYNOPSIS
  Build the container images and package them for a dark site.

.DESCRIPTION
  Builds the dashboards image (vcommunity-observability) and, unless -SkipAsk is
  given, the vCommunity Ask image (vcommunity-ask). Each image is saved as a
  gzipped tarball in dist/ with a .sha256 file next to it.

.EXAMPLE
  ./scripts/New-OfflineBundle.ps1 -Version 0.1.0 -Target core-pwsh
  # Produces dist/vco-core-pwsh-0.1.0.tar.gz and dist/vco-ask-0.1.0.tar.gz, each with a .sha256 file.
  # At the dark site:  docker load -i <file>.tar.gz  (both files), then  docker compose up -d --no-build

.EXAMPLE
  ./scripts/New-OfflineBundle.ps1 -Version 0.1.0 -Target core -SkipAsk
  # Dashboards image only, without PowerShell.

.EXAMPLE
  ./scripts/New-OfflineBundle.ps1 -Version 0.1.0 -SkipDrawio
  # Without the draw.io images (jgraph/drawio-mcp and the jgraph/drawio editor). By default both
  # are pulled and saved as dist/drawio-mcp.tar.gz and dist/drawio.tar.gz, so `docker compose up -d`
  # also works at the dark site.

.EXAMPLE
  ./scripts/New-OfflineBundle.ps1 -Version 0.1.0 -SkipAsk -SkipDrawio -Modules ./my-modules/* -SigningKey ~/.ssh/vcommunity-modules -Catalog
  # Also packs each module folder into dist/modules/<id>-<version>.zip (hash list, signed when
  # -SigningKey is given) and, with -Catalog, writes dist/modules/catalog.json for them.
  # At the dark site copy the zips into modules-installed/inbox/observability (or .../ask):
  # they install at the next start. Or point VCO_MODULE_CATALOG / ASK_MODULE_CATALOG at the
  # copied catalog.json and install them from the Modules page.
  # Needs python3 with PyYAML (pip install pyyaml) to run `python3 -m core.modkit`.
#>
param(
    [Parameter(Mandatory)][string]$Version,
    [ValidateSet('core', 'core-pwsh')][string]$Target = 'core-pwsh',
    [switch]$SkipAsk,
    [switch]$SkipDrawio,
    [string]$DrawioImage = 'jgraph/drawio-mcp:latest',
    [string]$DrawioEditorImage = 'jgraph/drawio:latest',
    [string[]]$Modules,
    [string]$SigningKey,
    [switch]$Catalog
)
$ErrorActionPreference = 'Stop'
New-Item -ItemType Directory -Force -Path dist | Out-Null

function Save-Bundle([string]$Image, [string]$Name) {
    $out = Join-Path 'dist' "$Name.tar"
    docker save -o $out $Image
    if ($LASTEXITCODE) { throw "docker save failed for $Image" }

    # Compress (works on macOS, Linux and Windows PowerShell 7)
    $gz = "$out.gz"
    $in = [IO.File]::OpenRead($out); $o = [IO.File]::Create($gz)
    $z  = [IO.Compression.GZipStream]::new($o, [IO.Compression.CompressionLevel]::Optimal)
    $in.CopyTo($z); $z.Dispose(); $o.Dispose(); $in.Dispose(); Remove-Item $out

    $hash = (Get-FileHash -Algorithm SHA256 $gz).Hash.ToLower()
    "$hash  $(Split-Path $gz -Leaf)" | Set-Content "$gz.sha256"
    Write-Output "Bundle: $gz"
    Write-Output "SHA256: $hash"
}

# Dashboards image (same tag as docker-compose.yml)
$image = "vcommunity-observability:$Target-$Version"
docker build --target $Target -t $image .
if ($LASTEXITCODE) { throw 'docker build failed (dashboards image)' }
Save-Bundle $image "vco-$Target-$Version"

# vCommunity Ask image (built from the repo root, same tag as docker-compose.yml)
if (-not $SkipAsk) {
    $askImage = "vcommunity-ask:$Version"
    docker build -f ask/Dockerfile -t $askImage .
    if ($LASTEXITCODE) { throw 'docker build failed (Ask image)' }
    Save-Bundle $askImage "vco-ask-$Version"
}

# draw.io MCP server: not built here, pulled from Docker Hub (same image as docker-compose.yml)
if (-not $SkipDrawio) {
    docker pull $DrawioImage
    if ($LASTEXITCODE) { throw "docker pull failed for $DrawioImage" }
    Save-Bundle $DrawioImage 'drawio-mcp'
    docker pull $DrawioEditorImage
    if ($LASTEXITCODE) { throw "docker pull failed for $DrawioEditorImage" }
    Save-Bundle $DrawioEditorImage 'drawio'
}

# Module zips for the inbox or a local catalog (see docs/modules/README.md)
if ($Modules) {
    $modOut = Join-Path 'dist' 'modules'
    New-Item -ItemType Directory -Force -Path $modOut | Out-Null
    $python = (Get-Command python3 -ErrorAction SilentlyContinue).Source
    if (-not $python) { $python = (Get-Command python -ErrorAction Stop).Source }
    $folders = foreach ($m in $Modules) { Get-Item -Path $m | Where-Object PSIsContainer }
    foreach ($folder in $folders) {
        $packArgs = @('-m', 'core.modkit', 'pack', $folder.FullName, '--out', $modOut)
        if ($SigningKey) { $packArgs += @('--key', $SigningKey) }
        $zip = (& $python @packArgs | Select-Object -Last 1)
        if ($LASTEXITCODE) { throw "modkit pack failed for $($folder.FullName)" }
        Write-Output "Module: $zip"
        if ($Catalog) {
            & $python -m core.modkit catalog-add (Join-Path $modOut 'catalog.json') $zip
            if ($LASTEXITCODE) { throw "modkit catalog-add failed for $zip" }
        }
    }
}
