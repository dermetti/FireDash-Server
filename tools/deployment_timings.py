# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.

"""Opt-in deployment CI timings. Never print node IDs or parameter values."""

from collections import defaultdict

MODULES = {
    "test_configuration",
    "test_tls",
    "test_verify_systemd",
    "test_pdf_sanitizer",
    "test_eula",
    "test_eula_assembly",
    "test_eula_acceptance",
    "test_eula_modes",
    "test_eula_evidence",
    "test_eula_installer",
    "test_monitoring_deployment",
}
RECOVERY = {
    "test_combined_backup_restores_files_and_database": "combined restore",
    "test_restored_application_schema_privileges_and_active_file": "application recovery",
    "test_isolated_postgres_and_atomic_database_switch": "database switch",
    "test_wall_clock_retention_and_repository_isolation": "repository retention",
    "test_guided_backup": "guided backup",
}
durations: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))


def pytest_runtest_logreport(report):
    path, _, case = report.nodeid.partition("::")
    if path == "deploy/tests/test_backup_recovery.py":
        label = RECOVERY.get(case.partition("[")[0], "other recovery")
    else:
        label = path.removeprefix("deploy/tests/").removesuffix(".py")
        if label not in MODULES:
            return
    durations[label][report.when] += report.duration


def pytest_terminal_summary(terminalreporter):
    terminalreporter.write_sep("-", "Deployment timings (seconds, completed phases)")
    for label, phases in sorted(durations.items()):
        terminalreporter.write_line(
            f"{label:<28} setup {phases['setup']:6.2f}  call {phases['call']:6.2f}  "
            f"teardown {phases['teardown']:6.2f}  total {sum(phases.values()):6.2f}"
        )
