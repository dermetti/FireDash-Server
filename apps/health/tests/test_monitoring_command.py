# Licensed under the GNU Affero General Public License, Version 3 (AGPL-3.0).
# Additional terms pursuant to Section 7 of the AGPL-3.0 apply to this file.
# See legal/AGPL-ADDITIONAL-TERMS.de.md and legal/AGPL-ADDITIONAL-TERMS.en.md.


import json
import os
import subprocess
import sys
from datetime import datetime
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.core.management import call_command
from django.db import connection
from django.utils import timezone

from apps.health import services
from apps.health.tests.test_monitoring import department as department
from apps.health.tests.test_monitoring import make_job
from apps.publications.models import PublicationJob


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("code", "status", "issues"),
    [
        (0, "ok", []),
        (1, "degraded", ["publication_job_failed"]),
        (2, "critical", ["database_unavailable"]),
        (3, "unknown", ["monitoring_unavailable"]),
    ],
)
def test_manage_py_json_and_process_exit(request, code, status, issues):
    env = {
        **os.environ,
        "DJANGO_SETTINGS_MODULE": "config.settings.test",
        "TEST_POSTGRES_DB": connection.settings_dict["NAME"],
        "PUBLICATION_JOB_HEARTBEAT_TIMEOUT_SECONDS": "300",
    }
    if status == "degraded":
        make_job(
            request.getfixturevalue("department"),
            PublicationJob.Status.FAILED,
            completed_at=timezone.now(),
        )
    elif status == "critical":
        env["TEST_POSTGRES_DB"] = f"missing_monitoring_test_{uuid4().hex}"
    elif status == "unknown":
        env["PUBLICATION_JOB_HEARTBEAT_TIMEOUT_SECONDS"] = "0"

    result = subprocess.run(
        [sys.executable, "manage.py", "monitoring_status", "--json"],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )

    assert result.returncode == code
    assert result.stderr == ""
    assert len(result.stdout.splitlines()) == 1
    body = json.loads(result.stdout)
    assert set(body) == {"schema_version", "status", "checked_at", "checks", "metrics", "issues"}
    assert type(body["schema_version"]) is int and body["schema_version"] == 1
    assert body["status"] == status
    assert body["issues"] == issues
    assert body["checks"]["liveness"] == "not_checked"
    assert body["checked_at"].endswith("Z") and datetime.fromisoformat(body["checked_at"]).tzinfo
    assert set(body["checks"]) == {
        "liveness",
        "database",
        "publication_build",
        "publication_delivery",
        "report_transfer",
        "outbound_mail",
    }
    assert set(body["metrics"]) == {
        "publication_jobs_stalled",
        "recent_publication_failures",
        "recent_delivery_failures",
        "recent_mail_failures",
        "recent_mail_unknown",
        "stalled_report_transfers",
    }
    assert all(
        value is None or (type(value) is int and value >= 0) for value in body["metrics"].values()
    )
    if status == "critical":
        assert set(body["metrics"].values()) == {None}
        assert env["TEST_POSTGRES_DB"] not in result.stdout


@pytest.mark.django_db(transaction=True)
def test_command_uses_shared_evaluator_with_local_liveness():
    output = StringIO()
    with patch.object(services, "evaluate_health", wraps=services.evaluate_health) as evaluator:
        call_command("monitoring_status", stdout=output)
    evaluator.assert_called_once_with(liveness="not_checked")
    assert json.loads(output.getvalue())["status"] == "ok"
