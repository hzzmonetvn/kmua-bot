# Waku Go backend

This module is an in-progress port, **not a replacement for the running bot**. It contains an existing-data preflight, a Mini App preview, a text client for the configured model gateway, and a Telegram Bot API text preview. There is no production Go runtime or migration runner yet.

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

## Mini App preview

```sh
# Build from go-backend/, run from the deployment root.
go build -o /tmp/waku-panel-preview ./cmd/waku-panel-preview
(cd .. && /tmp/waku-panel-preview -settings settings.toml)
```

The preview binds to `127.0.0.1:8181` only. By default it serves `GET /api/me` and `GET /api/me/chats` using existing signed bearer sessions and read-only PostgreSQL transactions.

With an **isolated PostgreSQL database and a test bot's settings**, pass `-write-test-accounts` to also enable:

- `POST /api/auth/telegram`: verify signed Telegram launch data and issue a compatible session.
- `PATCH /api/me/config`: update only the signed-in user's language and mention preference.
- `GET /api/me/quotes` and `DELETE /api/me/quotes/{link}`: list and delete the signed-in user's own quotes.

The preview does not serve the frontend. Don't direct production traffic to it or enable writes against the production database. To exercise the SQL integration test, set `WAKU_TEST_POSTGRES_DSN` to a disposable, empty database named `waku_fixture` and run `go test ./internal/storage -run TestPanelAccountWritesAgainstLegacyPostgres`. The test creates fixture tables in that database.

## Telegram text preview

With a separate test bot and test model credentials in an isolated settings file, set `WAKU_TELEGRAM_PREVIEW_TOKEN` privately in your shell, then run from `go-backend/`:

```sh
go run ./cmd/waku-telegram-preview -settings /path/to/test/settings.toml
```

Use `/chat <text>` to start a turn, the stop button to cancel, and `/forget` to clear preview history. The preview refuses a token for the bot ID in the supplied settings; never use the production token, even with another settings file. Test bots must not already have a webhook or another polling client. Add `-business` only for isolated test Business connections when `business_chat_enabled` is also true. Business sends text using the connection ID and checks reply rights before invoking the model and again before sending. Stop buttons are currently for ordinary Telegram chat only.

Preview history is in memory, not shared with Python. Guest mode, rich drafts, automatic chat triggers, tools, media and sticker learning are not implemented in this runtime. Tests use local HTTP fixtures rather than a live bot or gateway.

## Gates before switching the running bot

- **Telegram:** Preserve normal/Business and group behavior, including MTProto methods used by guest replies and rich drafts. Test user scoping and cancellation before enabling any privileged tools.
- **Discord and Zalo:** Verify gateway/session, message delivery and authorization behavior independently.
- **Mini App:** Complete the HTTP endpoint contract and resolve roles from storage on every privileged request; signed session tokens carry identity only.
- **Data:** Exercise equivalent reads and writes on a PostgreSQL copy; verify `sqlite-vec` queries and scheduled job conversion separately. Do not execute Python pickle data in the new runtime.
- **Cutover:** Test on copies and a separate bot account before stopping Python. Keep the current container and a rollback path; never run two update consumers with the production token during the switch.
