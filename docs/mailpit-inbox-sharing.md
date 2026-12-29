# Share a Mailpit inbox

A read-only inbox link grants access to the captured messages in a single
hosted stack. The recipient can search the inbox, read text or HTML source,
and download the original email. The download includes its MIME attachments.
Opening a message leaves its read status unchanged.

Use the **Share Mailpit inbox** action on the stack card, or run the following
commands from your controller.

```sh
./sb host share create --inbox --stack pr-123 --remote dev --ttl 2h --uses 1 --json
./sb host share list --inbox --stack pr-123 --remote dev --json
./sb host share revoke l-0123456789ab --inbox --stack pr-123 --remote dev --json
```

The link works without a tailnet login and is shown once. Anyone holding it can
open the inbox while it remains live. Creation defaults to seven days and
unlimited opens. The login service end date caps the link's expiry, and the
gate's configured session lifetime also caps each browser session. Panel
creation and CLI output to a pipe require `share.agent_mint: true`. With that
setting off, the CLI can show the link on the operator's terminal.

Revoke a link from **Live links** or by ID to end its existing sessions and
block new opens. Revoke an `s-…` ID to end one browser session. Use
`revoke all --inbox` to end every read-only inbox grant on the selected stack.
The regular share inventory includes inbox links with `kind: mail`.

The stack needs an applied `share:` gate serving a Compose `mailpit` background
service at `http://mailpit:8025`, with `MP_WEBROOT=/mail/`. Apply the current
Sandbox revision before creating inbox links. Before issuing a link, the gate
checks that `GET /mail/api/v1/messages` returns a valid list within three
seconds. An empty list passes. If creation reports `mailpit_list_unavailable`,
check that Mailpit is running with this webroot, then apply the stack and
retry. The check discards the upstream response. A replaced gate drops its
previous share links and sessions.

The inbox viewer opens at `/mail/readonly/`. Links grant inbox access only.
The viewer renders message content as text and serves raw emails as
downloads. It caps a Mailpit response at 8 MiB and displays up to 262,144
characters in a preview. Mailbox mutations, attachment rendering, remote
resource fetching, Mailpit's utility endpoints and WebSocket upgrades are
outside its route allowlist.

See [login service](login-service.md) for full-access inbox gates and whole-stack shares.
