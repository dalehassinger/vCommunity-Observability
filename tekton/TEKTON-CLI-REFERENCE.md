# Tekton CLI Reference (Mac, Rancher Desktop)

Quick reference for running Tekton pipelines locally on an Apple Silicon Mac
with Rancher Desktop (k3s, dockerd engine). Covers install, the two PowerCLI
pipelines (`vcenter-vm-names`, `vcenter-vm-inventory`), day-to-day commands,
and troubleshooting.

Versions in use when this was written:

| Component | Version |
|---|---|
| Rancher Desktop (`rdctl`) | 1.25.0 |
| Kubernetes (k3s) | v1.37.2+k3s1 |
| Tekton Pipelines | v1.6.0 |
| Tekton Dashboard | v0.63.1 (read-write) |
| `tkn` CLI | 0.47.0 |
| PowerShell image | `vcommunity-observability:core-pwsh-0.1.0` (arm64, PowerCLI 13.3) |

---

## 1. Install and set up

### 1.1 Rancher Desktop

1. Install Rancher Desktop: `brew install --cask rancher` (or download from rancherdesktop.io).
2. Preferences:
   - **Kubernetes:** enabled.
   - **Container Engine:** `dockerd (moby)`. This matters: with dockerd, images you
     build locally with `docker build` are visible to k3s pods, so tasks can use
     `imagePullPolicy: Never`.
3. Check the cluster:

```bash
kubectl config use-context rancher-desktop
kubectl get nodes
```

### 1.2 Tekton Pipelines

```bash
kubectl apply -f https://storage.googleapis.com/tekton-releases/pipeline/latest/release.yaml
kubectl get pods -n tekton-pipelines --watch     # wait until all are Running, then Ctrl+C
```

### 1.3 Tekton Dashboard (read-write)

`release-full.yaml` is the read-write build, so you can start, rerun and delete
runs from the UI. (`release.yaml` is read-only.)

```bash
kubectl apply -f https://storage.googleapis.com/tekton-releases/dashboard/latest/release-full.yaml
kubectl get pods -n tekton-pipelines -l app.kubernetes.io/part-of=tekton-dashboard
```

### 1.4 Always-on dashboard access

Two options, both set up on this Mac. Either one survives a reboot, unlike
`kubectl port-forward`.

**Option A: NodePort 30097**

```bash
kubectl patch svc tekton-dashboard -n tekton-pipelines \
  -p '{"spec":{"type":"NodePort","ports":[{"port":9097,"targetPort":9097,"nodePort":30097}]}}'
```

Open http://localhost:30097

**Option B: Rancher Desktop Port Forwarding**

Rancher Desktop > **Port Forwarding** > find `tekton-pipelines / tekton-dashboard`
> set the local port to `9097`.

Open http://localhost:9097

Temporary alternative (only while the terminal is open):

```bash
kubectl port-forward -n tekton-pipelines svc/tekton-dashboard 9097:9097
```

### 1.5 tkn CLI

```bash
brew install tektoncd-cli
tkn version
```

### 1.6 vCenter credentials secret

The tasks read `server`, `username` and `password` from the secret `vcenter-creds`
in the `default` namespace.

```bash
kubectl create secret generic vcenter-creds -n default \
  --from-literal=server=192.168.101.10 \
  --from-literal=username='administrator@vsphere.local' \
  --from-literal=password='YOUR-PASSWORD'

kubectl get secret vcenter-creds -n default          # confirm it exists (values stay hidden)
```

To change it later, delete and recreate it:

```bash
kubectl delete secret vcenter-creds -n default
```

### 1.7 PowerShell image (arm64)

Use the local core-pwsh image, which is arm64 and already has PowerCLI:

```bash
docker images | grep -i pwsh
docker image inspect vcommunity-observability:core-pwsh-0.1.0 --format '{{.Architecture}}'   # arm64
```

---

## 2. The pipelines

Both use the same pattern:

- `image: vcommunity-observability:core-pwsh-0.1.0` with `imagePullPolicy: Never`
- `command: [pwsh, -NoProfile, -Command]` with the script in `args`
  (a Tekton `script:` file has no `.ps1` extension, so pwsh won't run it as a script)
- `HOME=/tekton/home`, because the image runs as user `vco`, which can't write to `/home/vco`
- `Set-PowerCLIConfiguration ... -Scope Session` (not `-Scope User`, for the same reason)

### 2.1 vcenter-vm-names

Save as `vcenter-vm-names.yaml`:

```yaml
apiVersion: tekton.dev/v1
kind: Task
metadata:
  name: get-vm-names
  namespace: default
spec:
  steps:
  - name: powercli
    image: vcommunity-observability:core-pwsh-0.1.0
    imagePullPolicy: Never
    command: ["pwsh", "-NoProfile", "-Command"]
    args:
    - |
      $ErrorActionPreference = 'Stop'
      Set-PowerCLIConfiguration -InvalidCertificateAction Ignore -Confirm:$false -Scope Session | Out-Null
      Connect-VIServer -Server $env:VC_SERVER -User $env:VC_USER -Password $env:VC_PASS | Out-Null
      Get-VM | Sort-Object Name | Select-Object -ExpandProperty Name
      Disconnect-VIServer -Confirm:$false
    env:
    - name: HOME
      value: /tekton/home
    - name: VC_SERVER
      valueFrom: {secretKeyRef: {name: vcenter-creds, key: server}}
    - name: VC_USER
      valueFrom: {secretKeyRef: {name: vcenter-creds, key: username}}
    - name: VC_PASS
      valueFrom: {secretKeyRef: {name: vcenter-creds, key: password}}
---
apiVersion: tekton.dev/v1
kind: Pipeline
metadata:
  name: vcenter-vm-names
  namespace: default
spec:
  tasks:
  - name: get-vm-names
    taskRef:
      name: get-vm-names
```

### 2.2 vcenter-vm-inventory (Name, CPUs, Memory GB)

Save as `vcenter-vm-inventory.yaml`:

```yaml
apiVersion: tekton.dev/v1
kind: Task
metadata:
  name: get-vm-inventory
  namespace: default
spec:
  steps:
  - name: powercli
    image: vcommunity-observability:core-pwsh-0.1.0
    imagePullPolicy: Never
    command: ["pwsh", "-NoProfile", "-Command"]
    args:
    - |
      $ErrorActionPreference = 'Stop'
      Set-PowerCLIConfiguration -InvalidCertificateAction Ignore -Confirm:$false -Scope Session | Out-Null
      Connect-VIServer -Server $env:VC_SERVER -User $env:VC_USER -Password $env:VC_PASS | Out-Null
      $vms = Get-VM | Sort-Object Name
      $vms | Select-Object Name, @{N='CPUs';E={$_.NumCpu}}, @{N='MemoryGB';E={[math]::Round($_.MemoryGB,2)}} |
        Format-Table -AutoSize | Out-String -Width 200
      "Total VMs: {0}  Total vCPUs: {1}  Total Memory GB: {2}" -f $vms.Count, ($vms | Measure-Object NumCpu -Sum).Sum, [math]::Round(($vms | Measure-Object MemoryGB -Sum).Sum,2)
      Disconnect-VIServer -Confirm:$false
    env:
    - name: HOME
      value: /tekton/home
    - name: VC_SERVER
      valueFrom: {secretKeyRef: {name: vcenter-creds, key: server}}
    - name: VC_USER
      valueFrom: {secretKeyRef: {name: vcenter-creds, key: username}}
    - name: VC_PASS
      valueFrom: {secretKeyRef: {name: vcenter-creds, key: password}}
---
apiVersion: tekton.dev/v1
kind: Pipeline
metadata:
  name: vcenter-vm-inventory
  namespace: default
spec:
  tasks:
  - name: get-vm-inventory
    taskRef:
      name: get-vm-inventory
```

### 2.3 Apply them

```bash
kubectl apply -f vcenter-vm-names.yaml
kubectl apply -f vcenter-vm-inventory.yaml
tkn pipeline list
tkn task list
```

---

## 3. Running pipelines

### Start a run and follow the logs

```bash
tkn pipeline start vcenter-vm-inventory -n default --showlog
tkn pipeline start vcenter-vm-names -n default --showlog
```

### Sample output (real run, 2026-12-02)

```text
$ tkn pipeline start vcenter-vm-inventory -n default --showlog
PipelineRun started: vcenter-vm-inventory-run-l6w6g
Waiting for logs to be available...
[get-vm-inventory : powercli] Name              CPUs MemoryGB
[get-vm-inventory : powercli] ----              ---- --------
[get-vm-inventory : powercli] collector            4    16.00
[get-vm-inventory : powercli] DC-02                4     4.00
[get-vm-inventory : powercli] DC-03                2     4.00
[get-vm-inventory : powercli] lic91                2     4.00
[get-vm-inventory : powercli] minion01             1     2.00
[get-vm-inventory : powercli] minion02             1     2.00
[get-vm-inventory : powercli] MPB2                 2     8.00
[get-vm-inventory : powercli] nsx02                6    24.00
[get-vm-inventory : powercli] offDepot             2     4.00
[get-vm-inventory : powercli] OPS91                4    16.00
[get-vm-inventory : powercli] POWERSHELL-HOST      1     2.00
[get-vm-inventory : powercli] ROCKY-Postgres       2     2.00
[get-vm-inventory : powercli] SaltMaster           2     8.00
[get-vm-inventory : powercli] TWINGATE             2     4.00
[get-vm-inventory : powercli] TWINGATE-02          2     4.00
[get-vm-inventory : powercli] UniFi                4     8.00
[get-vm-inventory : powercli] vcf-esx-01          12    64.00
[get-vm-inventory : powercli] vcf-esx-02          12    64.00
[get-vm-inventory : powercli] vcf-esx-03          12    64.00
[get-vm-inventory : powercli] VCF-Installer-911    4    16.00
[get-vm-inventory : powercli] vcf91installer       4    16.00
[get-vm-inventory : powercli] vcf91sddc            4    16.00
[get-vm-inventory : powercli] vcsa91               4    21.00
[get-vm-inventory : powercli] veeam-01             2     8.00
[get-vm-inventory : powercli] vsp01-b2hr2         12    24.00
[get-vm-inventory : powercli] vsp01-c2td7          4    10.00
[get-vm-inventory : powercli] vsp01-lhkgg         12    24.00
[get-vm-inventory : powercli] vsp01-lzfms         12    24.00

[get-vm-inventory : powercli] Total VMs: 28  Total vCPUs: 135  Total Memory GB: 463
```

### Start a run with kubectl instead of tkn

```bash
cat <<'EOF' | kubectl create -f -
apiVersion: tekton.dev/v1
kind: PipelineRun
metadata:
  generateName: vcenter-vm-inventory-run-
  namespace: default
spec:
  pipelineRef:
    name: vcenter-vm-inventory
EOF
```

### Rerun the last run

```bash
tkn pipeline start vcenter-vm-inventory --last --showlog
```

---

## 4. Viewing runs and logs

```bash
# Pipelines and runs
tkn pipeline list
tkn pipelinerun list                              # all runs, newest first
tkn pipelinerun list --label tekton.dev/pipeline=vcenter-vm-inventory
tkn pipelinerun describe --last                   # status, timing, task results
tkn pipelinerun describe vcenter-vm-inventory-run-l6w6g

# Logs
tkn pipelinerun logs --last                       # last run, any pipeline
tkn pipelinerun logs --last -f                    # follow a running one
tkn pipeline logs vcenter-vm-inventory --last     # last run of one pipeline
tkn taskrun list
tkn taskrun logs --last

# Same with kubectl
kubectl get pipelineruns
kubectl get taskruns
kubectl get pods -l tekton.dev/pipelineRun=vcenter-vm-inventory-run-l6w6g
kubectl logs -l tekton.dev/pipelineRun=vcenter-vm-inventory-run-l6w6g -c step-powercli
```

Step containers are named `step-<step name>`, so the `powercli` step is `step-powercli`.

---

## 5. Cleaning up

```bash
tkn pipelinerun delete vcenter-vm-inventory-run-l6w6g      # one run
tkn pipelinerun delete --pipeline vcenter-vm-inventory -f  # all runs of a pipeline
tkn pipelinerun delete --keep 5 -f                          # keep the newest 5, delete the rest
tkn pipelinerun delete --all -f                             # every run in the namespace

# Remove a pipeline and its task
tkn pipeline delete vcenter-vm-inventory -f
tkn task delete get-vm-inventory -f
```

---

## 6. Editing a task

```bash
kubectl edit task get-vm-inventory                 # edit live in $EDITOR
kubectl get task get-vm-inventory -o yaml > get-vm-inventory.yaml   # export, edit, re-apply
kubectl apply -f get-vm-inventory.yaml
tkn task describe get-vm-inventory
```

---

## 7. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `exec format error` | Image is amd64 (e.g. `mcr.microsoft.com/powershell:latest`) on an arm64 Mac | Use the arm64 `vcommunity-observability:core-pwsh-0.1.0` image. Check with `docker image inspect <image> --format '{{.Architecture}}'` |
| `ErrImageNeverPull` | `imagePullPolicy: Never` but the image isn't in the local Docker engine | `docker images \| grep pwsh`. Make sure Rancher Desktop uses the dockerd engine, then build or load the image |
| `Settings are not persisted for scope User. Permission to /home/vco/... denied` | Image runs as user `vco` with no writable home | Use `-Scope Session` and set `HOME=/tekton/home` |
| `WARNING: Access to the path '/home/vco' is denied.` | Same as above, harmless | Set env `HOME=/tekton/home` on the step |
| pwsh ignores the script / "not recognized as a cmdlet" | Used Tekton `script:`; the file has no `.ps1` extension | Use `command: [pwsh, -NoProfile, -Command]` and put the script in `args` |
| `CreateContainerConfigError` / secret not found | `vcenter-creds` missing or wrong key names | `kubectl get secret vcenter-creds -o jsonpath='{.data}'` should list `server`, `username`, `password` |
| Run stuck in `Pending` | Pod can't schedule or pull | `kubectl describe pod -l tekton.dev/pipelineRun=<run>` and read Events |
| Dashboard not loading | Port forward or NodePort missing | `kubectl get svc -n tekton-pipelines tekton-dashboard`; try http://localhost:30097 |
| Can't start runs from the dashboard | Read-only dashboard installed | Re-apply `release-full.yaml` |

Useful health checks:

```bash
kubectl get pods -n tekton-pipelines
tkn version
kubectl get events --sort-by=.lastTimestamp | tail -20
```
