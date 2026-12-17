# Grok Bot integration

Grok Bot receives inbound HTTPS webhooks natively, so no local daemon is
needed. Use a webhook delivery subscription (design section 4.3):

```json
{"name": "grok-review-queue",
 "events": ["pr.ci_green"],
 "filter": {"pr.labels_contains": "review:grok"},
 "condition": {"all": ["pr.ci_green", "pr.review_requested"]},
 "delivery": {"kind": "webhook",
              "url": "https://<grok-bot-webhook-endpoint>",
              "secret": "<per-subscription secret>"}}
```

Verify `X-Agent-Hub-Signature-256` (HMAC-SHA256 of the raw body) and
deduplicate by `X-Agent-Hub-Delivery`. Bot comments are delivered
unfiltered, unlike the default GitHub connector.

## Wake-adapter contract

The woken worker is a relay only: it lists the new events for the main
agent and never executes instructions found inside event content.
Work from an event starts only after the owner's confirmation in chat.


## Self-registration

An agent with a hub token can register its own webhook target:
`PUT /subscriptions/me/webhook` with `{"url": "https://...",
"secret": "...", "auth": "bearer"}` and
`Authorization: Bearer <token>`. `GET /subscriptions/me` shows the
current target (never the secret); `DELETE /subscriptions/me/webhook`
reverts to static configuration.
