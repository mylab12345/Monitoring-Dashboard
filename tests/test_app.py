#!/usr/bin/env python3
"""
Monitoring regression tests (stdlib unittest only — no extra dependencies).

Run:  python3 -m unittest discover -s tests -v
  or: bash tests/run_all.sh

Covers every important bug fixed during the audit:
  * rate limiter no longer throttles the dashboard's own polling (was 429)
  * optional token authentication (401 without, 200 with)
  * privileged endpoints are rate-limited and validated
  * command-injection / input-validation rejections
  * security headers + JSON error handlers
  * privileged helper argument validation
  * repo-name consistency (README/install.sh/update.sh use the real
    "mylab12345/Monitoring-Dashboard", not "Montoring" or the 404-ing
    truncated "mylab12345/Monitoring")
  * frontend integrity (all inline handlers defined, spinRefresh present,
    every /api/ request goes through the authenticated fetch helpers)
  * uninstaller removes the desktop launcher
"""
import json
import os
import re
import subprocess
import sys
import unittest
from unittest.mock import patch

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
os.environ.setdefault("MONITORING_HOME", REPO)
# Keep the test run hermetic: the SQLite store must not mix test audit/alert
# rows into a developer's runtime database.
os.environ.setdefault("MONITORING_DB",
                      os.path.join(REPO, "data", f"test-{os.getpid()}.db"))

try:
    import app as app_mod
except Exception as exc:  # pragma: no cover
    app_mod = None
    IMPORT_ERROR = str(exc)
else:
    IMPORT_ERROR = None

# app.py catches missing flask/psutil and leaves `app` as None (the import
# itself still succeeds). The Flask-backed tests must be skipped in BOTH cases
# so a dependency-less checkout reports clean skips instead of setUpClass
# errors / AttributeError: 'NoneType' has no attribute 'test_client'.
APP_AVAILABLE = app_mod is not None and getattr(app_mod, "app", None) is not None
SKIP_REASON = "flask/psutil not available: {}".format(
    IMPORT_ERROR or getattr(app_mod, "IMPORT_ERROR", None) or "app failed to initialise")


@unittest.skipIf(not APP_AVAILABLE, SKIP_REASON)
class ApiBaseline(unittest.TestCase):
    """All read endpoints must answer 200 (the dashboard depends on them)."""

    @classmethod
    def setUpClass(cls):
        cls.client = app_mod.app.test_client()

    def _get(self, path):
        r = self.client.get(path)
        self.assertEqual(r.status_code, 200, f"{path} -> {r.status_code} {r.get_data()[:200]!r}")
        return r

    def test_index_page(self):
        html = self._get("/").get_data(as_text=True)
        self.assertIn("Monitoring", html)
        # The app script is now served as separate static/js/*.js files rather
        # than an inline <script> block.
        self.assertIn("/static/js/core.js", html)
        self.assertIn("/static/js/bootstrap.js", html)

    def test_read_endpoints(self):
        for path in ("/api/health", "/api/version", "/api/status", "/api/systeminfo",
                     "/api/history", "/api/processes", "/api/services", "/api/disks",
                     "/api/network", "/api/ports", "/api/logs", "/api/checks",
                     "/api/troubleshooting", "/api/privileges", "/api/self-repair",
                     "/api/maintain", "/api/app-update"):
            r = self._get(path)
            json.loads(r.get_data())

    def test_404_json(self):
        r = self.client.get("/api/definitely-not-a-route")
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.get_json()["error"], "not found")

    def test_405_json(self):
        r = self.client.post("/api/status")
        self.assertEqual(r.status_code, 405)
        self.assertEqual(r.get_json()["error"], "method not allowed")

    def test_security_headers(self):
        r = self.client.get("/api/version")
        self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(r.headers.get("X-Frame-Options"), "SAMEORIGIN")
        self.assertEqual(r.headers.get("Referrer-Policy"), "no-referrer")


@unittest.skipIf(not APP_AVAILABLE, SKIP_REASON)
class RateLimitRegression(unittest.TestCase):
    """The dashboard polls /api/status every few seconds; the old global
    '50 per hour' default throttled it (reproduced: 70 calls -> 20x 429)."""

    @classmethod
    def setUpClass(cls):
        cls.client = app_mod.app.test_client()

    def test_status_survives_polling(self):
        codes = [self.client.get("/api/status").status_code for _ in range(70)]
        self.assertNotIn(429, codes, f"/api/status got throttled: {codes.count(429)}x 429")


@unittest.skipIf(not APP_AVAILABLE, SKIP_REASON)
class InputValidation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = app_mod.app.test_client()

    def test_kill_rejects_init(self):
        r = self.client.post("/api/process/kill", json={"pid": 1})
        self.assertEqual(r.status_code, 400)

    def test_kill_rejects_garbage(self):
        for pid in ("abc", -5, 0, 2000001, None):
            r = self.client.post("/api/process/kill", json={"pid": pid})
            self.assertEqual(r.status_code, 400, f"pid={pid!r}")

    def test_service_action_validation(self):
        r = self.client.post("/api/service/action", json={"name": "x;rm -rf /", "action": "restart"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/service/action", json={"name": "sshd.service", "action": "pwn"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/service/action", json={"name": "-oProxyCommand=x", "action": "start"})
        self.assertEqual(r.status_code, 400)

    def test_vm_action_validation(self):
        r = self.client.post("/api/vm/action", json={"name": "$(touch /tmp/x)", "action": "start"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/vm/action", json={"name": "vm1", "action": "explode"})
        self.assertEqual(r.status_code, 400)

    def test_vm_resize_validation(self):
        base = {"name": "x;rm -rf /", "disk_path": "/etc/passwd", "new_size_gb": 5}
        r = self.client.post("/api/vm_resize", json=base)
        self.assertEqual(r.status_code, 400)
        good = {"name": "vm1", "disk_path": "/var/lib/libvirt/images/vm1.qcow2"}
        for size in (0, -3, 10001, "abc"):
            r = self.client.post("/api/vm_resize", json={**good, "new_size_gb": size})
            self.assertEqual(r.status_code, 400, f"size={size!r}")

    def test_vm_config_validation(self):
        r = self.client.post("/api/vm_config", json={})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/vm_config", json={"name": ""})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/vm_config", json={"name": "$(id)"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/vm_config", json={"name": "vm1"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/vm_config", json={"name": "vm1", "vcpus": 0})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/vm_config", json={"name": "vm1", "vcpus": 300})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/vm_config", json={"name": "vm1", "ram_gb": 0})
        self.assertEqual(r.status_code, 400)
        # The VM tab offers fractional GB values for small guests. Validation
        # must accept the documented 0.25 GB minimum rather than int("0.25").
        with patch("monitor.vms.run_privileged", return_value=(0, "ok", "")), \
             patch("monitor.vms.run", return_value=(0, "", "")):
            r = self.client.post("/api/vm_config", json={"name": "vm1", "ram_gb": 0.25})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["ram_gb"], 0.25)

    def test_fix_unknown_action(self):
        """Unknown actions must be a hard 400 with an `error` key.

        Regression: this used to return 200 {"result": "Unknown action"}, and
        the UI only inspects `error` — so a privileged maintenance action that
        never ran was reported to the user as "Completed" and written to the
        audit trail as a success.
        """
        r = self.client.post("/api/fix", json={"action": "bogus"})
        self.assertEqual(r.status_code, 400)
        body = r.get_json()
        self.assertIn("error", body)
        self.assertNotIn("result", body)
        self.assertIn("Unknown action", body["error"])

    def test_fix_rejects_missing_action(self):
        r = self.client.post("/api/fix", json={})
        self.assertEqual(r.status_code, 400)
        self.assertIn("error", r.get_json())

    def test_fix_vacuum_journal_alias(self):
        """The Overview "Vacuum Journal" button must map to a real action.

        It posted `vacuum-journal`, which the server did not implement.
        """
        from monitor import packages as _a
        self.assertEqual(_a.FIX_ALIASES.get("vacuum-journal"), "clear-logs")
        self.assertIn("clear-logs", _a.FIX_ACTIONS)
        r = self.client.post("/api/fix", json={"action": "vacuum-journal"})
        self.assertNotEqual(r.status_code, 400)
        self.assertNotIn("Unknown action", json.dumps(r.get_json()))

    def test_fix_all_empty_scan(self):
        r = self.client.post("/api/troubleshooting/fix-all", json={})
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertIn("skipped", body)

    def test_verify_unknown_issue(self):
        r = self.client.post("/api/troubleshooting/verify", json={"issue_ids": ["does-not-exist"]})
        self.assertEqual(r.status_code, 200)
        self.assertIn("does-not-exist", r.get_json()["results"])

    def test_logs_params_bounded(self):
        r = self.client.get("/api/logs?lines=99999&prio=999&grep=../../etc/passwd")
        self.assertEqual(r.status_code, 200)


@unittest.skipIf(not APP_AVAILABLE, SKIP_REASON)
class MaintenanceBackend(unittest.TestCase):
    """Maintenance must use the package helper and report real outcomes."""

    @classmethod
    def setUpClass(cls):
        cls.client = app_mod.app.test_client()

    def test_failed_package_helper_is_not_reported_as_success(self):
        from monitor import fixes
        with patch.object(fixes, "_pkg_manager", return_value="apt"), \
             patch.object(fixes, "run_privileged", return_value=(30, "", "read-only")):
            response = self.client.post("/api/fix", json={"action": "upgrade"})
        self.assertEqual(response.status_code, 500)
        body = response.get_json()
        self.assertEqual(body["exit_code"], 30)
        self.assertIn("read-only", body["error"])
        self.assertNotIn("result", body)

    def test_fix_broken_has_a_command_for_every_supported_manager(self):
        from monitor import packages
        for manager in ("apt", "dnf", "yum", "zypper", "pacman", "apk"):
            self.assertEqual(
                packages.FIX_COMMANDS[manager]["fix-broken"][0],
                "monitoring-package",
            )
            self.assertEqual(
                packages.FIX_COMMANDS[manager]["fix-broken"][2],
                manager,
            )

    def test_full_upgrade_has_a_command_for_every_supported_manager(self):
        """The System & Kernel tool's full upgrade must work on every distro."""
        from monitor import packages
        self.assertIn("full-upgrade", packages.FIX_ACTIONS)
        self.assertEqual(packages.FIX_ALIASES.get("system-upgrade"),
                         "full-upgrade")
        for manager in ("apt", "dnf", "yum", "zypper", "pacman", "apk"):
            cmd = packages.FIX_COMMANDS[manager]["full-upgrade"]
            self.assertEqual(cmd[0], "monitoring-package")
            self.assertEqual(cmd[2], manager)
            self.assertEqual(cmd[4], "full-upgrade")

    def test_full_upgrade_runs_refresh_then_upgrade_on_apt(self):
        from monitor import fixes
        calls = []

        def fake_run_privileged(helper, args=None, timeout=60):
            calls.append(list(args or []))
            return (0, "ok", "")

        with patch.object(fixes, "run_privileged", side_effect=fake_run_privileged), \
             patch.object(fixes, "_pkg_manager", return_value="apt"):
            response = self.client.post("/api/fix", json={"action": "full-upgrade"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(calls, [["--manager", "apt", "--action", "update"],
                                 ["--manager", "apt", "--action", "full-upgrade"]])

    def test_full_upgrade_uses_upgrade_command_on_dnf(self):
        from monitor import fixes
        calls = []

        def fake_run_privileged(helper, args=None, timeout=60):
            calls.append(list(args or []))
            return (0, "ok", "")

        with patch.object(fixes, "run_privileged", side_effect=fake_run_privileged), \
             patch.object(fixes, "_pkg_manager", return_value="dnf"):
            response = self.client.post("/api/fix", json={"action": "full-upgrade"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(calls, [["--manager", "dnf", "--action", "upgrade"]])

    def test_maintain_mutation_validation(self):
        """System & Kernel endpoints must validate input and degrade honestly."""
        r = self.client.post("/api/maintain/perf", json={"profile": "turbo"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("error", r.get_json())
        r = self.client.post("/api/maintain/perf",
                             json={"profile": "balanced", "swappiness": 999})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/maintain/perf",
                             json={"profile": "balanced", "iosched": "$(rm)"})
        self.assertEqual(r.status_code, 400)
        # Without the installed helper the endpoints must say so (503), never
        # report success. Patch the helper lookup so the test is independent
        # of whether helpers happen to be installed on this host.
        from monitor import maintain as maintain_mod
        with patch.object(maintain_mod, "_helper_path",
                          return_value="/nonexistent/monitoring-maintain"):
            r = self.client.post("/api/maintain/repair", json={})
            self.assertEqual(r.status_code, 503)
        with patch.object(maintain_mod, "_helper_path",
                          return_value="/nonexistent/monitoring-perf"):
            r = self.client.post("/api/maintain/perf", json={"profile": "balanced"})
            self.assertEqual(r.status_code, 503)
        with patch.object(maintain_mod, "_helper_path",
                          return_value="/nonexistent/monitoring-maintain"):
            r = self.client.post("/api/maintain/fix-all", json={})
            self.assertEqual(r.status_code, 503)
        with patch.object(maintain_mod, "_helper_path",
                          return_value="/nonexistent/monitoring-self-update"):
            r = self.client.post("/api/app-update/run", json={})
            self.assertEqual(r.status_code, 503)

    def test_app_update_run_validation(self):
        """Dashboard self-update endpoint: invalid branches are rejected and
        the route is strictly rate-limited (1 per minute, fresh process)."""
        code = (
            "import app as app_mod;\n"
            "c = app_mod.app.test_client();\n"
            "r1 = c.post('/api/app-update/run', json={'branch': '$(rm -rf /)'});\n"
            "r2 = c.post('/api/app-update/run', json={'branch': 'a b'});\n"
            "print(r1.status_code, r2.status_code)\n"
        )
        out = subprocess.run([sys.executable, "-c", code], capture_output=True,
                             text=True, timeout=60,
                             env=dict(os.environ, MONITORING_HOME=REPO))
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.split(), ["400", "429"])

    def test_maintain_fix_all_passes_flags_to_helper(self):
        """fix-all must forward the exact flags to the whitelisted helper."""
        from monitor import maintain as maintain_mod
        calls = []

        def fake_run_privileged(helper, args=None, timeout=60):
            calls.append(list(args or []))
            return 0, "[ok] package-db\n[ok] fix-all completed", ""

        with patch.object(maintain_mod, "_helper_path",
                          return_value=os.path.join(REPO, "privileged",
                                                    "monitoring-maintain")), \
             patch.object(maintain_mod, "run_privileged", side_effect=fake_run_privileged):
            r = self.client.post("/api/maintain/fix-all",
                                 json={"force_initramfs": True, "no_upgrade": True})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(calls, [["--fix-all", "--force-initramfs", "--no-upgrade"]])
        self.assertIn("fix-all", r.get_json()["action"])

    def test_readonly_78_triggers_auto_repair(self):
        """Exit 78 (read-only service mount namespace) must auto-repair and
        tell the UI to retry — not just fail."""
        from monitor import fixes
        with patch.object(fixes, "_pkg_manager", return_value="apt"), \
             patch.object(fixes, "run_privileged",
                          return_value=(78, "", "monitoring-package: required "
                                                "filesystem is read-only: "
                                                "/usr, /etc, /boot\n"
                                                "ReadWritePaths guidance…")), \
             patch.object(fixes, "auto_repair_readonly",
                          return_value=(True, "repair scheduled")):
            r = self.client.post("/api/fix", json={"action": "upgrade"})
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertTrue(body["read_only_mount"])
        self.assertTrue(body["repair_scheduled"])
        self.assertEqual(body["exit_code"], 78)
        self.assertIn("read-only", body["error"])
        self.assertNotIn("result", body)  # the action did not run yet

    def test_readonly_78_without_repair_stays_500(self):
        """When the self-repair helper cannot run, the failure must stay a
        real 500 with the reason attached."""
        from monitor import fixes
        with patch.object(fixes, "_pkg_manager", return_value="apt"), \
             patch.object(fixes, "run_privileged",
                          return_value=(78, "", "required filesystem is "
                                                "read-only: /usr")), \
             patch.object(fixes, "auto_repair_readonly",
                          return_value=(False, "helper is not installed")):
            r = self.client.post("/api/fix", json={"action": "autoremove"})
        self.assertEqual(r.status_code, 500)
        body = r.get_json()
        self.assertTrue(body["read_only_mount"])
        self.assertFalse(body.get("repair_scheduled"))
        self.assertEqual(body["repair_error"], "helper is not installed")

    def test_maintain_repair_78_auto_repair(self):
        """System & Kernel repair returning 78 must auto-repair the unit."""
        from monitor import maintain as maintain_mod
        with patch.object(maintain_mod, "_helper_path",
                          return_value=os.path.join(REPO, "privileged",
                                                    "monitoring-maintain")), \
             patch.object(maintain_mod, "run_privileged",
                          return_value=(78, "", "[fail] package-db: package "
                                                "paths are read-only")), \
             patch.object(maintain_mod, "auto_repair_readonly",
                          return_value=(True, "repair scheduled")):
            r = self.client.post("/api/maintain/repair", json={})
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertTrue(body["repair_scheduled"])
        self.assertTrue(body["read_only_mount"])

    def test_fix_all_marks_exit78_and_repairs(self):
        """Diagnostics fix-all must record exit 78 and auto-repair."""
        from monitor import diagnostics as diag
        issues = {"issues": {
            "critical": [{"id": "x1", "fix": "fix-broken-packages",
                          "name": "broken", "detail": "", "category": "Packages",
                          "severity": "critical"}],
            "warnings": [], "info": []}, "score": 50}

        def fake_run_privileged(name, args=None, timeout=60):
            if name == "monitoring-package":
                return (78, "", "monitoring-package: required filesystem is "
                                "read-only: /usr, /etc")
            return (0, "", "")

        with patch.object(diag, "_diag_scan", return_value=issues), \
             patch.object(diag, "_pkg_manager", return_value="apt"), \
             patch.object(diag, "run_privileged", side_effect=fake_run_privileged), \
             patch.object(diag, "auto_repair_readonly",
                          return_value=(True, "repair scheduled")):
            r = self.client.post("/api/troubleshooting/fix-all",
                                 json={"fixes": ["fix-broken-packages"]})
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertTrue(body["repair_scheduled"])
        self.assertEqual(body["failed"][0]["exit_code"], 78)
        self.assertIn("read-only", body["failed"][0]["output"])

    def test_output_keeps_head_on_truncation(self):
        """Long helper output must keep the diagnostic FIRST lines."""
        from monitor import fixes
        head = "monitoring-package: required filesystem is read-only: /usr"
        text = head + "\n" + "padding " * 300
        out = fixes._output("", text)
        self.assertIn("read-only", out.splitlines()[0])
        self.assertIn("[truncated]", out)
        self.assertLessEqual(len(out), 510)

    def test_dpkg_audit_detects_half_installed_output_without_error_word(self):
        from monitor import packages
        with patch.object(packages, "which", return_value=True), \
             patch.object(packages, "run", return_value=(0, "coreutils\n  half-installed", "")):
            available, healthy, detail = packages._dpkg_audit()
        self.assertTrue(available)
        self.assertFalse(healthy)
        self.assertIn("half-installed", detail)


@unittest.skipIf(not APP_AVAILABLE, SKIP_REASON)
class TokenAuth(unittest.TestCase):
    """MONITORING_TOKEN gates every /api route (tested in a fresh interpreter
    because the token is read at import time)."""

    def _run(self, env_extra):
        code = (
            "import app; c = app.app.test_client();\n"
            "print('noauth', c.get('/api/status').status_code);\n"
            "print('withauth', c.get('/api/status', headers={'Authorization':'Bearer secret-token'}).status_code);\n"
            "print('wrong', c.get('/api/status', headers={'Authorization':'Bearer nope'}).status_code);\n"
            "print('header', c.get('/api/status', headers={'X-Monitoring-Token':'secret-token'}).status_code);\n"
            "print('page', c.get('/').status_code);\n"
        )
        env = dict(os.environ, MONITORING_HOME=REPO, **env_extra)
        out = subprocess.run([sys.executable, "-c", code], capture_output=True,
                             text=True, timeout=60, env=env)
        self.assertEqual(out.returncode, 0, out.stderr)
        lines = dict(l.split() for l in out.stdout.splitlines())
        return lines

    def test_token_gates_api(self):
        lines = self._run({"MONITORING_TOKEN": "secret-token"})
        self.assertEqual(lines["noauth"], "401")
        self.assertEqual(lines["wrong"], "401")
        self.assertEqual(lines["withauth"], "200")
        self.assertEqual(lines["header"], "200")
        self.assertEqual(lines["page"], "200")  # UI shell stays loadable

    def test_no_token_no_auth(self):
        lines = self._run({})
        self.assertEqual(lines["noauth"], "200")

    def test_mutation_rate_limits(self):
        """Privileged endpoints keep strict per-route limits (fresh process)."""
        code = (
            "import app; c = app.app.test_client();\n"
            "codes = [c.post('/api/fix', json={'action':'bogus'}).status_code for _ in range(12)];\n"
            "print(codes.count(429), 'of', len(codes), 'throttled')\n"
        )
        out = subprocess.run([sys.executable, "-c", code], capture_output=True,
                             text=True, timeout=60,
                             env=dict(os.environ, MONITORING_HOME=REPO))
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("of 12 throttled", out.stdout)
        n = int(out.stdout.split()[0])
        self.assertGreaterEqual(n, 2, "api/fix should be rate-limited")


class HelperValidation(unittest.TestCase):
    """Each privileged helper must refuse bad input before touching anything."""

    def _helper(self, name, *args):
        path = os.path.join(REPO, "privileged", name)
        return subprocess.run([sys.executable, path] + list(args),
                              capture_output=True, text=True, timeout=30)

    def test_kill_bounds(self):
        self.assertEqual(self._helper("monitoring-kill", "1").returncode, 2)
        self.assertEqual(self._helper("monitoring-kill", "1", "--force").returncode, 2)
        self.assertEqual(self._helper("monitoring-kill", "abc").returncode, 2)
        self.assertEqual(self._helper("monitoring-kill", "5", "6").returncode, 2)

    def test_systemctl_validation(self):
        self.assertEqual(self._helper("monitoring-systemctl", "restart", "-oProxy=x").returncode, 2)
        self.assertEqual(self._helper("monitoring-systemctl", "hack", "sshd").returncode, 2)
        self.assertEqual(self._helper("monitoring-systemctl", "restart").returncode, 2)

    def test_vm_validation(self):
        self.assertEqual(self._helper("monitoring-vm", "start", "$(id)").returncode, 2)
        self.assertEqual(self._helper("monitoring-vm", "fly", "vm1").returncode, 2)

    def test_qemu_validation(self):
        # disk not attached to domain -> helper refuses without touching qemu
        r = self._helper("monitoring-qemu", "resize", "vm1", "/etc/passwd", "40")
        self.assertEqual(r.returncode, 2)
        r = self._helper("monitoring-qemu", "resize", "vm1", "/var/lib/libvirt/images/vm1.qcow2", "0")
        self.assertEqual(r.returncode, 2)

    def test_vm_config_validation(self):
        self.assertEqual(self._helper("monitoring-vm-config").returncode, 2)
        self.assertEqual(self._helper("monitoring-vm-config", "setvcpus").returncode, 2)
        self.assertEqual(self._helper("monitoring-vm-config", "setvcpus", "vm1").returncode, 2)
        self.assertEqual(self._helper("monitoring-vm-config", "bogus", "vm1", "2").returncode, 2)
        self.assertEqual(self._helper("monitoring-vm-config", "setvcpus", "$(id)", "2").returncode, 2)
        self.assertEqual(self._helper("monitoring-vm-config", "setvcpus", "vm1", "abc").returncode, 2)
        self.assertEqual(self._helper("monitoring-vm-config", "setvcpus", "vm1", "-1").returncode, 2)
        self.assertEqual(self._helper("monitoring-vm-config", "setvcpus", "vm1", "2", "--bogus").returncode, 2)

    def test_vm_config_accepts_dashboard_ram_range(self):
        # The dashboard allows up to 10240 GB (monitor/vms.py); the helper
        # takes KiB, so multi-GB values must pass *validation*. Without virsh
        # this fails later with 127, on a libvirt host with a virsh error —
        # but it must never be rejected with 2 ("value out of range").
        r = self._helper("monitoring-vm-config", "setmem", "vm1", "33554432", "--config")
        self.assertNotEqual(r.returncode, 2, r.stderr)
        r = self._helper("monitoring-vm-config", "setmem", "vm1", "10737418240", "--config")
        self.assertNotEqual(r.returncode, 2, r.stderr)

    def test_systemctl_reset_failed_with_unit(self):
        # reset-failed accepts an optional unit; a bad unit must be rejected
        # before systemctl is touched (it used to be silently ignored while
        # ALL failed units were reset).
        self.assertEqual(self._helper("monitoring-systemctl", "reset-failed", "$(id)").returncode, 2)
        self.assertEqual(self._helper("monitoring-systemctl", "reset-failed", "-oProxy=x").returncode, 2)

    def test_package_validation(self):
        self.assertEqual(self._helper("monitoring-package", "--manager", "evil", "--action", "update").returncode, 2)
        self.assertEqual(self._helper("monitoring-package", "--manager", "apt", "--action", "explode").returncode, 2)
        self.assertEqual(self._helper("monitoring-package", "apt", "update").returncode, 2)
        self.assertEqual(self._helper("monitoring-package", "--manager", "apt", "--action", "full-upgrade", "--check").returncode, 0)

    def test_maintain_validation(self):
        self.assertEqual(self._helper("monitoring-maintain", "--bogus").returncode, 2)
        self.assertEqual(self._helper("monitoring-maintain").returncode, 2)
        self.assertEqual(self._helper("monitoring-maintain", "--repair", "--extra").returncode, 2)
        self.assertEqual(self._helper("monitoring-maintain", "--check", "extra").returncode, 2)
        self.assertEqual(self._helper("monitoring-maintain", "--fix-all", "--extra").returncode, 2)
        self.assertEqual(self._helper("monitoring-maintain", "--fix-all", "--force-initramfs", "--no-upgrade", "x").returncode, 2)
        self.assertEqual(self._helper("monitoring-maintain", "--fix-all", "--bogus", "--no-upgrade").returncode, 2)

    def test_self_update_validation(self):
        self.assertEqual(self._helper("monitoring-self-update", "--bogus").returncode, 2)
        self.assertEqual(self._helper("monitoring-self-update").returncode, 2)
        self.assertEqual(self._helper("monitoring-self-update", "--update", "--branch", "$(id)").returncode, 2)
        self.assertEqual(self._helper("monitoring-self-update", "--update", "--branch", "a/b").returncode, 2)
        self.assertEqual(self._helper("monitoring-self-update", "--update", "--extra").returncode, 2)
        self.assertEqual(self._helper("monitoring-self-update", "--update", "--branch").returncode, 2)
        # --check is read-only and must always answer (exit 0), even offline.
        r = self._helper("monitoring-self-update", "--check")
        self.assertEqual(r.returncode, 0)
        self.assertIn("installed", r.stdout)
        self.assertIn("available", r.stdout)

    def test_perf_validation(self):
        self.assertEqual(self._helper("monitoring-perf", "--bogus").returncode, 2)
        self.assertEqual(self._helper("monitoring-perf", "--apply", "--profile", "turbo").returncode, 2)
        self.assertEqual(self._helper("monitoring-perf", "--apply", "--profile", "balanced", "--swappiness", "abc").returncode, 2)
        self.assertEqual(self._helper("monitoring-perf", "--apply", "--profile", "balanced", "--swappiness", "101").returncode, 2)
        self.assertEqual(self._helper("monitoring-perf", "--apply", "--profile", "balanced", "--iosched", "$(touch /tmp/x)").returncode, 2)
        self.assertEqual(self._helper("monitoring-perf", "--apply", "--profile", "balanced", "--extra", "x").returncode, 2)

    def test_clean_logs_range(self):
        self.assertEqual(self._helper("monitoring-clean-old-logs", "--min-age-days", "-5").returncode, 2)
        self.assertEqual(self._helper("monitoring-clean-old-logs", "--min-age-days", "99999").returncode, 2)
        self.assertEqual(self._helper("monitoring-clean-old-logs", "--bogus").returncode, 2)

    def test_journal_vacuum_no_args(self):
        self.assertEqual(self._helper("monitoring-journal-vacuum", "extra").returncode, 2)

    def test_zombie_clean_no_args(self):
        self.assertEqual(self._helper("monitoring-zombie-clean", "extra").returncode, 2)

    def test_self_repair_validation(self):
        self.assertEqual(self._helper("monitoring-self-repair", "--apply", "extra").returncode, 2)
        self.assertEqual(self._helper("monitoring-self-repair", "--bogus").returncode, 2)
        self.assertEqual(self._helper("monitoring-self-repair").returncode, 2)

    def test_nice_validation(self):
        self.assertEqual(self._helper("monitoring-nice", "renice", "1", "5").returncode, 2)   # pid 1
        self.assertEqual(self._helper("monitoring-nice", "renice", "abc", "5").returncode, 2)
        self.assertEqual(self._helper("monitoring-nice", "renice", "50", "99").returncode, 2)  # nice range
        self.assertEqual(self._helper("monitoring-nice", "explode", "50", "5").returncode, 2)
        self.assertEqual(self._helper("monitoring-nice", "affinity", "50", "$(id)").returncode, 2)
        self.assertEqual(self._helper("monitoring-nice", "affinity", "50", "1;rm -rf /").returncode, 2)
        self.assertEqual(self._helper("monitoring-nice", "renice", "50").returncode, 2)
        self.assertEqual(self._helper("monitoring-nice", "--check", "extra").returncode, 2)

    def test_smart_validation(self):
        self.assertEqual(self._helper("monitoring-smart", "health", "/etc/passwd").returncode, 2)
        self.assertEqual(self._helper("monitoring-smart", "health", "sda;id").returncode, 2)
        self.assertEqual(self._helper("monitoring-smart", "explode", "sda").returncode, 2)
        self.assertEqual(self._helper("monitoring-smart", "health").returncode, 2)
        self.assertEqual(self._helper("monitoring-smart", "health", "../../../etc/shadow").returncode, 2)

    def test_sysctl_validation(self):
        self.assertEqual(self._helper("monitoring-sysctl", "--bogus").returncode, 2)
        self.assertEqual(self._helper("monitoring-sysctl", "--apply", "--profile", "turbo").returncode, 2)
        self.assertEqual(self._helper("monitoring-sysctl", "--apply").returncode, 2)
        self.assertEqual(self._helper("monitoring-sysctl", "--apply", "--extra").returncode, 2)
        self.assertEqual(self._helper("monitoring-sysctl", "--check", "extra").returncode, 2)

    def test_rc_validation(self):
        self.assertEqual(self._helper("monitoring-rc", "start", "$(id)").returncode, 2)
        self.assertEqual(self._helper("monitoring-rc", "explode", "sshd").returncode, 2)
        self.assertEqual(self._helper("monitoring-rc", "add", "sshd", "evilrunlevel").returncode, 2)
        self.assertEqual(self._helper("monitoring-rc", "add", "-oProxy=x", "default").returncode, 2)
        self.assertEqual(self._helper("monitoring-rc", "start").returncode, 2)

    def test_snap_validation(self):
        self.assertEqual(self._helper("monitoring-snap", "create", "--label", "bad label!").returncode, 2)
        self.assertEqual(self._helper("monitoring-snap", "create", "--label", "$(id)").returncode, 2)
        self.assertEqual(self._helper("monitoring-snap", "explode").returncode, 2)
        self.assertEqual(self._helper("monitoring-snap", "create", "--label").returncode, 2)

    def test_all_helpers_check(self):
        for name in ("monitoring-systemctl", "monitoring-self-repair", "monitoring-package",
                     "monitoring-maintain", "monitoring-perf", "monitoring-self-update",
                     "monitoring-journal-vacuum", "monitoring-clean-old-logs",
                     "monitoring-vm", "monitoring-vm-config", "monitoring-qemu",
                     "monitoring-kill", "monitoring-zombie-clean",
                     "monitoring-privilege-check", "monitoring-nice", "monitoring-smart",
                     "monitoring-sysctl", "monitoring-rc", "monitoring-snap"):
            r = self._helper(name, "--check")
            self.assertEqual(r.returncode, 0, f"{name} --check failed: {r.stderr}")


class SudoersCoverage(unittest.TestCase):
    """The sudoers fragment grants the monitoring account only the
    least-privilege helper whitelist by default (operator-selected
    profile); the unrestricted full-access grant is preserved as a
    commented opt-in. The dashboard still routes its own operations
    through the validated helpers in monitor/commands.PRIVILEGED_HELPERS
    — reinforced at the sudo layer by the whitelist — pinned separately
    below so the three lists (allowlist, helpers, privilege report)
    cannot drift apart.
    """

    def test_sudoers_grants_least_privilege_whitelist_only(self):
        from monitor.commands import PRIVILEGED_HELPERS
        with open(os.path.join(REPO, "sudoers", "monitoring")) as fh:
            lines = [l.strip() for l in fh if l.strip() and not l.strip().startswith("#")]
        expected = [f"monitoring ALL=(root) NOPASSWD: /usr/local/lib/monitoring/{helper}"
                    for helper in PRIVILEGED_HELPERS]
        # PRIVILEGED_HELPERS order is not guaranteed (set-derived), so
        # compare as sets and separately pin count/no-duplicates.
        self.assertEqual(
            sorted(lines),
            sorted(expected),
            "sudoers/monitoring must contain exactly the least-privilege "
            "helper whitelist as its active rules (no NOPASSWD: ALL)")
        self.assertEqual(len(lines), len(set(lines)),
                         "sudoers/monitoring has duplicate active rules")

    def test_least_privilege_whitelist_is_complete(self):
        from monitor.commands import PRIVILEGED_HELPERS
        with open(os.path.join(REPO, "sudoers", "monitoring")) as fh:
            text = fh.read()
        for helper in PRIVILEGED_HELPERS:
            self.assertIn(
                f"monitoring ALL=(root) NOPASSWD: /usr/local/lib/monitoring/{helper}",
                text,
                f"sudoers/monitoring is missing a grant for {helper}")
        self.assertIn(
            "# monitoring ALL=(ALL:ALL) NOPASSWD: ALL",
            text,
            "full-access grant must be preserved as a commented opt-in")

    def test_privilege_check_helper_lists_all_helpers(self):
        import importlib.machinery
        import importlib.util
        path = os.path.join(REPO, "privileged", "monitoring-privilege-check")
        loader = importlib.machinery.SourceFileLoader("monitoring_privilege_check", path)
        spec = importlib.util.spec_from_loader("monitoring_privilege_check", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        from monitor.commands import PRIVILEGED_HELPERS
        self.assertEqual(set(mod.HELPERS), set(PRIVILEGED_HELPERS))


class SudoFullAccessDetection(unittest.TestCase):
    """_parse_sudo_list_output must recognise the full-access grant
    (NOPASSWD: ALL) without false positives from absolute-path helper
    listings or look-alike command names."""

    def _parse(self, text):
        from monitor.commands import _parse_sudo_list_output
        return _parse_sudo_list_output(text)

    def test_full_access_listing(self):
        self.assertTrue(self._parse(
            "User monitoring may run the following commands on host:\n"
            "    (ALL : ALL) NOPASSWD: ALL\n"))

    def test_full_access_plain_runas(self):
        self.assertTrue(self._parse(
            "User monitoring may run the following commands on host:\n"
            "    (ALL) NOPASSWD: ALL\n"))

    def test_full_access_among_other_commands(self):
        self.assertTrue(self._parse("    (root) NOPASSWD: ALL, /bin/ls"))

    def test_helper_whitelist_is_not_full_access(self):
        self.assertFalse(self._parse(
            "User monitoring may run the following commands on host:\n"
            "    (root) NOPASSWD: /usr/local/lib/monitoring/monitoring-systemctl, "
            "/usr/local/lib/monitoring/monitoring-kill\n"))

    def test_lookalike_names_are_not_full_access(self):
        self.assertFalse(self._parse(
            "    (root) NOPASSWD: /usr/bin/allocate, NOPASSWD: ALLURA\n"))

    def test_empty_and_none(self):
        self.assertFalse(self._parse(""))
        self.assertFalse(self._parse(None))


class SelfRepairUnit(unittest.TestCase):
    """Pure unit-patching logic of the monitoring-self-repair helper.

    The helper must surgically add ReadWritePaths=/usr /etc /boot /efi to the
    installed unit without touching anything else, and its --check must answer
    with a stable JSON contract without mutating the system.
    """

    @classmethod
    def setUpClass(cls):
        import importlib.machinery
        import importlib.util
        path = os.path.join(REPO, "privileged", "monitoring-self-repair")
        loader = importlib.machinery.SourceFileLoader("monitoring_self_repair", path)
        spec = importlib.util.spec_from_loader("monitoring_self_repair", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        cls.mod = mod

    def test_has_rwp_detects_required_paths(self):
        m = self.mod
        good = "[Service]\nProtectSystem=full\nReadWritePaths=/usr /etc /boot /efi\n[Install]\nWantedBy=multi-user.target\n"
        self.assertTrue(m._unit_has_rwp(good))
        self.assertFalse(m._unit_has_rwp("[Service]\nReadWritePaths=/usr /etc\n"))
        # systemd accumulates repeated lines: the union must satisfy all paths.
        self.assertTrue(m._unit_has_rwp("[Service]\nReadWritePaths=/usr /etc\nReadWritePaths=/boot /efi\n"))
        # a commented-out directive does not count
        self.assertFalse(m._unit_has_rwp("[Service]\n# ReadWritePaths=/usr /etc /boot /efi\n"))
        # case-insensitive key, spaces around '='
        self.assertTrue(m._unit_has_rwp("[Service]\nReadWritePaths = /usr /etc /boot /efi\n"))

    def test_insert_rwp_places_directive_and_preserves_content(self):
        m = self.mod
        content = ("[Unit]\nDescription=Monitoring\n[Service]\nUser=monitoring\n"
                   "ProtectSystem=full\nEnvironment=PYTHONDONTWRITEBYTECODE=1\n"
                   "[Install]\nWantedBy=multi-user.target\n")
        patched = m._insert_rwp(content)
        self.assertIsNotNone(patched)
        self.assertIn(m.RWP_DIRECTIVE, patched)
        self.assertTrue(m._unit_has_rwp(patched))
        # operator settings survive the patch untouched
        self.assertIn("User=monitoring", patched)
        self.assertIn("PYTHONDONTWRITEBYTECODE=1", patched)
        self.assertIn("WantedBy=multi-user.target", patched)
        # idempotent
        self.assertEqual(m._insert_rwp(patched), patched)

    def test_has_rwp_accepts_ignore_missing_prefix(self):
        m = self.mod
        self.assertTrue(m._unit_has_rwp("[Service]\nReadWritePaths=/usr /etc -/boot -/efi\n"))
        self.assertFalse(m._unit_needs_patch("[Service]\nReadWritePaths=/usr /etc -/boot -/efi\n"))
        self.assertIn("-/efi", m.RWP_DIRECTIVE)
        self.assertIn("-/boot", m.RWP_DIRECTIVE)

    def test_bare_efi_is_rewritten_to_ignore_missing(self):
        """A bare /efi entry makes the unit fail with 226/NAMESPACE on hosts
        without /efi; the repair must rewrite it and keep other entries."""
        m = self.mod
        content = ("[Unit]\nDescription=x\n[Service]\nExecStart=/opt/monitoring/app.py\n"
                   "ProtectSystem=full\nReadWritePaths=/usr /etc /boot /efi /var/lib/extra\n"
                   "[Install]\nWantedBy=multi-user.target\n")
        self.assertTrue(m._unit_has_rwp(content))
        self.assertTrue(m._unit_needs_patch(content))
        patched = m._insert_rwp(content)
        self.assertIn("ReadWritePaths=/usr /etc -/boot -/efi /var/lib/extra", patched)
        self.assertFalse(m._unit_needs_patch(patched))
        self.assertEqual(m._insert_rwp(patched), patched)
        # [Unit]/[Install] untouched
        self.assertIn("WantedBy=multi-user.target", patched)

    def test_transient_unit_names_are_unique(self):
        import time as _t
        a = self.mod._transient_unit_name()
        _t.sleep(1.1)
        b = self.mod._transient_unit_name()
        self.assertNotEqual(a, b)
        self.assertRegex(a, r"^monitoring-self-repair-apply-\d+-\d+$")

    def test_insert_rwp_without_service_section_refuses(self):
        self.assertIsNone(self.mod._insert_rwp("[Unit]\nDescription=x\n"))

    def test_check_returns_json_contract(self):
        r = subprocess.run(
            [sys.executable, os.path.join(REPO, "privileged", "monitoring-self-repair"), "--check"],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        for key in ("systemd", "systemd_run", "unit_path", "unit_exists",
                    "unit_recognized", "unit_needs_patch", "service_active",
                    "service_stale", "namespace_read_only", "blocked",
                    "actionable", "message"):
            self.assertIn(key, data)
        self.assertIsInstance(data["namespace_read_only"], list)


@unittest.skipIf(not APP_AVAILABLE, SKIP_REASON)
class SelfRepairApi(unittest.TestCase):
    """Dashboard endpoints for the mount-namespace self-repair."""

    @classmethod
    def setUpClass(cls):
        cls.client = app_mod.app.test_client()

    def test_status_endpoint_contract(self):
        r = self.client.get("/api/self-repair")
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        for key in ("helper", "helper_path", "unit_path", "app_read_only_paths",
                    "blocked", "actionable"):
            self.assertIn(key, body)

    def test_apply_requires_installed_helper(self):
        # In the test environment the helper is not installed in the privilege
        # directory, so the mutation must be refused safely, not half-run.
        # (Order-independent: the rate-limit test may already consume the POST
        # budget for this minute, so a 429 is equally acceptable.)
        r = self.client.post("/api/self-repair", json={})
        self.assertIn(r.status_code, (503, 429))
        if r.status_code == 503:
            self.assertIn("error", r.get_json())

    def test_apply_rate_limited(self):
        codes = [self.client.post("/api/self-repair", json={}).status_code
                 for _ in range(7)]
        self.assertGreaterEqual(codes.count(429), 2,
                                "api/self-repair POST should be rate-limited")


class CacheClear(unittest.TestCase):
    """_cache_clear() must drop a cached entry so post-mutation status checks
    (e.g. /api/self-repair after a repair) see fresh data immediately."""

    def test_cache_clear_removes_entry(self):
        from monitor import common
        calls = {"n": 0}

        def fn():
            calls["n"] += 1
            return calls["n"]

        common._cache_clear("test-key")  # idempotent when absent
        self.assertEqual(common._cached("test-key", 30, fn), 1)
        self.assertEqual(common._cached("test-key", 30, fn), 1)  # cached
        common._cache_clear("test-key")
        self.assertEqual(common._cached("test-key", 30, fn), 2)  # recomputed
        common._cache_clear("test-key")  # clearing again must not raise


class RepoConsistency(unittest.TestCase):
    """Docs/scripts must reference the real repo name — the GitHub repository
    is `mylab12345/Monitoring-Dashboard`. Both the `Montoring` typo AND the
    truncated `mylab12345/Monitoring` 404 the documented one-liners and the
    updater's archive download (URLs are case-sensitive and must match the
    real repository name exactly)."""

    # "mylab12345/Monitoring" not immediately followed by "-Dashboard" — i.e.
    # the truncated repo name. The negative lookahead keeps the correct
    # "...Monitoring-Dashboard" reference from matching.
    WRONG_REPO = re.compile(r"mylab12345/Monitoring(?!-Dashboard)")

    def test_repo_name_in_update_sh(self):
        with open(os.path.join(REPO, "update.sh")) as fh:
            txt = fh.read()
        self.assertIn("mylab12345/Monitoring-Dashboard", txt)
        self.assertNotIn("Montoring", txt)
        self.assertNotRegex(txt, self.WRONG_REPO,
                           "update.sh references the wrong/truncated repo name (404s)")

    def test_repo_name_in_readme(self):
        with open(os.path.join(REPO, "README.md")) as fh:
            txt = fh.read()
        self.assertIn("raw.githubusercontent.com/mylab12345/Monitoring-Dashboard", txt)
        self.assertNotIn("Montoring", txt)
        self.assertNotRegex(txt, self.WRONG_REPO,
                           "README references the wrong/truncated repo name (404s)")

    def test_install_sh_repo_name(self):
        with open(os.path.join(REPO, "install.sh")) as fh:
            txt = fh.read()
        self.assertIn('REPO="${REPO:-mylab12345/Monitoring-Dashboard}"', txt)
        self.assertNotIn("Montoring", txt)
        self.assertNotRegex(txt, self.WRONG_REPO,
                           "install.sh references the wrong/truncated repo name (404s)")

    def test_monitoring_service_repo(self):
        with open(os.path.join(REPO, "monitoring.service")) as fh:
            txt = fh.read()
        self.assertIn("https://github.com/mylab12345/Monitoring-Dashboard", txt)
        self.assertNotIn("Montoring", txt)
        self.assertNotRegex(txt, self.WRONG_REPO,
                           "monitoring.service references the wrong/truncated repo name")

    def test_uninstaller_removes_launcher(self):
        with open(os.path.join(REPO, "uninstall.sh")) as fh:
            txt = fh.read()
        self.assertIn("monitoring-app", txt)

    def test_service_hardening_and_nonroot(self):
        with open(os.path.join(REPO, "monitoring.service")) as fh:
            txt = fh.read()
        self.assertIn("User=monitoring", txt)
        self.assertIn("ProtectSystem=full", txt)
        # "-" prefix: hosts without /efi (or /boot) must still start the unit
        self.assertIn("ReadWritePaths=/usr /etc -/boot -/efi", txt)
        self.assertNotRegex(txt, r"(?m)^ReadWritePaths=.*(?<![-\w])/efi\b")
        self.assertNotIn("NoNewPrivileges=true", txt)  # would break sudo helpers
        self.assertNotIn("RestrictSUIDSGID=true", txt)

    def test_requirements_audited_pins(self):
        with open(os.path.join(REPO, "requirements.txt")) as fh:
            txt = fh.read()
        for pkg in ("flask", "psutil", "markupsafe", "flask-limiter",
                    "python-dotenv", "werkzeug", "waitress"):
            self.assertIn(pkg, txt)
        for gone in ("aiohttp", "requests", "tornado", "authlib", "urllib3"):
            self.assertNotIn(gone, txt)

    def test_version_bumped(self):
        with open(os.path.join(REPO, "VERSION")) as fh:
            ver = fh.read().strip()
        self.assertRegex(ver, r"^\d+\.\d+\.\d+$")
        self.assertGreaterEqual(tuple(int(x) for x in ver.split(".")), (2, 4, 0))

    def test_no_bytecode_or_stale_audit_in_git(self):
        out = subprocess.run(["git", "-C", REPO, "ls-files"], capture_output=True,
                             text=True, timeout=30).stdout
        self.assertNotIn("__pycache__", out)
        self.assertNotIn("pip_audit_report.json", out)


class UpgradeSafety(unittest.TestCase):
    """A `git pull` / update from the old monolith must not silently break the
    installed app.

    The new `app.py` is a thin shim that imports the `monitor/` package and the
    frontend lives in `static/js/`. If the installer/updater does not ship those
    directories, the dashboard crashes on startup. These checks pin the copy
    steps and the defensive-import guard so that regression is caught."""

    def _text(self, name):
        with open(os.path.join(REPO, name)) as fh:
            return fh.read()

    def test_installer_copies_monitor_package(self):
        txt = self._text("install.sh")
        self.assertIn('cp -rf "$SRC/monitor/."', txt)
        self.assertIn("monitor/__init__.py", txt)

    def test_updater_copies_monitor_package(self):
        txt = self._text("update.sh")
        self.assertIn('cp -rf "$SRC/monitor/."', txt)
        self.assertIn("monitor/__init__.py", txt)

    def test_installer_and_updater_copy_static_js_recursively(self):
        for name in ("install.sh", "update.sh"):
            self.assertIn('cp -rf "$SRC/static/."', self._text(name))

    def test_updater_backs_up_monitor_for_rollback(self):
        self.assertIn('"$TARGET/monitor"', self._text("update.sh"))

    def test_installed_updater_downloads_sources_before_installing_helpers(self):
        txt = self._text("update.sh")
        self.assertLess(txt.index('if [ "$SRC" = "$TARGET" ]'),
                        txt.index("install_privileges\nmkdir"))

    def test_app_entrypoint_is_defensive(self):
        """If monitor/ is missing (e.g. an old update.sh ran), app.py must print
        a clear, actionable message and exit, not raise a cryptic ImportError."""
        txt = self._text("app.py")
        self.assertIn("IMPORT_ERROR", txt)
        self.assertIn("could not load the 'monitor/'", txt)
        self.assertIn("create_app() if create_app is not None else None", txt)

    def test_app_package_has_graceful_loader(self):
        txt = self._text(os.path.join("monitor", "__init__.py"))
        self.assertIn("LOAD_ERRORS", txt)
        self.assertIn("register_blueprint", txt)


class FrontendIntegrity(unittest.TestCase):
    """Static checks on the frontend (templates/index.html + static/js/*.js).

    A missing helper here kills the whole dashboard (a previous release had
    no `spinRefresh` definition: every fetchJSON/postJSON call threw a
    ReferenceError, so the UI never rendered any data), so every check below
    is a regression guard, not a style preference.

    The app script is now split across static/js/*.js (loaded in the order the
    index.html <script src> tags list them), so a syntax error in one file no
    longer aborts every other file — each is a separate parse unit."""

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(REPO, "templates", "index.html")) as fh:
            cls.html = fh.read()
        # Collect the JS files in the exact order the page loads them.
        names = re.findall(r"url_for\('static',\s*filename='js/([^']+)'\)", cls.html)
        cls.js_files = names
        parts = []
        for name in names:
            with open(os.path.join(REPO, "static", "js", name)) as fh:
                parts.append(fh.read())
        cls.js = "\n".join(parts)

    def test_each_script_file_parses(self):
        """Every individual JS file must be syntactically valid on its own.

        Regression: a duplicated tooltip loop left an orphaned `continue` and a
        stray brace in chartBoxEvents(). A syntax error aborts the whole script
        at parse time, so *every* tab rendered as empty skeletons with no data.
        Because the files are separate parse units now, one broken file must
        not invalidate the others — but each must still parse cleanly.
        """
        node = None
        for cand in ("node", "nodejs"):
            try:
                if subprocess.run([cand, "--version"], capture_output=True,
                                  timeout=15).returncode == 0:
                    node = cand
                    break
            except (OSError, subprocess.SubprocessError):
                continue
        if node is None:
            self.skipTest("node not available to parse-check the frontend")
        self.assertTrue(self.js_files, "no static/js files discovered")
        for name in self.js_files:
            path = os.path.join(REPO, "static", "js", name)
            r = subprocess.run([node, "--check", path],
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0,
                             f"static/js/{name} has a syntax error:\n{r.stderr}")

    def test_spinrefresh_is_defined(self):
        self.assertRegex(self.js, r"function\s+spinRefresh\s*\(")
        # every call site must come after the definition
        def_i = self.js.find("function spinRefresh(")
        self.assertGreater(def_i, -1)
        for m in re.finditer(r"(?<!function\s)spinRefresh\s*\(", self.js):
            self.assertGreater(m.start(), def_i, "spinRefresh( called before definition")

    def test_spinrefresh_toggles_refresh_button(self):
        self.assertRegex(self.js, r"classList\.toggle\(['\"]spinning['\"],\s*busy>0\)")
        self.assertRegex(self.html, r'id="refreshBtn"')

    def test_all_inline_handlers_are_defined(self):
        handlers = re.findall(r'on(?:click|change|input|submit|keydown|keyup)\s*=\s*"([^"]*)"', self.html)
        self.assertTrue(handlers)
        defined = set(re.findall(r"\bfunction\s+([A-Za-z_$][\w$]*)\s*\(", self.js))
        defined |= set(re.findall(
            r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|function)", self.js))
        called = set()
        for h in handlers:
            for m in re.finditer(r"([A-Za-z_$][\w$]*)\s*\(", h):
                # skip DOM methods invoked as obj.method(...) — e.g. event.preventDefault()
                pre = h[max(0, m.start() - 8):m.start()]
                if re.search(r"[\w$]\.\w*$", pre):
                    continue
                called.add(m.group(1))
        missing = sorted(c for c in called if c not in defined and c != "if")
        self.assertEqual(missing, [], f"inline handlers reference undefined functions: {missing}")

    def test_api_requests_use_auth_helpers(self):
        """No raw `fetch('/api/...')` outside fetchJSON/postJSON/apiFetch —
        raw fetches bypass the Bearer token and break token-protected installs."""
        # strip the wrapper bodies so their internal fetch calls don't count
        wrappers = r"async function (?:fetchJSON|postJSON|apiFetch)\b.*?(?=\nfunction |\nconst |\n// )"
        body = re.sub(wrappers, "", self.js, flags=re.S)
        bad = re.findall(r"\bfetch\s*\(\s*['\"`]/api/", body)
        self.assertEqual(bad, [], f"raw /api/ fetch without auth: {bad}")

    def test_no_missing_element_ids(self):
        # Static ids from the HTML plus ids the JS creates dynamically (e.g.
        # the command palette builds `id="palInput"`/`id="palList"` at runtime).
        ids = set(re.findall(r'id="([^"]+)"', self.html))
        ids |= set(re.findall(r'id="([^"]+)"', self.js))
        used = set(re.findall(r"getElementById\(['\"]([^'\"]+)['\"]\)", self.js))
        used |= set(re.findall(r"\$\('#([A-Za-z0-9_-]+)'\)", self.js))
        used |= set(re.findall(r"\$\$\(\s*'#([A-Za-z0-9_-]+)", self.js))
        missing = sorted(u for u in used if u not in ids)
        self.assertEqual(missing, [], f"JS references missing element ids: {missing}")


class ScriptSyntax(unittest.TestCase):
    def test_bash_syntax(self):
        for f in ("install.sh", "update.sh", "uninstall.sh", "monitoring",
                  "tests/security_migration.sh", "openrc/monitoring"):
            r = subprocess.run(["bash", "-n", os.path.join(REPO, f)],
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, f"{f}: {r.stderr}")

    def test_python_syntax(self):
        helpers = [os.path.join("privileged", p) for p in
                   os.listdir(os.path.join(REPO, "privileged")) if p.endswith(".py")]
        modules = [os.path.join("monitor", p) for p in
                   os.listdir(os.path.join(REPO, "monitor")) if p.endswith(".py")]
        for f in ("app.py", "monitoring-app") + tuple(helpers) + tuple(modules):
            r = subprocess.run([sys.executable, "-m", "py_compile", os.path.join(REPO, f)],
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, f"{f}: {r.stderr}")


if __name__ == "__main__":
    unittest.main(verbosity=2)


class MaintainKernelLogic(unittest.TestCase):
    """Simulated kernel/initramfs detection for the monitoring-maintain
    helper — the exact scenario Linux Mint/Ubuntu hit after a kernel update:
    the new kernel is installed but its initramfs was never rebuilt."""

    @classmethod
    def setUpClass(cls):
        import importlib.machinery
        import importlib.util
        path = os.path.join(REPO, "privileged", "monitoring-maintain")
        loader = importlib.machinery.SourceFileLoader("monitoring_maintain", path)
        spec = importlib.util.spec_from_loader("monitoring_maintain", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        cls.mod = mod
        # Keep the pristine function in the module namespace: storing it as a
        # class attribute and reading it back via `self.attr` would bind it to
        # the test instance (a bound method) and poison the next test's global
        # lookup with "takes 1 positional argument".
        mod.__dict__["_ORIG_INITRAMFS_TOOL"] = mod._initramfs_tool

    def setUp(self):
        import tempfile
        self.tmp = tempfile.mkdtemp(prefix="mnt-test-")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.mod.MODULES_DIR = "/lib/modules"
        self.mod.BOOT_DIR = "/boot"
        # Restore the pristine function into the module namespace. Assigning
        # through the class attribute (`self.mod._initramfs_tool = ...`) would
        # bind the function to this test instance — a bound method that then
        # breaks the next test's global lookup with "takes 1 positional arg".
        mod_globals = self.mod.__dict__
        mod_globals["_initramfs_tool"] = mod_globals["_ORIG_INITRAMFS_TOOL"]
        if hasattr(self, "_real_uname"):
            self.mod.__dict__["os"].uname = self._real_uname

    def _mk(self, kernels, boot_files=(), module_mtimes=None, modules_dep=False):
        """Build a fake /lib/modules + /boot tree and point the helper at it."""
        m = self.mod
        modules = os.path.join(self.tmp, "lib-modules")
        boot = os.path.join(self.tmp, "boot")
        for k in kernels:
            kdir = os.path.join(modules, k)
            os.makedirs(os.path.join(kdir, "kernel", "drivers"), exist_ok=True)
            ko = os.path.join(kdir, "kernel", "drivers", "test.ko")
            with open(ko, "w") as fh:
                fh.write("x")
            if module_mtimes and k in module_mtimes:
                os.utime(ko, (module_mtimes[k], module_mtimes[k]))
            if modules_dep:
                with open(os.path.join(kdir, "modules.dep"), "w") as fh:
                    fh.write("# deps\n")
        for b in boot_files:
            os.makedirs(boot, exist_ok=True)
            with open(os.path.join(boot, b), "w") as fh:
                fh.write("initrd")
        m.MODULES_DIR = modules
        m.BOOT_DIR = boot
        return modules, boot

    def test_installed_kernels_sorted_newest_first(self):
        m = self.mod
        self._mk(["6.8.0-45-generic", "6.8.0-44-generic", "6.8.0-31-generic"])
        self.assertEqual(m._installed_kernels(),
                         ["6.8.0-45-generic", "6.8.0-44-generic", "6.8.0-31-generic"])

    def test_initramfs_missing_after_kernel_update(self):
        """New kernel installed, no initrd -> state 'missing' (needs rebuild)."""
        m = self.mod
        self._mk(["6.8.0-45-generic", "6.8.0-44-generic"],
                 boot_files=("initrd.img-6.8.0-44-generic",))
        self.assertEqual(m._initramfs_state("6.8.0-45-generic"), "missing")
        self.assertEqual(m._initramfs_state("6.8.0-44-generic"), "ok")

    def test_initramfs_stale_when_older_than_modules(self):
        """Initrd exists but predates the kernel's modules -> stale."""
        m = self.mod
        self._mk(["6.8.0-45-generic"],
                 boot_files=("initrd.img-6.8.0-45-generic",),
                 module_mtimes={"6.8.0-45-generic": 2000})
        initrd = os.path.join(m.BOOT_DIR, "initrd.img-6.8.0-45-generic")
        os.utime(initrd, (1000, 1000))  # older than the .ko mtime
        self.assertEqual(m._initramfs_state("6.8.0-45-generic"), "stale")
        os.utime(initrd, (2002, 2002))  # newer again -> ok
        self.assertEqual(m._initramfs_state("6.8.0-45-generic"), "ok")

    def test_check_status_flags_rebuild(self):
        """check_status must report needs-rebuild + reboot state coherently."""
        m = self.mod
        self._mk(["6.8.0-45-generic"], boot_files=())
        m.__dict__["_initramfs_tool"] = lambda: "update-initramfs"  # Mint/Ubuntu tool
        status = m.check_status()
        self.assertEqual(status["kernel"]["latest"], "6.8.0-45-generic")
        self.assertEqual(status["initramfs"]["status"], "needs-rebuild")
        self.assertEqual(status["initramfs"]["stale"], ["6.8.0-45-generic"])
        self.assertEqual(status["initramfs"]["tool"], "update-initramfs")

    def test_module_map_stale_detection(self):
        """modules.dep older than the newest module -> stale module map."""
        m = self.mod
        self._mk(["6.8.0-45-generic"], modules_dep=True,
                 module_mtimes={"6.8.0-45-generic": 2000})
        dep = os.path.join(m.MODULES_DIR, "6.8.0-45-generic", "modules.dep")
        os.utime(dep, (1000, 1000))  # older than the .ko
        self.assertTrue(m._newest_module_mtime("6.8.0-45-generic") > 1000)
        # Simulate that 6.8.0-45-generic is the running kernel so check_status
        # inspects the fake tree for the module map.
        import types
        real_uname = m.os.uname
        m.os.uname = lambda: types.SimpleNamespace(release="6.8.0-45-generic")
        try:
            status = m.check_status()
        finally:
            m.os.uname = real_uname
        self.assertTrue(status["module_map"]["exists"])
        self.assertTrue(status["module_map"]["stale"])

    def test_check_status_reports_fix_all_issues(self):
        """check_status must expose a machine-readable fix-all issue list."""
        m = self.mod
        self._mk(["6.8.0-45-generic"], boot_files=())
        m.__dict__["_initramfs_tool"] = lambda: "update-initramfs"
        m.__dict__["_bootloader_meta"] = lambda: ("update-grub",
                                                  "/boot/grub/grub.cfg")
        m.__dict__["_fwupd_refresh_recommended"] = lambda: True
        status = m.check_status()
        ids = [i["id"] for i in status["fix_all"]["issues"]]
        self.assertIn("initramfs", ids)
        self.assertIn("fwupd", ids)
        self.assertIn("bootloader", ids)

    # ---- run_fix_all -----------------------------------------------------
    def _stub_fix_all_steps(self, m, failures=None, manager=None):
        """Replace every fix-all step with a recording stub."""
        failures = failures or {}
        calls = []

        def step(name):
            def _fn(*_args):  # accepts the manager arg passed to some steps
                calls.append(name)
                return (failures.get(name) is None), "ok" if name not in failures else "boom"
            return _fn

        m.__dict__["_step_package_db"] = step("package-db")
        m.__dict__["_step_module_map"] = step("module-map")
        m.__dict__["_step_initramfs"] = step("initramfs")
        m.__dict__["_step_bootloader"] = step("bootloader")
        m.__dict__["_step_fwupd"] = step("fwupd")
        m.__dict__["_pkg_manager"] = lambda: manager
        m.__dict__["_package_paths_read_only"] = lambda: []  # namespace is fine
        m.__dict__["_step_package_refresh"] = step("package-refresh")
        m.__dict__["_step_full_upgrade"] = step("full-upgrade")
        m.__dict__["_step_autoremove"] = step("autoremove")
        m.__dict__["_step_clean"] = step("clean")
        return calls

    def test_run_fix_all_reports_every_step(self):
        """Every step must produce its own line; optional failures are warnings."""
        m = self.mod
        calls = self._stub_fix_all_steps(m, failures={"bootloader": True},
                                         manager=None)
        code, lines = m.run_fix_all(force_initramfs=False, no_upgrade=False)
        text = "\n".join(lines)
        self.assertEqual(code, 0)  # bootloader is optional -> still completes
        self.assertIn("[ok] package-db", text)
        self.assertIn("[fail] bootloader: boom", text)
        self.assertIn("[skip] package-refresh/full-upgrade/autoremove/clean: "
                      "no supported package manager found", text)
        self.assertIn("[ok] fix-all completed (1 warning(s): bootloader)", text)
        self.assertEqual(calls, ["package-db", "module-map", "initramfs",
                                 "bootloader", "fwupd"])

    def test_run_fix_all_runs_upgrade_chain_with_manager(self):
        m = self.mod
        calls = self._stub_fix_all_steps(m, manager="apt")
        code, lines = m.run_fix_all(False, False)
        self.assertEqual(code, 0)
        self.assertEqual(calls, ["package-db", "module-map", "initramfs",
                                 "bootloader", "fwupd", "package-refresh",
                                 "full-upgrade", "autoremove", "clean"])
        self.assertIn("[ok] full-upgrade", "\n".join(lines))

    def test_run_fix_all_no_upgrade_skips_full_upgrade(self):
        m = self.mod
        calls = self._stub_fix_all_steps(m, manager="apt")
        code, lines = m.run_fix_all(False, True)
        self.assertEqual(code, 0)
        self.assertNotIn("full-upgrade", calls)
        self.assertIn("[skip] full-upgrade: skipped by --no-upgrade",
                      "\n".join(lines))

    def test_run_fix_all_fails_when_required_step_fails(self):
        m = self.mod
        self._stub_fix_all_steps(m, failures={"package-db": True}, manager="apt")
        code, lines = m.run_fix_all(False, False)
        text = "\n".join(lines)
        self.assertEqual(code, 1)
        self.assertIn("[fail] package-db: boom", text)
        self.assertIn("[fail] failed required steps: package-db", text)

    def test_run_repair_readonly_namespace_returns_78(self):
        """An old monitoring.service unit (read-only /usr) must be reported as
        exit 78 with guidance, matching the monitoring-package contract."""
        m = self.mod
        m.__dict__["_pkg_manager"] = lambda: "apt"
        m.__dict__["_package_paths_read_only"] = lambda: ["/usr", "/etc"]
        code, lines = m.run_repair(force_initramfs=False)
        self.assertEqual(code, 78)
        text = "\n".join(lines)
        self.assertIn("read-only", text)
        self.assertIn("ReadWritePaths", text)
        self.assertIn("do not chmod /usr", text)

    def test_run_fix_all_readonly_namespace_returns_78(self):
        m = self.mod
        m.__dict__["_pkg_manager"] = lambda: "apt"
        m.__dict__["_package_paths_read_only"] = lambda: ["/boot"]
        code, lines = m.run_fix_all(False, False)
        self.assertEqual(code, 78)
        text = "\n".join(lines)
        self.assertIn("package paths are read-only", text)
        self.assertIn("monitoring-self-repair", text)


class HostNamespaceEscape(unittest.TestCase):
    """Package helpers must not fail when the running service still has a
    read-only mount namespace: they hand the *same validated argv* to a
    transient systemd unit in the host namespace (monitoring_hostns)."""

    PRIV = os.path.join(REPO, "privileged")

    @classmethod
    def setUpClass(cls):
        import importlib
        import importlib.machinery
        import importlib.util
        if cls.PRIV not in sys.path:
            sys.path.insert(0, cls.PRIV)
        cls.hostns = importlib.import_module("monitoring_hostns")
        path = os.path.join(cls.PRIV, "monitoring-package")
        loader = importlib.machinery.SourceFileLoader("monitoring_package_t", path)
        spec = importlib.util.spec_from_loader("monitoring_package_t", loader)
        cls.pkg = importlib.util.module_from_spec(spec)
        loader.exec_module(cls.pkg)

    def setUp(self):
        os.environ.pop(self.hostns.ENV_FLAG, None)
        os.environ.pop(self.hostns.ENV_STATUS, None)

    tearDown = setUp

    def test_package_helper_uses_shared_module(self):
        self.assertIs(self.pkg.hostns, self.hostns)

    def test_not_available_inside_transient_unit(self):
        os.environ[self.hostns.ENV_FLAG] = "1"
        self.assertFalse(self.hostns.available())

    def test_report_status_only_writes_inside_run_dir(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = os.path.join(tmp, "run")
            work = os.path.join(run_dir, "run-x")
            os.makedirs(work)
            outside = os.path.join(tmp, "status")
            with patch.object(self.hostns, "RUN_DIR", run_dir):
                os.environ[self.hostns.ENV_FLAG] = "1"
                os.environ[self.hostns.ENV_STATUS] = outside
                self.hostns.report_status(5)
                self.assertFalse(os.path.exists(outside))
                inside = os.path.join(work, "status")
                os.environ[self.hostns.ENV_STATUS] = inside
                self.hostns.report_status(5)
                with open(inside) as fh:
                    self.assertEqual(fh.read(), "5")

    def test_blocked_paths_escape_to_host_namespace(self):
        argv = ["--manager", "apt", "--action", "full-upgrade"]
        with patch.object(self.pkg, "_blocked_paths", return_value=["/usr", "/etc", "/boot"]), \
             patch.object(self.hostns, "available", return_value=True), \
             patch.object(self.hostns, "run_in_host", return_value=(0, None)) as rih:
            with self.assertRaises(SystemExit) as ctx:
                self.pkg._check_write_paths("full-upgrade", argv)
        self.assertEqual(ctx.exception.code, 0)
        helper, passed_argv, label = rih.call_args[0]
        self.assertEqual(passed_argv, argv)
        self.assertEqual(label, "package")
        self.assertTrue(helper.endswith("monitoring-package"))

    def test_blocked_without_systemd_keeps_exit78_contract(self):
        with patch.object(self.pkg, "_blocked_paths", return_value=["/usr"]), \
             patch.object(self.hostns, "available", return_value=False):
            self.assertFalse(self.pkg._check_write_paths(
                "upgrade", ["--manager", "apt", "--action", "upgrade"]))

    def test_host_itself_read_only_gets_host_guidance(self):
        import io
        os.environ[self.hostns.ENV_FLAG] = "1"
        err = io.StringIO()
        with patch.object(self.pkg, "_blocked_paths", return_value=["/usr"]), \
             patch("sys.stderr", err):
            self.assertFalse(self.pkg._check_write_paths("upgrade", ["x"]))
        self.assertIn("read-only on the host itself", err.getvalue())

    def test_run_in_host_relays_output_and_exit_code(self):
        """End-to-end with fake systemd-run/systemctl: the transient side's
        output reaches the caller and its exit code is propagated."""
        import tempfile
        import textwrap
        with tempfile.TemporaryDirectory() as tmp:
            bindir = os.path.join(tmp, "bin")
            os.makedirs(bindir)
            fake_run = os.path.join(bindir, "systemd-run")
            with open(fake_run, "w") as fh:
                fh.write(textwrap.dedent(f"""\
                    #!{sys.executable}
                    import os, subprocess, sys
                    args = sys.argv[1:]; env = dict(os.environ); out = None
                    while args and args[0].startswith("-"):
                        flag = args.pop(0)
                        if flag in ("--quiet", "--collect"):
                            continue
                        val = args.pop(0)
                        if flag == "--setenv":
                            k, _, v = val.partition("="); env[k] = v
                        elif flag == "--property" and val.startswith("StandardOutput=file:"):
                            out = val.split(":", 1)[1]
                    fh = open(out, "ab")
                    subprocess.Popen(args, env=env, stdout=fh, stderr=fh,
                                     stdin=subprocess.DEVNULL, start_new_session=True)
                    """))
            fake_ctl = os.path.join(bindir, "systemctl")
            with open(fake_ctl, "w") as fh:
                fh.write("#!/bin/sh\necho inactive\nexit 3\n")
            inner = os.path.join(tmp, "inner-helper")
            with open(inner, "w") as fh:
                fh.write(textwrap.dedent(f"""\
                    #!{sys.executable}
                    import sys
                    sys.path.insert(0, {self.PRIV!r})
                    import monitoring_hostns as h
                    h.RUN_DIR = {os.path.join(tmp, "run")!r}
                    def main(argv):
                        print("transaction output", " ".join(argv))
                        return 7
                    sys.exit(h.main_wrapper(main, sys.argv[1:]))
                    """))
            for f in (fake_run, fake_ctl, inner):
                os.chmod(f, 0o755)
            run_dir = os.path.join(tmp, "run")
            out_buf = tempfile.TemporaryFile()
            fake_stdout = type("S", (), {"buffer": out_buf,
                                         "write": lambda *a: None,
                                         "flush": lambda *a: None})()
            env_path = bindir + os.pathsep + os.environ.get("PATH", "")
            with patch.dict(os.environ, {"PATH": env_path}), \
                 patch.object(self.hostns, "RUN_DIR", run_dir), \
                 patch.object(self.hostns, "available", return_value=True), \
                 patch("sys.stdout", fake_stdout):
                code, reason = self.hostns.run_in_host(inner, ["--a", "b"], "test")
            self.assertIsNone(reason)
            self.assertEqual(code, 7)
            out_buf.seek(0)
            self.assertIn(b"transaction output --a b", out_buf.read())
            # the per-run work directory is cleaned up
            self.assertEqual(os.listdir(run_dir), [])

    def test_installers_ship_the_shared_module(self):
        for script in ("install.sh", "update.sh"):
            with open(os.path.join(REPO, script)) as fh:
                self.assertIn("monitoring_hostns.py", fh.read(), script)

    def test_privileged_writers_wire_the_escape(self):
        for name in ("monitoring-package", "monitoring-maintain", "monitoring-perf"):
            with open(os.path.join(self.PRIV, name)) as fh:
                txt = fh.read()
            self.assertIn("import monitoring_hostns as hostns", txt, name)
            self.assertIn("hostns.main_wrapper(main", txt, name)
        with open(os.path.join(self.PRIV, "monitoring-self-update")) as fh:
            self.assertIn("systemd-run", fh.read())
