"""``POST /v1/crew/owner/bots/{slug}/restart``: a new engine session for one Bot."""

from __future__ import annotations

from typing import Any

from e2e.crew_api_contract_spec import APP, OWNER, Case


def _restarted(body: Any) -> None:
    assert body["engine"] in {"running", "not_started"}, body
    assert body["stopped_turn"] is False and body["queued"] == 0, body


CASES = [
    Case(
        "the owner restarts an idle Bot",
        OWNER,
        200,
        path=lambda gateway: {"slug": gateway.owner_bot[0]},
        check=_restarted,
    ),
    Case("a Bot no one has is not found", OWNER, 404, "not_found", path={"slug": "no-such-bot"}),
    Case(
        "an app is refused on an Owner route", APP, 403, "owner_only", path={"slug": "no-such-bot"}
    ),
]
