"""Report one Apply observation. Never send the build's publication credentials."""

import json
import os
import sys
import urllib.parse
import urllib.request

ENDPOINT = "https://queria.io/api/oidc/github/dataset-events"
SCOPES = {
    "dataset-municipalities": {
        "sync": "apply", "themes": "apply", "pref-tokyo": "apply", "notices": "apply",
    },
    "dataset-e-stat": {"sync": "apply"},
    "dataset-houjin-bangou": {"sync": "full", "sync-daily": "diff"},
}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def scope_for(env):
    if env.get("GITHUB_REF") != "refs/heads/main":
        return None
    if env.get("GITHUB_EVENT_NAME") not in {"push", "schedule", "workflow_dispatch"}:
        return None
    for repo, workflows in SCOPES.items():
        for workflow, scope in workflows.items():
            ref = f"queria-io/{repo}/.github/workflows/{workflow}.yml@refs/heads/main"
            if env.get("GITHUB_WORKFLOW_REF") == ref:
                return scope
    return None


def report(state, target, start_date=None, through=None, mode=None):
    scope = scope_for(os.environ)
    if not scope:
        return
    if state == "fetched":
        if not start_date or not through or mode not in {"diff", "full"} or scope not in {"diff", "full"}:
            raise ValueError("fetched requires the actual range and mode")
        # A daily run may bootstrap the full dataset.
        scope = mode
    url = os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"]
    bearer = os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]
    url += ("&" if "?" in url else "?") + urllib.parse.urlencode({"audience": ENDPOINT})
    client = urllib.request.build_opener(NoRedirect())
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {bearer}"})
    with client.open(request, timeout=2) as response:
        token = json.load(response)["value"]

    paths = target.split() if state == "planned" else [target]
    for start in range(0, len(paths), 100):
        payload = {"state": state, "scope": scope}
        if state == "planned":
            payload["paths"] = paths[start:start + 100]
        else:
            payload["path"] = target
        if state == "fetched":
            payload.update({"from": start_date, "through": through})
        request = urllib.request.Request(
            ENDPOINT, data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        )
        with client.open(request, timeout=2):
            pass


if __name__ == "__main__":
    try:
        report(*sys.argv[1:])
    except Exception as exc:
        # Neither token nor the request URL belongs in the log.
        print(f"::warning::Dataset observation unavailable ({type(exc).__name__})", file=sys.stderr)
