"""Vault bot: Discord /vault plus the OAuth pages that back the verify link.

One process. Uvicorn serves HTTP, and startup connects the Discord client in
the background. Command sync runs once, from on_ready, and publishes this
application's vault, premiumpanel, and ticket commands.
"""
import asyncio
import logging
import os
import re
import secrets
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import quote

import discord
from discord import app_commands
import httpx
from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, RedirectResponse
from motor.motor_asyncio import AsyncIOMotorClient

load_dotenv(Path(__file__).resolve().parent / ".env")

DISCORD_API = "https://discord.com/api/v10"
MONGO_URL = os.environ.get("MONGO_URL", "mongodb://localhost:27017").strip() or "mongodb://localhost:27017"
# Live mod-ctrl-backend uses this database name. Set DB_NAME to that same value.
DB_NAME = os.environ.get("DB_NAME", "modctrl").strip() or "modctrl"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s :: %(message)s")
log = logging.getLogger("vault-bot")


def _log(msg: str) -> None:
    print(msg, flush=True)


def _bot_token() -> str:
    return os.environ.get("DISCORD_BOT_TOKEN", "").strip()


def _client_id() -> str:
    return os.environ.get("DISCORD_APP_ID", "").strip()


def _vault_public() -> str:
    return (os.environ.get("VAULT_PUBLIC") or os.environ.get("PUBLIC_BASE_URL") or "").strip().rstrip("/")


def _vault_redirect() -> str:
    base = _vault_public()
    if not base:
        return ""
    return f"{base}/vault/callback"


def _vault_link(guild_id) -> str:
    return f"{_vault_public()}/vault/go?guild={guild_id}"


APP_ID_RAW = _client_id()
APP_ID = int(APP_ID_RAW) if APP_ID_RAW.isdigit() else None

# Commands used outside this server require membership here. This process can
# guilds.join with the vault OAuth tokens, so a verified person is pulled back in.
_HOME_GUILD_RAW = (os.environ.get("HOME_GUILD_ID") or "").strip()
HOME_GUILD_ID = int(_HOME_GUILD_RAW) if _HOME_GUILD_RAW.isdigit() else 1342297342807638016
JOIN_INVITE_URL = (os.environ.get("JOIN_INVITE_URL") or "").strip() or "https://discord.gg/nsRn7eFKBH"
# Discord error code for "that user is not in this guild".
_UNKNOWN_MEMBER = 10007

mongo = AsyncIOMotorClient(MONGO_URL)
db = mongo[DB_NAME]

intents = discord.Intents.default()
intents.guilds = True
intents.members = False
intents.message_content = False

client = discord.Client(
    intents=intents,
    application_id=APP_ID,
    chunk_guilds_at_startup=False,
    member_cache_flags=discord.MemberCacheFlags.none(),
    max_messages=100,
)
tree = app_commands.CommandTree(client)

_SYNCED = False
_PULLS = set()


def _vault_staff(interaction: discord.Interaction) -> bool:
    member = interaction.user
    perms = getattr(member, "guild_permissions", None)
    return bool(perms and (perms.manage_guild or perms.administrator))


def _channel_kind(channel) -> Optional[str]:
    kinds = {
        discord.ChannelType.text: "text",
        discord.ChannelType.news: "news",
        discord.ChannelType.voice: "voice",
        discord.ChannelType.stage_voice: "stage",
        discord.ChannelType.forum: "forum",
    }
    return kinds.get(channel.type)


async def _vault_backup(guild: discord.Guild) -> dict:
    roles = []
    for role in guild.roles:
        if role.managed:
            continue
        roles.append({
            "name": role.name,
            "color": role.color.value,
            "hoist": role.hoist,
            "mentionable": role.mentionable,
            "permissions": role.permissions.value,
            "position": role.position,
            "everyone": role.is_default(),
        })
    categories = []
    channels = []
    for category in guild.categories:
        categories.append({"name": category.name, "position": category.position})
    for channel in guild.channels:
        if isinstance(channel, discord.CategoryChannel):
            continue
        kind = _channel_kind(channel)
        if not kind:
            continue
        overwrites = []
        for target, overwrite in channel.overwrites.items():
            if not isinstance(target, discord.Role):
                continue
            allow, deny = overwrite.pair()
            overwrites.append({"role": target.name, "allow": allow.value, "deny": deny.value})
        channels.append({
            "name": channel.name,
            "type": kind,
            "category": channel.category.name if channel.category else None,
            "position": channel.position,
            "topic": (getattr(channel, "topic", None) or "")[:1000],
            "nsfw": bool(getattr(channel, "is_nsfw", lambda: False)()),
            "slowmode": int(getattr(channel, "slowmode_delay", 0) or 0),
            "overwrites": overwrites[:30],
        })
    return {
        "guild_id": str(guild.id),
        "guild_name": guild.name,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "roles": roles,
        "categories": categories,
        "channels": channels[:500],
    }


async def _apply_overwrites(channel, guild: discord.Guild, rows):
    for row in rows or []:
        role = discord.utils.get(guild.roles, name=row.get("role"))
        if role is None:
            continue
        allow = discord.Permissions(int(row.get("allow") or 0))
        deny = discord.Permissions(int(row.get("deny") or 0))
        try:
            await channel.set_permissions(role, overwrite=discord.PermissionOverwrite.from_pair(allow, deny))
        except Exception:
            continue


async def _restore_backup(guild: discord.Guild, doc: dict) -> str:
    made_roles = 0
    for row in sorted(doc.get("roles") or [], key=lambda item: item.get("position") or 0):
        if row.get("everyone"):
            try:
                await guild.default_role.edit(permissions=discord.Permissions(int(row.get("permissions") or 0)))
            except Exception:
                pass
            continue
        if discord.utils.get(guild.roles, name=row.get("name")):
            continue
        try:
            await guild.create_role(
                name=str(row.get("name") or "role")[:100],
                colour=discord.Colour(int(row.get("color") or 0)),
                hoist=bool(row.get("hoist")),
                mentionable=bool(row.get("mentionable")),
                permissions=discord.Permissions(int(row.get("permissions") or 0)),
            )
            made_roles += 1
        except Exception:
            continue
    made_categories = 0
    category_map = {category.name: category for category in guild.categories}
    for row in doc.get("categories") or []:
        name = row.get("name")
        if not name or name in category_map:
            continue
        try:
            category_map[name] = await guild.create_category(name=name[:100])
            made_categories += 1
        except Exception:
            continue
    existing = {channel.name for channel in guild.channels}
    made_channels = 0
    for row in doc.get("channels") or []:
        name = row.get("name")
        if not name or name in existing:
            continue
        category = category_map.get(row.get("category"))
        kind = row.get("type")
        try:
            if kind == "voice":
                channel = await guild.create_voice_channel(name=name[:100], category=category)
            elif kind == "stage":
                channel = await guild.create_stage_channel(name=name[:100], category=category)
            elif kind == "forum":
                channel = await guild.create_forum(name=name[:100], category=category)
            else:
                channel = await guild.create_text_channel(
                    name=name[:100],
                    category=category,
                    topic=row.get("topic") or None,
                    nsfw=bool(row.get("nsfw")),
                    slowmode_delay=min(21600, int(row.get("slowmode") or 0)),
                )
            await _apply_overwrites(channel, guild, row.get("overwrites"))
            existing.add(name)
            made_channels += 1
        except Exception:
            continue
    return f"Added {made_roles} roles, {made_categories} categories, and {made_channels} channels. Existing ones were left alone."


def _stored_unverified_id(doc) -> str:
    raw = str((doc or {}).get("unverified_role_id") or "").strip()
    return raw if raw.isdigit() else ""


def _matching_unverified_id(stored: str, roles) -> str:
    rows = []
    for role in roles or []:
        if isinstance(role, dict):
            role_id = str(role.get("id") or "")
            name = str(role.get("name") or "")
        else:
            role_id = str(getattr(role, "id", "") or "")
            name = str(getattr(role, "name", "") or "")
        if role_id.isdigit():
            rows.append((role_id, name))
    if stored and any(role_id == stored for role_id, _name in rows):
        return stored
    for role_id, name in rows:
        if name.lower() == "unverified":
            return role_id
    return ""


async def _drop_unverified(member, doc, verified_role_id: int) -> None:
    chosen = _matching_unverified_id(_stored_unverified_id(doc), getattr(member.guild, "roles", ()))
    if not chosen or int(chosen) == int(verified_role_id):
        return
    role = member.guild.get_role(int(chosen))
    if role is None or role not in getattr(member, "roles", ()):
        return
    try:
        await member.remove_roles(role, reason="Vault verify")
    except Exception as exc:
        _log(f"[vault-verify] unverified remove failed: {type(exc).__name__}")


async def _rest_remove_unverified(http, token: str, guild_id: str, user_id: str, cfg, verified_role_id: str) -> None:
    stored = _stored_unverified_id(cfg)
    role_id = ""
    try:
        roles = await http.get(
            f"{DISCORD_API}/guilds/{guild_id}/roles",
            headers={"Authorization": f"Bot {token}"},
        )
        if roles.status_code < 400 and isinstance(roles.json(), list):
            role_id = _matching_unverified_id(stored, roles.json())
        else:
            _log(f"[vault-verify] roles {roles.status_code} guild={guild_id}")
            role_id = stored
    except Exception as exc:
        _log(f"[vault-verify] roles lookup failed: {type(exc).__name__}")
        role_id = stored
    if not role_id or role_id == str(verified_role_id):
        return
    try:
        removed = await http.delete(
            f"{DISCORD_API}/guilds/{guild_id}/members/{user_id}/roles/{role_id}",
            headers={"Authorization": f"Bot {token}"},
        )
    except Exception as exc:
        _log(f"[vault-verify] unverified remove failed: {type(exc).__name__}")
        return
    if removed.status_code != 204:
        _log(f"[vault-verify] unverified remove {removed.status_code} guild={guild_id}")


class VaultVerify(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Verify", style=discord.ButtonStyle.success, custom_id="vault:verify")
    async def verify(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild is None:
            await interaction.response.send_message("Use this in a server.", ephemeral=True)
            return
        doc = await db.vault_settings.find_one({"guild_id": str(interaction.guild.id)}, {"_id": 0})
        role_id = int(doc["role_id"]) if doc and str(doc.get("role_id") or "").isdigit() else 0
        role = interaction.guild.get_role(role_id) if role_id else None
        if role is None:
            await interaction.response.send_message("Verification is not set up.", ephemeral=True)
            return
        member = interaction.user if isinstance(interaction.user, discord.Member) else interaction.guild.get_member(interaction.user.id)
        if member is None:
            await interaction.response.send_message("I can't see you in this server.", ephemeral=True)
            return
        if role in member.roles:
            await interaction.response.send_message("You are already verified.", ephemeral=True)
            return
        try:
            await member.add_roles(role, reason="Vault verify")
        except discord.Forbidden:
            await interaction.response.send_message("Move my role above the verify role.", ephemeral=True)
            return
        await _drop_unverified(member, doc, role.id)
        await db.vault_members.update_one(
            {"guild_id": str(interaction.guild.id), "user_id": str(member.id)},
            {"$set": {"name": str(member), "at": datetime.now(timezone.utc).isoformat()}},
            upsert=True,
        )
        await interaction.response.send_message("You are verified.", ephemeral=True)


class VaultRestoreView(discord.ui.View):
    def __init__(self, backup_id: str):
        super().__init__(timeout=90)
        self.backup_id = backup_id
        self.owner_id = None

    async def interaction_check(self, interaction: discord.Interaction):
        if self.owner_id and interaction.user.id != self.owner_id:
            await interaction.response.send_message("This isn't yours.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Restore", style=discord.ButtonStyle.danger)
    async def go(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild is None:
            await interaction.response.send_message("Use this in a server.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        doc = await db.vault_backups.find_one({"id": self.backup_id}, {"_id": 0})
        if not doc:
            await interaction.followup.send("That backup is gone.", ephemeral=True)
            return
        try:
            text = await _restore_backup(interaction.guild, doc)
        except Exception as exc:
            _log(f"[vault-restore] {exc}")
            await interaction.followup.send("Restore failed. I need Manage Roles and Manage Channels.", ephemeral=True)
            return
        await interaction.edit_original_response(content=text, view=None)


vault_group = app_commands.Group(
    name="vault",
    description="Back up a server, verify members, and invite them back.",
)


@vault_group.command(name="backup", description="Save this server's roles, categories, and channels.")
async def vault_backup_cmd(interaction: discord.Interaction):
    if interaction.guild is None or not _vault_staff(interaction):
        await interaction.response.send_message("You need Manage Server.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    doc = await _vault_backup(interaction.guild)
    doc["id"] = str(uuid.uuid4())
    doc["by"] = str(interaction.user.id)
    await db.vault_backups.insert_one(doc)
    saved = await db.vault_backups.find(
        {"guild_id": str(interaction.guild.id)},
        {"_id": 0, "id": 1, "created_at": 1},
    ).sort("created_at", -1).to_list(20)
    for old in saved[8:]:
        await db.vault_backups.delete_one({"id": old["id"]})
    await interaction.followup.send(
        f"Saved **{interaction.guild.name}**.\n{len(doc['roles'])} roles, {len(doc['categories'])} categories, {len(doc['channels'])} channels.\nServer ID: `{interaction.guild.id}`",
        ephemeral=True,
    )


@vault_group.command(name="list", description="Show saved backups for this server.")
async def vault_list_cmd(interaction: discord.Interaction):
    if interaction.guild is None or not _vault_staff(interaction):
        await interaction.response.send_message("You need Manage Server.", ephemeral=True)
        return
    rows = await db.vault_backups.find(
        {"guild_id": str(interaction.guild.id)},
        {"_id": 0, "created_at": 1, "roles": 1, "channels": 1},
    ).sort("created_at", -1).to_list(8)
    if not rows:
        await interaction.response.send_message("No backups yet. Use /vault backup.", ephemeral=True)
        return
    lines = []
    for index, row in enumerate(rows, start=1):
        when = (row.get("created_at") or "")[:16].replace("T", " ")
        lines.append(f"**{index}.** {when} · {len(row.get('roles') or [])} roles · {len(row.get('channels') or [])} channels")
    await interaction.response.send_message("\n".join(lines), ephemeral=True)


@vault_group.command(name="restore", description="Add the saved roles and channels back. It does not delete what is already here.")
@app_commands.describe(number="Which backup. 1 is the newest. Leave empty for the newest.")
async def vault_restore_cmd(interaction: discord.Interaction, number: Optional[app_commands.Range[int, 1, 8]] = None):
    if interaction.guild is None or not _vault_staff(interaction):
        await interaction.response.send_message("You need Manage Server.", ephemeral=True)
        return
    rows = await db.vault_backups.find(
        {"guild_id": str(interaction.guild.id)},
        {"_id": 0, "id": 1, "created_at": 1},
    ).sort("created_at", -1).to_list(8)
    pick = int(number or 1) - 1
    if pick >= len(rows):
        await interaction.response.send_message("That backup does not exist.", ephemeral=True)
        return
    view = VaultRestoreView(rows[pick]["id"])
    view.owner_id = interaction.user.id
    when = (rows[pick].get("created_at") or "")[:16].replace("T", " ")
    await interaction.response.send_message(
        f"Restore the {when} backup into **{interaction.guild.name}**? Nothing already here gets deleted.",
        view=view,
        ephemeral=True,
    )


async def _vault_secret() -> str:
    env = os.environ.get("DISCORD_CLIENT_SECRET", "").strip()
    if env:
        return env
    doc = await db.bot_config.find_one({}, {"_id": 0, "discord_client_secret": 1})
    return ((doc or {}).get("discord_client_secret") or "").strip()


async def _post_verify_link(channel, guild_id):
    embed = discord.Embed(
        title="Verify",
        description="Press Verify, then press Authorize.\nThis will give you the verified role and more access to the server, and help you stay in the server if anything happens.",
        color=0x57F287,
    )
    view = discord.ui.View()
    view.add_item(discord.ui.Button(label="Verify", url=_vault_link(guild_id)))
    await channel.send(embed=embed, view=view)


async def _refresh_join_token(http, row: dict, secret: str):
    refresh = row.get("refresh_token") or ""
    access = row.get("access_token") or ""
    expires = float(row.get("expires_at") or 0)
    client_id = _client_id()
    if access and expires > datetime.now(timezone.utc).timestamp():
        return access, refresh
    if not refresh or not client_id or not secret:
        return "", refresh
    tok = await http.post(
        f"{DISCORD_API}/oauth2/token",
        data={
            "client_id": client_id,
            "client_secret": secret,
            "grant_type": "refresh_token",
            "refresh_token": refresh,
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    if tok.status_code >= 400:
        return "", refresh
    data = tok.json()
    access = data.get("access_token") or ""
    refresh = data.get("refresh_token") or refresh
    expires = datetime.now(timezone.utc).timestamp() + max(0, int(data.get("expires_in") or 0) - 60)
    await db.vault_members.update_one(
        {"guild_id": row.get("guild_id"), "user_id": row.get("user_id")},
        {"$set": {"access_token": access, "refresh_token": refresh, "expires_at": expires}},
    )
    return access, refresh


async def _home_member(user_id: int) -> Optional[bool]:
    """True if the user is in the home guild, False if Discord says they are not.

    None means the lookup failed. Callers fail open so a Discord outage does not
    lock every command.
    """
    guild = client.get_guild(HOME_GUILD_ID)
    if guild is not None and guild.get_member(user_id) is not None:
        return True
    token = _bot_token()
    if not token:
        _log("[home] membership lookup skipped, bot token unset")
        return None
    try:
        async with httpx.AsyncClient(timeout=8) as http:
            resp = await http.get(
                f"{DISCORD_API}/guilds/{HOME_GUILD_ID}/members/{user_id}",
                headers={"Authorization": f"Bot {token}"},
            )
    except Exception as exc:
        _log(f"[home] membership lookup failed user={user_id}: {type(exc).__name__}")
        return None
    if resp.status_code == 200:
        return True
    code = None
    try:
        code = resp.json().get("code")
    except Exception:
        code = None
    if resp.status_code == 404 and code == _UNKNOWN_MEMBER:
        return False
    _log(f"[home] membership lookup inconclusive status={resp.status_code} code={code} user={user_id}")
    return None


async def _pull_back_home(user_id: int) -> Optional[bool]:
    """Re-add a verified user to the home guild.

    True when Discord accepts the join. False when they are not verified or the
    join fails. None when the member record could not be read.
    """
    home = str(HOME_GUILD_ID)
    uid = str(user_id)
    try:
        row = await db.vault_members.find_one({"guild_id": home, "user_id": uid}, {"_id": 0})
    except Exception as exc:
        _log(f"[home] member record failed user={user_id}: {type(exc).__name__}")
        return None
    if not row or not (row.get("access_token") or row.get("refresh_token")):
        return False
    token = _bot_token()
    if not token:
        _log("[home] pull skipped, bot token unset")
        return False
    secret = ""
    try:
        secret = await _vault_secret()
    except Exception as exc:
        _log(f"[home] secret lookup failed: {type(exc).__name__}")
    row = dict(row)
    row["guild_id"] = home
    row["user_id"] = uid
    role_id = ""
    try:
        cfg = await db.vault_settings.find_one({"guild_id": home}, {"_id": 0, "role_id": 1})
        role_id = str((cfg or {}).get("role_id") or "")
    except Exception as exc:
        _log(f"[home] verify role lookup failed: {type(exc).__name__}")
    try:
        async with httpx.AsyncClient(timeout=12) as http:
            access, _refresh = await _refresh_join_token(http, row, secret)
            if not access:
                return False
            headers = {"Authorization": f"Bot {token}", "Content-Type": "application/json"}
            body = {"access_token": access}
            if role_id.isdigit():
                body["roles"] = [role_id]
            result = await http.put(
                f"{DISCORD_API}/guilds/{home}/members/{uid}",
                json=body,
                headers=headers,
            )
            if result.status_code not in (201, 204) and role_id.isdigit():
                result = await http.put(
                    f"{DISCORD_API}/guilds/{home}/members/{uid}",
                    json={"access_token": access},
                    headers=headers,
                )
    except Exception as exc:
        _log(f"[home] pull failed user={user_id}: {type(exc).__name__}")
        return False
    if result.status_code not in (201, 204):
        _log(f"[home] pull {result.status_code} user={user_id}")
        return False
    _log(f"[home] pulled user={user_id} status={result.status_code}")
    try:
        await db.vault_members.update_one(
            {"guild_id": home, "user_id": uid},
            {"$addToSet": {"joined": home}},
        )
    except Exception:
        pass
    return True


async def _require_home_membership(interaction: discord.Interaction) -> bool:
    """Allow members of the home server. Pull a verified person back in, otherwise block."""
    if interaction.type is discord.InteractionType.autocomplete:
        return True
    try:
        if interaction.guild_id == HOME_GUILD_ID:
            return True
        is_member = await _home_member(interaction.user.id)
    except Exception as exc:
        _log(f"[home] check error: {type(exc).__name__}")
        return True
    if is_member is not False:
        return True
    try:
        pulled = await _pull_back_home(interaction.user.id)
    except Exception as exc:
        _log(f"[home] pull error: {type(exc).__name__}")
        pulled = None
    if pulled is None or pulled is True:
        return True
    text = f"You need to join the discord server in order to use the bot\n{JOIN_INVITE_URL}"

    async def _dm() -> None:
        if interaction.guild_id is None:
            return
        try:
            await interaction.user.send(text)
        except Exception as exc:
            _log(f"[home] join DM failed user={interaction.user.id}: {type(exc).__name__}")

    async def _channel() -> None:
        try:
            await interaction.response.send_message(text)
        except Exception as exc:
            _log(f"[home] join reply failed: {type(exc).__name__}")

    await asyncio.gather(_dm(), _channel())
    return False


tree.interaction_check = _require_home_membership


def _redirect_line() -> str:
    redirect = _vault_redirect()
    if redirect:
        return f"`{redirect}`"
    return "`{VAULT_PUBLIC}/vault/callback` (set VAULT_PUBLIC to this service's https origin, with no trailing slash)"


@vault_group.command(name="secret", description="Save the bot's client secret so Authorize can force people in. Only the bot owner.")
@app_commands.describe(secret="The Client Secret from the Discord Developer Portal. OAuth2 page.")
async def vault_secret_cmd(interaction: discord.Interaction, secret: str):
    info = await interaction.client.application_info()
    owner = getattr(info, "owner", None)
    if owner is None or interaction.user.id != owner.id:
        await interaction.response.send_message("Only the bot owner can save this.", ephemeral=True)
        return
    cleaned = secret.strip()
    if len(cleaned) < 20:
        await interaction.response.send_message("That does not look like a client secret.", ephemeral=True)
        return
    await db.bot_config.update_one({}, {"$set": {"discord_client_secret": cleaned}}, upsert=True)
    await interaction.response.send_message(
        "Saved. In the Discord Developer Portal, open your bot, then OAuth2, and add this redirect:\n"
        f"{_redirect_line()}\n"
        "Then use /vault verify in the channel.",
        ephemeral=True,
    )


@vault_group.command(name="verify", description="Set the verified role and post the Authorize link in this channel.")
@app_commands.describe(
    role="The role people get after they press Authorize.",
    unverified_role="Role to remove after verify.",
)
async def vault_verify_cmd(interaction: discord.Interaction, role: discord.Role, unverified_role: Optional[discord.Role] = None):
    if interaction.guild is None or not _vault_staff(interaction):
        await interaction.response.send_message("You need Manage Server.", ephemeral=True)
        return
    if role.managed or role.is_default():
        await interaction.response.send_message("Pick a normal role.", ephemeral=True)
        return
    if unverified_role is not None and (unverified_role.managed or unverified_role.is_default() or unverified_role.id == role.id):
        await interaction.response.send_message("Pick a normal role to remove.", ephemeral=True)
        return
    secret = await _vault_secret()
    if not secret:
        await interaction.response.send_message(
            "Save the client secret first with /vault secret.\n"
            f"Then add this redirect in the Developer Portal:\n{_redirect_line()}",
            ephemeral=True,
        )
        return
    if not _vault_public():
        await interaction.response.send_message(
            f"Set VAULT_PUBLIC to this service's https origin, then try again.\nRedirect:\n{_redirect_line()}",
            ephemeral=True,
        )
        return
    saved = {"role_id": str(role.id), "channel_id": str(interaction.channel_id)}
    if unverified_role is not None:
        saved["unverified_role_id"] = str(unverified_role.id)
    await db.vault_settings.update_one(
        {"guild_id": str(interaction.guild.id)},
        {"$set": saved},
        upsert=True,
    )
    try:
        await _post_verify_link(interaction.channel, interaction.guild.id)
    except discord.Forbidden:
        await interaction.response.send_message("I need Send Messages in this channel, and the bot has to be in the server.", ephemeral=True)
        return
    text = f"Verify link posted. The role is {role.mention}. People must press Authorize, not just close the page."
    if unverified_role is not None:
        text += f" {unverified_role.mention} is removed after verify."
    await interaction.response.send_message(text, ephemeral=True)


@vault_group.command(name="link", description="Post the Authorize link again in this channel.")
async def vault_link_cmd(interaction: discord.Interaction):
    if interaction.guild is None or not _vault_staff(interaction):
        await interaction.response.send_message("You need Manage Server.", ephemeral=True)
        return
    cfg = await db.vault_settings.find_one({"guild_id": str(interaction.guild.id)}, {"_id": 0, "role_id": 1})
    if not cfg:
        await interaction.response.send_message("Use /vault verify first so the role is set.", ephemeral=True)
        return
    if not await _vault_secret():
        await interaction.response.send_message(
            f"Save the client secret with /vault secret, and add this redirect:\n{_redirect_line()}",
            ephemeral=True,
        )
        return
    if not _vault_public():
        await interaction.response.send_message(
            f"Set VAULT_PUBLIC to this service's https origin, then try again.\nRedirect:\n{_redirect_line()}",
            ephemeral=True,
        )
        return
    try:
        await _post_verify_link(interaction.channel, interaction.guild.id)
    except discord.Forbidden:
        await interaction.response.send_message("I need Send Messages in this channel.", ephemeral=True)
        return
    await interaction.response.send_message("Verify link posted. Only you can see this.", ephemeral=True)


@vault_group.command(name="members", description="See who authorized the bot, and who can be added back.")
@app_commands.describe(server_id="A server ID. Leave empty for this server.")
async def vault_members_cmd(interaction: discord.Interaction, server_id: Optional[str] = None):
    if interaction.guild is None or not _vault_staff(interaction):
        await interaction.response.send_message("You need Manage Server.", ephemeral=True)
        return
    gid = re.sub(r"\D", "", server_id or "") or str(interaction.guild.id)
    rows = await db.vault_members.find(
        {"guild_id": gid},
        {"_id": 0, "name": 1, "user_id": 1, "refresh_token": 1},
    ).sort("at", -1).to_list(20)
    count = await db.vault_members.count_documents({"guild_id": gid})
    ready = await db.vault_members.count_documents({"guild_id": gid, "refresh_token": {"$nin": ["", None]}})
    if not rows:
        await interaction.response.send_message("Nobody has authorized for that server.", ephemeral=True)
        return
    lines = []
    for row in rows:
        mark = "can be added" if row.get("refresh_token") else "not authorized"
        lines.append(f"{row.get('name') or 'user'} · `{row.get('user_id')}` · {mark}")
    extra = f"\n+{count - len(rows)} more" if count > len(rows) else ""
    await interaction.response.send_message(
        f"**{count} verified · {ready} can be force-added**\n" + "\n".join(lines) + extra,
        ephemeral=True,
    )


@vault_group.command(name="pull", description="Force authorized people into this server. The bot must already be here.")
@app_commands.describe(server_id="The old server ID they verified in. Leave empty for this server.")
async def vault_pull_cmd(interaction: discord.Interaction, server_id: Optional[str] = None):
    if interaction.guild is None or not _vault_staff(interaction):
        await interaction.response.send_message("You need Manage Server, and you have to use this in the server they should join.", ephemeral=True)
        return
    secret = await _vault_secret()
    if not secret:
        await interaction.response.send_message("Save the client secret with /vault secret first.", ephemeral=True)
        return
    token = _bot_token()
    if not token:
        await interaction.response.send_message("DISCORD_BOT_TOKEN is not set on this service.", ephemeral=True)
        return
    source = re.sub(r"\D", "", server_id or "") or str(interaction.guild.id)
    target = str(interaction.guild.id)
    role_id = ""
    cfg = await db.vault_settings.find_one({"guild_id": target}, {"_id": 0, "role_id": 1})
    if cfg and str(cfg.get("role_id") or "").isdigit():
        role_id = str(cfg["role_id"])
    await interaction.response.defer(ephemeral=True)
    rows = await db.vault_members.find({"guild_id": source}, {"_id": 0}).to_list(150)
    todo = [row for row in rows if target not in (row.get("joined") or []) and (row.get("refresh_token") or row.get("access_token"))]
    if not todo:
        await interaction.followup.send("Nobody authorized can be added. They have to press Verify and Authorize first.", ephemeral=True)
        return

    async def _run():
        added = already = failed = 0
        try:
            await interaction.edit_original_response(content=f"Adding 0/{len(todo)}...")
        except Exception:
            pass
        async with httpx.AsyncClient(timeout=20) as http:
            for index, row in enumerate(todo, start=1):
                uid = str(row.get("user_id") or "")
                row["guild_id"] = source
                access, _refresh = await _refresh_join_token(http, row, secret)
                if not access or not uid.isdigit():
                    failed += 1
                    continue
                body = {"access_token": access}
                if role_id:
                    body["roles"] = [role_id]
                result = await http.put(
                    f"{DISCORD_API}/guilds/{target}/members/{uid}",
                    json=body,
                    headers={"Authorization": f"Bot {token}", "Content-Type": "application/json"},
                )
                if result.status_code not in (201, 204) and role_id:
                    result = await http.put(
                        f"{DISCORD_API}/guilds/{target}/members/{uid}",
                        json={"access_token": access},
                        headers={"Authorization": f"Bot {token}", "Content-Type": "application/json"},
                    )
                if result.status_code == 201:
                    added += 1
                    await db.vault_members.update_one(
                        {"guild_id": source, "user_id": uid},
                        {"$addToSet": {"joined": target}},
                    )
                elif result.status_code == 204:
                    already += 1
                    await db.vault_members.update_one(
                        {"guild_id": source, "user_id": uid},
                        {"$addToSet": {"joined": target}},
                    )
                else:
                    failed += 1
                    _log(f"[vault-pull] {result.status_code} user={uid}")
                if index % 5 == 0:
                    try:
                        await interaction.edit_original_response(content=f"Adding {index}/{len(todo)}... {added} new, {already} already in, {failed} failed.")
                    except Exception:
                        pass
                await asyncio.sleep(1.2)
        text = f"Done. {added} added, {already} already in, {failed} failed."
        if failed:
            text += " Failed usually means they removed the app, they are banned, or the bot is missing Create Invite."
        try:
            await interaction.edit_original_response(content=text)
        except Exception:
            _log(f"[vault-pull] {text}")

    task = asyncio.create_task(_run())
    _PULLS.add(task)
    task.add_done_callback(_PULLS.discard)


# EDIT PERKS HERE. Placeholder lines the server owner can change.
PREMIUM_PERKS = (
    "Access to premium-only commands",
    "Higher limits on existing commands",
    "Priority support",
)

_PUBLISHED_COMMANDS = {"vault", "premiumpanel", "ticket"}
_TICKET_TOPIC = "premium-ticket"
_TICKET_OPEN_LOCKS = {}


def _ticket_open_lock(guild_id: int, user_id: int) -> asyncio.Lock:
    key = (guild_id, user_id)
    lock = _TICKET_OPEN_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _TICKET_OPEN_LOCKS[key] = lock
    return lock


_PREMIUM_COLOR = 0xF1C40F
_EMBED_RULE = "━━━━━━━━━━━━━━━━━━━━"


def _premium_embed() -> discord.Embed:
    perks = "\n".join(f"• {line}" for line in PREMIUM_PERKS)
    embed = discord.Embed(
        title="Premium",
        description=f"Private access for members who want more from this server.\n\n{_EMBED_RULE}",
        color=_PREMIUM_COLOR,
        timestamp=datetime.now(timezone.utc),
    )
    embed.add_field(name="Perks", value=perks, inline=False)
    embed.add_field(
        name="How do I get Premium?",
        value="Buy Premium with any payment method, or boost the server 2 times to get Premium temporarily. Open a ticket below to get started.",
        inline=False,
    )
    embed.set_footer(text="Open a ticket with the button below")
    return embed


def _ticket_welcome_embed(member: discord.Member) -> discord.Embed:
    embed = discord.Embed(
        title="Premium Ticket",
        description=(
            "Thanks for opening a ticket. A staff member will be with you shortly — let us know what you need and we’ll take care of it.\n"
            f"\n{_EMBED_RULE}"
        ),
        color=_PREMIUM_COLOR,
        timestamp=datetime.now(timezone.utc),
    )
    embed.add_field(name="Opened by", value=member.mention, inline=True)
    embed.add_field(name="Status", value="Open", inline=True)
    embed.set_footer(text="Staff can close this ticket with the button below")
    return embed


def _ticket_slug(username: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (username or "").lower()).strip("-")
    return (slug or "user")[:80]


def _ticket_channel_name(username: str, taken: set, user_id: int) -> str:
    base = f"ticket-{_ticket_slug(username)}"[:100]
    if base not in taken:
        return base
    suffix = f"-{str(user_id)[-4:]}"
    candidate = f"{base[:100 - len(suffix)].rstrip('-')}{suffix}"
    if candidate not in taken:
        return candidate
    suffix = f"-{user_id}"
    return f"{base[:100 - len(suffix)].rstrip('-')}{suffix}"[:100]


def _ticket_topic(user_id: int) -> str:
    return f"{_TICKET_TOPIC} opener:{user_id}"


def _ticket_opener_id(channel) -> Optional[int]:
    topic = (getattr(channel, "topic", None) or "").strip()
    match = re.fullmatch(rf"{re.escape(_TICKET_TOPIC)} opener:(\d+)", topic)
    if match is None:
        return None
    return int(match.group(1))


def _is_ticket_channel(channel) -> bool:
    return isinstance(channel, discord.TextChannel) and _ticket_opener_id(channel) is not None


def _open_tickets(guild: discord.Guild) -> list:
    found = [channel for channel in guild.text_channels if _is_ticket_channel(channel)]
    found.sort(key=lambda channel: channel.id, reverse=True)
    return found


def _find_open_ticket(guild: discord.Guild, user_id: int) -> Optional[discord.TextChannel]:
    for channel in _open_tickets(guild):
        if _ticket_opener_id(channel) == user_id:
            return channel
    return None


def _staff_ticket_roles(guild: discord.Guild) -> list:
    roles = []
    for role in guild.roles:
        if role.is_default():
            continue
        perms = role.permissions
        if perms.administrator or perms.manage_guild:
            roles.append(role)
    return roles


async def _bot_member(guild: discord.Guild) -> Optional[discord.Member]:
    me = guild.me
    if me is not None:
        return me
    user = client.user
    if user is None:
        return None
    try:
        return await guild.fetch_member(user.id)
    except Exception:
        return None


def _ticket_speak() -> discord.PermissionOverwrite:
    return discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)


async def _ticket_overwrites(guild: discord.Guild, member: discord.Member) -> dict:
    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        member: _ticket_speak(),
    }
    for role in _staff_ticket_roles(guild)[:90]:
        overwrites[role] = _ticket_speak()
    me = await _bot_member(guild)
    if me is not None and me not in overwrites:
        overwrites[me] = discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            manage_channels=True,
        )
    return overwrites


async def _tickets_category(guild: discord.Guild) -> discord.CategoryChannel:
    for category in guild.categories:
        if category.name == "Tickets":
            return category
    overwrites = {guild.default_role: discord.PermissionOverwrite(view_channel=False)}
    for role in _staff_ticket_roles(guild)[:90]:
        overwrites[role] = _ticket_speak()
    me = await _bot_member(guild)
    if me is not None:
        overwrites[me] = discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            manage_channels=True,
        )
    return await guild.create_category(name="Tickets", overwrites=overwrites, reason="Premium tickets")


async def _create_ticket(guild: discord.Guild, member: discord.Member) -> discord.TextChannel:
    category = await _tickets_category(guild)
    taken = {channel.name for channel in guild.channels}
    name = _ticket_channel_name(member.name, taken, member.id)
    channel = await guild.create_text_channel(
        name=name,
        category=category,
        overwrites=await _ticket_overwrites(guild, member),
        topic=_ticket_topic(member.id),
        reason=f"Premium ticket for {member}",
    )
    try:
        await channel.send(
            content=member.mention,
            embed=_ticket_welcome_embed(member),
            view=TicketCloseView(),
        )
    except discord.HTTPException as exc:
        _log(f"[ticket] welcome failed: {exc}")
    return channel


class PremiumTicketView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Make a Ticket", style=discord.ButtonStyle.primary, custom_id="premium:ticket", emoji="✨")
    async def make_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild is None:
            await interaction.response.send_message("Use this in a server.", ephemeral=True)
            return
        member = interaction.user if isinstance(interaction.user, discord.Member) else interaction.guild.get_member(interaction.user.id)
        if member is None:
            try:
                member = await interaction.guild.fetch_member(interaction.user.id)
            except Exception:
                member = None
        if member is None:
            await interaction.response.send_message("I can't see you in this server.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        async with _ticket_open_lock(interaction.guild.id, member.id):
            existing = _find_open_ticket(interaction.guild, member.id)
            if existing is not None:
                await interaction.followup.send(f"You already have a ticket: {existing.mention}", ephemeral=True)
                return
            try:
                channel = await _create_ticket(interaction.guild, member)
            except discord.Forbidden:
                await interaction.followup.send("I need Manage Channels to open a ticket.", ephemeral=True)
                return
            except Exception as exc:
                _log(f"[ticket] {exc}")
                await interaction.followup.send("I couldn't open a ticket.", ephemeral=True)
                return
            await interaction.followup.send(f"Your ticket is {channel.mention}.", ephemeral=True)


class TicketCloseView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Close", style=discord.ButtonStyle.danger, custom_id="ticket:close", emoji="🔒")
    async def close_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild is None:
            await interaction.response.send_message("Use this in a server.", ephemeral=True)
            return
        if not _vault_staff(interaction):
            await interaction.response.send_message("Only staff can close tickets.", ephemeral=True)
            return
        channel = interaction.channel
        if not _is_ticket_channel(channel):
            channel = interaction.guild.get_channel(interaction.channel_id)
        if not _is_ticket_channel(channel):
            await interaction.response.send_message("This isn't a ticket.", ephemeral=True)
            return
        await interaction.response.send_message("Ticket closed.", ephemeral=True)
        try:
            await channel.delete(reason=f"Ticket closed by {interaction.user}")
        except discord.NotFound:
            return
        except discord.Forbidden:
            await interaction.followup.send("I need Manage Channels to delete this ticket.", ephemeral=True)
        except discord.HTTPException as exc:
            _log(f"[ticket-close] {exc}")
            await interaction.followup.send("I couldn't delete this ticket.", ephemeral=True)


def _close_summary(closed: int, failed: int) -> str:
    if closed == 0 and failed == 0:
        return "Those tickets are already closed."
    if closed == 1:
        text = "Closed 1 ticket."
    else:
        text = f"Closed {closed} tickets."
    if failed:
        text += f" {failed} could not be deleted."
    return text


async def _delete_tickets(channels, reason: str):
    closed = 0
    failed = 0
    for channel in list(channels):
        if not _is_ticket_channel(channel):
            continue
        try:
            await channel.delete(reason=reason)
            closed += 1
        except discord.NotFound:
            continue
        except (discord.Forbidden, discord.HTTPException) as exc:
            _log(f"[ticket-delete] {exc}")
            failed += 1
    return closed, failed


def _ticket_select_options(channels) -> list:
    options = []
    seen = set()
    for channel in channels[:25]:
        opener = _ticket_opener_id(channel)
        label = (channel.name or "ticket")[:100]
        if label in seen:
            suffix = f" · {str(opener or channel.id)[-4:]}"
            label = f"{label[:100 - len(suffix)]}{suffix}"
        seen.add(label)
        description = f"Opened by {opener}"[:100] if opener else None
        options.append(discord.SelectOption(label=label, value=str(channel.id), description=description))
    return options


class TicketCloseSelect(discord.ui.Select):
    def __init__(self, options):
        super().__init__(
            placeholder="Select tickets to close",
            min_values=1,
            max_values=len(options),
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        if interaction.guild is None:
            await interaction.response.send_message("Use this in a server.", ephemeral=True)
            return
        if interaction.user.id != self.view.owner_id or not _vault_staff(interaction):
            await interaction.response.send_message("You need Manage Server.", ephemeral=True)
            return
        await interaction.response.defer()
        chosen = []
        missed = 0
        for raw in self.values:
            if not str(raw).isdigit():
                missed += 1
                continue
            channel = interaction.guild.get_channel(int(raw))
            if channel is None:
                try:
                    channel = await interaction.guild.fetch_channel(int(raw))
                except discord.NotFound:
                    continue
                except (discord.Forbidden, discord.HTTPException) as exc:
                    _log(f"[ticket-close] {exc}")
                    missed += 1
                    continue
            if _is_ticket_channel(channel):
                chosen.append(channel)
        closed, failed = await _delete_tickets(chosen, f"Tickets closed by {interaction.user}")
        failed += missed
        try:
            await interaction.edit_original_response(content=_close_summary(closed, failed), view=None)
        except discord.HTTPException as exc:
            _log(f"[ticket-close] {exc}")


class TicketClosePick(discord.ui.View):
    def __init__(self, channels, owner_id: int):
        super().__init__(timeout=120)
        self.owner_id = owner_id
        self.add_item(TicketCloseSelect(_ticket_select_options(channels)))


class TicketClearConfirm(discord.ui.View):
    def __init__(self, owner_id: int):
        super().__init__(timeout=60)
        self.owner_id = owner_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("This isn't yours.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild is None:
            await interaction.response.send_message("Use this in a server.", ephemeral=True)
            return
        if not _vault_staff(interaction):
            await interaction.response.send_message("You need Manage Server.", ephemeral=True)
            return
        await interaction.response.defer()
        closed, failed = await _delete_tickets(
            _open_tickets(interaction.guild),
            f"All tickets cleared by {interaction.user}",
        )
        try:
            await interaction.edit_original_response(content=_close_summary(closed, failed), view=None)
        except discord.HTTPException as exc:
            _log(f"[ticket-clear] {exc}")

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Cancelled. No tickets were closed.", view=None)


@tree.command(name="premiumpanel", description="Post the Premium panel in this channel.")
async def premiumpanel_cmd(interaction: discord.Interaction):
    if interaction.guild is None or not _vault_staff(interaction):
        await interaction.response.send_message("You need Manage Server.", ephemeral=True)
        return
    channel = interaction.channel
    if channel is None or not hasattr(channel, "send"):
        await interaction.response.send_message("Use this in a text channel.", ephemeral=True)
        return
    try:
        await channel.send(embed=_premium_embed(), view=PremiumTicketView())
    except discord.Forbidden:
        await interaction.response.send_message("I need Send Messages in this channel.", ephemeral=True)
        return
    except discord.HTTPException as exc:
        _log(f"[premiumpanel] {exc}")
        await interaction.response.send_message("I couldn't post the Premium panel.", ephemeral=True)
        return
    await interaction.response.send_message("Premium panel posted.", ephemeral=True)


ticket_group = app_commands.Group(name="ticket", description="Manage premium tickets.")


@ticket_group.command(name="close", description="Choose one or more open tickets and delete them.")
async def ticket_close_cmd(interaction: discord.Interaction):
    if interaction.guild is None or not _vault_staff(interaction):
        await interaction.response.send_message("You need Manage Server.", ephemeral=True)
        return
    tickets = _open_tickets(interaction.guild)
    if not tickets:
        await interaction.response.send_message("No open tickets.", ephemeral=True)
        return
    shown = tickets[:25]
    text = "Choose one or more tickets to close."
    if len(tickets) > len(shown):
        text = f"Choose tickets to close. Showing the {len(shown)} newest of {len(tickets)}. Run this again for the rest, or use /ticket clearall."
    await interaction.response.send_message(
        text,
        view=TicketClosePick(shown, interaction.user.id),
        ephemeral=True,
    )


@ticket_group.command(name="clearall", description="Delete every open ticket after you confirm.")
async def ticket_clearall_cmd(interaction: discord.Interaction):
    if interaction.guild is None or not _vault_staff(interaction):
        await interaction.response.send_message("You need Manage Server.", ephemeral=True)
        return
    tickets = _open_tickets(interaction.guild)
    if not tickets:
        await interaction.response.send_message("No open tickets.", ephemeral=True)
        return
    count = len(tickets)
    noun = "ticket" if count == 1 else "tickets"
    await interaction.response.send_message(
        f"Delete all {count} open {noun}? This cannot be undone.",
        view=TicketClearConfirm(interaction.user.id),
        ephemeral=True,
    )


@ticket_group.command(name="add", description="Let another member see this ticket.")
@app_commands.describe(user="The member who should be able to view and send messages.")
async def ticket_add_cmd(interaction: discord.Interaction, user: discord.Member):
    if interaction.guild is None or not _vault_staff(interaction):
        await interaction.response.send_message("You need Manage Server.", ephemeral=True)
        return
    channel = interaction.channel
    if not _is_ticket_channel(channel):
        await interaction.response.send_message("Use this inside a ticket channel.", ephemeral=True)
        return
    try:
        await channel.set_permissions(
            user,
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            reason=f"Added to ticket by {interaction.user}",
        )
    except discord.Forbidden:
        await interaction.response.send_message("I need Manage Channels to add them.", ephemeral=True)
        return
    except discord.HTTPException as exc:
        _log(f"[ticket-add] {exc}")
        await interaction.response.send_message("I couldn't add them to this ticket.", ephemeral=True)
        return
    await interaction.response.send_message(f"Added {user.mention} to this ticket.", ephemeral=True)


tree.add_command(vault_group)
tree.add_command(ticket_group)


async def _sync_commands():
    """Publish this application's command tree once."""
    global _SYNCED
    if _SYNCED:
        return
    _SYNCED = True
    try:
        for cmd in list(tree.get_commands()):
            if cmd.name.lower() not in _PUBLISHED_COMMANDS:
                tree.remove_command(cmd.name, type=getattr(cmd, "type", discord.AppCommandType.chat_input))
                _log(f"[sync] removed unexpected command {cmd.name}")
        synced = await tree.sync()
        names = ", ".join(sorted(command.name for command in synced))
        _log(f"[sync] {len(synced)} commands: {names}")
    except Exception as exc:
        _SYNCED = False
        _log(f"[sync] {exc}")


@client.event
async def on_ready():
    user = client.user
    _log(f"[ready] logged in as {user} ({user.id if user else '?'})")
    _log(f"[ready] connected to {len(client.guilds)} guild(s)")
    _log(f"[home] guild={HOME_GUILD_ID} pull-back=on")
    try:
        client.add_view(VaultVerify())
    except Exception as exc:
        _log(f"[vault-view] failed: {exc}")
    try:
        client.add_view(PremiumTicketView())
    except Exception as exc:
        _log(f"[premium-view] failed: {exc}")
    try:
        client.add_view(TicketCloseView())
    except Exception as exc:
        _log(f"[ticket-view] failed: {exc}")
    try:
        asyncio.create_task(_sync_commands())
    except Exception as exc:
        _log(f"[sync] {exc}")


def _vault_page(title: str, body: str) -> HTMLResponse:
    safe_title = title.replace("<", "")
    return HTMLResponse(f"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{safe_title}</title>
<style>
body{{margin:0;background:#111214;color:#f2f3f5;font-family:system-ui,sans-serif;display:flex;min-height:100vh;align-items:center;justify-content:center}}
main{{max-width:420px;padding:28px;text-align:center}}
h1{{font-size:1.6rem;margin:0 0 10px}}
p{{color:#b5bac1;line-height:1.45}}
</style></head><body><main><h1>{safe_title}</h1><p>{body}</p></main></body></html>""")


async def _vault_client_secret() -> str:
    return await _vault_secret()


async def _check_mongo():
    try:
        await mongo.admin.command("ping")
        _log(f"[mongo] connected db={DB_NAME}")
    except Exception as exc:
        _log(f"[mongo] ping failed: {type(exc).__name__}")


async def _run_bot():
    token = _bot_token()
    if not token:
        _log("[boot] DISCORD_BOT_TOKEN is unset")
        return
    _log(f"[boot] starting Discord client, app_id={APP_ID}")
    try:
        await client.start(token)
    except asyncio.CancelledError:
        raise
    except discord.LoginFailure as exc:
        _log(f"[fatal] login failed: {exc}")
    except Exception as exc:
        _log(f"[fatal] {type(exc).__name__}: {exc}")


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    _log(f"[boot] db={DB_NAME} public={_vault_public() or '(unset)'} app_id={_client_id() or '(unset)'}")
    if not os.environ.get("MONGO_URL", "").strip():
        _log("[boot] MONGO_URL is unset. Use the same MONGO_URL and DB_NAME as mod-ctrl-backend.")
    mongo_task = asyncio.create_task(_check_mongo())
    bot_task = asyncio.create_task(_run_bot()) if _bot_token() else None
    if bot_task is None:
        _log("[boot] DISCORD_BOT_TOKEN is unset. HTTP is up; the Discord client stays offline.")
    try:
        yield
    finally:
        if bot_task is not None:
            try:
                await client.close()
            except Exception as exc:
                _log(f"[stop] {exc}")
            bot_task.cancel()
            try:
                await bot_task
            except (asyncio.CancelledError, Exception):
                pass
        mongo_task.cancel()
        try:
            await mongo_task
        except (asyncio.CancelledError, Exception):
            pass
        mongo.close()


app = FastAPI(title="Vault Bot", lifespan=_lifespan)


@app.get("/")
async def root():
    return {"service": "vault-bot", "status": "ok"}


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.get("/vault/go")
async def vault_go(guild: str = ""):
    guild_id = "".join(ch for ch in guild if ch.isdigit())
    client_id = _client_id()
    redirect = _vault_redirect()
    if not guild_id or not client_id or not redirect:
        return _vault_page("Not ready", "Verification is not set up yet. Ask the server owner to finish it.")
    secret = await _vault_client_secret()
    if not secret:
        return _vault_page("Not ready", "Verification is not set up yet. Ask the server owner to finish it.")
    cfg = await db.vault_settings.find_one({"guild_id": guild_id}, {"_id": 0, "role_id": 1})
    if not cfg:
        return _vault_page("Not ready", "This server has not posted a verify link yet.")
    state = secrets.token_urlsafe(24)
    await db.vault_states.insert_one({
        "state": state,
        "guild_id": guild_id,
        "at": datetime.now(timezone.utc).isoformat(),
    })
    url = (
        "https://discord.com/oauth2/authorize"
        f"?client_id={client_id}"
        f"&redirect_uri={quote(redirect, safe='')}"
        "&response_type=code"
        "&scope=identify%20guilds.join"
        "&prompt=consent"
        f"&state={quote(state, safe='')}"
    )
    return RedirectResponse(url)


@app.get("/vault/callback", response_class=HTMLResponse)
async def vault_callback(code: str = "", state: str = "", error: str = ""):
    if error:
        return _vault_page("Cancelled", "You closed Discord's Authorize screen. Nothing was saved.")
    saved = await db.vault_states.find_one({"state": state}, {"_id": 0}) if state else None
    if not saved:
        return _vault_page("Link expired", "Open the verify message in Discord and press Verify again.")
    await db.vault_states.delete_one({"state": state})
    secret = await _vault_client_secret()
    client_id = _client_id()
    token = _bot_token()
    redirect = _vault_redirect()
    if not secret or not token or not client_id or not redirect:
        return _vault_page("Not ready", "Verification is not set up yet.")
    guild_id = saved["guild_id"]
    cfg = await db.vault_settings.find_one({"guild_id": guild_id}, {"_id": 0}) or {}
    async with httpx.AsyncClient(timeout=20) as http:
        tok = await http.post(
            f"{DISCORD_API}/oauth2/token",
            data={
                "client_id": client_id,
                "client_secret": secret,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if tok.status_code >= 400:
            _log(f"[vault] token exchange {tok.status_code}")
            return _vault_page("Could not verify", "Discord rejected the login. Press Verify and try again.")
        tok_data = tok.json()
        access = tok_data.get("access_token") or ""
        me = await http.get(f"{DISCORD_API}/users/@me", headers={"Authorization": f"Bearer {access}"})
        if me.status_code >= 400:
            return _vault_page("Could not verify", "Discord did not return the account. Try again.")
        user = me.json()
        name = (user.get("global_name") or user.get("username") or "there").replace("&", "").replace("<", "").replace(">", "")
        expires = int(tok_data.get("expires_in") or 0)
        await db.vault_members.update_one(
            {"guild_id": guild_id, "user_id": str(user["id"])},
            {"$set": {
                "name": name,
                "username": user.get("username") or "",
                "access_token": access,
                "refresh_token": tok_data.get("refresh_token") or "",
                "expires_at": datetime.now(timezone.utc).timestamp() + max(0, expires - 60),
                "at": datetime.now(timezone.utc).isoformat(),
            }},
            upsert=True,
        )
        role_id = str(cfg.get("role_id") or "")
        body = {"access_token": access}
        if role_id.isdigit():
            body["roles"] = [role_id]
        added = await http.put(
            f"{DISCORD_API}/guilds/{guild_id}/members/{user['id']}",
            json=body,
            headers={"Authorization": f"Bot {token}", "Content-Type": "application/json"},
        )
        role_applied = added.status_code == 201 and role_id.isdigit()
        if added.status_code not in (201, 204) and role_id.isdigit():
            added = await http.put(
                f"{DISCORD_API}/guilds/{guild_id}/members/{user['id']}",
                json={"access_token": access},
                headers={"Authorization": f"Bot {token}", "Content-Type": "application/json"},
            )
        if added.status_code == 204 and role_id.isdigit():
            gave = await http.put(
                f"{DISCORD_API}/guilds/{guild_id}/members/{user['id']}/roles/{role_id}",
                headers={"Authorization": f"Bot {token}"},
            )
            role_applied = gave.status_code == 204
        if added.status_code not in (201, 204):
            _log(f"[vault] join {added.status_code} guild={guild_id}")
        elif role_applied:
            await _rest_remove_unverified(http, token, guild_id, str(user["id"]), cfg, role_id)
    return _vault_page("Verified", f"You're in, {name}. You can close this and go back to Discord.")
