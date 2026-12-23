"""Build and deploy the authenticated CodexBar MCP Worker using a dedicated Doppler token."""

import argparse
import getpass
import json
import os
import re
import subprocess
import warnings
from pathlib import Path

WORKER = Path(__file__).resolve().parents[1]
TOKEN_NAME = "CODEXBAR_WORKER_DEPLOY_TOKEN"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account-id", required=True)
    parser.add_argument("--namespace-id", required=True)
    parser.add_argument("--dry-run", action="store_true", help="Build and validate without fetching secrets or uploading")
    args = parser.parse_args()
    if any(not re.fullmatch(r"[a-f0-9]{32}", v) for v in (args.account_id, args.namespace_id)):
        parser.error("Cloudflare account and namespace IDs must be 32 lowercase hexadecimal characters")

    env = {k: v for k, v in os.environ.items() if k not in
           {"CLOUDFLARE_API_TOKEN", "CLOUDFLARE_API_KEY", "CLOUDFLARE_EMAIL", "CONNECTOR_TOKEN"}}
    env.update(CLOUDFLARE_ACCOUNT_ID=args.account_id, CODEXBAR_KV_NAMESPACE_ID=args.namespace_id)
    if subprocess.run(["npm", "run", "build"], cwd=WORKER, env=env).returncode:
        return 1
    output_path = WORKER / ".cloudflare/output/v1/workers/default/worker.config.json"
    output = json.loads(output_path.read_text())
    expected = {"CODEXBAR_KV": {"type": "kv", "id": args.namespace_id},
                "CONNECTOR_TOKEN": {"type": "secret"}}
    if (output.get("name") != "codexbar-usage-mcp" or output.get("env") != expected
            or output.get("workersDev") is not True or output.get("previewUrls") is not False):
        raise SystemExit("Unexpected Worker build configuration. Deployment stopped.")

    command = ["cf", "deploy", "--prebuilt", "--no-provision"]
    if args.dry_run:
        return subprocess.run([*command, "--dry-run"], cwd=WORKER, env=env).returncode

    secret = subprocess.run(["doppler", "secrets", "get", TOKEN_NAME, "--plain"],
                            cwd=WORKER.parent, capture_output=True, text=True)
    api_token = secret.stdout.strip()
    if secret.returncode or not re.fullmatch(r"[A-Za-z0-9_=-]+", api_token):
        raise SystemExit(f"Cannot obtain {TOKEN_NAME} from the selected Doppler config.")
    warnings.simplefilter("error", getpass.GetPassWarning)
    connector_token = getpass.getpass("MCP connector token: ")
    if not re.fullmatch(r"[a-f0-9]{64}", connector_token):
        raise SystemExit("Expected a 64-character lowercase hexadecimal connector token.")

    result = subprocess.run(
        [*command, "--secrets-file", "/dev/stdin"], cwd=WORKER,
        env={**env, "CLOUDFLARE_API_TOKEN": api_token},
        input=json.dumps({"CONNECTOR_TOKEN": connector_token}), capture_output=True, text=True,
    )
    for stream in (result.stdout, result.stderr):
        print(stream.replace(api_token, "[redacted]").replace(connector_token, "[redacted]"), end="")
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
