"""Source init-script regression checks; all paths and manager calls are isolated."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"


class SourceSystemdTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.unit = self.root / "etc/systemd/system/auto-cpufreq.service"
        self.unit.parent.mkdir(parents=True)
        self.vendor = self.root / "usr/lib/systemd/system/auto-cpufreq.service"
        self.wants = self.unit.parent / "multi-user.target.wants/auto-cpufreq.service"
        self.wants.parent.mkdir()
        self.scripts = self.root / "checkout/scripts"
        self.scripts.mkdir(parents=True)
        self.mapping = {p: str(self.root / p.lstrip("/")) for p in (
            "/etc/systemd/system", "/usr/lib/systemd/system", "/run/systemd/system",
            "/lib/systemd/system", "/opt/auto-cpufreq",
            "/usr/local/share/auto-cpufreq",
            "/etc/os-release", "/etc/s6", "/etc/dinit.d", "/etc/init.d", "/etc/runlevels",
        )}
        for name in ("auto-cpufreq-install.sh", "auto-cpufreq-remove.sh",
                     "auto-cpufreq.service", "auto-cpufreq-dinit", "auto-cpufreq-openrc",
                     "auto-cpufreq-runit", "auto-cpufreq-s6/run", "auto-cpufreq-s6/type"):
            text = (SCRIPTS / name).read_text()
            text = self.translate(text).replace("((EUID != 0))", "((EUID == -1))")
            text = text.replace("rm_sv /etc /var", f"rm_sv {self.root}/etc {self.root}/var")
            text = text.replace("runit_ln /etc /var", f"runit_ln {self.root}/etc {self.root}/var")
            dest = self.scripts / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(text)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for name, command in (
            ("ps", 'echo "${TEST_INIT:-systemd}"'), ("tput", "echo 80"), ("sleep", ":"),
            ("sv", 'echo "$1" >> "$TEST_LOG"; [ "$1" != status ]'),
            ("rc-update", '[[ "$1" = show ]]'),
            ("s6-db-reload", 'echo s6-db-reload >> "$TEST_LOG"; [ "${TEST_RELOAD_FAIL:-0}" = 0 ]'),
        ):
            path = self.bin / name
            path.write_text("#!/bin/bash\n" + command + "\n")
            path.chmod(0o755)
        self.state_path = self.root / "state.json"
        self.log_path = self.root / "calls"
        self.state = {
            "active": "inactive", "dropins": "", "fragment": "",
            "pid": "0", "fail_stop": False, "fail_reload": False,
            "load_override": "", "show_missing_status": 0,
            "fail_start": False, "fake_stop": False, "unit_file_override": "",
            "start_limit": False, "sub_state": "",
        }
        manager = self.bin / "systemctl"
        manager.write_text(f"#!{sys.executable}\n" + r'''
import json
import os
from pathlib import Path
import sys
state_path = Path(os.environ["TEST_STATE"])
state = json.loads(state_path.read_text())
unit = Path(os.environ["TEST_UNIT"])
wants = Path(os.environ["TEST_WANTS"])
args = sys.argv[1:]
command = args[0]
with open(os.environ["TEST_LOG"], "a") as f:
    f.write(command + "\n")
if command == "show":
    if "MainPID" in args:
        print(state["pid"])
    elif "--value" in args:
        print(state["active"])
    else:
        load = state["load_override"] or ("loaded" if unit.exists() or state["fragment"] else "not-found")
        print("LoadState=" + load)
        print("FragmentPath=" + (state["fragment"] or (str(unit) if unit.exists() else "")))
        print("DropInPaths=" + state["dropins"])
        print("ActiveState=" + state["active"])
        print("SubState=" + state["sub_state"])
        print("UnitFileState=" + (state["unit_file_override"] or ("enabled" if wants.is_symlink() else "disabled" if unit.exists() else "")))
        if load == "not-found":
            sys.exit(state["show_missing_status"])
elif command == "stop":
    if state["fail_stop"]:
        sys.exit(1)
    if not state["fake_stop"]:
        state.update(active="inactive", pid="0")
elif command == "disable":
    wants.unlink(missing_ok=True)
elif command == "daemon-reload":
    if state["fail_reload"]:
        sys.exit(1)
    if not unit.exists():
        state["fragment"] = ""
elif command == "enable":
    wants.symlink_to(unit)
elif command == "reset-failed":
    if state["active"] == "inactive":
        sys.exit(1)  # an inactive unit can be garbage collected
    if state["active"] == "failed":
        state.update(active="inactive", pid="0")
    state["start_limit"] = False
elif command == "start":
    if not (state["fail_start"] or state["start_limit"]):
        state.update(active="active", pid="1234")
    else:
        state.update(active="failed", pid="0")
elif command == "is-active":
    sys.exit(0 if state["active"] == "active" else 3)
else:
    raise AssertionError("Unexpected systemctl command: " + str(args))
state_path.write_text(json.dumps(state))
''')
        manager.chmod(0o755)
        self.env = {
            **os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}",
            "TEST_STATE": str(self.state_path), "TEST_LOG": str(self.log_path),
            "TEST_UNIT": str(self.unit), "TEST_WANTS": str(self.wants),
        }
        self.save_state()

    def translate(self, text):
        return re.sub("|".join(map(re.escape, self.mapping)),
                      lambda m: self.mapping[m.group(0)], text)

    def save_state(self):
        self.state_path.write_text(json.dumps(self.state))

    def run_script(self, script, *args):
        result = subprocess.run(
            ["bash", str(self.scripts / script), "--source", *args],
            text=True, capture_output=True, env=self.env,
        )
        self.state.update(json.loads(self.state_path.read_text()))
        return result

    def remove(self, *args):
        return self.run_script("auto-cpufreq-remove.sh", *args)

    def install(self, *args):
        return self.run_script("auto-cpufreq-install.sh", *args)

    def commands(self):
        return self.log_path.read_text().splitlines() if self.log_path.exists() else []

    def assert_checked_without_mutation(self, result, code):
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        self.assertTrue(all(c == "show" for c in self.commands()))

    def old_unit(self, base, network=False):
        after = "After=network.target network-online.target\n" if network else ""
        self.unit.write_text(self.translate(f"""[Unit]
Description=auto-cpufreq - Automatic CPU speed & power optimizer for Linux
{after}
[Service]
Type=simple
User=root
WorkingDirectory={base}/venv
Environment=PYTHONPATH={base}
ExecStart={base}/venv/bin/python {base}/venv/bin/auto-cpufreq --daemon
Restart=on-failure

[Install]
WantedBy=multi-user.target
"""))

    def test_absent_service_check(self):
        self.assert_checked_without_mutation(self.remove("--check"), 0)

    def test_service_state_is_read_only(self):
        result = self.remove("--state")
        self.assert_checked_without_mutation(result, 0)
        self.assertEqual(result.stdout, "absent\n")
        self.old_unit("/opt/auto-cpufreq")
        for enabled in (False, True):
            if enabled:
                self.wants.symlink_to(self.unit)
            for active in ("active", "inactive", "failed"):
                self.state.update(active=active)
                self.save_state()
                result = self.remove("--state")
                self.assert_checked_without_mutation(result, 0)
                desired_active = active == "active" or (enabled and active == "failed")
                expected = ("enabled" if enabled else "disabled") + ("-active" if desired_active else "-inactive")
                self.assertEqual(result.stdout, expected + "\n")
        self.state["unit_file_override"] = "enabled-runtime"
        self.save_state()
        result = self.remove("--state")
        self.assert_checked_without_mutation(result, 1)
        self.assertEqual(result.stdout, "")
        self.assert_checked_without_mutation(self.remove("--check"), 1)

    def test_health_distinguishes_failed_from_intentionally_inactive(self):
        self.old_unit("/opt/auto-cpufreq")
        self.wants.symlink_to(self.unit)
        self.assertEqual(self.remove("--health").stdout, "enabled-inactive\n")
        for active, sub_state in (("failed", ""), ("activating", "auto-restart")):
            self.state.update(active=active, sub_state=sub_state)
            self.save_state()
            self.assertEqual(self.remove("--state").stdout, "enabled-active\n")
            result = self.remove("--health")
            self.assert_checked_without_mutation(result, 1)
            self.assertEqual(result.stdout, "")
        self.wants.unlink()
        self.state.update(active="failed", sub_state="")
        self.save_state()
        self.assertEqual(self.remove("--state").stdout, "disabled-inactive\n")
        self.assert_checked_without_mutation(self.remove("--health"), 1)

    def test_custom_enablement_refused_even_during_partial_cleanup(self):
        self.old_unit("/opt/auto-cpufreq")
        for root in (self.unit.parent, self.root / "run/systemd/system"):
            target = root / "custom.target.wants/auto-cpufreq.service"
            target.parent.mkdir(parents=True)
            target.symlink_to(self.unit)
            self.assert_checked_without_mutation(self.remove("--check"), 1)
            self.assert_checked_without_mutation(self.remove(), 1)
            self.assertTrue(target.is_symlink())
            self.assertTrue(self.unit.exists())
            target.unlink()

    def test_install_preserves_state(self):
        share = Path(self.mapping["/opt/auto-cpufreq"]) / "releases/test/share"
        shutil.copytree(self.scripts, share / "scripts")
        (share / "scripts/auto-cpufreq-remove.sh").write_text("exit 99\n")
        for enabled in (False, True):
            for active in (False, True):
                self.log_path.unlink(missing_ok=True)
                state = ("enabled" if enabled else "disabled") + ("-active" if active else "-inactive")
                result = self.install("--state", state, "--share-dir", str(share))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.wants.is_symlink(), enabled)
                self.assertEqual(self.state["active"], "active" if active else "inactive")
                self.assertEqual("enable" in self.commands(), enabled)
                self.assertEqual("start" in self.commands(), active)
                self.assertNotIn("reset-failed", self.commands())
                self.assertEqual(self.remove().returncode, 0)

    def test_failed_daemon_start_limit_reset_before_removal(self):
        share = Path(self.mapping["/opt/auto-cpufreq"]) / "releases/test/share"
        shutil.copytree(self.scripts, share / "scripts")
        self.old_unit("/opt/auto-cpufreq")
        self.wants.symlink_to(self.unit)
        self.state.update(active="failed", start_limit=True)
        self.save_state()
        result = self.remove("--state")
        self.assertEqual(result.stdout, "enabled-active\n")
        self.assertNotIn("reset-failed", self.commands())
        self.assertEqual(self.remove().returncode, 0)
        self.assertLess(self.commands().index("reset-failed"), self.commands().index("stop"))
        result = self.install("--state", "enabled-active", "--share-dir", str(share))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.state["active"], "active")

    def test_absent_service_with_nonzero_status(self):
        self.state["show_missing_status"] = 4
        self.save_state()
        self.assert_checked_without_mutation(self.remove("--check"), 0)

    def test_legacy_and_versioned_unit_without_resources_can_be_removed(self):
        for base, network in (
            ("/opt/auto-cpufreq", True),
            ("/opt/auto-cpufreq", False),
            ("/opt/auto-cpufreq/current", False),
        ):
            with self.subTest(base=base, network=network):
                self.log_path.unlink(missing_ok=True)
                self.old_unit(base, network)
                self.state.update(active="active", pid="1234")
                self.save_state()
                self.assert_checked_without_mutation(self.remove("--check"), 10)
                result = self.remove()
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertFalse(self.unit.exists())
                commands = self.commands()
                self.assertLess(commands.index("stop"), commands.index("disable"))
                self.assertLess(commands.index("disable"), commands.index("daemon-reload"))
                self.assertEqual(self.state["active"], "inactive")

    def test_unmanaged_and_native_service_are_not_touched(self):
        self.unit.write_text("[Service]\nExecStart=/usr/bin/other\n")
        self.assert_checked_without_mutation(self.remove("--check"), 1)
        result = self.remove()
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.unit.exists())
        self.assertTrue(all(c == "show" for c in self.commands()))
        self.unit.unlink()
        self.vendor.parent.mkdir(parents=True)
        self.vendor.write_text("package owned")
        self.assert_checked_without_mutation(self.remove("--check"), 1)
        self.assertEqual(self.vendor.read_text(), "package owned")

    def test_dropin_is_preserved(self):
        self.old_unit("/opt/auto-cpufreq")
        self.state["dropins"] = "/etc/systemd/system/auto-cpufreq.service.d/override.conf"
        self.save_state()
        self.assert_checked_without_mutation(self.remove("--check"), 1)
        self.assertTrue(self.unit.exists())

    def test_fedora_service_wide_dropin_is_not_a_conflict(self):
        self.old_unit("/opt/auto-cpufreq")
        self.state["dropins"] = "/usr/lib/systemd/system/service.d/10-timeout-abort.conf"
        self.save_state()
        self.assert_checked_without_mutation(self.remove("--check"), 10)
        self.assertEqual(self.remove().returncode, 0)
        self.assertFalse(self.unit.exists())

    def test_failed_stop_keeps_ownership_evidence(self):
        self.old_unit("/opt/auto-cpufreq")
        for flag in ("fail_stop", "fake_stop"):
            self.state.update(active="active", fail_stop=False, fake_stop=False)
            self.state[flag] = True
            self.save_state()
            result = self.remove()
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(self.unit.exists())
            self.assertNotIn("disable", self.commands())

    def test_dangling_enablement_link_retry(self):
        self.wants.symlink_to(self.unit)
        self.state.update(fragment=str(self.unit), fail_reload=True)
        self.save_state()
        self.assert_checked_without_mutation(self.remove("--check"), 10)
        result = self.remove()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.wants.is_symlink())
        self.state["fail_reload"] = False
        self.save_state()
        result = self.remove()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.state["fragment"], "")

    def test_orphan_running_unit_is_not_treated_as_absent(self):
        self.state.update(active="active", fragment=str(self.unit), pid="1234")
        self.save_state()
        self.assert_checked_without_mutation(self.remove("--check"), 1)

    def test_source_deployment_validates_real_start(self):
        installed = Path(self.mapping["/opt/auto-cpufreq"]) / "current/share/scripts"
        shutil.copytree(self.scripts, installed)
        result = self.install("--check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.unit.exists())
        self.state["fail_start"] = True
        self.save_state()
        result = self.install()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("failed to stay running", result.stdout)
        self.assertTrue(self.unit.exists())  # core can remove the owned unit to roll back
        self.assertEqual(self.remove().returncode, 0)
        self.state["fail_start"] = False
        self.save_state()
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.state["active"], "active")

    def test_partial_runit_removal(self):
        self.env["TEST_INIT"] = "runit"
        (self.root / "etc/os-release").write_text("ID=void\n")
        service = self.root / "etc/sv/auto-cpufreq"
        (service / "supervise").mkdir(parents=True)
        self.assertEqual(self.remove("--check").returncode, 10)
        self.assertTrue(service.exists())
        result = self.remove()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(service.exists())
        self.assertEqual(self.remove("--check").returncode, 0)

    def test_s6_pending_removal_retries_database_reload(self):
        self.env["TEST_INIT"] = "s6-svscan"
        pending = self.root / "etc/s6/sv/.auto-cpufreq-removing"
        pending.mkdir(parents=True)
        shutil.copyfile(self.scripts / "auto-cpufreq-s6/type", pending / "type")
        self.assertEqual(self.remove("--check").returncode, 10)
        self.env["TEST_RELOAD_FAIL"] = "1"
        self.assertNotEqual(self.remove().returncode, 0)
        self.assertTrue(pending.exists())
        self.env["TEST_RELOAD_FAIL"] = "0"
        result = self.remove()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(pending.exists())
        self.assertEqual(self.remove("--check").returncode, 0)

    def test_other_init_state_queries_fail_safe(self):
        def mock_command(name, body):
            path = self.bin / name
            path.write_text("#!/bin/bash\n" + body + "\n")
            path.chmod(0o755)

        # OpenRC keeps runlevel membership independent of the runtime status.
        self.env["TEST_INIT"] = "init"
        service = self.root / "etc/init.d/auto-cpufreq"
        service.parent.mkdir(parents=True)
        shutil.copyfile(self.scripts / "auto-cpufreq-openrc", service)
        link = self.root / "etc/runlevels/default/auto-cpufreq"
        link.parent.mkdir(parents=True)
        link.symlink_to(service)
        mock_command("rc-update", '[[ "$1" = show ]] && echo "auto-cpufreq | default"')
        mock_command("rc-service", '[[ "$2" = status ]] && exit 3; exit 1')
        self.assertEqual(self.remove("--state").stdout, "enabled-inactive\n")
        mock_command("rc-service", '[[ "$2" = status ]] && exit 32; exit 1')
        self.assertEqual(self.remove("--state").stdout, "enabled-active\n")
        self.assertEqual(self.remove("--health").returncode, 1)
        link.rename(link.with_name("auto-cpufreq-preserved"))
        custom_link = link.parent.parent / "boot/auto-cpufreq"
        custom_link.parent.mkdir()
        custom_link.symlink_to(service)
        self.assertEqual(self.remove("--state").returncode, 1)
        self.assertEqual(self.remove("--check").returncode, 1)
        self.assertTrue(custom_link.is_symlink())

        # dinit's enable operation also starts the service. Refuse to
        # reconstruct an explicitly stopped, enabled service by starting it.
        self.env["TEST_INIT"] = "dinit"
        service = self.root / "etc/dinit.d/auto-cpufreq"
        service.parent.mkdir()
        shutil.copyfile(self.scripts / "auto-cpufreq-dinit", service)
        mock_command("dinitctl", '[[ "$1" = list ]] && echo "[     {-}] auto-cpufreq"')
        self.assertEqual(self.remove("--state").stdout, "disabled-inactive\n")
        link = service.parent / "boot.d/auto-cpufreq"
        link.parent.mkdir()
        link.symlink_to(service)
        self.assertEqual(self.remove("--state").returncode, 1)
        mock_command("dinitctl", '[[ "$1" = list ]] && echo "[{+}     ] auto-cpufreq"')
        self.assertEqual(self.remove("--health").stdout, "enabled-active\n")
        mock_command("dinitctl", '[[ "$1" = list ]] && echo "[     {X}] auto-cpufreq"')
        self.assertEqual(self.remove("--state").stdout, "enabled-active\n")
        self.assertEqual(self.remove("--health").returncode, 1)

        # Runit starts on supervisor link creation. A currently stopped
        # enabled service is different from one trying (and failing) to run.
        self.env["TEST_INIT"] = "runit"
        (self.root / "etc/os-release").write_text("ID=void\n")
        service = self.root / "etc/sv/auto-cpufreq"
        service.mkdir(parents=True)
        shutil.copyfile(self.scripts / "auto-cpufreq-runit", service / "run")
        self.assertEqual(self.remove("--state").stdout, "disabled-inactive\n")
        link = self.root / "var/service/auto-cpufreq"
        link.parent.mkdir(parents=True)
        link.symlink_to(service)
        mock_command("sv", '[[ "$1" = status ]] && echo "down: auto-cpufreq: 1s, normally up"')
        self.assertEqual(self.remove("--state").returncode, 1)
        mock_command("sv", '[[ "$1" = status ]] && echo "down: auto-cpufreq: 1s, normally up, want up"')
        self.assertEqual(self.remove("--state").stdout, "enabled-active\n")
        self.assertEqual(self.remove("--health").returncode, 1)

        # s6 tracks the desired active set separately from the boot bundle.
        self.env["TEST_INIT"] = "s6-svscan"
        service = self.root / "etc/s6/sv/auto-cpufreq"
        shutil.copytree(self.scripts / "auto-cpufreq-s6", service)
        mock_command("s6-rc", '[[ "$*" = "-a list" ]] && echo auto-cpufreq')
        self.assertEqual(self.remove("--state").stdout, "disabled-active\n")
        entry = self.root / "etc/s6/adminsv/default/contents.d/auto-cpufreq"
        entry.parent.mkdir(parents=True)
        entry.touch()
        mock_command("s6-rc", '[[ "$*" = "-a list" ]]')
        self.assertEqual(self.remove("--state").stdout, "enabled-inactive\n")
        entry.write_text("custom")
        self.assertEqual(self.remove("--state").returncode, 1)
        self.assertEqual(self.remove("--check").returncode, 1)

    def test_other_init_systems_refuse_modified_definitions(self):
        for init, location, template in (
            ("dinit", "etc/dinit.d/auto-cpufreq", "auto-cpufreq-dinit"),
            ("init", "etc/init.d/auto-cpufreq", "auto-cpufreq-openrc"),
        ):
            with self.subTest(init=init):
                self.env["TEST_INIT"] = init
                service = self.root / location
                service.parent.mkdir(parents=True)
                service.write_text("modified by administrator")
                self.assertEqual(self.remove("--check").returncode, 1)
                self.assertEqual(self.remove().returncode, 1)
                self.assertEqual(service.read_text(), "modified by administrator")
                shutil.copyfile(self.scripts / template, service)
                self.assertEqual(self.remove("--check").returncode, 10)


if __name__ == "__main__":
    unittest.main()
