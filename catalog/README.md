# vCommunity module catalog (template)

This folder is a template for the community module catalog repository (planned under
Dale Hassinger's GitHub account). Copy it to the root of a new repository, put the
maintainer's public signing key in `trusted-keys/`, and push. The included GitHub Actions
workflow checks every pull request.

```
catalog.json            the index both apps read (catalog: 1)
zips/<id>-<version>.zip one zip per module version (made by modkit pack)
trusted-keys/*.pub      public keys whose signatures the workflow accepts
.github/workflows/validate.yml
```

## Add a module version

From a checkout of vCommunity-Observability (needs Python 3 with PyYAML and `ssh-keygen`):

```bash
python -m core.modkit validate path/to/my-module                 # manifest checks
python -m core.modkit pack path/to/my-module -o ../catalog/zips --key ~/.ssh/vcommunity_modules
python -m core.modkit catalog-add ../catalog/catalog.json ../catalog/zips/my-module-1.0.0.zip
python -m core.modkit catalog-check ../catalog/catalog.json --keys ../catalog/trusted-keys --require-signed
```

Contributors without the signing key open a pull request with the module folder; the
maintainer reviews it, then packs, signs and adds it.

## Use the catalog

* Internet: set `VCO_MODULE_CATALOG` and `ASK_MODULE_CATALOG` in `.env` to the raw URL of
  `catalog.json`, for example
  `https://raw.githubusercontent.com/<owner>/<catalog-repo>/main/catalog.json`.
* Dark site: copy this folder with the offline bundle and point the same settings at the
  copied `catalog.json` (inside the containers, for example `/app/modules-installed/catalog/catalog.json`).

Each app's Modules page lists the newest version of every module for that app, with an
Install button. The zip's sha256 is checked against catalog.json, and the module's own hash
list and signature are checked before it is installed. See `docs/modules/README.md`.
