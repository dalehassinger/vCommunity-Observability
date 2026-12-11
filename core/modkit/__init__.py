"""modkit: the module format shared by vCommunity Observability and vCommunity Ask.

A module is a folder with module.yaml or module.json at its root. This package reads and
checks manifests (manifest.py), compares versions (versions.py), checks the hash list and
the offline signature (trust.py), installs, updates and rolls back module zips (install.py)
and reads the community catalog (catalog.py). It needs only PyYAML and the standard
library, and ssh-keygen for signatures, so both images can use it.

    python -m core.modkit --help      (Observability image / repo root)
    python -m modkit --help           (Ask image)
"""

# The platform API every module is written against (see docs/modules/README.md).
# Minor versions only add things; a major version may remove or change them.
PLATFORM_API = "2.0"
MANIFEST_NAMES = ("module.yaml", "module.yml", "module.json")
