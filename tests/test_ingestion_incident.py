from unittest.mock import Mock

from ingestion import incident


def test_incident_transitions_notify_once_and_clear_on_recovery(monkeypatch):
    issues, comments = [], []
    path = "repos/owner/repo/issues"

    def github(method, endpoint, payload=None):
        if method == "GET":
            if endpoint.startswith(path + "/42/comments?"):
                return comments
            assert endpoint.startswith(path + "?state=open")
            return [i for i in issues if i["state"] == "open"]
        if method == "PATCH":
            assert endpoint == path + "/42"
            issues[0].update(payload)
        elif endpoint == path:
            assert method == "POST"
            issues.append(dict(payload, number=42, state="open"))
        else:
            assert method == "POST" and endpoint == path + "/42/comments"
            comments.append(dict(payload, user={"login": incident.BOT}))

    monkeypatch.setattr(incident, "api", github)

    def run(keys):
        incident.reconcile("owner/repo", "https://example.org/run", keys)

    run([])
    assert not issues
    run(["provider-stale/ashby"])
    assert len(issues) == 1 and not comments
    run(["provider-stale/ashby", "degraded-ratio/shopify"])
    assert len(comments) == 1 and "degraded-ratio/shopify" in comments[-1]["body"]
    run(["degraded-ratio/shopify", "provider-stale/ashby"])
    assert len(comments) == 1
    run(["provider-stale/ashby"])
    assert len(comments) == 2 and "degraded-ratio/shopify" not in comments[-1]["body"]
    run([])
    run([])
    assert len(comments) == 3 and "cleared" in comments[-1]["body"]
    assert issues[0]["state"] == "closed"


def test_incident_update_retry_deduplicates_already_posted_transition(monkeypatch):
    state = '<!-- breaches: ["workflow-failure"] -->'
    old_issue = {"body": incident.MARKER + "\nPrevious incident", "number": 42}
    old_comment = {"body": "Already notified\n" + state, "user": {"login": incident.BOT}}
    monkeypatch.setattr(incident, "pages", lambda path: [old_comment] if path.endswith("/comments") else [old_issue])
    api = Mock()
    monkeypatch.setattr(incident, "api", api)
    incident.reconcile("owner/repo", "run", ["workflow-failure"])
    api.assert_called_once()
    assert api.call_args.args[:2] == ("PATCH", "repos/owner/repo/issues/42")
    assert state in api.call_args.args[2]["body"]


def test_missing_output_from_failed_job_opens_workflow_incident(monkeypatch):
    reconcile = Mock()
    monkeypatch.setattr(incident, "reconcile", reconcile)
    for key, value in {"GITHUB_REPOSITORY": "owner/repo", "GITHUB_SERVER_URL": "https://github.com",
                       "GITHUB_RUN_ID": "123", "ACTIVE_BREACHES": "", "SYNC_RESULT": "failure"}.items():
        monkeypatch.setenv(key, value)
    incident.main()
    reconcile.assert_called_once_with("owner/repo", "https://github.com/owner/repo/actions/runs/123", ["workflow-failure"])
