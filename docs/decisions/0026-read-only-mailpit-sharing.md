---
id: 0026
title: Read-only Mailpit inbox links
status: proposed
updated: 2026-12-29
paths:
  - sandbox/hosting/login_service/runtime.py
  - sandbox/hosting/share/__init__.py
  - sandbox/hosting/server_share.py
  - sandbox/hosting/owner_panel_gate.py
  - sandbox/hosting/owner_panel_share.py
  - tests/test_mailpit_inbox_sharing.py
---

# 0026 Read-only Mailpit inbox links

Store inbox links and sessions in the existing share gate under `kind: mail`
and fixed scope `/mail/`. Reuse the fragment redemption and revocable session
mechanisms. A mail grant is independent of the stack page, companion grants,
WordPress keys and the gate's upstream site.

Mailpit's ordinary message endpoint changes read status. The gate serves the
dedicated viewer itself and makes fixed GET requests to Mailpit's list, search,
and raw message endpoints. Only the bounded message ID, search query and page
offset affect those requests. The gate renders HTML and email text from the
message as escaped text, and returns original mail as an attachment.

`host share create|list|revoke --inbox` uses `host.share-mail-here.v1` on
joined remotes. The controller checks the capability before sending the
request and confirms the kind and scope before returning the bearer URL.
An inbox mint includes the expected public configuration digest. The running
gate compares it before storing the record, so a changed manifest alone
cannot enable agent minting or select a different share hostname.
Before storing an inbox grant, the gate performs one bounded list request
against its configured Mailpit upstream. It checks the same JSON list shape
that the viewer expects and discards the response. A probe failure settles
the panel attempt without a grant.
Append a literal `mail` to the gate's existing list or revoke invocation
to operate on mail grants only. The gate enforces the filter when applying
the revoke. A stopped gate has lost its in-memory filesystem.

The admitted owner-panel create request can set `entry: "mail"`. Its
durable attempt records just the parent gate grant. The panel can revoke
an inbox link or session minted elsewhere when the selected gate proves
it is an inbox grant. It passes the mail filter to the actual revoke.
