"""Exercise the installed Ansible dependencies without contacting Proxmox.

Run from the repository root on a Linux controller after installing both
requirements files: python -m unittest discover -s tests -v
"""

import base64
import copy
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import yaml


ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles" / "veeam_appliance"
HOSTS = ("vbr01.example.com", "vem01.example.com", "lhr01.example.com")
# Public, deliberately unusable test values, never real secrets.
DUMMY_BOOTSTRAP = {
    "veeamadmin_password": "Ci-Only1!Admin2!Pass",
    "veeamso_password": "Ci-Only3!User4!Pass",
    "veeamadmin_mfa_secret_key": "ABCDEFGHIJKLMNOP",
    "veeamso_mfa_secret_key": "QRSTUVWXYZ234567",
    "veeamso_recovery_token": "00000000-0000-0000-0000-000000000000",
}


def read_yaml(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def tasks_in(tasks):
    for task in tasks:
        yield task
        for section in ("block", "rescue", "always"):
            yield from tasks_in(task.get(section, []))


def validation_tasks(filename):
    """Read the role's preflight prefix and stop at its first external action."""
    selected = []
    for task in read_yaml(ROLE / "tasks" / filename):
        if not any(key in task for key in ("ansible.builtin.assert", "ansible.builtin.set_fact")):
            break
        selected.append(task)
    if not selected:
        raise AssertionError(f"No preflight tasks found in {filename}")
    return selected


def run_command(*args):
    result = subprocess.run(
        args, cwd=ROOT, text=True, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, timeout=120, check=False,
        env={**os.environ, "ANSIBLE_NOCOLOR": "1"},
    )
    if result.stderr:
        print(result.stderr, end="", file=sys.stderr)
    return result.returncode, result.stdout + (result.stderr if result.returncode else "")


class OfflineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.main_tasks = read_yaml(ROLE / "tasks" / "main.yml")
        cls.deployment_vars = next(task["vars"] for task in cls.main_tasks if "block" in task)
        cls.module_tasks = []
        for path in sorted((ROLE / "tasks").glob("*.yml")):
            for task in tasks_in(read_yaml(path)):
                for key in task:
                    if key.startswith("community.proxmox."):
                        cls.module_tasks.append((key, task))
        if not cls.module_tasks:
            raise AssertionError("No Proxmox module calls found")
        modules = sorted({name for name, _ in cls.module_tasks})
        code, output = run_command("ansible-doc", "--json", *modules)
        if code:
            raise AssertionError(output)
        cls.module_docs = json.loads(output)
        for name in modules:
            if name not in cls.module_docs or "doc" not in cls.module_docs[name]:
                raise AssertionError(f"Installed collection does not document {name}: {output}")

    def run_play(self, tasks, *, host=HOSTS[0], overrides=None, failure=None):
        variables = {
            **self.deployment_vars,
            "ansible_python_interpreter": sys.executable,
            "proxmox_api_user": "ci-user@pam",
            "proxmox_api_password": "ci-only-no-api-access",
            "veeam_appliance_bootstrap_credentials": {
                name: DUMMY_BOOTSTRAP for name in HOSTS
            },
            "veeam_appliance_effective_ntp_servers": ["time.example.com"],
            "test_module_calls": [],
            "test_template_dir": (ROLE / "templates").as_posix(),
        }
        with tempfile.TemporaryDirectory(prefix="veeam-tests-") as directory:
            directory = Path(directory)
            # Load the real defaults at role precedence without deployment tasks.
            # vars_files would override the inventory's appliance settings.
            defaults_role = directory / "role_defaults"
            defaults_role.mkdir()
            (defaults_role / "defaults").symlink_to(ROLE / "defaults", target_is_directory=True)
            (directory / "templates").symlink_to(ROLE / "templates", target_is_directory=True)
            output = directory / "result.json"
            play = [{
                "name": "Offline regression test",
                "hosts": host,
                "connection": "local",
                "gather_facts": False,
                "roles": [str(defaults_role)],
                "vars": variables,
                "tasks": tasks + [{
                    "name": "Export rendered configuration",
                    "ansible.builtin.copy": {
                        "dest": str(output),
                        "mode": "0600",
                        "content": "{{ test_result | default({}) | to_json }}",
                    },
                }],
            }]
            playbook = directory / "test.yml"
            playbook.write_text(yaml.safe_dump(play, sort_keys=False), encoding="utf-8")
            extra_vars = directory / "vars.json"
            extra_vars.write_text(json.dumps(overrides or {}), encoding="utf-8")
            code, log = run_command(
                "ansible-playbook", str(playbook), "--inventory", str(ROOT / "inventory" / "hosts.yml"),
                "--extra-vars", f"@{extra_vars}",
            )
            if failure:
                self.assertNotEqual(code, 0, log)
                executed_tasks = re.findall(r"^TASK \[(.+)\]", log, re.MULTILINE)
                self.assertTrue(executed_tasks, log)
                self.assertEqual(executed_tasks[-1], failure, log)
                self.assertFalse(output.exists(), log)
                return None
            self.assertEqual(code, 0, log)
            return json.loads(output.read_text(encoding="utf-8"))

    def render(self, host, overrides=None):
        tasks = validation_tasks("main.yml") + validation_tasks("prepare_iso.yml")
        tasks += [
            task for task in read_yaml(ROLE / "tasks" / "create_vm.yml")
            if "ansible.builtin.set_fact" in task
        ]
        # Render every real Proxmox call, including calls inside dynamic includes.
        # The actual modules are never executed. Loops and task variables still
        # pass through Ansible's templating engine and the installed filters.
        for module, source in self.module_tasks:
            task = {
                "name": f"Render parameters: {source['name']}",
                "ansible.builtin.set_fact": {
                    "test_module_calls": "{{ test_module_calls + [test_module_call] }}",
                },
                "vars": {
                    **source.get("vars", {}),
                    "test_module_call": {"module": module, "args": source[module]},
                },
            }
            for key in ("loop", "loop_control"):
                if key in source:
                    task[key] = source[key]
            tasks.append(task)
        cidata = next(task for task in read_yaml(ROLE / "tasks" / "prepare_cidata.yml")
                      if "ansible.builtin.copy" in task and "loop" in task)
        tasks.append({
            "name": "Render the production cidata files",
            "vars": cidata["vars"],
            "loop": cidata["loop"],
            "when": "veeam_appliance_installer == 'cidata'",
            "ansible.builtin.set_fact": {
                "test_cidata_files": "{{ test_cidata_files | default({}) | combine({item.filename: item.content}) }}",
            },
            "no_log": True,
        })
        tasks.append({
            "name": "Render the production templates and resolved module arguments",
            "ansible.builtin.set_fact": {
                "test_result": {
                    "network": "{{ lookup('ansible.builtin.template', test_template_dir ~ '/network.j2') }}",
                    "bootstrap": "{{ lookup('ansible.builtin.template', test_template_dir ~ '/bootstrap.j2') }}",
                    "mac": "{{ veeam_appliance_primary_mac }}",
                    "extra_macs": "{{ veeam_appliance_additional_macs }}",
                    "calls": "{{ test_module_calls }}",
                    "asset": "{{ veeam_appliance_asset }}",
                    "cidata": "{{ test_cidata_files | default({}) }}",
                },
            },
        })
        return self.run_play(tasks, host=host, overrides=overrides)

    def assert_module_contract(self, call):
        # Use the installed collection's documentation, including nested argument
        # definitions, so removed/renamed parameters and changed choices fail CI.
        from ansible.module_utils.common.arg_spec import ArgumentSpecValidator

        def argument_spec(options):
            return {
                name: {
                    **{key: value for key, value in option.items()
                       if key in ("type", "elements", "required", "choices", "aliases", "default")},
                    **({"options": argument_spec(option["suboptions"])} if "suboptions" in option else {}),
                }
                for name, option in options.items()
            }

        options = self.module_docs[call["module"]]["doc"]["options"]
        result = ArgumentSpecValidator(argument_spec(options)).validate(call["args"])
        self.assertEqual(result.error_messages, [], f"{call['module']}: {result.error_messages}")

    def test_all_role_task_files_have_valid_ansible_syntax(self):
        # A syntax check of veeam.yml alone does not follow include_tasks.
        tasks = [{
            "name": f"Parse {path.name}",
            "ansible.builtin.import_role": {"name": "veeam_appliance", "tasks_from": path.stem},
        } for path in sorted((ROLE / "tasks").glob("*.yml"))]
        with tempfile.TemporaryDirectory(prefix="veeam-syntax-") as directory:
            playbook = Path(directory) / "syntax.yml"
            playbook.write_text(yaml.safe_dump([{
                "name": "Parse all role tasks", "hosts": "localhost", "gather_facts": False, "tasks": tasks,
            }]), encoding="utf-8")
            code, output = run_command("ansible-playbook", str(playbook), "--syntax-check")
            self.assertEqual(code, 0, output)

    def test_vm_info_preserves_the_return_value_used_by_the_role(self):
        returns = self.module_docs["community.proxmox.proxmox_vm_info"].get("return", {})
        self.assertIn("proxmox_vms", returns)
        self.assertEqual(returns["proxmox_vms"]["type"], "list")
        self.assertEqual(returns["proxmox_vms"]["elements"], "dict")

    def test_guest_agent_query_retrieves_network_from_installed_collection(self):
        from ansible.plugins.loader import init_plugin_loader

        init_plugin_loader()
        from ansible_collections.community.proxmox.plugins.modules import proxmox_vm_info

        task = next(task for task in read_yaml(ROLE / "tasks" / "complete_deployment.yml")
                    if task.get("register") == "veeam_appliance_installed")
        args = task["community.proxmox.proxmox_vm_info"]
        defaults = proxmox_vm_info.module_args()
        vm = {"vmid": 1001, "node": "pve01", "type": "qemu", "status": "running"}
        interfaces = [{
            "name": "eth0",
            "ip-addresses": [{"ip-address": "192.0.2.101", "ip-address-type": "ipv4", "prefix": 24}],
        }]
        # Exercise the real collection against a fake API: valid module arguments
        # alone do not guarantee that the network endpoint is actually queried.
        api = Mock()
        qemu = api.nodes.return_value.qemu
        qemu.return_value.get.return_value = [vm]
        qemu.return_value.config.return_value.get.return_value = {"agent": "enabled=1"}
        qemu.return_value.agent.return_value.get.return_value = {"result": interfaces}
        module = Mock()
        module.fail_json.side_effect = AssertionError
        with patch.object(proxmox_vm_info.ProxmoxVmInfoAnsible, "_connect", return_value=api):
            client = proxmox_vm_info.ProxmoxVmInfoAnsible(module)
        result = client.get_vms_from_nodes(
            {vm["vmid"]: vm.copy()}, args["type"],
            config=args.get("config", defaults["config"]["default"]),
            network=args.get("network", defaults["network"]["default"]),
        )
        self.assertEqual(result[1001].get("network"), interfaces)
        qemu.return_value.agent.assert_called_once_with("network-get-interfaces")

    def test_role_defaults_respect_inventory_and_extra_vars(self):
        tasks = [{
            "name": "Export resolved role settings",
            "ansible.builtin.set_fact": {
                "test_result": {
                    "single_disk": "{{ veeam_appliance_single_disk }}",
                    "grub_timeout": "{{ veeam_appliance_grub_timeout }}",
                },
            },
        }]
        for host, overrides, single_disk in (
            (HOSTS[0], {}, False),
            (HOSTS[2], {}, True),
            (HOSTS[2], {"veeam_appliance_single_disk": False}, False),
        ):
            with self.subTest(host=host, overrides=overrides):
                result = self.run_play(tasks, host=host, overrides=overrides)
                self.assertEqual(result, {"single_disk": single_disk, "grub_timeout": 10})

    def test_example_appliances_render_and_match_installed_module_interfaces(self):
        for index, host in enumerate(HOSTS, start=101):
            with self.subTest(host=host):
                result = self.render(host)
                network = result["network"]
                self.assertIn(f"--ip=192.0.2.{index} --netmask=255.255.255.0", network)
                self.assertIn("--gateway=192.0.2.1 --nameserver=192.0.2.53", network)
                self.assertIn(f"--hostname={host}", network)
                self.assertIn(f"--device={result['mac']} --bindto=mac", network)
                self.assertRegex(result["mac"], r"^02(:[0-9a-f]{2}){5}$")
                self.assertEqual(result["extra_macs"], [])
                bootstrap = result["bootstrap"]
                self.assertIn("ntp.servers=time.example.com", bootstrap)
                self.assertIn("veeamadmin.password=Ci-Only1!Admin2!Pass", bootstrap)
                self.assertIn("vbr_control.runInitIso=true", bootstrap)
                self.assertEqual("highAvailability.enabled=false" in bootstrap, host == HOSTS[0])
                self.assertEqual("applianceRole.role=veeam-lhr" in bootstrap, host == HOSTS[2])
                # Check the generated shell, without running any bootstrap commands.
                shell = subprocess.run(["bash", "-n"], input=bootstrap, text=True, capture_output=True, check=False)
                self.assertEqual(shell.returncode, 0, shell.stderr)
                for call in result["calls"]:
                    self.assert_module_contract(call)
                create = next(call["args"] for call in result["calls"] if "scsi" in call["args"])
                self.assertEqual(create["ide"], {"ide2": f"local:iso/{host}-bootstrap.iso,media=cdrom"})
                self.assertEqual(create["boot"], "order=scsi0;ide2")
                self.assertIn("_13.1.", result["asset"]["url"])
                self.assertEqual(result["cidata"], {})
                self.assertEqual(create["net"]["net0"], f"virtio={result['mac']},bridge=vmbr0,firewall=1")
                disks = [call["args"] for call in result["calls"] if call["args"].get("disk", "").startswith("scsi")]
                self.assertEqual(len(disks), 0 if host == HOSTS[2] else 1)

    def test_13_2_cidata_selects_the_installation_and_configures_each_appliance(self):
        password = 'Ci-Only1!Admin2!P"a\\ss'
        custom_bootstrap = {
            "veeam_appliance_ntp_servers": ["time.example.com"],
            "veeam_appliance_bootstrap": {**DUMMY_BOOTSTRAP, "veeamadmin_password": password},
        }
        virtual = read_yaml(ROOT / "inventory" / "host_vars" / f"{HOSTS[2]}.yml")["virtual"]
        virtual["proxmox"].update({
            "additional_disks": [{"size_gb": 128}],
            "additional_networks": [{"bridge": "vmbr1", "ip_config": {"ipv4": "198.51.100.10/255.255.255.128"}}],
        })
        for host, autoinstall, single_disk, overrides in (
            (HOSTS[0], "vbr", None, custom_bootstrap),
            (HOSTS[1], "em", None, {}),
            (HOSTS[2], "proxy", True, {}),
            (HOSTS[2], "proxy", False, {"virtual": virtual, "veeam_appliance_single_disk": False}),
        ):
            with self.subTest(host=host, single_disk=single_disk):
                result = self.render(host, {"veeam_appliance_version": "13.2", **overrides})
                asset = "Infrastructure" if host == HOSTS[2] else "Software"
                self.assertIn(f"Veeam{asset}Appliance_13.2.0.193_", result["asset"]["url"])
                for call in result["calls"]:
                    self.assert_module_contract(call)
                create = next(call["args"] for call in result["calls"] if "scsi" in call["args"])
                self.assertEqual(create["boot"], "order=scsi0;ide3;ide2")
                self.assertEqual(create["ide"], {
                    "ide2": f"local:iso/{host}-bootstrap.iso,media=cdrom",
                    "ide3": f"local:iso/{host}-veeam-stock.iso,media=cdrom",
                })
                cidata = result["cidata"]
                filename = f"veeam-{autoinstall}-autoinstall.json"
                self.assertEqual(set(cidata), {filename, "meta-data", "network-config", "user-data"})
                install_settings = {"install_mode": "install"}
                if single_disk is not None:
                    install_settings["is_singledisk"] = single_disk
                self.assertEqual(json.loads(cidata[filename]), install_settings)
                self.assertEqual(yaml.safe_load(cidata["meta-data"]), {"instance-id": host, "local-hostname": host})
                network = yaml.safe_load(cidata["network-config"])
                primary = network["ethernets"]["nic0"]
                self.assertEqual(network["version"], 2)
                self.assertEqual(primary["match"]["macaddress"], result["mac"])
                self.assertEqual(primary["addresses"], [f"192.0.2.{101 + HOSTS.index(host)}/24"])
                self.assertEqual(primary["routes"], [{"to": "0.0.0.0/0", "via": "192.0.2.1"}])
                self.assertEqual(primary["nameservers"], {"addresses": ["192.0.2.53"]})
                if single_disk is False:
                    self.assertEqual(network["ethernets"]["nic1"], {
                        "match": {"macaddress": result["extra_macs"][0]},
                        "dhcp4": False,
                        "addresses": ["198.51.100.10/25"],
                    })
                self.assertTrue(cidata["user-data"].startswith("#cloud-config\n"))
                answer = yaml.safe_load(cidata["user-data"])["write_files"][0]
                self.assertEqual(answer["path"], "/opt/veeam/hostmanager/veeamhostmanager-init.cfg")
                self.assertEqual(answer["permissions"], "0600")
                settings = json.loads(answer["content"])
                admin_password = password if host == HOSTS[0] else DUMMY_BOOTSTRAP["veeamadmin_password"]
                self.assertEqual(settings["veeamadmin"]["password"], admin_password)
                self.assertEqual(settings["veeamso"]["recoveryToken"], DUMMY_BOOTSTRAP["veeamso_recovery_token"])
                expected_ntp = {"runSync": True}
                if host == HOSTS[0]:
                    expected_ntp["servers"] = ["time.example.com"]
                self.assertEqual(settings["ntp"], expected_ntp)
                self.assertEqual(settings.get("applianceRole"), {"role": "veeam-lhr"} if host == HOSTS[2] else None)

    def test_version_selection_validates_iso_sources_and_accepts_flat_overrides(self):
        self.run_play(validation_tasks("main.yml"), overrides={"veeam_appliance_version": "13.9"},
                      failure="Validate the requested Veeam release")
        tasks = validation_tasks("prepare_iso.yml")
        inventory = read_yaml(ROOT / "inventory" / "group_vars" / "veeam_appliances.yml")
        old_images = inventory["veeam_appliance_images"]["13.1"]
        self.run_play(tasks, overrides={"veeam_appliance_images": old_images})
        self.run_play(tasks, overrides={"veeam_appliance_version": "13.2", "veeam_appliance_images": old_images},
                      failure="Validate the selected image source")

    def test_media_cleanup_handles_reruns_and_requires_confirmed_ejection(self):
        cleanup = read_yaml(ROLE / "tasks" / "complete_deployment.yml")
        eject = next(task for task in cleanup if "community.proxmox.proxmox_disk" in task)
        verify = next(task for task in cleanup if task["name"] == "Require confirmed ISO ejection before deleting installation media")
        capture = {
            "name": "Record drives the production task would eject",
            "ansible.builtin.set_fact": {"test_result": "{{ (test_result | default([])) + [item.key] }}"},
            "loop": eject["loop"],
            "when": eject["when"],
        }
        # A previous 13.2 deployment may still need cleanup after the host's selector changes.
        stock = f"local:iso/{HOSTS[0]}-veeam-stock.iso,media=cdrom"
        unrelated = "local:iso/diagnostics.iso,media=cdrom"
        for attached, expected in ((stock, ["ide3"]), (unrelated, {})):
            with self.subTest(attached=attached):
                result = self.run_play([capture, verify], overrides={
                    "veeam_appliance_media_before": {"proxmox_vms": [{"config": {"ide3": attached}}]},
                    "veeam_appliance_media_after": {"proxmox_vms": [{"config": {"ide3": unrelated}}]},
                })
                self.assertEqual(result, expected)
        self.run_play([verify], overrides={
            "veeam_appliance_media_after": {"proxmox_vms": [{"config": {"ide3": stock}}]},
        }, failure=verify["name"])

    def test_optional_networks_disks_and_overrides(self):
        virtual = read_yaml(ROOT / "inventory" / "host_vars" / f"{HOSTS[0]}.yml")["virtual"]
        virtual["proxmox"].update({
            "api_host": "cluster.example.com",
            "storage": "fast-disks",
            "additional_disks": [{"size_gb": 512, "storage": "data-disks"}, {"size_gb": 256}],
            "additional_networks": [{"bridge": "vmbr1", "ip_config": {"ipv4": "198.51.100.10/25"}}],
        })
        virtual["proxmox"]["network"].update({
            "bridge": "vmbr2", "dns": {"servers": ["192.0.2.54", "192.0.2.55"]},
        })
        virtual["proxmox"]["network"]["ip_config"]["gateway"] = "192.0.2.254"
        result = self.render(HOSTS[0], {"virtual": virtual})
        self.assertIn("--gateway=192.0.2.254 --nameserver=192.0.2.54,192.0.2.55", result["network"])
        self.assertEqual(len(result["extra_macs"]), 1)
        self.assertNotEqual(result["mac"], result["extra_macs"][0])
        self.assertIn(f"--device={result['extra_macs'][0]} --bindto=mac --activate --nodefroute", result["network"])
        self.assertIn("--ip=198.51.100.10 --netmask=255.255.255.128", result["network"])
        for call in result["calls"]:
            self.assert_module_contract(call)
            self.assertEqual(call["args"]["api_host"], "cluster.example.com")
        create = next(call["args"] for call in result["calls"] if "scsi" in call["args"])
        self.assertEqual(create["net"]["net1"], f"virtio={result['extra_macs'][0]},bridge=vmbr1,firewall=1")
        disks = [call["args"] for call in result["calls"] if call["args"].get("disk", "").startswith("scsi")]
        self.assertEqual([(disk["disk"], disk["size"], disk["storage"]) for disk in disks],
                         [("scsi1", 512, "data-disks"), ("scsi2", 256, "fast-disks")])

    def test_invalid_vm_definitions_are_rejected(self):
        original = read_yaml(ROOT / "inventory" / "host_vars" / f"{HOSTS[0]}.yml")["virtual"]
        for update in ({"disk_gb": 10}, {"additional_disks": []}, {"vmid": 0},
                       {"network": {"ip_config": {"ipv4": "invalid/24"}}},
                       {"network": {"ip_config": {"ipv4": "192.0.2.101"}}}):
            with self.subTest(update=update):
                virtual = copy.deepcopy(original)
                virtual["proxmox"].update(update)
                self.run_play(validation_tasks("main.yml"), overrides={"virtual": virtual},
                              failure="Validate Veeam VM definition")
        self.run_play(validation_tasks("main.yml"), overrides={"veeam_appliance_single_disk": True},
                      failure="Validate Veeam VM definition")

    def test_missing_api_credentials_are_rejected(self):
        self.run_play(validation_tasks("main.yml"), overrides={"proxmox_api_password": ""},
                      failure="Validate Proxmox API credentials were supplied")

    def test_invalid_ntp_values_are_rejected(self):
        for value, task in (
            ("time.example.com", "Validate the optional NTP server list"),
            (["time.example.com;injected=true"], "Validate NTP server addresses are single answer-file values"),
        ):
            with self.subTest(ntp=value):
                self.run_play(validation_tasks("prepare_iso.yml"), overrides={"veeam_appliance_ntp_servers": value},
                              failure=task)

    def test_invalid_bootstrap_values_are_rejected(self):
        credential_task = "Validate bootstrap credentials without logging secrets"
        password_task = "Validate Veeam password requirements and single-line answer values"
        self.run_play(validation_tasks("prepare_iso.yml"), overrides={"veeam_appliance_bootstrap_credentials": {}},
                      failure=credential_task)
        for update, task in (
            ({"veeamadmin_password": "short"}, password_task),
            ({"veeamadmin_password": DUMMY_BOOTSTRAP["veeamadmin_password"] + "\n"}, password_task),
            ({"veeamso_password": DUMMY_BOOTSTRAP["veeamadmin_password"]}, credential_task),
            ({"veeamadmin_mfa_secret_key": "invalid-base32"}, credential_task),
            ({"veeamso_recovery_token": "invalid-uuid"}, credential_task),
        ):
            with self.subTest(update=update):
                self.run_play(validation_tasks("prepare_iso.yml"),
                              overrides={"veeam_appliance_bootstrap": {**DUMMY_BOOTSTRAP, **update}},
                              failure=task)

    def test_stock_ntp_fallback_and_override(self):
        keys = {"veeam_appliance_stock_ntp", "veeam_appliance_effective_ntp_servers"}
        tasks = [task for task in read_yaml(ROLE / "tasks" / "prepare_kickstart.yml")
                 if keys.intersection(task.get("ansible.builtin.set_fact", {}))]
        self.assertEqual(len(tasks), 2)
        tasks.append({
            "name": "Export selected NTP servers",
            "ansible.builtin.set_fact": {"test_result": "{{ veeam_appliance_effective_ntp_servers }}"},
        })
        stock = base64.b64encode(b"timesource --ntp-server stock-time.example.com\n").decode("ascii")
        for servers in ([], ["time1.example.com", "time2.example.com"]):
            with self.subTest(servers=servers):
                result = self.run_play(tasks, overrides={
                    "veeam_appliance_stock_files": {"results": [{"content": stock}]},
                    "veeam_appliance_ntp_servers": servers,
                })
                self.assertEqual(result, servers or ["stock-time.example.com"])


if __name__ == "__main__":
    unittest.main()
