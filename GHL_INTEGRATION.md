# GoHighLevel

Sellbird can hand a positive reply to a GoHighLevel sub-account. It creates or updates the contact, adds the tag `Sellbird - Interested`, writes one note, and, if you pick a pipeline, adds or updates one opportunity. It never sends email or SMS through GoHighLevel. Your team, or a workflow you build there, takes the conversation from that point.

Transfer stays **off** until you turn it on. With no token and no Location ID the dashboard says **Not connected**, and Sellbird keeps handling replies itself.

## What gets transferred

Only these replies:

- Interested
- Requesting more information
- Meeting or call requested (including a reply that says they already booked)

These stay in Sellbird for you to read. They are not transferred:

- Unclear replies
- Objections
- Not interested
- Unsubscribe
- Out of office and other automated replies
- Wrong person
- Angry or legal replies

A reply Sellbird cannot classify is left as unclear. It is not treated as a question.

## Create a Private Integration Token

Use a **sub-account** token, not an agency token.

1. Open the sub-account in GoHighLevel.
2. Go to **Settings → Private Integrations**.
3. Create an integration. Name it something you will recognize, such as Sellbird.
4. Select only these scopes:
   - `contacts.readonly`
   - `contacts.write`
   - `opportunities.readonly`
   - `opportunities.write`
   - `locations.readonly`
5. Copy the token when it is shown. GoHighLevel shows it once.

The token is a Private Integration Token for API v3 (`Version: v3`, base URL `https://services.leadconnectorhq.com`). The old API key (v1) is not used.

## Find the Location ID

The Location ID is the sub-account id.

- **Settings → Business Profile**, or
- the id in the browser address after `/location/` while that sub-account is open.

In that same sub-account, set **Allow Duplicate Contact** so email is checked (email first if both email and phone are checked). Sellbird matches contacts by email. It does not send a phone when it does not have one. It never replaces existing tags: the interested tag is added with the add-tags call, not on the contact upsert.

## Configure it in Sellbird

Open the dashboard and go to **Set up → GoHighLevel**.

1. Paste the Private Integration Token. Saving writes it to `.env` as `GHL_PRIVATE_TOKEN`. The page does not show the saved token again. Leave the box empty to keep the token you already saved.
2. Paste the Location ID.
3. Click **Test connection**. Nothing is created. A success names the sub-account and the status becomes **Connected**.
4. Optional: choose a pipeline and a stage. Leave both empty to skip opportunities.
5. Click **Save**.
6. Turn on **Transfer interested replies automatically** only when the test has succeeded. The switch stays off until you turn it on, and it cannot turn on without a token and a Location ID.

You can also put the token in `.env` yourself:

```
GHL_PRIVATE_TOKEN=
```

Location, pipeline, stage, and the on/off switch are stored in the local database after you save them on this page. Until that first save, Sellbird reads `ghl:` from the config file it already uses (`sellbird.local.yaml` when that file exists, otherwise `sellbird.yaml`):

```yaml
ghl:
  enabled: false
  location_id: ""
  pipeline_id: ""
  stage_id: ""
```

Do not put the token in that file.

On a server or in Docker, set `GHL_PRIVATE_TOKEN` in the environment. The database lives in the data volume, so the location and the switch survive a restart. Sellbird only needs outbound HTTPS. It does not open a new port.

## What the contact contains

- Name, email, phone (when Sellbird has one), company, website, city, state, timezone
- Source set to `Sellbird`
- Tag `Sellbird - Interested` added beside any tags already on the contact
- One note titled **From Sellbird**: classification, lead source, job title, campaign, reply time, a short summary, the customer's reply, and the original email subject and body

The job title is in the note. It is not a standard GoHighLevel contact field.

A transfer is marked transferred only after the contact, tag, note, and (when selected) opportunity calls succeed. A retry uses the ids already saved, so it does not create a second contact or a second note. The opportunity call is an upsert for that contact in the pipeline you picked, so a retry updates the same opportunity. Temporary failures (the network, 408, 429, and 5xx) are retried on their own, up to five times, with a wait between tries. Use **Retry** on a failed row to try again immediately.

## Test it

Automated tests use mocked HighLevel responses. They do not call GoHighLevel and they do not send email:

```bash
python -m pytest tests/test_ghl.py -q
```

A live check waits until you have saved a token and a Location ID, then click **Test connection**. Leave the transfer switch off until that succeeds. With the switch off, Sellbird behaves as it did before this integration.

## Workflows in GoHighLevel

Sellbird does not email or text anyone through GoHighLevel.

In the sub-account, build a workflow that starts when a contact is tagged `Sellbird - Interested`. That workflow can assign an owner, move the opportunity, or send the next message. Those sends belong to your GoHighLevel account, not to Sellbird.

While transfer is on, Sellbird does not draft a further reply for a lead it is handing over. Follow-ups already stop when a person replies. Your team continues the conversation in GoHighLevel.

## Troubleshooting

| What you see | What to do |
|---|---|
| Not connected | Save a token and a Location ID. The status stays Not connected until both are present. |
| Saved, not tested | Click **Test connection**. |
| Connection failed, HTTP 401 or 403 | The token is wrong, expired, or missing a scope. Create a new sub-account token with the five scopes above. |
| Connection failed, HTTP 404 | The Location ID is not the sub-account this token belongs to. |
| A contact was duplicated | In the sub-account, set Allow Duplicate Contact to match on email, with email first. |
| Transfer failed | Open Set up → GoHighLevel and click **Retry**. The lead is not marked transferred until the retry succeeds. A 400 or 422 is not retried on its own; fix the pipeline or stage, then retry. |
| The same person was noted twice | A note has no idempotency key. Sellbird skips the note once it has saved the note id. If a crash happened after HighLevel accepted the note and before that id was stored, one extra note can exist. The contact is still the same one. |
| Transfer is on but replies still get a Sellbird draft | Restart the Sellbird loop so it loads this version. The dashboard switch is read on the next cycle. |
| You want Sellbird to keep answering | Turn the switch off. One click. Replies stay in Sellbird. |

Counts on the page are successful (Transferred), in progress (Pending), and Failed. History lists the latest transfers without the note body or the token.
