#!/usr/bin/env python
"""
CloudRunApp Pre-Flight & Post-Deployment Verification Script
Loads all configuration from a .env file (or OS environment variables)
and verifies GCP APIs, Organization Policies, Cloud Run security, External ALB,
SSL Certificate status, IAP configuration, and optional Workforce Identity Federation.

Requires: Python 3.8+ (standard library only) and authenticated `gcloud` CLI.
"""

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def load_dotenv(dotenv_path: Path) -> None:
    """Zero-dependency .env loader supporting quotes, comments, and export prefixes."""
    if not dotenv_path.exists():
        print(f"[FAIL] Configuration file not found: {dotenv_path.resolve()}")
        print("       Create a .env file in the current directory before running.")
        sys.exit(1)

    for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue

        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()

        # Strip matching single or double quotes
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        else:
            # Strip inline comments on unquoted values
            if " #" in val:
                val = val.split(" #", 1)[0].strip()

        # Do not overwrite already-exported OS environment variables
        os.environ.setdefault(key, val)


def get_env(key: str, default: str | None = None, required: bool = False) -> str:
    val = os.environ.get(key, default)
    if required and not val:
        print(f"[FAIL] Missing required setting in .env: {key}")
        sys.exit(1)
    return val or ""


def get_bool_env(key: str, default: bool = False) -> bool:
    val = os.environ.get(key)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


# Load .env (allows overriding path via ENV_FILE=/path/to/.env)
env_file = Path(os.environ.get("ENV_FILE", ".env"))
load_dotenv(env_file)

USE_WIF = get_bool_env("USE_WIF", default=False)

CONFIG = {
    "project_id": get_env("PROJECT_ID", required=True),
    "project_number": get_env("PROJECT_NUMBER", required=True),
    "region": get_env("REGION", required=True),
    "service_name": get_env("SERVICE_NAME", required=True),
    "backend_name": get_env("BACKEND_NAME", required=True),
    "url_map_name": get_env("URL_MAP_NAME", required=True),
    "ip_name": get_env("IP_NAME", required=True),
    "cert_name": get_env("CERT_NAME", required=True),
    "proxy_name": get_env("PROXY_NAME", required=True),
    "fwd_rule_name": get_env("FWD_RULE_NAME", required=True),
    "domain": get_env("DOMAIN", required=True),
    "expected_customer_id": get_env("EXPECTED_CUSTOMER_ID", default="C04lbo2j8"),
    "use_wif": USE_WIF,
    "org_id": get_env("ORG_ID", required=USE_WIF),
    "wif_pool_id": get_env("WIF_POOL_ID", required=USE_WIF),
    "wif_provider_id": get_env("WIF_PROVIDER_ID", required=USE_WIF),
}


@dataclass
class CheckResult:
    name: str
    status: str  # PASS, WARN, FAIL
    detail: str


results: list[CheckResult] = []


def record(name: str, status: str, detail: str) -> None:
    results.append(CheckResult(name=name, status=status, detail=detail))
    icon = {"PASS": "[PASS]", "WARN": "[WARN]", "FAIL": "[FAIL]"}[status]
    print(f"{icon} {name}: {detail}")


def run_gcloud(args: list[str], expect_json: bool = True) -> tuple[bool, Any]:
    cmd = ["gcloud"] + args
    if expect_json and "--format" not in " ".join(args):
        cmd.append("--format=json")
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        return False, proc.stderr.strip() or proc.stdout.strip()
    if expect_json:
        try:
            return True, json.loads(proc.stdout) if proc.stdout.strip() else {}
        except json.JSONDecodeError:
            return True, proc.stdout.strip()
    return True, proc.stdout.strip()


def check_project_and_apis() -> None:
    print("\n--- 1. Project & Required APIs ---")
    ok, data = run_gcloud(["projects", "describe", CONFIG["project_id"]])
    if not ok:
        record("Project Access", "FAIL", f"Cannot access project '{CONFIG['project_id']}': {data}")
        return
    proj_num = str(data.get("projectNumber", ""))
    if proj_num != CONFIG["project_number"]:
        record(
            "Project Number Match",
            "FAIL",
            f"Expected {CONFIG['project_number']}, got {proj_num}",
        )
    else:
        record("Project Access", "PASS", f"Verified project {CONFIG['project_id']} ({proj_num})")

    required_apis = [
        "compute.googleapis.com",
        "run.googleapis.com",
        "iap.googleapis.com",
        "orgpolicy.googleapis.com",
    ]
    ok, enabled = run_gcloud(
        ["services", "list", "--enabled", f"--project={CONFIG['project_id']}"]
    )
    if not ok:
        record("Enabled APIs", "FAIL", f"Could not list APIs: {enabled}")
        return

    enabled_names = {item.get("config", {}).get("name") for item in enabled}
    for api in required_apis:
        if api in enabled_names:
            record(f"API: {api}", "PASS", "Enabled")
        else:
            record(f"API: {api}", "FAIL", "Not enabled")


def check_org_policies() -> None:
    print("\n--- 2. Organization Policies ---")
    policies = {
        "run.allowedIngress": "Should allow internal-and-cloud-load-balancing",
        "iam.allowedPolicyMemberDomains": f"Expected customer ID {CONFIG['expected_customer_id']}",
        "iap.requireGlobalIapWebDisabled": "Should NOT be enforced",
        "compute.requireSslPolicy": "Check if custom SSL policy is required",
    }
    for constraint, note in policies.items():
        ok, data = run_gcloud(
            [
                "org-policies",
                "describe",
                constraint,
                f"--project={CONFIG['project_id']}",
                "--effective",
            ]
        )
        if not ok:
            if "NOT_FOUND" in str(data):
                record(f"OrgPolicy: {constraint}", "PASS", f"Not enforced ({note})")
            else:
                record(f"OrgPolicy: {constraint}", "WARN", f"Unable to inspect: {data}")
            continue

        spec = data.get("spec", {})
        rules = spec.get("rules", [])
        if constraint == "iap.requireGlobalIapWebDisabled":
            enforced = any(r.get("enforce") is True for r in rules)
            status = "FAIL" if enforced else "PASS"
            record(f"OrgPolicy: {constraint}", status, f"enforced={enforced}")
        elif constraint == "iam.allowedPolicyMemberDomains":
            allowed = []
            for r in rules:
                allowed.extend(r.get("values", {}).get("allowedValues", []))
            if CONFIG["expected_customer_id"] in allowed or not allowed:
                record(
                    f"OrgPolicy: {constraint}",
                    "PASS",
                    f"Allowed domains/IDs: {allowed or 'unrestricted'}",
                )
            else:
                record(f"OrgPolicy: {constraint}", "WARN", f"Allowed values: {allowed}")
        else:
            record(f"OrgPolicy: {constraint}", "PASS", f"Effective rules present ({note})")


def check_cloud_run() -> None:
    print("\n--- 3. Cloud Run Service Security ---")
    ok, svc = run_gcloud(
        [
            "run",
            "services",
            "describe",
            CONFIG["service_name"],
            f"--project={CONFIG['project_id']}",
            f"--region={CONFIG['region']}",
        ]
    )
    if not ok:
        record("Cloud Run Service", "FAIL", f"Service '{CONFIG['service_name']}' not found: {svc}")
        return

    annotations = svc.get("metadata", {}).get("annotations", {})
    ingress = annotations.get("run.googleapis.com/ingress", "all")
    if ingress == "internal-and-cloud-load-balancing":
        record("Cloud Run Ingress", "PASS", f"ingress='{ingress}' (direct *.run.app access blocked)")
    else:
        record(
            "Cloud Run Ingress",
            "FAIL",
            f"ingress='{ingress}' — must be 'internal-and-cloud-load-balancing'",
        )

    ok, iam = run_gcloud(
        [
            "run",
            "services",
            "get-iam-policy",
            CONFIG["service_name"],
            f"--project={CONFIG['project_id']}",
            f"--region={CONFIG['region']}",
        ]
    )
    if not ok:
        record("Cloud Run IAM", "FAIL", f"Could not fetch IAM policy: {iam}")
        return

    iap_sa = f"serviceAccount:service-{CONFIG['project_number']}@gcp-sa-iap.iam.gserviceaccount.com"
    invokers: list[str] = []
    for binding in iam.get("bindings", []):
        if binding.get("role") == "roles/run.invoker":
            invokers.extend(binding.get("members", []))

    if "allUsers" in invokers or "allAuthenticatedUsers" in invokers:
        record(
            "Cloud Run Public Access",
            "FAIL",
            f"Public member found in roles/run.invoker: {invokers}",
        )
    elif iap_sa in invokers:
        record(
            "Cloud Run IAP Invoker",
            "PASS",
            f"IAP service agent ({iap_sa}) holds roles/run.invoker",
        )
    else:
        record(
            "Cloud Run IAP Invoker",
            "FAIL",
            f"IAP service agent missing from roles/run.invoker. Current invokers: {invokers}",
        )


def check_load_balancer_and_iap() -> None:
    print("\n--- 4. External ALB, SSL Certificate & IAP ---")
    ok, backend = run_gcloud(
        [
            "compute",
            "backend-services",
            "describe",
            CONFIG["backend_name"],
            f"--project={CONFIG['project_id']}",
            "--global",
        ]
    )
    if not ok:
        record("ALB Backend Service", "FAIL", f"'{CONFIG['backend_name']}' not found: {backend}")
        return

    scheme = backend.get("loadBalancingScheme")
    if scheme == "EXTERNAL_MANAGED":
        record("ALB Scheme", "PASS", "EXTERNAL_MANAGED (Global External Application Load Balancer)")
    else:
        record("ALB Scheme", "FAIL", f"Expected EXTERNAL_MANAGED, got '{scheme}'")

    iap_cfg = backend.get("iap", {})
    if iap_cfg.get("enabled") is True:
        record("IAP Enabled on ALB", "PASS", f"IAP active (Backend ID: {backend.get('id')})")
    else:
        record("IAP Enabled on ALB", "FAIL", "IAP is NOT enabled on the backend service")

    ok, iap_iam = run_gcloud(
        [
            "iap",
            "web",
            "get-iam-policy",
            f"--project={CONFIG['project_id']}",
            "--resource-type=compute",
            f"--service={CONFIG['backend_name']}",
        ]
    )
    if ok:
        accessors = []
        for b in iap_iam.get("bindings", []):
            if b.get("role") == "roles/iap.httpsResourceAccessor":
                accessors.extend(b.get("members", []))
        if accessors:
            record("IAP Accessors", "PASS", f"Authorized principals: {accessors}")
        else:
            record("IAP Accessors", "FAIL", "No members hold roles/iap.httpsResourceAccessor")
    else:
        record("IAP Accessors", "WARN", f"Could not inspect IAP IAM policy: {iap_iam}")

    ok, ip_data = run_gcloud(
        [
            "compute",
            "addresses",
            "describe",
            CONFIG["ip_name"],
            f"--project={CONFIG['project_id']}",
            "--global",
        ]
    )
    if ok:
        record(
            "Static Global IP",
            "PASS",
            f"{ip_data.get('address')} (status={ip_data.get('status')})",
        )
    else:
        record("Static Global IP", "FAIL", f"IP '{CONFIG['ip_name']}' not found")

    ok, cert = run_gcloud(
        [
            "compute",
            "ssl-certificates",
            "describe",
            CONFIG["cert_name"],
            f"--project={CONFIG['project_id']}",
            "--global",
        ]
    )
    if ok:
        managed = cert.get("managed", {})
        cert_status = managed.get("status", "UNKNOWN")
        domain_status = managed.get("domainStatus", {})
        if cert_status == "ACTIVE":
            record("Managed SSL Cert", "PASS", f"ACTIVE for {domain_status}")
        else:
            record(
                "Managed SSL Cert",
                "WARN",
                f"Status is '{cert_status}' ({domain_status}) — verify DNS A record points to Static IP",
            )
    else:
        record("Managed SSL Cert", "FAIL", f"Certificate '{CONFIG['cert_name']}' not found")

    ok, proxy = run_gcloud(
        [
            "compute",
            "target-https-proxies",
            "describe",
            CONFIG["proxy_name"],
            f"--project={CONFIG['project_id']}",
            "--global",
        ]
    )
    if ok:
        ssl_policy = proxy.get("sslPolicy")
        if ssl_policy:
            record(
                "Target HTTPS Proxy & TLS",
                "PASS",
                f"SSL Policy attached: {ssl_policy.split('/')[-1]}",
            )
        else:
            record(
                "Target HTTPS Proxy & TLS",
                "WARN",
                "Proxy exists, but no custom MODERN TLS 1.2+ SSL policy is attached",
            )
    else:
        record("Target HTTPS Proxy", "FAIL", f"Proxy '{CONFIG['proxy_name']}' not found")

    ok, fwd = run_gcloud(
        [
            "compute",
            "forwarding-rules",
            "describe",
            CONFIG["fwd_rule_name"],
            f"--project={CONFIG['project_id']}",
            "--global",
        ]
    )
    if ok:
        record(
            "HTTPS Forwarding Rule",
            "PASS",
            f"Listening on {fwd.get('IPAddress')}:{fwd.get('portRange')}",
        )
    else:
        record(
            "HTTPS Forwarding Rule",
            "FAIL",
            f"Forwarding rule '{CONFIG['fwd_rule_name']}' not found",
        )


def check_wif_if_enabled() -> None:
    if not CONFIG["use_wif"]:
        print("\n--- 5. Workforce Identity Federation (Skipped: Standard IAP Mode) ---")
        return

    print("\n--- 5. Workforce Identity Federation (Org Level) ---")
    ok, pool = run_gcloud(
        [
            "iam",
            "workforce-pools",
            "describe",
            CONFIG["wif_pool_id"],
            f"--organization={CONFIG['org_id']}",
            "--location=global",
        ]
    )
    if not ok:
        record("WIF Pool", "FAIL", f"Pool '{CONFIG['wif_pool_id']}' not found: {pool}")
        return

    session_dur = pool.get("sessionDuration", "3600s")
    if session_dur == "43200s":
        record("WIF Session Duration", "PASS", "43200s (12 hours — ideal for offline mobile PWA)")
    else:
        record(
            "WIF Session Duration",
            "WARN",
            f"Currently '{session_dur}' — consider '43200s' (12h) to prevent mid-shift mobile re-auth",
        )

    ok, prov = run_gcloud(
        [
            "iam",
            "workforce-pools",
            "providers",
            "describe",
            CONFIG["wif_provider_id"],
            f"--workforce-pool={CONFIG['wif_pool_id']}",
            "--location=global",
        ]
    )
    if ok:
        record("WIF OIDC Provider", "PASS", f"Provider '{CONFIG['wif_provider_id']}' active")
    else:
        record(
            "WIF OIDC Provider",
            "FAIL",
            f"Provider '{CONFIG['wif_provider_id']}' not found: {prov}",
        )


def main() -> int:
    print(f"=== CloudRunApp GCP Deployment Verification (Project: {CONFIG['project_id']}) ===")
    print(f"Loaded configuration from: {env_file.resolve()}")
    check_project_and_apis()
    check_org_policies()
    check_cloud_run()
    check_load_balancer_and_iap()
    check_wif_if_enabled()

    passes = sum(1 for r in results if r.status == "PASS")
    warns = sum(1 for r in results if r.status == "WARN")
    fails = sum(1 for r in results if r.status == "FAIL")

    print("\n======================================================================")
    print(f"Summary: {passes} PASSED | {warns} WARNINGS | {fails} FAILED")
    print("======================================================================")

    if fails > 0:
        print("Action required: Resolve all [FAIL] checks before opening CloudRunApp to users.")
        return 1
    if warns > 0:
        print("Ready with advisories: Review [WARN] items (e.g. DNS propagation or TLS policy).")
        return 0
    print("All checks passed! Your infrastructure matches University security policies.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
