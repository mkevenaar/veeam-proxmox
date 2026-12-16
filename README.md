# Veeam appliances on Proxmox

A minimal Ansible project that creates Veeam 13.1 and 13.2 appliances on an
existing Proxmox VE installation. It downloads stock ISOs, builds private
unattended installation media per VM, creates the VM, waits for its services,
and removes the installation media after readiness checks pass.

The example inventory includes one of each appliance:

| Appliance | Host | vCPU | RAM | Disks |
| --- | --- | --- | --- | --- |
| Backup & Replication (VSA) | vbr01.example.com | 8 | 24 GiB | 2 x 256 GiB |
| Enterprise Manager (VEM) | vem01.example.com | 4 | 16 GiB | 2 x 256 GiB |
| Linux Hardened Repository (VIA) | lhr01.example.com | 4 | 8 GiB | 1 x 128 GiB |

The addresses in `192.0.2.0/24` and names under `example.com` are documentation
placeholders. Replace them before deployment. This project provisions and
initializes appliances; licensing, repository storage, connecting components,
backup jobs, and HA configuration remain manual. The single-disk LHR example
expects backup storage to be attached and configured after installation.

## Requirements

- A Linux controller with Python 3.13 or later, `venv`, and `xorriso`.
- Existing Proxmox nodes with VM disk storage and ISO-capable directory storage.
- Proxmox API access on TCP `8006`, plus SSH access to nodes as `root` using your
  own SSH key. Trust the node SSH host keys before running the playbook.
- Controller access to the appliance IPs on TCP `10443` and `443`.
- DNS, a gateway, and reachable NTP servers for appliance initialization and MFA.
- Controller space for the stock ISOs used by your inventory, plus one
  temporary custom ISO if you deploy 13.1.
- ISO storage space on Proxmox for the installer and, for 13.2, a small
  per-VM answer ISO. Failed deployments retain their installation media.

Install the controller dependencies on Debian or Ubuntu:

```sh
sudo apt-get install python3-venv xorriso
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
ansible-galaxy collection install -r requirements.yml
```

The playbook verifies stock ISOs against the SHA256 sums in the inventory.
It checks the 13.1 kickstart and boot menu before customizing that installer.
For 13.2, it attaches the stock installer and a `cidata` answer ISO with the
VM's network and initialization settings.
[Veeam ISO release history](https://www.veeam.com/kb4738)

## Configure

1. Edit `inventory/hosts.yml` to name your Proxmox node and selected appliances.
2. Edit `inventory/group_vars/all.yml` for the API endpoint, node DNS suffix,
   disk storage, VM bridge, gateway, and DNS servers.
3. Edit `inventory/group_vars/veeam_appliances.yml` for ISO storage, release
   selection, and optional NTP servers. The storage ID and filesystem directory
   must match on every target node. An empty NTP list keeps the appliance's
   default time servers.
4. Edit `inventory/host_vars/*.yml` for unused VM IDs, Proxmox node names,
   addresses, resource pools, and VM resources. Rename these files to match
   any hostnames changed in the inventory.
5. Create your own encrypted secrets file as described below. Its appliance
   keys must also match the inventory hostnames.

The default release is `13.1` (build `13.1.2.57`). Set
`veeam_appliance_version: "13.2"` in the group variables to use build
`13.2.0.193` for new appliances. Set the same variable in an individual
`inventory/host_vars/*.yml` file to select a release for that host in a mixed
deployment. Both releases use the same inventory and secrets fields.

`virtual.proxmox.host` is the Proxmox node name, for example `pve01`.
SSH delegation appends `ansible_pri_domain` to short node names, so the resulting
FQDN must be present in `proxmox_nodes`. The example uses `pve01.example.com`.
Set `virtual.proxmox.api_host` per VM if the cluster API endpoint needs an
override. Additional interfaces and disks are optional role inputs documented
in [the role README](roles/veeam_appliance/README.md).

Proxmox API TLS certificates are verified by default. To allow self-signed or
otherwise untrusted certificates, set `veeam_appliance_proxmox_validate_certs: false`
in `inventory/group_vars/veeam_appliances.yml`, or pass the flag when deploying:

```sh
ansible-playbook veeam.yml --extra-vars @secrets.yml --ask-vault-pass \
  --extra-vars veeam_appliance_proxmox_validate_certs=false
```

## Supply your own secrets

All credential fields in `secrets.example.yml` are empty. The project includes
no passwords, MFA seeds, recovery tokens, private keys, encrypted vault, or
vault password helper. Ansible prompts for your vault password when you run it.

Create your local file with restricted permissions:

```sh
install -m 600 secrets.example.yml secrets.yml
```

Edit `secrets.yml` locally before encrypting it:

- Set `proxmox_api_user` to your full Proxmox API username, including its
  authentication realm: for example, `root@pam` for the host's Linux root
  account, or `automation@pve` for a Proxmox VE realm account. The realm suffix
  is required; using just `root` causes authentication to fail. Set
  `proxmox_api_password` to that account's password. The account needs access
  to inspect VMs, manage pools, and create, start, and configure VMs and disks
  on the selected nodes and storage.
- Set different `veeamadmin_password` and `veeamso_password` values per host.
  Each must have at least 15 characters, uppercase, lowercase, a number, and a
  special character. No character class may appear five times consecutively.
- Supply separate `veeamadmin_mfa_secret_key` and `veeamso_mfa_secret_key` values:
  16 uppercase Base32 characters using `A-Z` and `2-7`. Enroll them in your
  authenticator before deployment.
- Set `veeamso_recovery_token` to your own UUID in `8-4-4-4-12` hexadecimal format.

Encrypt the completed file:

```sh
ansible-vault encrypt secrets.yml
```

Use `ansible-vault edit secrets.yml` for later edits. Keep this private file
outside anything you share publicly; `.gitignore` excludes it as a precaution.

## Deploy

Run these commands from the project directory:

```sh
ansible-playbook veeam.yml --syntax-check
ansible-playbook veeam.yml --list-hosts
ansible-playbook veeam.yml --extra-vars @secrets.yml --ask-vault-pass
```

To deploy just one appliance, add `--limit vbr01.example.com`. Remove unused
hosts or use a limit if you only need a subset. Deployments run one at a time.
Pass `--extra-vars veeam_appliance_version=13.2` to select 13.2 for all hosts
in a particular run.
The full playbook creates VMs and starts unattended installation; check mode
is not a deployment simulation.

## Completion and reruns

The role uses UEFI, Q35, TPM 2.0, VirtIO SCSI, and deterministic MAC addresses.
Each new VM's TPM state is stored on its configured disk storage. VSA and VEM
use their stock multi-disk installers. The LHR example selects VIA's single-disk
installer. Fresh installation formats its visible installation disks; attach
external backup storage after installation.

Existing VMs with the expected ID, name, and node keep their disks and
configuration. A conflicting VM ID fails. Reruns start the existing VM and
retry readiness checks and media cleanup. They do not reinstall the appliance,
rotate credentials, or apply new inventory settings to it.

If a fresh 13.2 deployment is waiting at the installer menu, stop its VM and check
that `ide3` has the stock installer ISO and `ide2` has the CIDATA bootstrap ISO.
In Proxmox **Options → Boot Order**, enable `scsi0`, `ide3`, and `ide2` in that
order, then start the VM. UEFI needs both CD-ROMs in the boot order so GRUB can
find the autoinstall file.

Readiness requires the guest agent to report the configured IPv4 address,
the Host Management page on HTTPS `10443`, and a listener on TCP `443`.
These checks establish network and service availability. They do not verify
successful authentication or the initialization script's exit status.
Follow the VM console for initialization results. The 13.1 bootstrap script
also writes `/var/log/veeam_init.log`.
NTP must work for the initial configuration to complete.

After readiness checks pass, the role ejects its installation ISOs, confirms
ejection, and deletes them from Proxmox storage. It uses `<host>-bootstrap.iso`
for both releases and `<host>-veeam-stock.iso` for the 13.2 installer. A failed
readiness check retains these files for troubleshooting. Rerun the playbook to
retry cleanup. Unexpected media in the bootstrap drive causes a failure.
Temporary files on the controller are removed even after a failed build. Stock
ISOs stay cached under `.cache/veeam_appliance/`.

The bootstrap ISO contains plaintext secrets. With 13.1, the installed
`/etc/veeam/vbr_init.cfg` also contains those secrets. ISO files use mode `0600`
and temporary build directories use mode `0700`. Treat retained bootstrap
media as private material.

## Validation

The `Tests` GitHub Actions workflow runs on every pull request (including
Renovate updates), push, and manual dispatch. It installs Python dependencies
from `requirements.txt` and collections from `requirements.yml` in that revision
using Python 3.14. No GitHub secrets or Proxmox access are required.

The offline suite checks all role task files and exercises input validation.
It renders the network and bootstrap configuration for VSA, VEM, and LHR on
both releases, including 13.2's autoinstall JSON and cloud-init data. It checks
Proxmox module arguments against the installed collection and covers optional
disks and interfaces. The 13.1 bootstrap scripts receive a shell syntax check.

Run the same checks on a Linux controller after installing both requirements
files as described above:

```sh
ansible-playbook veeam.yml --syntax-check
python -m unittest discover -s tests -v
```

These checks catch dependency and template incompatibilities without downloading
Veeam ISOs or creating VMs. Actual Proxmox API behavior, ISO booting, and Veeam
installation still require a deployment test against a disposable VM. Review
major dependency upgrades with those limitations in mind. To require CI before
merging, add `Ansible compatibility` as a required status check in the branch
ruleset.

Run the static checks from this directory after installing the development
tools into your environment:

```sh
python -m pip install ansible-lint==26.1.1
ansible-lint --offline
npx --yes markdownlint-cli2 '**/*.md'
```

Syntax, inventory, and lint checks do not deploy appliances or contact Proxmox.

## License and attribution

This extraction retains the source project's [MIT license](LICENSE).
The appliance bootstrap template's upstream attribution is documented in
[the role README](roles/veeam_appliance/README.md).
Veeam installation media remains subject to Veeam's own license terms.
