"""Exercise reversible power changes without touching the host's services."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


HELPER = Path(__file__).resolve().parents[1] / "scripts/auto-cpufreq-power-state.sh"
PPD = "power-profiles-daemon.service"
TUNED = "tuned.service"
TUNED_PPD = "tuned-ppd.service"

SYSTEMCTL = """#!/usr/bin/env python3
import json, os, pathlib, sys
path = pathlib.Path(os.environ['MOCK_STATE'])
data = json.loads(path.read_text())
command, *args = sys.argv[1:]
unit = args[-1]
record = data['units'].get(unit)
data['calls'].append([command, unit])
fail = data.get('fail')
def save():
    path.write_text(json.dumps(data))
if fail == [command, unit]:
    save()
    sys.exit(1)
if command == 'show':
    if record is None:
        print('Id=' + unit, 'LoadState=not-found', 'ActiveState=inactive',
              'UnitFileState=', sep='\\n')
        save()
        sys.exit(1)
    print('Id=' + record.get('id', unit), 'LoadState=' + record['load'],
          'ActiveState=' + record['active'], 'UnitFileState=' + record['file'],
          sep='\\n')
elif command == 'mask':
    record['load'] = record['file'] = 'masked'
elif command == 'unmask':
    record['load'] = 'loaded'
    record['file'] = record['enabled']
elif command == 'stop':
    record['active'] = 'inactive'
elif command == 'start':
    if record['load'] == 'masked':
        save()
        sys.exit(1)
    record['active'] = 'active'
else:
    sys.exit(2)
save()
"""


def unit_state(active="inactive", enabled="enabled", masked=False):
    return {
        "load": "masked" if masked else "loaded",
        "active": active,
        "file": "masked" if masked else enabled,
        "enabled": enabled,
    }


class PowerStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name)
        self.install = self.work / "install"
        self.install.mkdir(mode=0o755)
        self.state_dir = self.install / ".power-state"
        self.config = self.work / "main.conf"
        self.initial_config = "[General]\nExample=true\n[Policy]\n#AutoEnable=true\n\n[Other]\nValue=42\n"
        self.config.write_text(self.initial_config)
        self.config.chmod(0o640)
        self.systemctl_state = self.work / "systemctl-state.json"
        self.systemctl_state.write_text(json.dumps({
            "units": {
                TUNED: unit_state(active="active"),
                TUNED_PPD: unit_state(enabled="disabled"),
                PPD: unit_state(masked=True),
            },
            "calls": [],
        }))
        bin_path = self.work / "bin"
        bin_path.mkdir()
        self.mock_command(bin_path / "systemctl", SYSTEMCTL)
        self.mock_command(bin_path / "ps", '#!/bin/sh\nprintf "%s\\n" "${MOCK_INIT:-systemd}"\n')
        self.mock_command(bin_path / "bluetoothctl", "#!/bin/sh\nexit 0\n")
        self.env = dict(os.environ, PATH=str(bin_path) + os.pathsep + os.environ["PATH"],
                        MOCK_STATE=str(self.systemctl_state))
        # Redirect production constants in a temporary copy, not through
        # environment overrides accepted by a root-run production script.
        uid = str(os.getuid())
        script = (HELPER.read_text()
                  .replace("install_root=/opt/auto-cpufreq", f"install_root={self.install}")
                  .replace("bluetooth_config=/etc/bluetooth/main.conf", f"bluetooth_config={self.config}")
                  .replace('[ "$EUID" = 0 ]', f'[ "$EUID" = {uid} ]')
                  .replace('[ "$(stat -c %u "$install_root")" = 0 ]',
                           f'[ "$(stat -c %u "$install_root")" = {uid} ]')
                  .replace('= 0:700 ]', f'= {uid}:700 ]'))
        self.helper = self.work / "helper.sh"
        self.helper.write_text(script)

    @staticmethod
    def mock_command(path, script):
        path.write_text(script)
        path.chmod(0o755)

    def call_helper(self, action, expected=0):
        proc = subprocess.run(["bash", str(self.helper), action],
                              capture_output=True, text=True, env=self.env)
        self.assertEqual(proc.returncode, expected, proc.stdout + proc.stderr)
        return proc

    def get_state(self):
        return json.loads(self.systemctl_state.read_text())

    def set_failure(self, command=None, unit=None):
        state = self.get_state()
        state["fail"] = [command, unit] if command else None
        self.systemctl_state.write_text(json.dumps(state))

    def test_restore_only_changed_services_and_bluetooth(self):
        initial = self.get_state()["units"]
        self.call_helper("disable")
        state = self.get_state()
        self.assertEqual(state["units"][TUNED]["active"], "inactive")
        self.assertEqual(state["units"][TUNED_PPD]["file"], "masked")
        self.assertIn("AutoEnable=false\n", self.config.read_text())
        self.assertIn("#AutoEnable=true\n", self.config.read_text())
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o640)
        self.call_helper("restore")
        state = self.get_state()
        self.assertEqual(state["units"], initial)
        self.assertEqual([u for cmd, u in state["calls"] if cmd == "start"], [TUNED])
        self.assertNotIn(["unmask", PPD], state["calls"])
        self.assertEqual(self.config.read_text(), self.initial_config)
        self.assertFalse(self.state_dir.exists())

    def test_failed_stop_preserves_record_and_can_restore(self):
        self.set_failure("stop", TUNED)
        self.call_helper("disable", expected=1)
        self.assertTrue((self.state_dir / TUNED).exists())
        self.assertEqual(self.get_state()["units"][TUNED]["file"], "masked")
        self.set_failure()
        self.call_helper("restore")
        self.assertEqual(self.get_state()["units"][TUNED]["file"], "enabled")
        self.assertFalse(self.state_dir.exists())

    def test_failed_restore_is_retryable_and_does_not_double_mask(self):
        self.call_helper("disable")
        self.call_helper("disable", expected=1)
        self.set_failure("start", TUNED)
        self.call_helper("restore", expected=1)
        self.assertTrue((self.state_dir / TUNED).exists())
        self.set_failure()
        self.call_helper("restore")
        self.assertEqual(self.get_state()["units"][TUNED]["active"], "active")
        self.assertFalse(self.state_dir.exists())

    def test_legacy_removal_does_not_guess_service_or_bluetooth_state(self):
        proc = self.call_helper("restore")
        self.assertIn("No recorded power settings", proc.stderr)
        self.assertEqual(self.get_state()["calls"], [])
        self.assertEqual(self.config.read_text(), self.initial_config)

    def test_external_bluetooth_edits_are_not_overwritten(self):
        self.call_helper("disable")
        changed = self.config.read_text().replace("Value=42", "Value=43")
        self.config.write_text(changed)
        proc = self.call_helper("restore")
        self.assertIn("was edited since installation", proc.stderr)
        self.assertEqual(self.config.read_text(), changed)
        self.assertFalse(self.state_dir.exists())

    def test_non_systemd_bluetooth_roundtrip_has_no_systemctl_calls(self):
        self.env["MOCK_INIT"] = "runit"
        self.call_helper("disable")
        self.assertIn("AutoEnable=false\n", self.config.read_text())
        self.call_helper("restore")
        self.assertEqual(self.get_state()["calls"], [])
        self.assertEqual(self.config.read_text(), self.initial_config)

    def test_alias_of_tuned_ppd_is_not_masked_twice(self):
        state = self.get_state()
        state["units"][PPD] = dict(state["units"][TUNED_PPD], id=TUNED_PPD)
        self.systemctl_state.write_text(json.dumps(state))
        self.call_helper("disable")
        self.call_helper("restore")
        calls = self.get_state()["calls"]
        self.assertNotIn(["mask", PPD], calls)
        self.assertEqual(calls.count(["mask", TUNED_PPD]), 1)

    def test_active_orphaned_power_service_refuses_install(self):
        state = self.get_state()
        state["units"][PPD] = dict(unit_state(active="active"), load="not-found")
        self.systemctl_state.write_text(json.dumps(state))
        proc = self.call_helper("disable", expected=1)
        self.assertIn("has no unit file but has not stopped", proc.stderr)
        self.assertEqual(self.get_state()["calls"], [["show", PPD]])
        self.call_helper("restore")
        self.assertFalse(self.state_dir.exists())

    def test_empty_state_distinguishes_new_install_from_legacy(self):
        self.systemctl_state.write_text(json.dumps({"units": {}, "calls": []}))
        self.config.write_text("[Policy]\nAutoEnable=false\n")
        self.call_helper("disable")
        self.assertTrue(self.state_dir.is_dir())
        self.assertEqual(list(self.state_dir.iterdir()), [])
        proc = self.call_helper("restore")
        self.assertNotIn("No recorded power settings", proc.stderr)
        self.assertFalse(self.state_dir.exists())

    def test_insecure_state_is_refused(self):
        self.state_dir.mkdir(mode=0o777)
        self.state_dir.chmod(0o777)
        self.call_helper("restore", expected=1)
        self.call_helper("disable", expected=1)
        self.assertEqual(self.get_state()["calls"], [])


if __name__ == "__main__":
    unittest.main()
