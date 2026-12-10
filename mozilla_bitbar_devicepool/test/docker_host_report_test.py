from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from mozilla_bitbar_devicepool.lambdatest import docker_host_report as report


@pytest.mark.parametrize(
    "log, error",
    [
        ("""'HOST_IP': '10.146.2.47', 'DEVICE_SERIAL': 'other'""", "mismatched"),
        ("""'HOST_IP': '', 'DEVICE_SERIAL': 'phone'""", "HOST_IP missing"),
        ("""'HOST_IP': '10.146.2.47', 'HOST_IP': '10.146.2.48', 'DEVICE_SERIAL': 'phone'""", "Conflicting"),
    ],
)
def test_extract_host_ip_rejects_uncertain_placement(log, error):
    with pytest.raises(ValueError, match=error):
        report.extract_host_ip(log, "phone")


def test_uses_previous_run_when_current_run_has_no_host(monkeypatch):
    worker = {"workerGroup": "lambda", "workerId": "phone", "latestTask": {"taskId": "new", "runId": 1}}
    queue = Mock()
    queue.getWorker.return_value = {"recentTasks": [{"taskId": "old", "runId": 0}, worker["latestTask"]]}
    queue.buildUrl.side_effect = lambda _endpoint, task_id, *_args: task_id
    queue.status.side_effect = [
        {
            "status": {
                "workerType": "test-pool",
                "runs": [
                    {"runId": 0, "workerId": "another-phone", "workerGroup": "lambda", "state": "failed"},
                    {
                        "runId": 1,
                        "workerId": "phone",
                        "workerGroup": "lambda",
                        "state": "running",
                        "started": "2026-12-10T09:00:00Z",
                    },
                ],
            },
        },
        {
            "status": {
                "workerType": "test-pool",
                "runs": [
                    {
                        "runId": 0,
                        "workerId": "phone",
                        "workerGroup": "lambda",
                        "state": "completed",
                        "started": "2026-12-10T08:00:00Z",
                    },
                ],
            },
        },
    ]
    monkeypatch.setattr(report.taskcluster, "Queue", lambda _: queue)
    http = Mock()
    http.get.side_effect = [
        Mock(text="starting task"),
        Mock(text="""'HOST_IP': '10.146.2.47', 'DEVICE_SERIAL': 'phone'"""),
    ]
    monkeypatch.setattr(report.requests, "Session", lambda: nullcontext(http))

    tc = Mock()
    tc.get_workers.return_value = [worker]
    config = {"projects": {"perf": {"TC_WORKER_TYPE": "test-pool"}}, "device_groups": {"perf": ["phone"]}}
    result = report.build_report(config, {"A55": {"phone": "busy", "unknown": "active"}}, tc)

    phone, unknown = result["phones"]
    assert result["host_counts"] == {"10.146.2.47": 1}
    assert result["unverified_count"] == 1
    assert phone["latest_run"]["state"] == "running"
    assert phone["latest_run"]["url"].endswith("/new/runs/1")
    assert phone["host_evidence"][0]["url"].endswith("/old/runs/0")
    assert unknown["host"] is None


def test_default_report_groups_all_hosts_and_keeps_unverified_phones(capsys):
    run = {"url": "https://example.org/task", "state": "running", "started": "2026-12-10T08:00:00Z"}
    sample = {
        "as_of": "2026-12-10T09:00:00+00:00",
        "host_counts": {"10.146.2.47": 2, "10.146.2.48": 1},
        "inventory_count": 4,
        "unverified_count": 1,
        "pool_errors": {},
        "phones": [
            {
                "serial": serial,
                "host": host,
                "lt_state": "busy",
                "latest_run": run,
                "host_evidence": [run] if host else [],
                "workers": [],
                "configured_pools": ["perf"],
                "placement_issue": "No matching host IP",
            }
            for serial, host in [
                ("A48", "10.146.2.48"),
                ("B47", "10.146.2.47"),
                ("C48", None),
                ("D47", "10.146.2.47"),
            ]
        ],
    }
    report.add_running_jobs(
        sample,
        {"data": [{"job_label": '["tcdp","perf","B47"]', "job_number": 123}], "incomplete_reason": "cursor stalled"},
    )
    report.print_report(sample)
    output = capsys.readouterr().out
    assert output.index("## `10.146.2.47`") < output.index("`B47`") < output.index("`D47`")
    assert output.index("`D47`") < output.index("## `10.146.2.48`") < output.index("`A48`")
    assert output.index("## Unverified placement") < output.index("`C48`")
    assert "| `B47` | busy | [running](https://example.org/task) | 123 |" in output
    assert "No matching host IP" in output
    assert "HyperExecute scan incomplete (cursor stalled)" in output
