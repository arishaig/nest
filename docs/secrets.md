# Secrets

Moving from ansible-vault to **SOPS + age**, in phases. This page is the
reference for the key and the rules. It's updated as each phase lands.

| Phase | What | Status |
|---|---|---|
| 0 | sops/age on both CI runners (#696), age + SSH recovery keys, `.sops.yaml`, this doc | done |
| 1 | `vault.yml` → `inventory/group_vars/all.sops.yaml` (`community.sops` vars plugin); scripts and CI move to sops | done |
| 2 | k8s Secrets generated into `k8s/**/*.sops.yaml`, decrypted by Flux (closes architecture-review C2) | done |
| 3 | `terraform/secrets.tfvars` → generated from `all.sops.yaml` by `scripts/tofu-secrets.sh` | done |
| 4 | Post-quantum recipients: classical X25519 + ed25519 replaced by hybrid ML-KEM-768+X25519 age keys (2026-12-03) | done |

The source of truth is `inventory/group_vars/all.sops.yaml`.

**Why `group_vars/all.sops.yaml` and not `group_vars/all/…`:** Ansible's
default vars loader reads every YAML file *inside* `group_vars/all/`, so an
encrypted file there would also be loaded raw. Without the SOPS plugin that
silently yields ciphertext as the value (tested: a 151-char `ENC[…]` string
instead of a 32-char API key). As a sibling file, only the
`community.sops.sops` vars plugin loads it, and a run without the plugin fails
loudly on an undefined variable instead.

**Enabling the plugin:**
- The repo's `ansible.cfg` sets `vars_plugins_enabled = host_group_vars,community.sops.sops`.
- Anything that runs Ansible from another directory (the `terraform/`
  provisioners) sets `ANSIBLE_VARS_ENABLED=host_group_vars,community.sops.sops`.
- CI writes `SOPS_AGE_KEY` to a file and exports `SOPS_AGE_KEY_FILE`.

## Why
- **Reviewable diffs.** SOPS encrypts values, not keys, so a diff shows which
  key changed. ansible-vault re-encrypts the whole file on every change.
- **No more push.** Flux decrypts SOPS natively, so k8s Secrets can live in
  `k8s/` and be reconciled instead of pushed by `playbooks/provision/k8s.yml`.
- **One source.** It replaces the untracked `terraform/secrets.tfvars`.

Rejected: a secrets server (OpenBao or Infisical with External Secrets),
Sealed Secrets (k8s only), and Bitwarden Secrets Manager at runtime (an outside
service in the deploy path). Key names are visible in this public repo by
design; values never are.

## Keys

Every SOPS file is encrypted to **two post-quantum recipients** (age's hybrid
ML-KEM-768 + X25519, `age1pq1...`). Either one alone decrypts it (tested).
The age CLI refuses to mix PQ and classical recipients, so keep them all PQ.

**Working key.** Flux's kustomize-controller parses its key Secret line by
line as native age identities, so this one must be a plain age identity.

| Where | Used by |
|---|---|
| `~/.config/sops/age/keys.txt` (0600) on the workstation | sops, Ansible, scripts |
| GitHub secret `SOPS_AGE_KEY` | CI jobs |
| k8s Secret `flux-system/sops-age`, pushed by `playbooks/provision/k8s.yml` from `sops_age_pq_key` in `all.sops.yaml` | Flux kustomize-controller |

**Recovery key.** A second PQ age identity, held in Bitwarden as a secure
note. Nothing automated uses it. It exists so that losing every copy of the
working key doesn't mean losing the secrets.

To recover, save the identity from Bitwarden to a file, then:

```sh
SOPS_AGE_KEY_FILE=./nest-sops-recovery-pq sops decrypt <file>
# then re-key: generate new keys and follow "Rotating" below
```

**If both keys are lost, every SOPS-encrypted secret is lost.** Values would
have to be re-collected from the live systems (`scripts/pull-secrets.sh` covers
some).

## Encryption rules (`.sops.yaml`)

| Path | Encrypted |
|---|---|
| `k8s/**/*.sops.yaml` | only `data`/`stringData`, so kind and metadata stay readable |
| `inventory/**/*.sops.yaml` | every value |
| `terraform/*.sops.json` | every value (rule kept; phase 3 ended up needing no tofu file) |

`sops` refuses files matching no rule (`no matching creation rules found`).

## Everyday use
```sh
sops edit inventory/group_vars/all.sops.yaml        # edit in $EDITOR
sops set inventory/group_vars/all.sops.yaml '["new_key"]' '"value"'
sops decrypt --extract '["some_key"]' inventory/group_vars/all.sops.yaml
```

## k8s Secrets (phase 2)

Flux reconciles k8s Secrets from SOPS-encrypted files. Nothing pushes them.

- **Spec:** `playbooks/provision/k8s-secrets.yml` lists each Secret (name,
  namespace, data). Values reference the same vars as everything else, so
  `group_vars/all.sops.yaml` stays the single copy.
- **Generated files:** `scripts/render-k8s-secrets.sh` renders the spec through
  Ansible and writes `k8s/<dir>/<name>.sops.yaml`. Only `stringData`/`data` is
  encrypted. It also adds the file to that directory's `kustomization.yaml`.
  It rewrites a file only when the decrypted content would change, so
  re-running it never creates noise diffs.
- **Flux:** the `apps` and `infrastructure` Kustomizations decrypt with
  `flux-system/sops-age`. That's the only Secret `k8s.yml` pushes, because
  Flux can't decrypt the key it needs to decrypt. Namespaces come from git
  too.
- **Covered:** all 22 objects, i.e. the `media` Secrets, `cloudflare-api-token`
  (cert-manager), `authelia-env-secret`, `authelia-config` and the
  `authelia-users` ConfigMap (rendered from templates), plus `nest-mcp-secrets`
  and `nest-mcp-ssh-key`.
- **CI:** `lint.yml` runs `render-k8s-secrets.sh --check`. It fails if a
  generated file is missing, stale, orphaned or not listed. The k8s-validate
  job strips the `sops:` metadata block before strict kubeconform, so the
  Secrets themselves are still schema-checked.

To add or change a k8s Secret:
1. Edit the entry in `k8s-secrets.yml`, and the value in `all.sops.yaml`
   (`sops edit` / `sops set`) if needed.
2. Run `./scripts/render-k8s-secrets.sh`.
3. Commit both. Flux applies it on merge.

## OpenTofu secrets (phase 3)

There's no tofu secrets file. `scripts/tofu-secrets.sh` prints the six secret
variables as tfvars, read from `all.sops.yaml` through a variable → key map in
the script:

| tofu variable | SOPS key |
|---|---|
| `pve_api_token` | `tofu_pve_api_token` (`terraform@pam!terraform`) |
| `adguard_username` / `adguard_password` | `adguard_admin_username` / `adguard_admin_password` |
| `pbs_password` | `pbs_password` |
| `cf_api_token` | `traefik_cf_dns_api_token`. That's the DNS-edit token; the SOPS `cf_api_token` is a different one. |
| `vultr_api_key` | `vultr_api_key` |

Four of these were stored twice before (in the vault and in the untracked
`terraform/secrets.tfvars` / the `TF_SECRETS_TFVARS` GitHub secret). Now each
is stored once.

- **Workstation:** `tofu -chdir=terraform plan -var-file=<(scripts/tofu-secrets.sh)`.
  That's a pipe, so no plaintext file. `scripts/apply-tertiary.sh` and
  `terraform/import.sh` do the same.
- **CI:** `deploy-tofu` and `tofu-plan` write the output to
  `terraform/secrets.tfvars` (0600) for the run. Both also trigger on changes to
  `all.sops.yaml` or the script.

## Rotating the age key
1. `age-keygen -pq -o new.txt`. Add the new `age1pq1...` public key to the
   `recipients` anchor in `.sops.yaml`, alongside the old ones (sops mixes
   them fine; only the age CLI doesn't, and `scripts/backup-state.sh` then
   uses just the `age1pq1` ones).
2. `sops updatekeys -y <file>` for every encrypted file, then remove the old
   key from `.sops.yaml` and run `updatekeys` again.
3. Replace every copy in the tables above. **Order matters:** put the new
   identity in `flux-system/sops-age` (and the GitHub secret) *before* the
   old recipient is dropped, or Flux/CI cannot decrypt. The recovery key
   rotates the same way, then goes into Bitwarden.
4. Old ciphertext in git history stays readable with the old key, so rotate
   any value that the old key exposed.

## Post-quantum
SOPS files used to be encrypted to an X25519 age key and an ed25519 SSH
recovery key. A future quantum computer breaks both, and this repo is public,
so anyone can collect the ciphertext now and decrypt it later. Since
2026-12-03 new ciphertext is PQ-only. Migration was staged: an isolated Flux
canary (own Kustomization and key Secret) proved kustomize-controller reads PQ
identities, then PQ recipients were added alongside the old ones, then the
classical ones were dropped.

**What this does not fix:** git history still holds the old X25519/ed25519
ciphertext. Re-keying protects only future commits. The real protection for
values already committed is rotating the values themselves.

Not covered here: TLS and SSH key exchange are hybrid-PQ already (OpenSSH
mlkem768x25519, Traefik X25519MLKEM768); signatures (certificates, SSH host
and user keys, OIDC RS256) have no PQ option yet.

## History note
Pre-migration `vault.yml` revisions stay in git history, encrypted with the
ansible-vault password, and so do the `terraform.tfstate.*.vault` copies on the
NAS (`scripts/backup-state.sh` writes `*.age` from now on). Keep that password
secured, or rotate the secrets it covered. Nothing current uses it: the
`ANSIBLE_VAULT_PASS` GitHub secret and `~/.config/ansible-on-nest/vault-pass`
can be deleted once phase 1 has had a clean deploy.
