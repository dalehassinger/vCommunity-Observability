# vendor/test-wheels

Local copies of the test-only Python wheels in `tekton/requirements-test.txt` (httpx and
httpcore), used by the Tekton `vco-test-core` task to run `scripts/smoke_test.py` inside the
dashboards image without internet. `tekton/Start-VcoPipeline.ps1` downloads them here once and
checks their SHA256 against `tekton/requirements-test.txt`. For a dark site, copy this folder
along with the repository.

Git ignores everything here except this README.
