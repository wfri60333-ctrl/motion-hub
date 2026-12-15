# Vault bot

Private Discord bot that serves the `/vault` command group, the Premium panel, and ticket commands, plus the OAuth pages behind the verify link. It is a separate application from Daddy Daddy Bot Bot. This process syncs commands once on ready, and the tree contains `vault`, `premiumpanel`, and `ticket`.

Backups, verify settings, and authorized members are stored in the same MongoDB database as `mod-ctrl-backend`.

## Discord application

1. Open the Discord Developer Portal and use the application whose id is `1582267347421364258`.
2. Bot → enable **Server Members Intent**.
3. OAuth2 → Redirects → add `{VAULT_PUBLIC}/vault/callback`  
   Example: `https://your-vault-service.onrender.com/vault/callback`
4. OAuth2 URL generator, scopes `bot` and `applications.commands`. Bot permissions: View Channels, Send Messages, Embed Links, Manage Roles, Manage Channels, Create Invite. Invite the bot into each server it should back up.
5. Copy the bot token into `DISCORD_BOT_TOKEN` and the OAuth2 client secret into `DISCORD_CLIENT_SECRET` (or save the secret later with `/vault secret`).

`DISCORD_BOT_TOKEN` is the token for application `1582267347421364258`. The live mod-ctrl backend uses a different application id.

People who authorized the previous application have to press Verify again. Discord access tokens belong to the application that issued them. Server backups in Mongo carry over.

## Environment

Set these on the host. Leave them out of git.

| Variable | Required | Purpose |
| --- | --- | --- |
| `DISCORD_BOT_TOKEN` | yes | Bot token for application `1582267347421364258` |
| `DISCORD_APP_ID` | yes | `1582267347421364258` |
| `DISCORD_CLIENT_SECRET` | for OAuth | Client secret. `/vault secret` can store it in Mongo instead. The env value wins. |
| `MONGO_URL` | yes | Same connection string as the live `mod-ctrl-backend` service |
| `DB_NAME` | no | Same database as the live service. Default `modctrl` |
| `VAULT_PUBLIC` | for verify links | Public https origin of this service, no trailing slash. `PUBLIC_BASE_URL` is accepted as a fallback |
| `PORT` | set by Render | Port uvicorn binds |

`/vault secret` writes `discord_client_secret` on the shared `bot_config` document, which the old backend also reads. Prefer `DISCORD_CLIENT_SECRET` on this service so the new application's secret stays in its own environment.

## Run

Python 3.11. From this directory:

```bash
pip install -r requirements.txt
export PORT=8000
export MONGO_URL='same-as-mod-ctrl-backend'
export DB_NAME=modctrl
export DISCORD_APP_ID=1582267347421364258
export DISCORD_BOT_TOKEN='...'
export DISCORD_CLIENT_SECRET='...'
export VAULT_PUBLIC='https://your-vault-service.onrender.com'
uvicorn app:app --host 0.0.0.0 --port "$PORT"
```

`GET /healthz` returns `{"ok": true}`. `GET /` returns the service name. `GET /vault/go` and `GET /vault/callback` are the identify + `guilds.join` OAuth flow.

## Render

Create a Web Service from this repo:

- Runtime: **Docker**
- Root Directory: `vault-bot`
- Dockerfile path: `./Dockerfile`
- Health check path: `/healthz`

The image runs `uvicorn app:app --host 0.0.0.0 --port $PORT`. The filesystem is ephemeral; vault data lives in Mongo, so no disk is required. Copy `MONGO_URL` from `mod-ctrl-backend` and set `DB_NAME` to `modctrl` (that service's database). Set `VAULT_PUBLIC` to this service's `https://….onrender.com` origin after the first deploy, then add that same origin's `/vault/callback` path in the Discord application.

A free Render instance sleeps after idle time, and the Discord gateway drops with it. An always-on instance keeps `/vault` online.

## Commands

`/vault backup`, `backups`, `restore`, `secret`, `verify`, `link`, `members`, `pull`, `stats`, `list`, `lookup`, `remove`, `settings`. Staff commands need Manage Server. `/vault secret` is limited to the bot owner. Saved backups are `/vault backups`. `/vault list` pages through verified members. `/vault pull` can pull everyone who left, a chosen set, or people who verified recently, with a preview and a confirm step.

`/premiumpanel` posts the Premium panel in the current channel. Perk lines live in `PREMIUM_PERKS` in `app.py` (`# EDIT PERKS HERE.`). `/ticket add` lets another member view and send in that ticket. `/ticket close` opens an ephemeral multi-select of open tickets and deletes the ones you pick. `/ticket clearall` asks you to confirm, then deletes every open ticket. Those need Manage Server. Nothing is posted inside the tickets when they are closed from those commands.

The Make a Ticket button is a persistent view (`premium:ticket`). Each ticket's Close button is a persistent view (`ticket:close`) and only staff can use it. Both are registered on ready.
