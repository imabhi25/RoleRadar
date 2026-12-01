"""Reconcile a production ingestion incident from stable breach IDs emitted by the scheduler."""
import json
import os
import subprocess

MARKER = "<!-- roleradar-ingestion-incident -->"
STATE_PREFIX = "<!-- breaches: "
BOT = "github-actions[bot]"


def api(method, path, payload=None):
    args = ["gh", "api", "--method", method, path]
    if payload is not None:
        args.extend(["--input", "-"])
    response = subprocess.check_output(args, input=json.dumps(payload) if payload is not None else None, text=True)
    return json.loads(response)


def pages(path):
    separator = "&" if "?" in path else "?"
    page = 1
    while True:
        items = api("GET", f"{path}{separator}per_page=100&page={page}")
        yield from items
        if len(items) < 100:
            return
        page += 1


def reconcile(repo, run_url, breaches):
    path = f"repos/{repo}/issues"
    issue = next((i for i in pages(path + f"?state=open&creator={BOT}")
                  if "pull_request" not in i and (i["body"] or "").startswith(MARKER)), None)
    keys = sorted(set(breaches))
    state = STATE_PREFIX + json.dumps(keys) + " -->"
    summary = "Active breaches: " + ", ".join(keys) if keys else "All active breaches cleared."
    message = f"{summary}\n\n[Ingestion run]({run_url})\n\n{state}"
    body = f"{MARKER}\n{message}"
    if issue is None:
        if keys:
            api("POST", path, {"title": "Production ingestion needs attention", "body": body})
        return

    path += f"/{issue['number']}"
    if state not in issue["body"].splitlines():
        # If the comment succeeded but updating the issue failed, retry just the issue update.
        last_notice = ""
        for comment in pages(path + "/comments"):
            content = (comment["body"] or "").splitlines()
            if comment["user"]["login"] == BOT and content and content[-1].startswith(STATE_PREFIX):
                last_notice = content[-1]
        if last_notice != state:
            api("POST", path + "/comments", {"body": message})
    api("PATCH", path, {"body": body, "state": "open" if keys else "closed"})


def main():
    repo = os.environ["GITHUB_REPOSITORY"]
    keys = json.loads(os.environ.get("ACTIVE_BREACHES") or "[]")
    if not keys and os.environ["SYNC_RESULT"] == "failure":
        keys = ["workflow-failure"]
    reconcile(repo, f"{os.environ['GITHUB_SERVER_URL']}/{repo}/actions/runs/{os.environ['GITHUB_RUN_ID']}", keys)


if __name__ == "__main__":
    main()
