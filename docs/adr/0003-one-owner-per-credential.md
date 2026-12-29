# 3. One owner per credential

Date: 2026-11-14. Status: accepted. Source: spec #178.
Amendment 2026-12-26 (#1011): the CRM Sheet may also sign Sync requests. The holder and the route do not change.

## Context

Apps have held their own outside-service credentials, duplicating clients and
policy. A single holder makes the boundary and responsibility for each
credential explicit.

## Decision

Each credential has one holder. The t6 API and its main worker form one Compose
project and together are the one holder for their credentials.

| Credential | Holder | What an app does instead |
| --- | --- | --- |
| Notion | t6 API and main worker | Call the t6 API for Notion work. |
| LLM providers | t6 API and main worker | Call `llm run` on the API with the task definition. The transcribe worker uses the lease-checked route `POST /v1/transcribe/llm` for `transcript translate`. |
| Google | t6 API and main worker | Call the t6 API for Google work. |
| Google sign-in client secret of the CRM web app (`T6_GOOGLE_SIGNIN_CLIENT_SECRET`) | t6 API and main worker. Only the API reads it. | No app signs people in to the CRM web app; the t6 API serves the page. |
| ElevenLabs | Transcribe worker | Request transcription through t6. |
| Telegram | Gateway | Request Telegram transport through the gateway. |
| Frame.io | Frame.io worker | Request Frame.io work through t6. |
| CRM Sheet webhook signing secret (`T6_CRM_SHEET_SUBMIT_SECRET`) | Edge server (`t6 server run` in edge mode, on the VPS), which verifies the signature. The t6 API and main worker do not hold it. | The CRM Sheet's Apps Script keeps the one authorized signing copy in its Script Properties and uses it only to sign Sync, Import and Refresh requests to `/webhook/sheets/crm`. |
| `bay-scanner` service token | Mac mini only (1Password) | Post bay scan reports to the t6 API, tailnet only. No bay holds it (ADR 0008, #18). |
| AI agent secrets (`T6_API_AI_AGENT_SECRETS`, one per agent of a Person, ADR 0005) | The agent the secret was made for, on its Person's machine. The t6 API keeps the list and verifies the secret. | Each agent calls the t6 API (directly, or through `t6 mcp` or the `t6` command) with its own secret, never a Person's, a service's or another agent's secret. |

The API applies masking and the zero data retention (ZDR) flag to `llm run`;
apps supply their own prompt and output schema. Every new credential needs a
row in this record naming its holder and what apps do instead.

## Consequences

- Apps and the CLI do not need Notion, LLM provider or Google credentials.
- Credential-dependent work crosses a service boundary; the holder applies its
  policy and handles the outside service.
