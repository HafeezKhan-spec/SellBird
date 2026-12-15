"""GoHighLevel: hand a positive reply to the team's account.

Sellbird keeps finding people and reading replies. When a reply is genuinely
interested, asks for more information, or asks for a call, and the transfer
is switched on, this module creates or updates that contact with the official
API (version v3). It never sends email or SMS through GoHighLevel.

The Private Integration Token stays in ``.env`` (``GHL_PRIVATE_TOKEN``).
Location, pipeline and the on/off switch are saved in the local database
when you use the dashboard, or read from ``ghl:`` in the config file when
you have not saved them there yet. Transfer stays off until you turn it on.

Endpoints, checked against the HighLevel API docs (Version header ``v3``):

- ``POST /contacts/upsert`` creates or updates by the location's duplicate
  rule. Tags are left off this call, because a tag list here replaces every
  tag the contact already has.
- ``POST /contacts/{id}/tags`` adds ``Sellbird - Interested`` and leaves
  other tags in place.
- ``POST /contacts/{id}/notes`` carries the reply, the original email, the
  summary and the rest of the detail. A note has no idempotency key, so a
  retry skips it once its id is saved.
- ``POST /opportunities/upsert`` runs only when a pipeline and stage are
  selected. With a contact id and pipeline id it updates the newest
  opportunity in that pipeline, or creates one. A duplicate response of
  ``OPPORTUNITY_NO_DUPLICATE`` is also kept, using the existing id.
- ``GET /locations/{id}`` is the connection test.
- ``GET /opportunities/pipelines`` fills the dashboard dropdowns.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone

import httpx

from sellbird.booking import said_they_booked

logger = logging.getLogger("sellbird.gohighlevel")

API_BASE = "https://services.leadconnectorhq.com"
API_VERSION = "v3"
TOKEN_ENV = "GHL_PRIVATE_TOKEN"
TAG = "Sellbird - Interested"
MAX_AUTO_ATTEMPTS = 5

# Model labels that are handed over, and the words stored on the transfer.
CLASSIFICATION = {
    "interested": "Interested",
    "accepted_offer": "Interested",
    "question": "Requesting more information",
    "meeting": "Meeting or call requested",
}

_TIMEOUT = httpx.Timeout(connect=10.0, read=30.0, write=10.0, pool=10.0)


class GhlError(Exception):
    def __init__(self, message: str, *, status: int = 0, temporary: bool = False):
        super().__init__(message)
        self.status = status
        self.temporary = temporary


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso(when: datetime | None = None) -> str:
    return (when or _now()).isoformat(timespec="seconds")


def _redact(text: str, token: str) -> str:
    if token and text:
        text = text.replace(token, "[redacted]")
    return (text or "")[:300]


def private_token() -> str:
    """The token from the environment, or from ``.env`` when the process
    started before it was saved. Never logged."""
    env = (os.environ.get(TOKEN_ENV) or "").strip()
    if env:
        return env
    try:
        from sellbird.dashboard import ENV_FILE
        path = ENV_FILE
    except Exception:
        from sellbird.paths import PROJECT_ROOT
        path = PROJECT_ROOT / ".env"
    if not path.is_file():
        return ""
    try:
        from sellbird.textio import read_user_text
        for line in read_user_text(path).splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, _, value = stripped.partition("=")
            if key.strip() == TOKEN_ENV:
                return value.strip().strip("'\"")
    except OSError:
        return ""
    return ""


def transfer_label(intent: str, reply_text: str) -> str:
    """The model label to hand over, or '' when this reply stays in Sellbird.

    A reply that says they already booked is a meeting request even when the
    model called it interest or a question.
    """
    if intent in ("interested", "question", "accepted_offer") and said_they_booked(reply_text or ""):
        return "meeting"
    if intent in CLASSIFICATION:
        return intent
    return ""


def split_location(location: str) -> tuple[str, str]:
    parts = [p.strip() for p in (location or "").split(",") if p.strip()]
    if len(parts) >= 2:
        return parts[0][:80], parts[1][:80]
    return (parts[0][:80] if parts else ""), ""


async def resolved_settings(state, config) -> dict:
    """Dashboard values when they have been saved, otherwise the config file."""
    saved = (await state.get_setting("ghl_saved")) == "1"
    yaml_ghl = getattr(config, "ghl", None)
    if saved:
        enabled = (await state.get_setting("ghl_enabled")) == "1"
        location_id = await state.get_setting("ghl_location_id")
        pipeline_id = await state.get_setting("ghl_pipeline_id")
        stage_id = await state.get_setting("ghl_stage_id")
    else:
        enabled = bool(getattr(yaml_ghl, "enabled", False))
        location_id = str(getattr(yaml_ghl, "location_id", "") or "")
        pipeline_id = str(getattr(yaml_ghl, "pipeline_id", "") or "")
        stage_id = str(getattr(yaml_ghl, "stage_id", "") or "")
    token = private_token()
    return {
        "enabled": enabled,
        "location_id": (location_id or "").strip(),
        "pipeline_id": (pipeline_id or "").strip(),
        "stage_id": (stage_id or "").strip(),
        "token_set": bool(token),
        "token": token,
        "active": bool(enabled and token and (location_id or "").strip()),
        "last_test": await state.get_setting("ghl_last_test"),
        "last_test_at": await state.get_setting("ghl_last_test_at"),
        "location_name": await state.get_setting("ghl_location_name"),
    }


def connection_status(settings: dict) -> str:
    if not settings.get("token_set") or not settings.get("location_id"):
        return "not_connected"
    if settings.get("last_test") == "ok":
        return "connected"
    if settings.get("last_test") == "fail":
        return "error"
    return "untested"


class GhlClient:
    def __init__(self, token: str, location_id: str, transport: httpx.AsyncBaseTransport | None = None):
        self.token = token
        self.location_id = location_id
        self._transport = transport

    async def _request(self, method: str, path: str, *, body: dict | None = None,
                       params: dict | None = None) -> tuple[int, dict]:
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Version": API_VERSION,
            "Accept": "application/json",
        }
        try:
            async with httpx.AsyncClient(base_url=API_BASE, transport=self._transport,
                                         timeout=_TIMEOUT) as client:
                response = await client.request(method, path, headers=headers, json=body, params=params)
        except httpx.HTTPError as e:
            raise GhlError("Could not reach GoHighLevel.", status=0, temporary=True) from e
        payload: dict = {}
        if response.content:
            try:
                parsed = response.json()
                if isinstance(parsed, dict):
                    payload = parsed
            except json.JSONDecodeError:
                payload = {}
        if response.status_code >= 400:
            temporary = response.status_code in (408, 429) or response.status_code >= 500
            message = payload.get("message") or payload.get("error") or f"HTTP {response.status_code}"
            if isinstance(message, list):
                message = "; ".join(str(part) for part in message)
            raise GhlError(
                _redact(f"HTTP {response.status_code}: {message}", self.token),
                status=response.status_code,
                temporary=temporary,
            )
        return response.status_code, payload

    async def test_connection(self) -> str:
        """Return the sub-account name. Raises GhlError when the token or location is wrong."""
        _, payload = await self._request("GET", f"/locations/{self.location_id}")
        location = payload.get("location") if isinstance(payload.get("location"), dict) else payload
        name = str((location or {}).get("name") or "").strip()
        return name or self.location_id

    async def pipelines(self) -> list[dict]:
        _, payload = await self._request(
            "GET", "/opportunities/pipelines", params={"locationId": self.location_id})
        rows = []
        for pipeline in payload.get("pipelines") or []:
            if not isinstance(pipeline, dict) or not pipeline.get("id"):
                continue
            stages = []
            for stage in pipeline.get("stages") or []:
                if isinstance(stage, dict) and stage.get("id"):
                    stages.append({"id": str(stage["id"]), "name": str(stage.get("name") or "Stage")})
            rows.append({"id": str(pipeline["id"]), "name": str(pipeline.get("name") or "Pipeline"),
                         "stages": stages})
        return rows

    async def upsert_contact(self, fields: dict) -> str:
        body = {"locationId": self.location_id, **fields}
        body.pop("tags", None)
        _, payload = await self._request("POST", "/contacts/upsert", body=body)
        contact = payload.get("contact") if isinstance(payload.get("contact"), dict) else payload
        contact_id = str((contact or {}).get("id") or "")
        if not contact_id:
            raise GhlError("GoHighLevel did not return a contact id.", status=201, temporary=True)
        return contact_id

    async def add_tag(self, contact_id: str) -> None:
        await self._request("POST", f"/contacts/{contact_id}/tags", body={"tags": [TAG]})

    async def create_note(self, contact_id: str, body: str) -> str:
        _, payload = await self._request(
            "POST", f"/contacts/{contact_id}/notes",
            body={"body": body[:8000], "title": "From Sellbird"},
        )
        note = payload.get("note") if isinstance(payload.get("note"), dict) else payload
        return str((note or {}).get("id") or "")

    async def create_opportunity_keeping_existing(self, *, contact_id: str, name: str,
                                                  pipeline_id: str, stage_id: str) -> str:
        body = {
            "pipelineId": pipeline_id,
            "locationId": self.location_id,
            "name": (name or "Sellbird lead")[:255],
            "status": "open",
            "contactId": contact_id,
            "pipelineStageId": stage_id,
        }
        try:
            async with httpx.AsyncClient(base_url=API_BASE, transport=self._transport,
                                         timeout=_TIMEOUT) as client:
                response = await client.post(
                    "/opportunities/upsert",
                    headers={
                        "Authorization": f"Bearer {self.token}",
                        "Version": API_VERSION,
                        "Accept": "application/json",
                        "Content-Type": "application/json",
                    },
                    json=body,
                )
        except httpx.HTTPError as e:
            raise GhlError("Could not reach GoHighLevel.", status=0, temporary=True) from e
        payload: dict = {}
        if response.content:
            try:
                parsed = response.json()
                if isinstance(parsed, dict):
                    payload = parsed
            except json.JSONDecodeError:
                payload = {}
        if response.status_code == 400 and payload.get("code") == "OPPORTUNITY_NO_DUPLICATE":
            existing = str((payload.get("meta") or {}).get("existingId") or "")
            if existing:
                return existing
        if response.status_code >= 400:
            temporary = response.status_code in (408, 429) or response.status_code >= 500
            message = payload.get("message") or payload.get("error") or f"HTTP {response.status_code}"
            if isinstance(message, list):
                message = "; ".join(str(part) for part in message)
            raise GhlError(_redact(f"HTTP {response.status_code}: {message}", self.token),
                           status=response.status_code, temporary=temporary)
        opp = payload.get("opportunity") if isinstance(payload.get("opportunity"), dict) else payload
        opp_id = str((opp or {}).get("id") or "")
        if not opp_id:
            raise GhlError("GoHighLevel did not return an opportunity id.", status=201, temporary=True)
        return opp_id


def contact_fields(lead: dict) -> dict:
    """Standard contact fields. Tags are intentionally absent."""
    fields = {
        "firstName": (lead.get("first_name") or "")[:100],
        "lastName": (lead.get("last_name") or "")[:100],
        "email": (lead.get("email") or "").strip(),
        "companyName": (lead.get("company") or "")[:200],
        "source": "Sellbird",
    }
    name = " ".join(part for part in (fields["firstName"], fields["lastName"]) if part).strip()
    if name:
        fields["name"] = name[:200]
    phone = "".join(ch for ch in (lead.get("phone") or "") if ch.isdigit() or ch == "+")
    if phone:
        fields["phone"] = phone[:30]
    website = (lead.get("website") or "").strip()
    if website:
        fields["website"] = website[:300]
    if lead.get("city"):
        fields["city"] = lead["city"]
    if lead.get("state"):
        fields["state"] = lead["state"]
    if lead.get("timezone"):
        fields["timezone"] = lead["timezone"][:80]
    return {k: v for k, v in fields.items() if v}


def note_text(lead: dict) -> str:
    lines = [
        f"Classification: {lead.get('classification_label') or ''}",
        f"Lead source: {lead.get('lead_source') or ''}",
        f"Job title: {lead.get('title') or ''}",
        f"Campaign: {lead.get('campaign') or ''}",
        f"Reply at: {lead.get('reply_at') or ''}",
        "",
        "Summary:",
        (lead.get("summary") or "").strip(),
        "",
        "Customer reply:",
        (lead.get("reply") or "").strip(),
        "",
        "Original email:",
        (lead.get("original_subject") or "").strip(),
        (lead.get("original_body") or "").strip(),
    ]
    return "\n".join(lines).strip()


def plain_summary(classification_label: str, reply: str) -> str:
    text = " ".join((reply or "").split())
    if len(text) > 400:
        text = text[:400].rstrip() + "..."
    return f"{classification_label}. {text}".strip()


async def ai_summary(brain, classification_label: str, reply: str) -> str:
    """A short summary from the model, or the reply itself when the model is down."""
    fallback = plain_summary(classification_label, reply)
    if brain is None:
        return fallback
    try:
        text = await brain.think(
            "Summarize this email reply in two short sentences for a CRM note. "
            "Use only what the reply says. Do not invent prices, dates, or promises.\n\n"
            f"Classification: {classification_label}\n\n{reply[:2000]}",
            session_id="sellbird-handler",
            agent="handler",
            task="ghl_summary",
        )
    except Exception:
        logger.info("GoHighLevel: the summary used the reply text.")
        return fallback
    cleaned = " ".join((text or "").split())
    return cleaned[:1500] if cleaned else fallback


def _backoff(attempts: int) -> str:
    minutes = min(60, 2 ** max(1, attempts))
    return _iso(_now() + timedelta(minutes=minutes))


async def _fail(state, prospect_id: str, attempts: int, error: GhlError) -> dict:
    temporary = bool(error.temporary and attempts < MAX_AUTO_ATTEMPTS)
    await state.save_ghl_transfer(prospect_id, {
        "status": "failed",
        "attempts": attempts,
        "last_error": str(error)[:500],
        "temporary": 1 if temporary else 0,
        "next_retry_at": _backoff(attempts) if temporary else "",
        "updated_at": _iso(),
    })
    row = await state.get_ghl_transfer(prospect_id)
    return row or {"status": "failed", "prospect_id": prospect_id}


async def execute_transfer(state, client: GhlClient, prospect_id: str, lead: dict,
                           *, pipeline_id: str, stage_id: str) -> dict:
    """Run the API calls for a saved row. Stops after a confirmed contact.

    Each finished step is saved, so a retry does not create a second contact,
    note, or opportunity.
    """
    row = await state.get_ghl_transfer(prospect_id) or {}
    if row.get("status") == "transferred" and row.get("contact_id"):
        return row
    attempts = int(row.get("attempts") or 0) + 1
    await state.save_ghl_transfer(prospect_id, {
        "attempts": attempts,
        "status": "pending",
        "updated_at": _iso(),
        "payload_json": json.dumps(lead),
        "email": lead.get("email") or "",
        "name": lead.get("name") or "",
        "classification": lead.get("classification_label") or "",
        "conversation_id": lead.get("conversation_id") or "",
    })
    contact_id = row.get("contact_id") or ""
    note_id = row.get("note_id") or ""
    opportunity_id = row.get("opportunity_id") or ""
    try:
        if not contact_id:
            contact_id = await client.upsert_contact(contact_fields(lead))
            await state.save_ghl_transfer(prospect_id, {"contact_id": contact_id, "updated_at": _iso()})
        await client.add_tag(contact_id)
        if not note_id:
            note_id = await client.create_note(contact_id, note_text(lead))
            if not note_id:
                raise GhlError("GoHighLevel did not return a note id.", status=201, temporary=True)
            await state.save_ghl_transfer(prospect_id, {"note_id": note_id, "updated_at": _iso()})
        if pipeline_id and stage_id and not opportunity_id:
            opportunity_id = await client.create_opportunity_keeping_existing(
                contact_id=contact_id,
                name=lead.get("company") or lead.get("name") or lead.get("email") or "Sellbird lead",
                pipeline_id=pipeline_id,
                stage_id=stage_id,
            )
            if opportunity_id:
                await state.save_ghl_transfer(prospect_id, {
                    "opportunity_id": opportunity_id, "updated_at": _iso()})
    except GhlError as e:
        logger.info("GoHighLevel transfer did not finish (HTTP %s).", e.status or "network")
        return await _fail(state, prospect_id, attempts, e)
    now = _iso()
    await state.save_ghl_transfer(prospect_id, {
        "status": "transferred",
        "temporary": 0,
        "last_error": "",
        "next_retry_at": "",
        "transferred_at": now,
        "updated_at": now,
        "contact_id": contact_id,
    })
    logger.info("GoHighLevel transfer confirmed for one contact.")
    return await state.get_ghl_transfer(prospect_id) or {"status": "transferred"}


async def hand_off(state, config, brain, *, prospect, reply: str, reply_at: str,
                   intent: str, conversation_id: str = "", campaign_id: str = "",
                   client: GhlClient | None = None) -> dict | None:
    """Transfer one positive reply. None when the switch is off or this
    reply is not one of the three categories. Does not send mail."""
    settings = await resolved_settings(state, config)
    label_key = transfer_label(intent, reply)
    if not label_key:
        return None
    if not settings["active"]:
        return None
    existing = await state.get_ghl_transfer(prospect.id)
    if existing and existing.get("status") == "transferred":
        return existing
    company = None
    if getattr(prospect, "company_id", ""):
        company = await state.get_company(prospect.company_id)
    city, state_name = split_location(getattr(company, "location", "") if company else "")
    website = ""
    if company is not None:
        website = getattr(company, "website", "") or getattr(company, "domain", "") or ""
    subject, body = await state.first_sent_email(prospect.id)
    classification = CLASSIFICATION[label_key]
    summary = plain_summary(classification, reply)
    if not (existing and existing.get("payload_json")):
        summary = await ai_summary(brain, classification, reply)
    lead = {
        "first_name": prospect.first_name or "",
        "last_name": prospect.last_name or "",
        "name": " ".join(part for part in (prospect.first_name, prospect.last_name) if part).strip()
                or (prospect.email or ""),
        "email": prospect.email or "",
        "phone": prospect.phone or (getattr(company, "phone", "") if company else ""),
        "company": prospect.company or (getattr(company, "name", "") if company else ""),
        "website": website,
        "title": prospect.title or "",
        "city": city,
        "state": state_name,
        "timezone": prospect.timezone or "",
        "lead_source": prospect.source or "cold_email",
        "campaign": await state.campaign_name(campaign_id),
        "original_subject": subject,
        "original_body": body,
        "reply": reply or "",
        "reply_at": reply_at or _iso(),
        "summary": summary,
        "classification_label": classification,
        "conversation_id": conversation_id,
    }
    if existing and existing.get("payload_json"):
        try:
            saved = json.loads(existing["payload_json"])
            if isinstance(saved, dict) and saved.get("email"):
                lead = saved
        except json.JSONDecodeError:
            pass
    api = client or GhlClient(settings["token"], settings["location_id"])
    return await execute_transfer(
        state, api, prospect.id, lead,
        pipeline_id=settings["pipeline_id"], stage_id=settings["stage_id"],
    )


async def retry_transfer(state, config, prospect_id: str, *, force: bool = False,
                         client: GhlClient | None = None) -> dict:
    """Try one saved transfer again. ``force`` is the dashboard Retry button."""
    settings = await resolved_settings(state, config)
    row = await state.get_ghl_transfer(prospect_id)
    if row is None:
        raise GhlError("There is no transfer for that lead.")
    if row.get("status") == "transferred":
        return row
    if not force and row.get("status") != "pending":
        if not row.get("temporary") or int(row.get("attempts") or 0) >= MAX_AUTO_ATTEMPTS:
            return row
        due = row.get("next_retry_at") or ""
        if due and due > _iso():
            return row
    if not settings["active"]:
        raise GhlError("GoHighLevel is not connected.")
    try:
        lead = json.loads(row.get("payload_json") or "{}")
    except json.JSONDecodeError:
        lead = {}
    if not isinstance(lead, dict) or not lead.get("email"):
        raise GhlError("The saved transfer has no email to send.")
    api = client or GhlClient(settings["token"], settings["location_id"])
    return await execute_transfer(
        state, api, prospect_id, lead,
        pipeline_id=settings["pipeline_id"], stage_id=settings["stage_id"],
    )


async def retry_due(state, config) -> int:
    """Retry temporary failures whose wait has passed. Never raises."""
    try:
        settings = await resolved_settings(state, config)
        if not settings["active"]:
            return 0
        rows = await state.ghl_due_retries(_iso())
    except Exception:
        logger.info("GoHighLevel: could not list transfers to retry.")
        return 0
    done = 0
    for row in rows:
        if row.get("status") == "transferred":
            continue
        try:
            result = await retry_transfer(state, config, row["prospect_id"])
        except GhlError:
            continue
        if result.get("status") == "transferred":
            done += 1
    if done:
        logger.info("GoHighLevel: %s transfer(s) confirmed on retry.", done)
    return done
