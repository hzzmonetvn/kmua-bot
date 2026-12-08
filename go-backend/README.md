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

Add `-chat-policy` to test automatic text replies using an isolated PostgreSQL copy. With `agent = true`, group messages wake the bot via a configured keyword, its username, or a direct reply to one of its messages. Direct messages require `dm_ai_enabled`; groups must exist in `chat_data` and allow `ai_reply`. These switches and `agent_whitelist_mode` also apply to `/chat` when this flag is enabled. If the database check fails, the bot does not call the model. Forum replies keep their thread ID. Telegram can only trigger on messages it actually delivers to the test bot.

Owners may use `/run <shell command>` to execute on the configured SSH sandbox. The host must be pinned by SHA256 fingerprint; Instabox uses its token as the SSH username and never sends a key. Results are bounded and capped at ten minutes. Never route this preview at production data.

Ordinary preview history is in memory and not shared with the production bot. Guest mode, rich drafts, executable tools, general media handling and Python's transient user-block state are not implemented in this runtime. Tests use local HTTP fixtures rather than a live bot or gateway.

### Sticker preview

With `-chat-policy`, `agent = true`, and `agent_sticker_memory = true`, add `-sticker-extension /absolute/path/to/vec0.so`. Use a trusted native sqlite-vec library and point `agent_sticker_db_path` at an isolated copy of the legacy SQLite database, not the running bot's file. The preview learns static WebP stickers in enabled groups and supports `/sticker <mood>` to search and send a match from that group. An already known sticker updates its cached Telegram ID without another description request. Telegram file IDs belong to the bot that received them, so resend stickers to the test bot before testing delivery.

Keep the existing embedding model and dimensions to reuse its vectors. Startup checks the vector dimensions and refuses to create or migrate the database. This preview does not learn new animated/video stickers, apply legacy retention cleanup, or send stickers automatically during model turns.

### Skills and shared group memory

Set `agent_skill_installers = []` and `agent_handoff_chats = []` in the test settings (top-level TOML keys). `owners` can already manage skills; add approved numeric Telegram user IDs to `agent_skill_installers`. Add negative Telegram group IDs to `agent_handoff_chats` only if those groups may share summaries with one another.

- `SV29 cài skill <GitHub repo URL>` or `/skill install <URL>` imports one public `SKILL.md` at a specific commit. Installing again updates the saved copy. Use `/skill list` and `/skill remove <owner/repo>` to manage the library. The bot persists it in `data/go-skills.json` by default, or the path passed to `-skills`. Documents are available as references in future turns across chats. No repository code, dependencies, credentials, or installers are used; an imported Agent-Reach document does not activate its integrations.
- Opted-in groups share conversation context in this order of priority: latest request, current group history, summaries from other opted-in groups. Only successful bot turns are recorded, not ambient group traffic. After five idle minutes the bot uses the configured model to summarize one pending group per minute; it cancels background work when a new turn starts. Private and Business chats neither contribute nor receive this memory. Summarization is not guaranteed redaction: enable sharing only for mutually trusted groups and do not enter secrets. The data file (`data/go-handoff.json` by default, configurable with `-handoff`) contains recent group turns and summaries; keep it private. `/forget` does not erase group-wide history.
- Final model replies include `Token: input … · output …`. Counts are from the gateway when available; `~` marks a rough estimate. The footer does not become conversation history.

## Gates before switching the running bot

- **Telegram:** Preserve normal/Business and group behavior, including MTProto methods used by guest replies and rich drafts. Test user scoping and cancellation before enabling any privileged tools.
- **Discord and Zalo:** Verify gateway/session, message delivery and authorization behavior independently.
- **Mini App:** Complete the HTTP endpoint contract and resolve roles from storage on every privileged request; signed session tokens carry identity only.
- **Data:** Exercise equivalent reads and writes on a PostgreSQL copy; verify `sqlite-vec` queries and scheduled job conversion separately. Do not execute Python pickle data in the new runtime.
- **Cutover:** Test on copies and a separate bot account before stopping Python. Keep the current container and a rollback path; never run two update consumers with the production token during the switch.
