# DECISIONS

## Context

Branch `upstream-merged` merges the deployment fork (`feat/sandbox-exec-9router`,
package `waku/`) onto upstream `krau/v2` (package `kmua/`). Commit `5f83782d`
merged with **upstream as parent 1**, so every conflict defaulted to upstream
and 80 files of deployment code were discarded — while `cc2cc178` had already
renamed the package, so nothing pointed at the loss. Three test failures were
the visible symptom; the damage was much wider.

## What the merge lost (measured, not guessed)

Per-file resolution audit of `5f83782d` against both parents:

| Outcome | Files |
| --- | --- |
| Took deploy side, upstream changes lost | 9 |
| **Took upstream side, deploy changes lost** | **80** |
| Genuinely hand-merged | 139 |

Runtime proof of breakage before the repair:

- `import kmua.plugins.business_chat` → `ImportError: StreamingOutput`.
- `ChatConfig().bot_reply`, `.agent_group_manage_enabled`, `UserConfig().dm_ai_enabled`
  → `AttributeError` (crash on any `/config` toggle, `/start` button, digest run).
- `kmua/version.py` read `app_config.health_check_port`, renamed upstream to
  `webapp_port` → 2 test failures.
- Merged webapp was a chimera: backend = deploy copy, frontend = upstream copy →
  the frontend called `/api/admin/agent-runs`, `/chat-policies`, `/me/rss`,
  `/me/gifts/*` which the backend did not serve, and `routers/agent_runs.py`
  failed to import.

## Decisions

### 1. Restore the webapp backend from upstream, not from deploy

Chosen: `git checkout krau/v2 -- kmua/webapp/` (16 files).

Rejected: keep the deploy copy. It is older (loses agent-runs, chat-policies,
rss, verify-questions, gifts, block/unblock endpoints) and the frontend that
ships with this branch is the upstream one, so the deploy copy would 404 on
routes the UI calls. Deploy-only extras (`clean_mojibake`, `_is_secret_field`)
were checked: their consumers live only in the deploy copy, so nothing else
depends on them.

### 2. Merge the dataclasses field-by-field, keep `vi-VN`

`ChatConfig` / `UserConfig` are merged to the union of both sides (deploy
toggles and Discord auth state + upstream verify/sticker/rss/parse fields).
Default `lang` stays `vi-VN` (deployment's locale; `kmua/i18n` already defaults
to `vi-VN`). `from_dict` is the union too, with deploy's legacy fallback
(`agent_group_manage_enabled` derived from the older ban/mute flags).

Member snapshot columns (`member_status`, `member_tag`, `member_is_admin`,
`member_privileges`, `last_member_sync_at`, `gay_mode_*`) are restored to
`UserChatAssociation` to match the production schema already migrated in
`_ensure_user_chat_association_columns`. No data is lost or orphaned.

### 3. Port `StreamingOutput`, not deploy's `reply_output`

`business_chat` needs `StreamingOutput`; that is a small, self-contained class.
`reply_output` stays the upstream implementation (rich payloads + plain
fallback + failure circuit breaker) because the merged runner calls it with
three arguments and upstream's version is what upstream's runner expects.

Rejected: port deploy `output.py` wholesale (572 lines) — it drags in a second
reply path, `OfficialRichDraftStreamer`-coupled finalization and the deploy
`_split_text_for_telegram` chunker, duplicating what the rest of the merged tree
now does differently. The ported `finalize()` therefore hands the full text to
`reply_output` instead of re-implementing rich final delivery.

`guest_mode.py` and `rich_output.py` are ported verbatim (import path
rewritten) because they are new files with no upstream counterpart.

### 4. `_run_agent_impl` test retargeted, upstream behaviour kept

`tests/test_agent_complete_reply.py` asserted the deploy runner's contract
(reply only the final output). Upstream's `ff17fa52` deliberately removed
streaming edits and now sends each completed text block, then the final
output. The test is retargeted at the merged contract instead of changing the
runner back: the deploy behaviour would re-introduce the edit-rate-limit code
upstream just deleted.

## Known remaining gaps (not silently dropped)

The merge also lost deployment features. Status after the two restoration
commits:

| Lost | Size | Status |
| --- | --- | --- |
| Group moderation tools (`tools/block.py`) | 27 tools | **Restored.** All 27 registered on the agent (50 tools total), behind `prepare_group_moderation_tools` (group chat + `agent_group_manage_enabled`). Deployment guards kept: bot-admin/owner protection, self-action aliases, admin-or-bot-admin requirement. |
| Progress notices + Stop button (`status.py`, `tool_status.py`) | 241 lines | **Restored.** One throttled status message per turn with a stop button; the turn runs as its own task so the button cancels exactly that turn. `StatusReportingToolset` wraps the agent's `FunctionToolset`, so every tool reports without knowing about it. |
| Member snapshot / gay-mode DB helpers in `association.py` | 13 functions | **Restored**, plus `list_known_telegram_groups` / `get_chat_bot_admins` that the deploy-only `group_info` plugin and the panel's chats router already called (both were raising `AttributeError` before this). |
| Deploy-only agent tools `mcp.py`, `media.py`, `send.py`, `code_awareness.py` | 4 modules | **Not restored.** These were never merged in (they were deleted from the working tree during the merge and their tests were removed). |
| `runner` helpers `_TurnTrace`, effort overrides | ~120 lines | **Not restored.** Upstream's `trace` module and quota accounting replace the deploy diagnostics; `/effort` has no consumer yet. |

### Decisions on the restored pieces

- **Moderation gate goes through `prepare`, not per-tool checks.** Deploy
  checked `agent_group_manage_enabled` inside every function. Upstream's tool
  registry already has a `prepare` hook; using it keeps the check in one place
  and removes tools from the model's list entirely when disabled, instead of
  letting the model call them and fail.
- **Deploy's ported `block_user` is the superset.** The merged tree kept
  upstream's 89-line `block.py` (block/immune only). The deployment version adds
  the bot-admin/owner guard and the self-target aliases; it was ported whole
  rather than merged line-by-line because the shared functions were identical.
- **Progress integration is inside `run_agent`, not a new code path.**
  `_run_agent_impl` stays upstream's; the turn is wrapped in
  `asyncio.create_task` so the stop button can cancel it, and the
  `CancelledError` branch only swallows the cancellation when the button
  requested it — a shutdown or supervisor cancel still propagates.


## Verification performed

- 247/247 `kmua` modules import.
- 115/115 plugins load through the real `Client.load_plugins()` path.
- Webapp `create_app()` exposes 45 `/api` routes including agent-runs,
  chat-policies, rss, verify-questions, gifts.
- `pytest tests/ -q` → **61 passed**.
- Production schema migrated to `e5f6a7b8c9d0` beforehand, with a verified
  backup at `data/backups/wakudb-pre-merge-20261208065117.dump`; row counts
  unchanged (1782 users / 12 chats / 11 quotes).

## Deployment (2026-12-08)

Production was swapped onto the merged build from `/home/opc/waku-deploy`
(worktree of `upstream-merged`).

- Image: `localhost/waku-bot:local` rebuilt from the merged tree (tag 78e4ac1c).
- Previous image kept as `localhost/waku-bot:rollback-20261208` (324468af).
- Sync copied `kmua/`, dropped the old `waku/` directory, refreshed the
  Dockerfile, compose file, entrypoint, alembic and webapp sources. `data/`,
  `logs/`, `pgdata/` and `settings.toml` were excluded and untouched.
- Startup ran `alembic upgrade head` as a no-op; DB stayed at `e5f6a7b8c9d0`.
- Health: `running/healthy`, `bot_id=8928065766`, restart count 0.
- Verified inside the container: 50 agent tools including `ban_user`/`mute_user`,
  the stop-turn callback module present, 45 panel API routes registered.

Rollback is two steps: `bash /home/opc/waku-deploy/rollback.sh` restores the
old image and recreates the container; the old source tree is still in git at
`e1005f7c` and can be restored with `git checkout`.

## Sticker search when embeddings are unavailable

- Keep vector search as the first choice. If the provider fails to embed a
  query or vector search finds nothing, match words in saved descriptions from
  the current chat. Do not send an unrelated sticker when no words match.
- Save new descriptions even when embedding fails. Keep existing vectors and
  the schema unchanged; previously saved descriptions work immediately.
- Rejected switching embedding models in place: identical vector dimensions
  do not guarantee compatible embeddings. The keyword fallback is less
  flexible than semantic search but does not need credentials or a rebuild.

## Turn token footer and quotas

- Show one provider-reported input/output total under the final reply. Add
  separately tracked synchronous calls to the main run usage, but do not add
  compaction twice: it already shares the main usage object. If only a sticker,
  photo, or prompt with buttons was sent, put the total in a separate reply.
- Default to quota-free operation, including group-only senders. Keep recording
  usage without charging when quotas are disabled. Request/tool safety settings,
  history compaction, and provider limits are independent and remain unchanged.
- Rejected estimating tokens from reply length or using daily totals: neither
  can represent the cost of this particular turn, including its retries.

## Approved image generation

- Use the existing image tool and the configured `cx/gpt-image-2.5` route
  through 9Router. Keep the full model identifier on the wire for providers
  that require it. The generation model is set independently of the chat and
  vision models and can be changed in settings followed by a restart.
- Check the verified Telegram sender both when exposing the tool and when
  executing it. Owners are approved by default; other users require an
  explicit ID. Rejected global access and an automatic model fallback because
  either could spend credits in ways the operator did not approve.
- Add image request tokens to the chat turn total only when the provider
  reports them. For image-only turns, send the total after the image.

## Telegram settings, attachment VM, and Clawdee reactions

- Preserve the private and group `/config` menus and their current permissions.
  Use the installed Telegram client's link-preview API and exempt only the
  config command and its callbacks from the basic-group middleware gate.
- Use the fixed attachment extractor for verified non-owner senders. Only a
  fresh `hypervm.sh` VM with a separate SSH identity and verified host key can
  receive their documents. Reject arbitrary shell access and fallback routing.
  Leave the existing owner backend unchanged. The reader stays off until
  `agent_hypervm_host_key_fingerprint` is configured from a trusted source.
- Send one sticker from `Clawdee` at turn start, using pack emoji tags and the
  incoming message's tone without an extra provider call. Delete that sticker
  and its Stop button when the turn ends; don't leave a progress sticker next
  to the answer. Reject per-tool progress texts; a sticker delivery failure
  must not block the answer.
- Rotate through every Clawdee sticker per chat in memory. Prefer an unused
  mood match; otherwise draw from all unused stickers, including ones without
  emoji tags. Reject a fixed neutral subset: it left most of the pack unused.

## Turn timing in the token footer

- Keep streaming internal; send completed text blocks in Telegram, including
  Telegram Business. Measure TTFS from the first main model request until
  the first non-blank text event, not the first reasoning or tool event.
- Compute `toks/s` from the timed model responses and their output usage, not
  from the entire turn, which may spend most of its time waiting for tools.
  Count model steps from usage plus separately tracked model calls, not HTTP
  retries or Telegram calls. `Time` is measured from the start of the reply
  runner to footer formatting. Show `N/A` when the metric was not observable;
  in particular, channel comments use a non-streaming structured response.

## GIF sticker pack skill

- Use the built-in sticker pack tool rather than arbitrary shell instructions.
  Only the bot owner and configured Telegram IDs may use it. Pack ownership
  survives restarts in SQLite; updates cannot target third-party packs, and
  deleting an individual sticker requires the requester to confirm.
- Traverse public Drive folders through Drive API v3 and GitHub trees through
  the GitHub API. Do not require private Dropbox/Drive links or scrape HTML.
  Configure `agent_sticker_drive_api_key` locally for Drive folder listing;
  anonymous GitHub requests may be subject to rate limits.
- Reuse each valid GIF as silent VP9 WebM, bounded by Telegram video sticker
  limits. Prefer partial import with reported failures over discarding an
  otherwise usable pack. Each video pack holds at most 120 stickers.
