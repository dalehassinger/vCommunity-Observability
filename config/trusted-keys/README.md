# Trusted module keys

Put the **public** keys (`*.pub`, one SSH ed25519 key each) of the module signers this site
trusts in this folder. Both containers read it (docker-compose.yml mounts it read-only at
`/app/config/trusted-keys`). The file name, without `.pub`, is the signer's name shown on the
Modules pages ("Signed by vcommunity").

- `vcommunity.pub`: the vCommunity catalog key (Dale Hassinger). Copy it here from the catalog
  repository to trust catalog modules.
- Add your own key to trust modules you sign in-house:
  `python -m core.modkit keygen ~/.ssh/vcommunity_modules` makes one.

Never put a private key here. See [docs/modules/README.md](../../docs/modules/README.md#signing).
