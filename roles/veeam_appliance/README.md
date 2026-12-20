# Veeam appliance role

Builds per-host unattended media for Veeam 13.1 or 13.2 and creates its Proxmox VM.
See the [project README](../../README.md) for setup, credential requirements,
deployment, cleanup behavior, and limitations.

## Inputs

| Variable | Purpose |
| --- | --- |
| `veeam_appliance_type` | `vsa`, `vem`, or `lhr` |
| `veeam_appliance_version` | `"13.1"` (default) or `"13.2"`, selectable per host |
| `veeam_appliance_images` | Stock `vsa` and `via` ISO URLs and SHA256 sums keyed by release |
| `veeam_appliance_bootstrap_credentials` | Private credentials per host |
| `proxmox` | API connection: `api_host`, `api_user`, `api_password` |
| `veeam_appliance_proxmox_validate_certs` | Verify Proxmox API TLS certificates; default `true` |
| `proxmox_default` | Disk storage and network defaults |
| `ansible_pri_domain` | DNS suffix for SSH to short Proxmox node names |
| `virtual.proxmox` | VM resources and network settings; see host examples |
| `veeam_appliance_iso_storage` | ISO storage ID; default `local` |
| `veeam_appliance_iso_directory` | Path; default `/var/lib/vz/template/iso` |
| `veeam_appliance_single_disk` | VIA single-disk mode; default `false` |
| `veeam_appliance_ntp_servers` | Time servers, with `[]` keeping appliance defaults |
| `veeam_appliance_deployment_timeout` | Readiness timeout; 7200 seconds |
| `veeam_appliance_wait_delay` | Readiness polling delay; 15 seconds |
| `veeam_appliance_grub_timeout` | 13.1 unattended boot menu delay, 10 seconds by default |
| `veeam_appliance_cache_dir` | Defaults to `.cache/veeam_appliance` |

A flat `veeam_appliance_images` map with `vsa` and `via` keys also works when
the ISO filenames match the selected release. Use the release-keyed map for
mixed deployments. For 13.2 the role supplies a separate `cidata` ISO alongside
the stock installer. [Veeam unattended installation guide](https://helpcenter.veeam.com/docs/vbr/userguide/deployment_linux_automated_deployment.html?ver=13)

VSA and VEM require system and data disks of at least 240 GiB each. LHR
requires at least 120 GiB per disk. Single-disk mode is only supported for LHR;
multi-disk mode requires at least one `additional_disks` entry.

## Optional disks and interfaces

Add these beneath `virtual.proxmox` in the host variables:

```yaml
additional_disks:
  - size_gb: 256
    storage: local-lvm
additional_networks:
  - bridge: vmbr1
    ip_config:
      ipv4: 198.51.100.101/24
```

Additional interfaces use deterministic MACs and have no default route.
Defining an additional network does not configure Veeam HA. Clear
`additional_disks` when selecting LHR single-disk mode.

The stock installer controls partitioning, hardening, timezone, and package
selection. This role adds no monitoring agents or other application software.
This role is based on the autodeploy work by [Baptiste Tellier](https://github.com/BaptisteTellier/autodeploy)
