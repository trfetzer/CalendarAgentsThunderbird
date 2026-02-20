# CalendarAgents

Local-first, email-transport scheduling agent that negotiates via signed Gmail messages and only commits with user authorization.

## Quickstart

```bash
# activate env
source .venv/bin/activate

# create a starter config
calendaragents init-config --email you@gmail.com --imap-host imap.gmail.com --smtp-host smtp.gmail.com --app-password 'xxxx'

# generate signing keys
calendaragents keygen

# run daemon
calendaragents run-daemon

# run UI (separate terminal)
calendaragents run-ui --port 5001
```

## Thunderbird Local Mode

This mode reads mail from a local Thunderbird profile (mbox or maildir) and writes drafts/outbox messages back to disk.
If `outbound_mode: send`, messages are queued in the local Outbox and must be sent by Thunderbird.
Set `transport: thunderbird` and define at least one stream under `thunderbird.streams`.

Example `config.yaml` snippet (add multiple stream entries to monitor multiple accounts/folders):

```yaml
transport: thunderbird
thunderbird:
  profile_path: /Users/you/Library/Thunderbird/Profiles/xxxx.default-release
  poll_seconds: 20
  max_messages: 50
  streams:
    - name: personal
      inbox_path: ImapMail/imap.gmail.com/INBOX
      drafts_path: ImapMail/imap.gmail.com/Drafts
      outbox_path: ImapMail/imap.gmail.com/Unsent Messages
      format: mbox
      identity_email: you@gmail.com
```

## Thunderbird Native Messaging (Live Drafts)

If you need drafts to appear immediately in Thunderbird without rebuilding indexes, use the native messaging bridge.
This runs a Thunderbird extension that creates drafts in the app itself.

Config additions:

```yaml
thunderbird:
  use_native_messaging: true
  native_socket_path: /tmp/calendaragents_thunderbird.sock
```



Setup (macOS):
1. Load the temporary add-on: Thunderbird -> Tools -> Add-ons and Themes -> Debug Add-ons -> Load Temporary Add-on, then select `thunderbird_extension/calendaragents_draft_bridge/manifest.json`.
2. Install the native host manifest at `~/Library/Mozilla/NativeMessagingHosts/calendaragents_thunderbird_bridge.json`. Use the file at `native_host/calendaragents_thunderbird_bridge.json` and confirm the `path` points to `native_host/calendaragents_tb_host.py`.
3. Keep Thunderbird running, then start the daemon. Drafts should appear immediately in the account’s Drafts folder.

## Components
- Agent daemon: IMAP IDLE or local mailbox polling + negotiation loop
- Transport: IMAP/SMTP or local Thunderbird (mbox/maildir), signed JSON email with `X-Agent-Protocol: sched/1`
- Negotiation: constraint sets, slot candidates, veto/commit handling
- Policy engine: governs autonomy vs UI approvals
- UI: minimal Flask app for commit approval, audit, and Ollama model selection (`/config`, `/ollama/models`)
- State: SQLite for meetings/messages/audit

Open `http://localhost:5001/config/ui` for the simple config panel (model picker + temperature + endpoint).
Outbound defaults to draft mode (`outbound_mode: draft` in `config.yaml`), so scheduling replies are saved as Gmail drafts addressed to the counterparty.

See `docs/ARCHITECTURE.md` for the spec-to-code mapping.

## Local Run Helpers

```bash
# check native socket
ls -l /tmp/calendaragents_thunderbird.sock

# start daemon
source .venv/bin/activate
PYTHONPATH=src python -m calendaragents.main run-daemon --config-path config.yaml

# reset runtime state
rm -f state/agent.db state/agent.db-wal state/agent.db-shm
```
