# Waku Go backend

This module is the first compatibility slice, **not a replacement for the running bot**. It contains an existing-data preflight, Mini App authentication primitives and a text client for the configured model gateway. There is no Telegram consumer, production server, or migration runner yet.

## Verify the foundation

Use Go 1.23+ and a C compiler for the SQLite driver:

```sh
# From go-backend/
go test ./...
go vet ./...
go build -o /tmp/waku-preflight ./cmd/waku-preflight

# Run at the deployment root so relative data paths match Python.
(cd .. && /tmp/waku-preflight -settings settings.toml)
```

The preflight checks representative columns in legacy PostgreSQL tables, reports the migration revision and job count, and opens the SQLite sticker database in read-only mode if sticker memory is enabled. It does not read job payloads, load the vector extension, or contact messaging and model providers. The reported job count is not a proof that jobs can be restored in Go.

## Gates before switching the running bot

- **Telegram:** Preserve normal/Business and group behavior, including MTProto methods used by guest replies and rich drafts. Test user scoping and cancellation before enabling any privileged tools.
- **Discord and Zalo:** Verify gateway/session, message delivery and authorization behavior independently.
- **Mini App:** Complete the HTTP endpoint contract and resolve roles from storage on every privileged request; signed session tokens carry identity only.
- **Data:** Exercise equivalent reads and writes on a PostgreSQL copy; verify `sqlite-vec` queries and scheduled job conversion separately. Do not execute Python pickle data in the new runtime.
- **Cutover:** Test on copies and a separate bot account before stopping Python. Keep the current container and a rollback path; never run two update consumers with the production token during the switch.
