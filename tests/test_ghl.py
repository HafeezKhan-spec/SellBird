"""GoHighLevel handoff: classification, mocked API, and a dashboard that
never returns the token. No live HighLevel calls."""

import json
from types import SimpleNamespace

import httpx
import pytest

import sellbird.dashboard as dash
from sellbird.agents.handler import Handler, label_from_model
from sellbird.integrations import gohighlevel as ghl
from sellbird.models.prospect import Prospect
from sellbird.state import StateManager
from tests.test_dashboard_signals import client  # noqa: F401


def test_every_model_label_and_the_unclear_fallback():
    for label in (
        "accepted_offer", "interested", "meeting", "objection", "not_interested",
        "ooo", "wrong_person", "question", "unsubscribe", "escalate", "unclear",
    ):
        assert label_from_model(label) == label
        assert label_from_model(f"  {label.upper()}  ") == label
    assert label_from_model("not interested") == "not_interested"
    assert label_from_model("not-interested") == "not_interested"
    assert label_from_model("I am not interested") == "not_interested"
    assert label_from_model("") == "unclear"
    assert label_from_model("banana") == "unclear"
    assert label_from_model("maybe later?") == "unclear"
    # A word that merely contains another label is not that label.
    assert label_from_model("questionable") == "unclear"


def test_only_three_positive_replies_are_transferred():
    assert ghl.transfer_label("interested", "Sounds good.") == "interested"
    assert ghl.transfer_label("accepted_offer", "Yes please.") == "accepted_offer"
    assert ghl.transfer_label("question", "Can you send details?") == "question"
    assert ghl.transfer_label("meeting", "Can we schedule a call?") == "meeting"
    assert ghl.transfer_label("interested", "I booked a call for Thursday") == "meeting"
    for intent in ("objection", "not_interested", "ooo", "unsubscribe", "unclear", "escalate", "wrong_person"):
        assert ghl.transfer_label(intent, "hello") == ""


def test_connection_is_not_connected_without_credentials():
    from sellbird.config import GhlConfig
    assert GhlConfig().enabled is False
    assert ghl.connection_status({"token_set": False, "location_id": ""}) == "not_connected"
    assert ghl.connection_status({"token_set": True, "location_id": "loc"}) == "untested"
    assert ghl.connection_status(
        {"token_set": True, "location_id": "loc", "last_test": "ok"}) == "connected"
    assert ghl.connection_status(
        {"token_set": True, "location_id": "loc", "last_test": "fail"}) == "error"


def test_contact_fields_omit_tags_and_empty_phone():
    fields = ghl.contact_fields({
        "first_name": "Ada", "last_name": "Example", "email": "ada@example.com",
        "company": "Example Co", "phone": "", "website": "https://example.com",
        "city": "Austin", "state": "TX",
    })
    assert "tags" not in fields
    assert "phone" not in fields
    assert fields["email"] == "ada@example.com"
    assert fields["source"] == "Sellbird"
    note = ghl.note_text({
        "classification_label": "Interested", "lead_source": "cold_email",
        "title": "Owner", "campaign": "Spring", "reply_at": "2026-01-02T00:00:00",
        "summary": "They want details.", "reply": "Send me more.",
        "original_subject": "Quick note", "original_body": "Hello from us.",
    })
    assert "Sellbird - Interested" not in note
    assert "Send me more." in note and "Quick note" in note and "Hello from us." in note


@pytest.mark.asyncio
async def test_classifier_does_not_guess_question():
    handler = Handler.__new__(Handler)
    handler.config = SimpleNamespace(product=SimpleNamespace(offer=SimpleNamespace(entry="a written plan")))
    captured = {}

    class Brain:
        async def think(self, prompt, **kwargs):
            captured["prompt"] = prompt
            return "banana"

    handler.brain = Brain()
    prospect = Prospect(
        first_name="Ada", last_name="Example", title="Owner",
        company="Example Co", email="ada@example.com",
    )
    assert await handler._classify_intent("thanks", prospect) == "unclear"
    assert '"meeting"' in captured["prompt"]
    assert '"unclear"' in captured["prompt"]
    assert 'Do not guess "question"' in captured["prompt"]


def _config(enabled=True, location="loc_example", pipeline="pipe1", stage="stage1"):
    return SimpleNamespace(ghl=SimpleNamespace(
        enabled=enabled, location_id=location, pipeline_id=pipeline, stage_id=stage,
    ))


def _prospect():
    return Prospect(
        id="p-example", first_name="Ada", last_name="Example",
        email="ada@example.com", title="Owner", company="Example Co",
        phone="+15555550123", source="cold_email",
    )


async def _activate(state, monkeypatch, token="pit-test-token-not-real"):
    monkeypatch.setenv(ghl.TOKEN_ENV, token)
    await state.set_setting("ghl_saved", "1")
    await state.set_setting("ghl_enabled", "1")
    await state.set_setting("ghl_location_id", "loc_example")
    await state.set_setting("ghl_pipeline_id", "pipe1")
    await state.set_setting("ghl_stage_id", "stage1")


class _Script:
    def __init__(self, respond):
        self.calls = []
        self.respond = respond
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else {}
        self.calls.append({
            "method": request.method,
            "path": request.url.path,
            "body": body,
            "version": request.headers.get("version"),
        })
        status, payload = self.respond(request.url.path, body, self.calls)
        return httpx.Response(status, json=payload)

    def paths(self):
        return [c["path"] for c in self.calls]


def _ok(path, body, calls):
    assert not any(part in path for part in ("/conversations", "/messages", "sms", "/emails"))
    if path.endswith("/contacts/upsert"):
        assert "tags" not in body
        assert body["email"] == "ada@example.com"
        return 201, {"contact": {"id": "contact-1"}, "new": True}
    if path.endswith("/tags"):
        assert body["tags"] == ["Sellbird - Interested"]
        return 201, {"tags": ["sellbird - interested"], "tagsAdded": ["sellbird - interested"]}
    if path.endswith("/notes"):
        assert body["title"] == "From Sellbird"
        assert body["body"]
        return 201, {"note": {"id": "note-1"}}
    if path.endswith("/opportunities/upsert"):
        assert body["contactId"] == "contact-1"
        assert body["pipelineId"] == "pipe1"
        return 201, {"opportunity": {"id": "opp-1"}, "new": True}
    raise AssertionError(path)


@pytest.mark.asyncio
async def test_transfer_is_off_without_a_token(tmp_path, monkeypatch):
    monkeypatch.delenv(ghl.TOKEN_ENV, raising=False)
    state = StateManager(str(tmp_path / "t.db"))
    await state.init_db()
    result = await ghl.hand_off(
        state, _config(enabled=True), None,
        prospect=_prospect(), reply="Sounds good.", reply_at="", intent="interested",
    )
    assert result is None
    assert await state.ghl_transfer_counts() == {"transferred": 0, "pending": 0, "failed": 0}


@pytest.mark.asyncio
async def test_successful_transfer_then_no_second_call(tmp_path, monkeypatch):
    state = StateManager(str(tmp_path / "t.db"))
    await state.init_db()
    await _activate(state, monkeypatch)
    await state.add_outbox_item(
        prospect_id="p-example", to_email="ada@example.com",
        subject="Quick note", body="Hello from us.",
        send_at="2026-01-01T00:00:00", status="sent",
    )
    script = _Script(_ok)
    client = ghl.GhlClient("pit-test-token-not-real", "loc_example", transport=script.transport)
    row = await ghl.hand_off(
        state, _config(), None, prospect=_prospect(), reply="Send me more.",
        reply_at="2026-01-02T00:00:00", intent="question", client=client,
        campaign_id="",
    )
    assert row["status"] == "transferred"
    assert row["contact_id"] == "contact-1"
    assert row["note_id"] == "note-1"
    assert row["opportunity_id"] == "opp-1"
    assert script.calls[0]["version"] == "v3"
    note = next(c["body"]["body"] for c in script.calls if c["path"].endswith("/notes"))
    assert "Quick note" in note and "Hello from us." in note
    before = len(script.calls)
    again = await ghl.hand_off(
        state, _config(), None, prospect=_prospect(), reply="Send me more.",
        reply_at="2026-01-02T00:00:00", intent="question", client=client,
    )
    assert again["status"] == "transferred"
    assert len(script.calls) == before


@pytest.mark.asyncio
async def test_note_failure_retries_without_a_second_contact(tmp_path, monkeypatch):
    state = StateManager(str(tmp_path / "t.db"))
    await state.init_db()
    await _activate(state, monkeypatch)
    notes = {"n": 0}

    def respond(path, body, calls):
        if path.endswith("/notes"):
            notes["n"] += 1
            if notes["n"] == 1:
                return 500, {"message": "busy pit-test-token-not-real"}
        return _ok(path, body, calls)

    script = _Script(respond)
    client = ghl.GhlClient("pit-test-token-not-real", "loc_example", transport=script.transport)
    row = await ghl.hand_off(
        state, _config(), None, prospect=_prospect(), reply="Send me more.",
        reply_at="", intent="interested", client=client,
    )
    assert row["status"] == "failed"
    assert row["contact_id"] == "contact-1"
    assert "pit-test-token-not-real" not in (row["last_error"] or "")
    assert row["temporary"] == 1
    await state.save_ghl_transfer("p-example", {"next_retry_at": "2000-01-01T00:00:00"})
    recovered = await ghl.retry_transfer(state, _config(), "p-example", client=client)
    assert recovered["status"] == "transferred"
    assert recovered["note_id"] == "note-1"
    assert sum(1 for p in script.paths() if p.endswith("/contacts/upsert")) == 1


@pytest.mark.asyncio
async def test_duplicate_opportunity_keeps_the_existing_id(tmp_path, monkeypatch):
    state = StateManager(str(tmp_path / "t.db"))
    await state.init_db()
    await _activate(state, monkeypatch)

    def respond(path, body, calls):
        if path.endswith("/opportunities/upsert"):
            return 400, {"code": "OPPORTUNITY_NO_DUPLICATE", "meta": {"existingId": "opp-existing"}}
        return _ok(path, body, calls)

    script = _Script(respond)
    client = ghl.GhlClient("pit-test-token-not-real", "loc_example", transport=script.transport)
    row = await ghl.hand_off(
        state, _config(), None, prospect=_prospect(), reply="Can we talk?",
        reply_at="", intent="meeting", client=client,
    )
    assert row["status"] == "transferred"
    assert row["opportunity_id"] == "opp-existing"


@pytest.mark.asyncio
async def test_negative_replies_are_not_transferred(tmp_path, monkeypatch):
    state = StateManager(str(tmp_path / "t.db"))
    await state.init_db()
    await _activate(state, monkeypatch)

    def respond(path, body, calls):
        raise AssertionError(path)

    client = ghl.GhlClient("pit-test-token-not-real", "loc_example", transport=httpx.MockTransport(respond))
    for intent in ("objection", "not_interested", "ooo", "unsubscribe", "unclear"):
        result = await ghl.hand_off(
            state, _config(), None, prospect=_prospect(), reply="No thanks.",
            reply_at="", intent=intent, client=client,
        )
        assert result is None


@pytest.mark.asyncio
async def test_a_future_retry_waits_unless_forced(tmp_path, monkeypatch):
    state = StateManager(str(tmp_path / "t.db"))
    await state.init_db()
    await _activate(state, monkeypatch)
    await state.save_ghl_transfer("p-example", {
        "status": "failed", "temporary": 1, "attempts": 1,
        "email": "ada@example.com", "next_retry_at": "2999-01-01T00:00:00",
        "payload_json": json.dumps({"email": "ada@example.com", "reply": "Send me more."}),
    })
    calls = {"n": 0}

    def respond(request):
        calls["n"] += 1
        return httpx.Response(500, json={"message": "no"})

    client = ghl.GhlClient("t", "loc_example", transport=httpx.MockTransport(respond))
    waiting = await ghl.retry_transfer(state, _config(), "p-example", client=client)
    assert waiting["status"] == "failed"
    assert calls["n"] == 0
    forced = await ghl.retry_transfer(state, _config(), "p-example", force=True, client=client)
    assert forced["status"] == "failed"
    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_pending_transfer_is_retried(tmp_path, monkeypatch):
    state = StateManager(str(tmp_path / "t.db"))
    await state.init_db()
    await _activate(state, monkeypatch)
    await state.save_ghl_transfer("p-example", {
        "status": "pending", "temporary": 0, "attempts": 1,
        "contact_id": "contact-1", "email": "ada@example.com",
        "payload_json": json.dumps({
            "email": "ada@example.com", "reply": "Send me more.",
            "classification_label": "Interested", "name": "Ada Example",
        }),
    })
    script = _Script(_ok)
    client = ghl.GhlClient("pit-test-token-not-real", "loc_example", transport=script.transport)
    row = await ghl.retry_transfer(state, _config(), "p-example", client=client)
    assert row["status"] == "transferred"
    assert not any(p.endswith("/contacts/upsert") for p in script.paths())


@pytest.mark.asyncio
async def test_migration_replay_keeps_the_transfer_table(tmp_path):
    state = StateManager(str(tmp_path / "t.db"))
    await state.init_db()
    await state.init_db()
    assert await state.get_ghl_transfer("nobody") is None
    assert await state.ghl_transfer_counts() == {"transferred": 0, "pending": 0, "failed": 0}


def test_settings_page_has_the_gohighlevel_section(client):  # noqa: F811
    page = client.get("/")
    assert page.status_code == 200
    assert 'id="ghl"' in page.text
    script = client.get("/static/app.js")
    assert script.status_code == 200
    assert "function loadGhl(" in script.text
    assert "Sellbird - Interested" in script.text
    assert "GHL_PRIVATE_TOKEN" not in script.text


def test_dashboard_hides_the_token_and_starts_disconnected(client, monkeypatch, tmp_path):  # noqa: F811
    env = tmp_path / ".env"
    env.write_text("", encoding="utf-8")
    monkeypatch.setattr(dash, "ENV_FILE", env)
    monkeypatch.delenv(ghl.TOKEN_ENV, raising=False)
    secret = "pit-dashboard-secret-not-real"
    try:
        status = client.get("/api/ghl")
        assert status.status_code == 200
        body = status.json()
        assert body["status"] == "not_connected"
        assert body["status_label"] == "Not connected"
        assert body["enabled"] is False
        assert body["token_set"] is False
        assert "token" not in body
        assert secret not in status.text

        refused = client.post("/api/ghl", json={
            "location_id": "", "enabled": True, "pipeline_id": "", "stage_id": "",
        })
        assert refused.status_code == 400
        assert secret not in refused.text

        saved = client.post("/api/ghl", json={
            "location_id": "loc_example", "pipeline_id": "", "stage_id": "",
            "enabled": False, "token": secret,
        })
        assert saved.status_code == 200
        saved_body = saved.json()
        assert saved_body["success"] is True
        assert saved_body["token_set"] is True
        assert saved_body["status"] == "untested"
        assert saved_body["enabled"] is False
        assert "token" not in saved_body
        assert secret not in saved.text
        assert secret in env.read_text(encoding="utf-8")

        again = client.get("/api/ghl")
        assert secret not in again.text
        assert again.json()["counts"] == {"transferred": 0, "pending": 0, "failed": 0}

        missing = client.post("/api/ghl/retry/not-a-lead")
        assert missing.status_code == 400
        bad = client.post("/api/ghl/retry/../etc")
        assert bad.status_code == 404
    finally:
        monkeypatch.delenv(ghl.TOKEN_ENV, raising=False)
