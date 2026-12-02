<#
.SYNOPSIS
    Build and test the vCommunity-Observability images with Tekton on the local Kubernetes
    (Rancher Desktop k3s with the dockerd / moby engine).

.DESCRIPTION
    1. Checks kubectl, the Kubernetes context, Tekton and the docker CLI step image.
    2. Applies the namespace, the repository volume (a read-only hostPath of -RepoPath),
       the tasks in tekton/tasks and the vco-images pipeline (all idempotent).
    3. Starts a PipelineRun with the build settings from .env (PWSH_VERSION, DOTNET_HWINTRINSIC)
       and follows it, printing each task's log when it ends.
    The images are built by the Mac's Docker engine and tagged like docker-compose.yml, so
    "docker compose up -d --no-build" uses them afterwards. Nothing is pushed to a registry.

.EXAMPLE
    ./tekton/Start-VcoPipeline.ps1
    Build core-pwsh and Ask, run the smoke test and the Ask unit tests.

.EXAMPLE
    ./tekton/Start-VcoPipeline.ps1 -SkipCore
    Build and test only the Ask image.

.EXAMPLE
    ./tekton/Start-VcoPipeline.ps1 -InstallTekton ./dist/tekton-release.yaml
    Install Tekton Pipelines from a saved release file first, then run.

.EXAMPLE
    ./tekton/Start-VcoPipeline.ps1 -Remove
    Delete the vco-ci namespace (tasks, pipeline, runs) and the repository volume. Your files stay.
#>
[CmdletBinding()]
param(
    # The repository folder (default: the folder above this script).
    [string]$RepoPath = (Split-Path -Parent $PSScriptRoot),
    # The same folder as the Kubernetes node sees it. Default: -RepoPath on macOS and Linux
    # (Rancher Desktop mounts your home folder at the same path), /mnt/c/... on Windows (WSL).
    [string]$NodeRepoPath,
    [string]$Context = 'rancher-desktop',
    [string]$Namespace = 'vco-ci',
    # Image version, the same as docker-compose.yml (vcommunity-observability:<target>-<version>, vcommunity-ask:<version>).
    [string]$Version = '0.1.0',
    [ValidateSet('core', 'core-pwsh')][string]$Target = 'core-pwsh',
    [switch]$SkipCore,
    [switch]$SkipAsk,
    [switch]$SkipTests,
    # Build every layer again (docker build --no-cache).
    [switch]$NoCache,
    # Check Docker Hub for a newer base image (docker build --pull). Needs internet.
    [switch]$Pull,
    [string]$PythonImage = 'python:3.13-slim',
    [string]$DockerCliImage = 'docker:27.5.1-cli',
    [string]$OcrLangs = '',
    # Whole-run time limit (Go duration, e.g. 90m or 2h).
    [string]$Timeout = '2h',
    # Path or URL of a Tekton Pipelines release.yaml to apply first.
    [string]$InstallTekton,
    # Only apply the namespace, volume, tasks and pipeline; don't start a run.
    [switch]$SetupOnly,
    # Start the run and return at once (follow it with tkn or kubectl).
    [switch]$NoWait,
    # Delete the namespace and the repository volume, then stop.
    [switch]$Remove,
    # Pipeline runs to keep in the namespace (older ones are deleted before a new run).
    [ValidateRange(1, 1000)][int]$Keep = 10
)
$ErrorActionPreference = 'Stop'
$here = $PSScriptRoot
$pvName = 'vco-ci-source'

function Invoke-Kube {
    # kubectl with the chosen context. -Quiet hides errors (caller checks $LASTEXITCODE).
    param([Parameter(Mandatory)][string[]]$KubeArgs, [string]$InputText, [switch]$Quiet)
    $all = @('--context', $Context) + $KubeArgs
    if ($PSBoundParameters.ContainsKey('InputText')) {
        if ($Quiet) { $out = $InputText | & kubectl @all 2>$null } else { $out = $InputText | & kubectl @all }
    } else {
        if ($Quiet) { $out = & kubectl @all 2>$null } else { $out = & kubectl @all }
    }
    $out
}

function Assert-Kube([string]$What) {
    if ($LASTEXITCODE) { throw "kubectl failed: $What (exit $LASTEXITCODE)" }
}

function Q([string]$s) { "'" + $s.Replace("'", "''") + "'" }   # single-quoted YAML scalar

function Read-DotEnv([string]$Path) {
    $vars = @{}
    if (Test-Path $Path) {
        foreach ($line in Get-Content $Path) {
            if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$' -and $line -notmatch '^\s*#') {
                $vars[$Matches[1]] = $Matches[2].Trim('"', "'")
            }
        }
    }
    $vars
}

# --- Prerequisites -----------------------------------------------------------------------
if (-not (Get-Command kubectl -ErrorAction SilentlyContinue)) {
    throw 'kubectl not found. Rancher Desktop puts it in ~/.rd/bin (Preferences > Application > Environment: Automatic or Manual PATH).'
}
$contexts = & kubectl config get-contexts -o name
if ($contexts -notcontains $Context) {
    throw "Kubernetes context '$Context' not found (have: $($contexts -join ', ')). Turn on Kubernetes in Rancher Desktop, or pass -Context."
}

if ($Remove) {
    Write-Host "Deleting namespace $Namespace (tasks, pipeline, runs) and volume $pvName. Your repository files are not touched."
    Invoke-Kube @('delete', 'namespace', $Namespace, '--ignore-not-found', '--wait=true') | Out-Host
    Invoke-Kube @('delete', 'pv', $pvName, '--ignore-not-found') | Out-Host
    return
}

$RepoPath = (Resolve-Path $RepoPath).Path
if (-not (Test-Path (Join-Path $RepoPath 'Dockerfile')) -or -not (Test-Path (Join-Path $RepoPath 'ask/Dockerfile'))) {
    throw "$RepoPath is not the vCommunity-Observability repository (no Dockerfile / ask/Dockerfile)."
}
if (-not $NodeRepoPath) {
    if ($IsWindows -and $RepoPath -match '^([A-Za-z]):\\(.*)$') {
        $NodeRepoPath = "/mnt/$($Matches[1].ToLower())/$($Matches[2] -replace '\\', '/')"
    } else {
        $NodeRepoPath = $RepoPath
    }
}

if ($InstallTekton) {
    Write-Host "Installing Tekton Pipelines from $InstallTekton"
    Invoke-Kube @('apply', '-f', $InstallTekton) | Out-Host; Assert-Kube 'apply Tekton release'
    Invoke-Kube @('wait', '--for=condition=Available', 'deployment', '--all', '-n', 'tekton-pipelines', '--timeout=300s') | Out-Host
    Assert-Kube 'Tekton deployments did not become available (see kubectl get pods -n tekton-pipelines)'
}
Invoke-Kube @('get', 'crd', 'pipelines.tekton.dev') -Quiet | Out-Null
if ($LASTEXITCODE) {
    throw 'Tekton Pipelines is not installed in this cluster. Install it (kubectl apply -f <release.yaml>) or run this script with -InstallTekton <release.yaml path or URL>.'
}

# One node: the affinity assistant (which keeps tasks sharing a volume on one node) is not
# needed, and its pod would need another image. Turn it off once.
$cosched = Invoke-Kube @('get', 'configmap', 'feature-flags', '-n', 'tekton-pipelines', '-o', 'jsonpath={.data.coschedule}') -Quiet
if ($LASTEXITCODE -eq 0 -and $cosched -ne 'disabled') {
    Write-Host "Tekton: setting feature-flags coschedule=disabled (was '$cosched'; single-node cluster)"
    $patch = New-TemporaryFile
    try {
        Set-Content -Path $patch -Value '{"data":{"coschedule":"disabled"}}'
        Invoke-Kube @('patch', 'configmap', 'feature-flags', '-n', 'tekton-pipelines', '--type', 'merge', '--patch-file', $patch.FullName) | Out-Host
        Assert-Kube 'patch Tekton feature-flags'
    } finally { Remove-Item $patch -ErrorAction SilentlyContinue }
}

# The build steps run the docker CLI image; it must be in the Docker engine already.
if (Get-Command docker -ErrorAction SilentlyContinue) {
    & docker image inspect $DockerCliImage *> $null
    if ($LASTEXITCODE) {
        Write-Host "Step image $DockerCliImage is not local; pulling it once."
        & docker pull $DockerCliImage | Out-Host
        if ($LASTEXITCODE) {
            throw "Could not pull $DockerCliImage. Offline: docker load -i <saved tarball> (see README, Tekton pipeline)."
        }
    }
    & docker image inspect $PythonImage *> $null
    if ($LASTEXITCODE) { Write-Warning "Base image $PythonImage is not local; the builds will try to pull it from Docker Hub." }
} else {
    Write-Warning "docker CLI not found on PATH, so $DockerCliImage can't be checked. The run fails if it isn't in the Docker engine."
}

# The smoke test needs an HTTP test client (httpx) that the dashboards image doesn't have.
# Keep the pinned wheels from tekton/requirements-test.txt in vendor/test-wheels (downloaded
# once, SHA256 checked), so the test task installs them into /tmp without internet.
$wheelDir = Join-Path $RepoPath 'vendor/test-wheels'
$reqText = Get-Content -Raw (Join-Path $here 'requirements-test.txt')
foreach ($m in [regex]::Matches($reqText, '(?m)^([A-Za-z0-9_.-]+)==(\S+)\s*\\\s*\r?\n\s*--hash=sha256:([0-9a-fA-F]{64})')) {
    $pkg = $m.Groups[1].Value; $ver = $m.Groups[2].Value; $sha = $m.Groups[3].Value
    $leaf = "$($pkg.Replace('-', '_'))-$ver-py3-none-any.whl"
    $file = Join-Path $wheelDir $leaf
    if ((Test-Path $file) -and (Get-FileHash -Algorithm SHA256 $file).Hash -eq $sha) { continue }
    New-Item -ItemType Directory -Force -Path $wheelDir | Out-Null
    $url = "https://files.pythonhosted.org/packages/py3/$($pkg.Substring(0, 1))/$pkg/$leaf"
    try {
        Invoke-WebRequest -Uri $url -OutFile $file -TimeoutSec 60
    } catch {
        Remove-Item $file -ErrorAction SilentlyContinue
        Write-Warning "Could not download $leaf ($($_.Exception.Message)). The core test tries PyPI instead; offline, copy the wheel into vendor/test-wheels."
        continue
    }
    if ((Get-FileHash -Algorithm SHA256 $file).Hash -ne $sha) {
        Remove-Item $file
        Write-Warning "$leaf did not match its SHA256 in tekton/requirements-test.txt and was deleted."
    } else {
        Write-Host "Saved test wheel vendor/test-wheels/$leaf"
    }
}

# --- Namespace, repository volume, tasks and pipeline -------------------------------------
$nsYaml = (Get-Content -Raw (Join-Path $here 'namespace.yaml')) -replace 'name: vco-ci', "name: $Namespace"
Invoke-Kube @('apply', '-f', '-') -InputText $nsYaml | Out-Host; Assert-Kube 'apply namespace'

$oldPath = Invoke-Kube @('get', 'pv', $pvName, '-o', 'jsonpath={.spec.hostPath.path}') -Quiet
$oldNs = Invoke-Kube @('get', 'pv', $pvName, '-o', 'jsonpath={.spec.claimRef.namespace}') -Quiet
if ($oldPath -and ($oldPath -ne $NodeRepoPath -or $oldNs -ne $Namespace)) {
    Write-Host "Repository volume points at $oldPath ($oldNs); recreating it for $NodeRepoPath ($Namespace). Files are not touched (reclaim policy Retain)."
    if ($oldNs) { Invoke-Kube @('delete', 'pvc', $pvName, '-n', $oldNs, '--ignore-not-found', '--wait=true') | Out-Host }
    Invoke-Kube @('delete', 'pv', $pvName, '--ignore-not-found', '--wait=true') | Out-Host
}
$pvYaml = @"
apiVersion: v1
kind: PersistentVolume
metadata:
  name: $pvName
  labels:
    app.kubernetes.io/part-of: vcommunity-observability
spec:
  capacity:
    storage: 1Gi
  accessModes: [ReadWriteOnce]
  persistentVolumeReclaimPolicy: Retain
  storageClassName: ""
  claimRef:
    namespace: $Namespace
    name: $pvName
  hostPath:
    path: $(Q $NodeRepoPath)
    type: Directory
---
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: $pvName
  namespace: $Namespace
  labels:
    app.kubernetes.io/part-of: vcommunity-observability
spec:
  accessModes: [ReadWriteOnce]
  storageClassName: ""
  volumeName: $pvName
  resources:
    requests:
      storage: 1Gi
"@
Invoke-Kube @('apply', '-f', '-') -InputText $pvYaml | Out-Host; Assert-Kube 'apply repository volume'
Invoke-Kube @('apply', '-n', $Namespace, '-f', (Join-Path $here 'tasks'), '-f', (Join-Path $here 'pipeline.yaml')) | Out-Host
Assert-Kube 'apply tasks and pipeline'
Write-Host "Repository volume: $NodeRepoPath (read-only in the pipeline)"

if ($SetupOnly) {
    Write-Host "Setup done. Start a run with: ./tekton/Start-VcoPipeline.ps1"
    return
}

# --- Start a run ---------------------------------------------------------------------------
$envVars = Read-DotEnv (Join-Path $RepoPath '.env')
$pwshVersion = if ($envVars['PWSH_VERSION']) { $envVars['PWSH_VERSION'] } else { '7.6.9' }
$hwIntrinsic = if ($envVars['DOTNET_HWINTRINSIC']) { $envVars['DOTNET_HWINTRINSIC'] } else { '1' }
$coreImage = "vcommunity-observability:$Target-$Version"
$askImage = "vcommunity-ask:$Version"
$tf = { param($b) if ($b) { "'true'" } else { "'false'" } }

# Keep the newest -Keep runs (their pods and logs) and delete older ones.
$runs = @(Invoke-Kube @('get', 'pipelineruns', '-n', $Namespace, '-l', 'tekton.dev/pipeline=vco-images',
        '--sort-by=.metadata.creationTimestamp', '-o', 'jsonpath={range .items[*]}{.metadata.name}{"\n"}{end}') -Quiet |
    Where-Object { $_ })
if ($runs.Count -ge $Keep) {
    $old = $runs[0..($runs.Count - $Keep)]
    Invoke-Kube (@('delete', 'pipelinerun', '-n', $Namespace) + $old) -Quiet | Out-Null
}

$runYaml = @"
apiVersion: tekton.dev/v1
kind: PipelineRun
metadata:
  generateName: vco-images-
  namespace: $Namespace
  labels:
    app.kubernetes.io/part-of: vcommunity-observability
spec:
  pipelineRef:
    name: vco-images
  timeouts:
    pipeline: $(Q $Timeout)
  params:
    - { name: coreImage, value: $(Q $coreImage) }
    - { name: coreTarget, value: $(Q $Target) }
    - { name: askImage, value: $(Q $askImage) }
    - { name: pythonImage, value: $(Q $PythonImage) }
    - { name: pwshVersion, value: $(Q $pwshVersion) }
    - { name: dotnetHwIntrinsic, value: $(Q $hwIntrinsic) }
    - { name: ocrLangs, value: $(Q $OcrLangs) }
    - { name: buildCore, value: $(& $tf (-not $SkipCore)) }
    - { name: buildAsk, value: $(& $tf (-not $SkipAsk)) }
    - { name: runTests, value: $(& $tf (-not $SkipTests)) }
    - { name: noCache, value: $(& $tf $NoCache) }
    - { name: pull, value: $(& $tf $Pull) }
    - { name: dockerCliImage, value: $(Q $DockerCliImage) }
  workspaces:
    - name: source
      persistentVolumeClaim:
        claimName: $pvName
        readOnly: true
"@
$created = Invoke-Kube @('create', '-f', '-', '-o', 'name') -InputText $runYaml
Assert-Kube 'create PipelineRun'
$run = ($created | Select-Object -Last 1) -replace '^.*/', ''
Write-Host ""
Write-Host "Started $run in namespace $Namespace"
Write-Host "  core: $(if ($SkipCore) { 'skipped' } else { $coreImage })   ask: $(if ($SkipAsk) { 'skipped' } else { $askImage })   tests: $(if ($SkipTests) { 'off' } else { 'on' })   PWSH_VERSION=$pwshVersion DOTNET_HWINTRINSIC=$hwIntrinsic"

if ($NoWait) {
    Write-Host "Follow it with: tkn pipelinerun logs $run -n $Namespace -f    (or kubectl get taskruns -n $Namespace -w)"
    return
}

# --- Follow the run ------------------------------------------------------------------------
function Get-Cond($obj) { $obj.status.conditions | Where-Object { $_.type -eq 'Succeeded' } | Select-Object -First 1 }

if (Get-Command tkn -ErrorAction SilentlyContinue) {
    & tkn pipelinerun logs $run -n $Namespace -f --context $Context
} else {
    Write-Host "(tkn not found: printing each task's log when it ends; install the Tekton CLI for live logs)"
    $printed = @{}; $lastState = @{}
    while ($true) {
        $trs = (Invoke-Kube @('get', 'taskruns', '-n', $Namespace, '-l', "tekton.dev/pipelineRun=$run", '-o', 'json') | ConvertFrom-Json).items
        foreach ($tr in $trs) {
            $task = $tr.metadata.labels.'tekton.dev/pipelineTask'
            $c = Get-Cond $tr
            $state = if ($c) { "$($c.reason): $($c.message)" } else { 'Pending' }
            if ($lastState[$task] -ne $state -and -not $printed[$task]) {
                Write-Host ("[{0:HH:mm:ss}] {1,-13} {2}" -f (Get-Date), $task, $(if ($c) { $c.reason } else { 'Pending' }))
                if ($c -and $c.status -eq 'Unknown' -and $c.message -match 'ErrImageNeverPull|ImagePull') { Write-Host "    $($c.message)" }
                $lastState[$task] = $state
            }
            if ($c -and $c.status -ne 'Unknown' -and -not $printed[$task]) {
                Write-Host "----- $task ($($c.reason)) -----"
                if ($tr.status.podName) {
                    foreach ($s in $tr.status.steps) {
                        Invoke-Kube @('logs', '-n', $Namespace, $tr.status.podName, '-c', $s.container) -Quiet | Out-Host
                    }
                }
                if ($c.status -eq 'False') { Write-Host "    $($c.message)" }
                $printed[$task] = $true
            }
        }
        $pr = Invoke-Kube @('get', 'pipelinerun', $run, '-n', $Namespace, '-o', 'json') | ConvertFrom-Json
        $pc = Get-Cond $pr
        if ($pc -and $pc.status -ne 'Unknown') { break }
        Start-Sleep -Seconds 10
    }
}

$pr = Invoke-Kube @('get', 'pipelinerun', $run, '-n', $Namespace, '-o', 'json') | ConvertFrom-Json
$pc = Get-Cond $pr
$mins = if ($pr.status.completionTime) { [math]::Round(([datetime]$pr.status.completionTime - [datetime]$pr.status.startTime).TotalMinutes, 1) } else { '?' }
Write-Host ""
if ($pc.status -eq 'True') {
    Write-Host "$run succeeded in $mins min. Start the new images with: docker compose up -d --no-build" -ForegroundColor Green
} else {
    Write-Host "$run ended: $($pc.reason) after $mins min. $($pc.message)" -ForegroundColor Red
    Write-Host "Details: kubectl describe pipelinerun $run -n $Namespace"
    exit 1
}
