# Architecture Mapping to Spec

## Identity & Trust
- Ed25519 keypair generated locally (`calendaragents keygen`), stored in `state/agent.key` and `state/agent.pub`.
- All outbound agent messages are signed (helpers in `identity/keys.py`).
- Incoming processing expects signed JSON with headers `X-Agent-Protocol: sched/1`, `X-Agent-Message-Type`, `X-Meeting-ID`, plus signature and pubkey (`X-Agent-Signature`, `X-Agent-PubKey`) validated in `negotiation/engine.py`.

## Transport Layer (Gmail + Thunderbird)
- `transport/email_client.py`: IMAP poller for protocol-tagged mail, SMTP sender via `aiosmtplib` preserving plain MIME; signature + pubkey headers added automatically.
- `transport/thunderbird_local.py`: local Thunderbird poller (mbox/maildir) and draft/outbox writer for offline mode.
- `transport/thunderbird_native.py`: native messaging outbound sender that asks a Thunderbird extension to create drafts live.
- `transport/parse.py`: Enhanced email parsing with display name extraction, CC/recipient parsing, signature stripping, and HTML-to-text conversion.
- JSON body with strict schemas in `transport/message.py`.

## Calendar Adapter
- `calendar/adapter.py`: Reads busy times from Thunderbird's local calendar storage:
  - Scans `calendar-data/` directory for `.ics` files and SQLite databases (`local.sqlite`, `cache.sqlite`)
  - Parses VEVENT components from ICS files (handles recurring events via RRULE expansion)
  - Reads Thunderbird's `cal_events` SQLite table for CalDAV-cached events
  - Supports explicit `calendar_paths` per stream for external ICS files
  - Results cached with configurable TTL (default 120s)
  - Busy intervals are subtracted from the availability vector in `generate_constraint_set()`

## Negotiation Engine (PA Core)
- `negotiation/engine.py`: The core personal assistant logic:
  - **Intent classification**: Single LLM call via Ollama to detect scheduling requests with structured JSON output
  - **Calendar-aware availability**: Generates constraint sets by intersecting working hours with real calendar busy times
  - **Reply composition**: Single LLM call with tone-matching folded into the prompt (reduced from 3 calls to 2 total)
  - **Follow-up handling**: Regex-based fast path + LLM-assisted slot matching for natural language replies ("the first option", "Thursday works")
  - **Multi-party awareness**: Detects CC'd recipients and adjusts reply language for group scheduling
  - **Per-stream settings**: `StreamSettings` class resolves per-stream overrides (persona, working hours, meeting defaults) with fallback to global config
  - **Natural time formatting**: Relative day names ("Tomorrow", "Tuesday") and clean time formatting ("10 AM" not "10:00 AM")
- Slot grid helper in `utils/time.py`; leader/round logic available for future agent-to-agent negotiation.

## Email Parsing
- `transport/parse.py`: Enhanced parsing pipeline:
  - Display name extraction from From headers (first name for natural addressing)
  - CC/To recipient parsing with group detection
  - Email signature stripping (detects "Best regards", "Sent from my iPhone", "--", etc.)
  - Outlook-style quote header detection
  - RFC 2047 encoded header decoding

## Per-Stream Configuration
- Each `ThunderbirdStream` can override: `working_hours_start/end`, `working_hours_tz`, `persona`, `meeting_title`, `meeting_location`, `meeting_description`, `default_duration_minutes`, `calendar_paths`
- `StreamSettings` class in `negotiation/engine.py` resolves overrides with fallback to global `AgentConfig`

## Policy Engine
- `policy/engine.py`: evaluates autonomy vs UI requirement using defaults from config.

## Minimal UI
- `ui/app.py`: Flask app exposing `/health`, `/authorize`, `/audit`, `/config`, `/ollama/models`; will issue signed authorization tokens for commits and lets the user pick local Ollama model + temperature.

## State Store
- `state/store.py`: SQLite via SQLModel; tables for meetings, messages, meeting context, locks, authorizations, audit trail, drafts; helpers for recording messages, context tracking, and thread-based context lookup.

## Local LLM Integration
- Ollama endpoint configurable in `config.py` (`OllamaSettings`); used for:
  - Intent classification (scheduling request detection)
  - Reply composition (tone-matched, context-aware drafts)
  - Follow-up slot matching (interpreting natural language time selections)
- Centralized `_llm_json()` and `_llm_text()` helpers with timeout and error handling.

## Configuration
- Pydantic model `AgentConfig`; YAML loader/saver; `calendaragents init-config` writes a starter config.
- Per-stream overrides for working hours, persona, meeting defaults, and calendar paths.

## Processing Pipeline
1. **Inbound**: Transport polls mailbox → parses email (headers, body, display name, CC) → dispatches to engine
2. **Classification**: Engine cleans body text (strip HTML, quotes, signatures) → single LLM call for intent
3. **Availability**: If scheduling intent detected → generate constraint set (working hours − calendar busy times)
4. **Reply**: Compose natural reply via LLM (tone-matched, context-aware) with fallback template
5. **Draft**: Create draft in Thunderbird (via native messaging or mbox append) with threading headers
6. **Follow-up**: On reply, match selected slot (regex fast path → LLM fallback) → confirm + attach ICS invite

## Next Implementation Steps
1. Add Google Calendar / CalDAV API integration for remote calendar read.
2. Implement leader selection, slot intersection/scoring, and soft locks for agent-to-agent negotiation.
3. Build calendar adapter for gated ICS commit emission (write events after UI authorization).
4. Expand policy matrix + UI token signing/verification, audit log persistence and listing.
5. Add email pre-filtering heuristics to skip obvious non-meeting emails without LLM.
6. Add tests and structured logging configuration.
