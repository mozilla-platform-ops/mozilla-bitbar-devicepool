"""Report LambdaTest phone placement from recent Taskcluster run logs."""

import argparse
import ipaddress
import json
import os
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import requests
import taskcluster
from taskcluster.exceptions import TaskclusterFailure

from mozilla_bitbar_devicepool.configuration_lt import ConfigurationLt
from mozilla_bitbar_devicepool.lambdatest.status import Status, StatusDataUnavailable
from mozilla_bitbar_devicepool.taskcluster_client import ROOT_URL, TaskclusterClient

PROVISIONER = "proj-autophone"
WORKER_GROUP = "lambda"
LOG_NAME = "public/logs/live_backing.log"
HOST_IP = re.compile(r"""['"]HOST_IP['"]\s*:\s*['"]([^'"]+)['"]""")
DEVICE_SERIAL = re.compile(r"""['"]DEVICE_SERIAL['"]\s*:\s*['"]([^'"]+)['"]""")
CONFLICTING_LOG_HOSTS = "Conflicting HOST_IP values in run log"


def extract_host_ip(log: str, serial: str) -> str:
    """Return a single IPv4 address only when the log identifies the expected phone."""
    hosts = set(HOST_IP.findall(log))
    if not hosts:
        raise ValueError("HOST_IP missing from run log")
    if set(DEVICE_SERIAL.findall(log)) != {serial}:
        raise ValueError("DEVICE_SERIAL missing or mismatched in run log")
    addresses = {str(ipaddress.IPv4Address(host)) for host in hosts}
    if len(addresses) != 1:
        raise ValueError(CONFLICTING_LOG_HOSTS)
    return addresses.pop()


def describe_error(error):
    if isinstance(error, ValueError):
        return str(error)
    code = error.response.status_code if isinstance(error, requests.HTTPError) else getattr(error, "status_code", None)
    return f"HTTP {code}" if code else type(error).__name__


def inspect_run(queue, http, worker_type, serial, reference):
    task_id = reference["taskId"]
    run_id = reference["runId"]
    evidence = {"url": f"{ROOT_URL}/tasks/{task_id}/runs/{run_id}", "host": None}
    try:
        task = queue.status(task_id)["status"]
        run = next((item for item in task["runs"] if item["runId"] == run_id), {})
        if run.get("workerId") != serial or run.get("workerGroup") != WORKER_GROUP or task["workerType"] != worker_type:
            raise ValueError("Taskcluster run does not match worker and pool")
        evidence.update(state=run["state"], started=run.get("started"))
        url = queue.buildUrl("getArtifact", task_id, str(run_id), LOG_NAME)
        log = http.get(url, timeout=(8, 22))
        log.raise_for_status()
        evidence["host"] = extract_host_ip(log.text, serial)
    except (TaskclusterFailure, requests.RequestException, ValueError) as error:
        evidence["issue"] = describe_error(error)
    return evidence


def inspect_worker(worker_type, worker):
    serial = worker["workerId"]
    result = {
        "pool": f"{PROVISIONER}/{worker_type}",
        "group": WORKER_GROUP,
        "quarantine_until": worker.get("quarantineUntil"),
        "runs": [],
    }
    queue = taskcluster.Queue({"rootUrl": ROOT_URL, "maxRetries": 2})
    try:
        details = queue.getWorker(PROVISIONER, worker_type, WORKER_GROUP, serial)
    except TaskclusterFailure as error:
        result["worker_history_issue"] = describe_error(error)
        details = {}

    # Queue returns recentTasks oldest first. Check its newest claims first and
    # include Worker Manager's latestTask in case Queue lacks the reference.
    references = list(reversed(details.get("recentTasks", [])))
    latest = worker.get("latestTask")
    if latest and latest not in references:
        references.insert(0, latest)

    matches = 0
    with requests.Session() as http:
        for reference in references:
            run = inspect_run(queue, http, worker_type, serial, reference)
            result["runs"].append(run)
            if run["host"]:
                matches += 1
                if matches == 2:
                    break
    return result


def build_report(config, inventory, tc):
    phones = {
        serial: {"serial": serial, "model": model, "lt_state": state, "workers": []}
        for model, devices in inventory.items()
        for serial, state in devices.items()
    }
    for project, devices in config["device_groups"].items():
        for serial in devices or []:
            phone = phones.setdefault(serial, {"serial": serial, "model": None, "lt_state": None, "workers": []})
            phone.setdefault("configured_pools", []).append(project)

    pool_errors = {}
    worker_types = sorted(
        {entry["TC_WORKER_TYPE"] for entry in config["projects"].values() if "TC_WORKER_TYPE" in entry}
    )
    with ThreadPoolExecutor(max_workers=10) as executor:
        scans = []
        for worker_type in worker_types:
            try:
                workers = tc.get_workers(PROVISIONER, worker_type)
            except TaskclusterFailure as error:
                pool_errors[worker_type] = describe_error(error)
                continue
            scans.extend(
                (worker["workerId"], executor.submit(inspect_worker, worker_type, worker))
                for worker in workers
                if worker["workerGroup"] == WORKER_GROUP and worker["workerId"] in phones
            )
        for serial, future in scans:
            phones[serial]["workers"].append(future.result())

    counts = Counter()
    for phone in phones.values():
        runs = [run for worker in phone["workers"] for run in worker["runs"]]
        runs.sort(key=lambda run: run.get("started") or "", reverse=True)
        evidence = [run for run in runs if run["host"]]
        hosts = {run["host"] for run in evidence}
        conflicting = len(hosts) > 1 or any(run.get("issue") == CONFLICTING_LOG_HOSTS for run in runs)
        phone["latest_run"] = next((run for run in runs if "state" in run), None)
        phone["host_evidence"] = evidence
        phone["host"] = evidence[0]["host"] if evidence and not conflicting else None
        if phone["host"]:
            counts[phone["host"]] += 1
        elif conflicting:
            phone["placement_issue"] = "Conflicting host IPs in recent run logs"
        elif not phone["workers"]:
            phone["placement_issue"] = "No worker record in the listed pools"
        else:
            phone["placement_issue"] = "No matching host IP in recent run logs"

    return {
        "as_of": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "inventory_count": sum(len(devices) for devices in inventory.values()),
        "host_counts": dict(sorted(counts.items(), key=lambda item: ipaddress.IPv4Address(item[0]))),
        "unverified_count": len(phones) - sum(counts.values()),
        "pool_errors": pool_errors,
        "phones": sorted(phones.values(), key=lambda phone: phone["serial"]),
    }


def print_report(report):
    print(f"LambdaTest Docker hosts at {report['as_of']}")
    print(
        f"{report['inventory_count']} phones in LambdaTest inventory, "
        f"{sum(report['host_counts'].values())} mapped, {report['unverified_count']} unverified (live or configured)"
    )
    for host, count in report["host_counts"].items():
        print(f"  {host:15} {count:3} phones")
    for pool, error in report["pool_errors"].items():
        print(f"  Taskcluster pool {pool} could not be listed ({error})")
    if report.get("host_filter"):
        print(f"\nPhone details for {report['host_filter']} ({len(report['phones'])} mapped)")
    for phone in report["phones"]:
        host = phone["host"] or "unverified"
        lt_state = phone["lt_state"] or "missing from inventory"
        run = phone["latest_run"] or {}
        print(f"\n{host:15} {phone['serial']:18} LT {lt_state}, latest TC run {run.get('state', 'unknown')}")
        for worker in phone["workers"]:
            print(f"  {worker['pool']} / {worker['group']}   quarantine until {worker['quarantine_until'] or 'unset'}")
        if phone["host_evidence"]:
            for evidence in phone["host_evidence"]:
                print(f"  {evidence['host']:15} {evidence['started']}  {evidence['url']}")
        if phone.get("placement_issue"):
            pools = ", ".join(phone.get("configured_pools", []))
            label = f" ({pools})" if pools else ""
            print(f"  {phone['placement_issue']}{label}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", help="LambdaTest YAML config path")
    parser.add_argument("--host", type=ipaddress.IPv4Address, help="Show phone details for this Docker host")
    parser.add_argument("--json", action="store_true", help="Write the report as JSON")
    args = parser.parse_args()

    username, access_key = os.environ.get("LT_USERNAME"), os.environ.get("LT_ACCESS_KEY")
    if not username or not access_key:
        parser.error("set LT_USERNAME and LT_ACCESS_KEY before running the report")

    # This reporting command only needs the YAML and read-only APIs.
    config = ConfigurationLt(ci_mode_envvars=True, lightweight=True, quiet=True)
    config.configure(config_path=args.config)
    try:
        inventory = Status(username, access_key).get_device_list(require_inventory=True)
    except StatusDataUnavailable as error:
        raise SystemExit(str(error)) from error
    report = build_report(config.get_config(), inventory, TaskclusterClient())
    if args.host:
        report["host_filter"] = str(args.host)
        report["phones"] = [phone for phone in report["phones"] if phone["host"] == report["host_filter"]]
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print_report(report)
    return int(bool(report["pool_errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
