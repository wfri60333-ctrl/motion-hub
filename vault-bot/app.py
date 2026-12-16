"""Vault bot: Discord /vault plus the OAuth pages that back the verify link.

One process. Uvicorn serves HTTP, and startup connects the Discord client in
the background. Command sync runs once, from on_ready, and publishes this
application's vault, premiumpanel, and ticket commands.
"""
import asyncio
import hmac
import logging
import os
import random
import re
import secrets
import time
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
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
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
# Default home is Daddy Daddy | Raid Bots. HOME_GUILD_ID overrides it.
_HOME_GUILD_RAW = (os.environ.get("HOME_GUILD_ID") or "").strip()
HOME_GUILD_ID = int(_HOME_GUILD_RAW) if _HOME_GUILD_RAW.isdigit() else 1487519752816427008
JOIN_INVITE_URL = (os.environ.get("JOIN_INVITE_URL") or "").strip() or "https://discord.gg/bBgWWkTbF6"
# Discord error code for "that user is not in this guild".
_UNKNOWN_MEMBER = 10007

BOT_BIO = (
    "👑 Rising Raid Bot — Admin & Vault\n"
    "🔐 Secure Member Verification & Vault Backups\n"
    "🎫 Tickets • 💎 Premium Panel • 📊 Live Stats\n"
    "💸 Bot is Free & Paid\n"
    "\n"
    "👤 Owner: @nnxtro\n"
    "🌐 Main: https://discord.gg/bBgWWkTbF6"
)
_BIO_DONE = False

mongo = AsyncIOMotorClient(MONGO_URL)
db = mongo[DB_NAME]

intents = discord.Intents.default()
intents.guilds = True
# Server Members Intent must also be ON in the Developer Portal for this
# application, or join and leave events will not fire.
intents.members = True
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


_VAULT_BLURPLE = 0x5865F2
_VAULT_GREEN = 0x57F287
_VAULT_YELLOW = 0xFEE75C
_VAULT_RED = 0xED4245
_PRESENCE = {}
_PRESENCE_TTL = 60.0


def _brand_embed(guild, title: str, description: str = "", color: int = _VAULT_BLURPLE) -> discord.Embed:
    embed = discord.Embed(title=title, description=description or None, color=color, timestamp=datetime.now(timezone.utc))
    user = client.user
    name = user.name if user else "Vault"
    icon = user.display_avatar.url if user else None
    embed.set_author(name=name, icon_url=icon)
    if guild is not None and getattr(guild, "icon", None):
        embed.set_thumbnail(url=guild.icon.url)
    embed.set_footer(text=name, icon_url=icon)
    return embed


def _safe_name(name) -> str:
    cleaned = re.sub(r"[\r\n`*]", "", str(name or "")).strip()
    return cleaned[:80] or "Member"


def _parse_ids(text: str) -> list:
    return list(dict.fromkeys(re.findall(r"\d{15,22}", text or "")))


def _verified_unix(row) -> Optional[int]:
    raw = (row or {}).get("verified_at")
    if isinstance(raw, (int, float)) and raw > 0:
        return int(raw)
    return None


def _when_text(row) -> str:
    unix = _verified_unix(row)
    if unix is None:
        return "unknown"
    return f"<t:{unix}:R>"


def _token_state(row) -> str:
    access = (row or {}).get("access_token") or ""
    refresh = (row or {}).get("refresh_token") or ""
    try:
        expires = float((row or {}).get("expires_at") or 0)
    except (TypeError, ValueError):
        expires = 0
    if access and expires > datetime.now(timezone.utc).timestamp():
        return "valid"
    if access or refresh:
        return "expired"
    return "none"


def _progress_bar(done: int, total: int, width: int = 14) -> str:
    if total <= 0:
        return "░" * width
    filled = max(0, min(width, int(round(width * done / total))))
    return "█" * filled + "░" * (width - filled)


def _cache_presence(guild_id: str, user_id: str, value: Optional[bool]) -> None:
    _PRESENCE[(str(guild_id), str(user_id))] = (time.monotonic(), value)
    if len(_PRESENCE) <= 2000:
        return
    oldest = sorted(_PRESENCE, key=lambda key: _PRESENCE[key][0])[:400]
    for key in oldest:
        _PRESENCE.pop(key, None)


async def _member_in_guild(guild_id: str, user_id: str, http=None) -> Optional[bool]:
    guild_id = str(guild_id)
    user_id = str(user_id)
    if not user_id.isdigit():
        return None
    cached = _PRESENCE.get((guild_id, user_id))
    if cached and time.monotonic() - cached[0] < _PRESENCE_TTL:
        return cached[1]
    guild = client.get_guild(int(guild_id)) if guild_id.isdigit() else None
    if guild is not None and guild.get_member(int(user_id)) is not None:
        _cache_presence(guild_id, user_id, True)
        return True
    token = _bot_token()
    if not token:
        return None

    async def _lookup(client_http) -> Optional[bool]:
        try:
            resp = await client_http.get(
                f"{DISCORD_API}/guilds/{guild_id}/members/{user_id}",
                headers={"Authorization": f"Bot {token}"},
            )
        except Exception as exc:
            _log(f"[vault] member lookup failed: {type(exc).__name__}")
            return None
        if resp.status_code == 429:
            try:
                retry = float(resp.json().get("retry_after") or 1)
            except Exception:
                retry = 1.0
            await asyncio.sleep(min(30.0, max(0.5, retry)))
            try:
                resp = await client_http.get(
                    f"{DISCORD_API}/guilds/{guild_id}/members/{user_id}",
                    headers={"Authorization": f"Bot {token}"},
                )
            except Exception as exc:
                _log(f"[vault] member lookup failed: {type(exc).__name__}")
                return None
        if resp.status_code == 200:
            _cache_presence(guild_id, user_id, True)
            return True
        if resp.status_code == 404:
            code = None
            try:
                code = resp.json().get("code")
            except Exception:
                code = None
            if code == _UNKNOWN_MEMBER:
                _cache_presence(guild_id, user_id, False)
                return False
        return None

    if http is not None:
        return await _lookup(http)
    async with httpx.AsyncClient(timeout=8) as owned:
        return await _lookup(owned)


async def _presence_many(guild_id: str, user_ids) -> dict:
    unique = list(dict.fromkeys(str(user_id) for user_id in user_ids if str(user_id or "").isdigit()))
    found = {}
    semaphore = asyncio.Semaphore(4)

    async with httpx.AsyncClient(timeout=8) as http:
        async def _one(user_id: str) -> None:
            async with semaphore:
                found[user_id] = await _member_in_guild(guild_id, user_id, http)

        await asyncio.gather(*(_one(user_id) for user_id in unique))
    return found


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
        now = datetime.now(timezone.utc)
        await db.vault_members.update_one(
            {"guild_id": str(interaction.guild.id), "user_id": str(member.id)},
            {"$set": {
                "name": str(member),
                "at": now.isoformat(),
                "verified_at": int(now.timestamp()),
            }},
            upsert=True,
        )
        await interaction.response.send_message(
            embed=_brand_embed(interaction.guild, "✅ Verified", "You are verified.", _VAULT_GREEN),
            ephemeral=True,
        )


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
    description="Back up a server, verify members, and bring them back.",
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
    embed = _brand_embed(interaction.guild, "💾 Backup saved", f"**{interaction.guild.name}** is stored.", _VAULT_GREEN)
    embed.add_field(name="Roles", value=str(len(doc["roles"])), inline=True)
    embed.add_field(name="Categories", value=str(len(doc["categories"])), inline=True)
    embed.add_field(name="Channels", value=str(len(doc["channels"])), inline=True)
    embed.add_field(name="Server ID", value=f"`{interaction.guild.id}`", inline=False)
    await interaction.followup.send(embed=embed, ephemeral=True)


@vault_group.command(name="backups", description="Show saved backups for this server.")
async def vault_backups_cmd(interaction: discord.Interaction):
    if interaction.guild is None or not _vault_staff(interaction):
        await interaction.response.send_message("You need Manage Server.", ephemeral=True)
        return
    rows = await db.vault_backups.find(
        {"guild_id": str(interaction.guild.id)},
        {"_id": 0, "created_at": 1, "roles": 1, "channels": 1},
    ).sort("created_at", -1).to_list(8)
    if not rows:
        await interaction.response.send_message(
            embed=_brand_embed(interaction.guild, "💾 Backups", "No backups yet. Use `/vault backup`.", _VAULT_YELLOW),
            ephemeral=True,
        )
        return
    lines = []
    for index, row in enumerate(rows, start=1):
        when = (row.get("created_at") or "")[:16].replace("T", " ")
        lines.append(f"**{index}.** {when} · {len(row.get('roles') or [])} roles · {len(row.get('channels') or [])} channels")
    await interaction.response.send_message(
        embed=_brand_embed(interaction.guild, "💾 Backups", "\n".join(lines)),
        ephemeral=True,
    )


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
    embed = _brand_embed(
        interaction.guild,
        "♻️ Restore backup",
        f"Restore the **{when}** backup into **{interaction.guild.name}**?\nNothing already here gets deleted.",
        _VAULT_YELLOW,
    )
    await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


async def _vault_secret() -> str:
    env = os.environ.get("DISCORD_CLIENT_SECRET", "").strip()
    if env:
        return env
    doc = await db.bot_config.find_one({}, {"_id": 0, "discord_client_secret": 1})
    return ((doc or {}).get("discord_client_secret") or "").strip()


async def _post_verify_link(channel, guild_id):
    guild = getattr(channel, "guild", None)
    embed = _brand_embed(
        guild,
        "✅ Verify",
        "Press **Verify**, then **Authorize**.\nYou get the verified role, more of the server, and a way back in if you leave.",
        _VAULT_GREEN,
    )
    embed.add_field(name="🛡️ What this does", value="Discord asks you to authorize this bot. That is what lets staff bring you back.", inline=False)
    view = discord.ui.View()
    view.add_item(discord.ui.Button(label="Verify", url=_vault_link(guild_id), emoji="✅"))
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


_HOME_CACHE = {}
_HOME_CACHE_TTL = 60.0


def _home_cached(user_id: int) -> Optional[bool]:
    hit = _HOME_CACHE.get(user_id)
    if hit and time.monotonic() - hit[0] < _HOME_CACHE_TTL:
        return hit[1]
    return None


def _home_store(user_id: int, value: bool) -> None:
    _HOME_CACHE[user_id] = (time.monotonic(), value)
    if len(_HOME_CACHE) <= 2000:
        return
    oldest = sorted(_HOME_CACHE, key=lambda key: _HOME_CACHE[key][0])[:400]
    for key in oldest:
        _HOME_CACHE.pop(key, None)


async def _home_member(user_id: int) -> Optional[bool]:
    """True if REST says they are in the home guild, False on 404.

    The member cache is not consulted. A person who left must fail the next
    command. None is only a network error or a 5xx, and those are not cached.
    """
    cached = _home_cached(user_id)
    if cached is not None:
        return cached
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
            if resp.status_code == 429:
                try:
                    retry = float(resp.json().get("retry_after") or 1)
                except Exception:
                    retry = 1.0
                await asyncio.sleep(min(30.0, max(0.5, retry)))
                resp = await http.get(
                    f"{DISCORD_API}/guilds/{HOME_GUILD_ID}/members/{user_id}",
                    headers={"Authorization": f"Bot {token}"},
                )
    except Exception as exc:
        _log(f"[home] membership lookup failed user={user_id}: {type(exc).__name__}")
        return None
    if resp.status_code == 200:
        _home_store(user_id, True)
        return True
    if resp.status_code == 404:
        _home_store(user_id, False)
        return False
    if resp.status_code >= 500:
        _log(f"[home] membership lookup {resp.status_code} user={user_id}")
        return None
    _log(f"[home] membership lookup inconclusive status={resp.status_code} user={user_id}")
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
    _home_store(user_id, True)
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
            if interaction.response.is_done():
                await interaction.followup.send(text, ephemeral=True)
            else:
                await interaction.response.send_message(text, ephemeral=True)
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
    await interaction.response.send_message(
        embed=_brand_embed(interaction.guild, "✅ Verify link posted", "The Authorize button is in this channel.", _VAULT_GREEN),
        ephemeral=True,
    )


@vault_group.command(name="members", description="See who authorized the bot, and who can be added back.")
@app_commands.describe(server_id="A server ID. Leave empty for this server.")
async def vault_members_cmd(interaction: discord.Interaction, server_id: Optional[str] = None):
    if interaction.guild is None or not _vault_staff(interaction):
        await interaction.response.send_message("You need Manage Server.", ephemeral=True)
        return
    gid = re.sub(r"\D", "", server_id or "") or str(interaction.guild.id)
    rows = await db.vault_members.find(
        {"guild_id": gid},
        {"_id": 0, "name": 1, "user_id": 1, "refresh_token": 1, "access_token": 1, "expires_at": 1},
    ).sort("at", -1).to_list(10)
    count = await db.vault_members.count_documents({"guild_id": gid})
    ready = await db.vault_members.count_documents({"guild_id": gid, "refresh_token": {"$nin": ["", None]}})
    if not rows:
        await interaction.response.send_message(
            embed=_brand_embed(interaction.guild, "👥 Verified members", "Nobody has authorized for that server.", _VAULT_YELLOW),
            ephemeral=True,
        )
        return
    lines = []
    for row in rows:
        state = _token_state(row)
        mark = "🟢 Can be added" if state == "valid" or row.get("refresh_token") else "🔴 Not authorized"
        lines.append(f"**{_safe_name(row.get('name'))}** · `{row.get('user_id')}` · {mark}")
    extra = f"\n\n+{count - len(rows)} more. Use `/vault list` for the full pages." if count > len(rows) else ""
    embed = _brand_embed(interaction.guild, "👥 Verified members", "\n".join(lines) + extra)
    embed.add_field(name="Total", value=str(count), inline=True)
    embed.add_field(name="Can be added", value=str(ready), inline=True)
    await interaction.response.send_message(embed=embed, ephemeral=True)


async def _guild_rows(guild_id, limit: int = 500) -> list:
    return await db.vault_members.find({"guild_id": str(guild_id)}, {"_id": 0}).sort("verified_at", -1).to_list(limit)


async def _records_for(guild_id, user_ids) -> list:
    ids = [str(user_id) for user_id in user_ids if str(user_id).isdigit()]
    if not ids:
        return []
    return await db.vault_members.find(
        {"guild_id": str(guild_id), "user_id": {"$in": ids}},
        {"_id": 0},
    ).to_list(len(ids))


def _filter_recent(rows, days: int) -> list:
    if not days:
        return list(rows)
    cutoff = datetime.now(timezone.utc).timestamp() - days * 86400
    return [row for row in rows if (_verified_unix(row) or 0) >= cutoff]


def _name_lines(rows, limit: int = 12) -> str:
    lines = [f"**{_safe_name(row.get('name'))}** · `{row.get('user_id')}`" for row in rows[:limit]]
    if len(rows) > limit:
        lines.append(f"…and {len(rows) - limit} more")
    return "\n".join(lines) or "Nobody."


async def _split_absent(guild_id, rows) -> tuple:
    presence = await _presence_many(guild_id, [row.get("user_id") for row in rows])
    absent = []
    skipped = 0
    for row in rows:
        if str(row.get("guild_id") or guild_id) != str(guild_id):
            skipped += 1
            continue
        state = presence.get(str(row.get("user_id") or ""))
        if state is False:
            absent.append(row)
        else:
            skipped += 1
    return absent, skipped


def _pull_embed(guild, counts, done: int, total: int, finished: bool = False) -> discord.Embed:
    if finished and counts["failed"] == 0 and counts["expired"] == 0:
        color = _VAULT_GREEN
    elif finished:
        color = _VAULT_YELLOW
    else:
        color = _VAULT_BLURPLE
    title = "✅ Pull finished" if finished else "⏳ Pulling members"
    embed = _brand_embed(guild, title, f"`{_progress_bar(done, total)}`  **{done}/{total}**", color)
    embed.add_field(name="🟢 Pulled", value=str(counts["pulled"]), inline=True)
    embed.add_field(name="🟡 Already in", value=str(counts["already"]), inline=True)
    embed.add_field(name="🔴 Failed", value=str(counts["failed"]), inline=True)
    embed.add_field(name="🔴 Token expired", value=str(counts["expired"]), inline=True)
    embed.add_field(name="⏭️ Skipped", value=str(counts["skipped"]), inline=True)
    return embed


def _preview_embed(guild, rows, skipped: int) -> discord.Embed:
    embed = _brand_embed(guild, "👀 Pull preview", _name_lines(rows), _VAULT_YELLOW)
    embed.add_field(name="Would pull", value=str(len(rows)), inline=True)
    embed.add_field(name="⏭️ Skipped", value=str(skipped), inline=True)
    embed.add_field(name="Note", value="Nobody was added.", inline=False)
    return embed


def _confirm_embed(guild, rows) -> discord.Embed:
    embed = _brand_embed(
        guild,
        "⚠️ Confirm pull",
        f"Add **{len(rows)}** verified members back into **{guild.name}**?\n\n{_name_lines(rows, 8)}",
        _VAULT_YELLOW,
    )
    embed.add_field(name="People", value=str(len(rows)), inline=True)
    return embed


async def _put_join(http, url: str, body: dict, headers: dict):
    result = await http.put(url, json=body, headers=headers)
    if result.status_code != 429:
        return result
    try:
        retry = float(result.json().get("retry_after") or 1)
    except Exception:
        retry = 1.0
    await asyncio.sleep(min(30.0, max(0.5, retry)))
    return await http.put(url, json=body, headers=headers)


async def _join_outcome(http, token: str, secret: str, guild_id: str, role_id: str, row) -> str:
    uid = str(row.get("user_id") or "")
    if str(row.get("guild_id") or "") != str(guild_id) or not uid.isdigit():
        return "skipped"
    if not (row.get("access_token") or row.get("refresh_token")):
        return "skipped"
    stored = dict(row)
    stored["guild_id"] = str(guild_id)
    stored["user_id"] = uid
    access, _refresh = await _refresh_join_token(http, stored, secret)
    if not access:
        return "expired"
    headers = {"Authorization": f"Bot {token}", "Content-Type": "application/json"}
    url = f"{DISCORD_API}/guilds/{guild_id}/members/{uid}"
    body = {"access_token": access}
    if role_id:
        body["roles"] = [role_id]
    result = await _put_join(http, url, body, headers)
    if result.status_code not in (201, 204) and role_id:
        result = await _put_join(http, url, {"access_token": access}, headers)
    if result.status_code == 201:
        await db.vault_members.update_one(
            {"guild_id": str(guild_id), "user_id": uid},
            {"$addToSet": {"joined": str(guild_id)}},
        )
        _cache_presence(str(guild_id), uid, True)
        return "pulled"
    if result.status_code == 204:
        await db.vault_members.update_one(
            {"guild_id": str(guild_id), "user_id": uid},
            {"$addToSet": {"joined": str(guild_id)}},
        )
        _cache_presence(str(guild_id), uid, True)
        return "already"
    _log(f"[vault-pull] {result.status_code} user={uid}")
    return "failed"


async def _run_pull(interaction: discord.Interaction, guild, user_ids) -> None:
    counts = {"pulled": 0, "already": 0, "failed": 0, "expired": 0, "skipped": 0}
    ordered = list(dict.fromkeys(str(user_id) for user_id in user_ids if str(user_id).isdigit()))
    total = len(ordered)
    try:
        await interaction.edit_original_response(embed=_pull_embed(guild, counts, 0, total), view=None)
    except Exception:
        pass
    token = _bot_token()
    if not token:
        counts["failed"] = total
        try:
            await interaction.edit_original_response(embed=_pull_embed(guild, counts, total, total, finished=True), view=None)
        except Exception:
            pass
        return
    secret = await _vault_secret()
    role_id = ""
    cfg = await db.vault_settings.find_one({"guild_id": str(guild.id)}, {"_id": 0, "role_id": 1})
    if cfg and str(cfg.get("role_id") or "").isdigit():
        role_id = str(cfg["role_id"])
    rows = await _records_for(guild.id, ordered)
    by_id = {str(row.get("user_id")): row for row in rows if str(row.get("guild_id")) == str(guild.id)}
    async with httpx.AsyncClient(timeout=20) as http:
        for index, uid in enumerate(ordered, start=1):
            row = by_id.get(uid)
            if row is None:
                counts["skipped"] += 1
            else:
                try:
                    kind = await _join_outcome(http, token, secret, str(guild.id), role_id, row)
                except Exception as exc:
                    _log(f"[vault-pull] {type(exc).__name__} user={uid}")
                    kind = "failed"
                counts[kind] = counts.get(kind, 0) + 1
            if index % 5 == 0 or index == total:
                try:
                    await interaction.edit_original_response(
                        embed=_pull_embed(guild, counts, index, total, finished=index == total),
                        view=None,
                    )
                except Exception:
                    pass
            await asyncio.sleep(1.0)


def _start_pull(interaction: discord.Interaction, guild, user_ids) -> None:
    task = asyncio.create_task(_run_pull(interaction, guild, user_ids))
    _PULLS.add(task)
    task.add_done_callback(_PULLS.discard)


async def _present_pull(interaction: discord.Interaction, guild, rows, skipped: int, dry_run: bool) -> None:
    if dry_run:
        await interaction.edit_original_response(embed=_preview_embed(guild, rows, skipped), view=None)
        return
    if not rows:
        embed = _brand_embed(guild, "Nothing to pull", "Nobody verified in this server needs to be added back.", _VAULT_YELLOW)
        if skipped:
            embed.add_field(name="⏭️ Skipped", value=str(skipped), inline=True)
        await interaction.edit_original_response(embed=embed, view=None)
        return
    if len(rows) == 1:
        _start_pull(interaction, guild, [str(rows[0].get("user_id"))])
        return
    view = VaultPullConfirm(interaction.user.id, guild.id, [str(row.get("user_id")) for row in rows])
    await interaction.edit_original_response(embed=_confirm_embed(guild, rows), view=view)


async def _present_ids(interaction: discord.Interaction, guild, user_ids, dry_run: bool = False) -> None:
    wanted = [str(user_id) for user_id in user_ids if str(user_id).isdigit()]
    rows = await _records_for(guild.id, wanted)
    found = {str(row.get("user_id")) for row in rows}
    missing = len([user_id for user_id in wanted if user_id not in found])
    absent, skipped = await _split_absent(guild.id, rows)
    await _present_pull(interaction, guild, absent, skipped + missing, dry_run)


class VaultPullConfirm(discord.ui.View):
    def __init__(self, owner_id: int, guild_id: int, user_ids):
        super().__init__(timeout=120)
        self.owner_id = owner_id
        self.guild_id = int(guild_id)
        self.user_ids = [str(user_id) for user_id in user_ids if str(user_id).isdigit()]

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id or not _vault_staff(interaction):
            await interaction.response.send_message("This isn't yours.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Confirm pull", style=discord.ButtonStyle.danger, emoji="✅")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        _start_pull(interaction, interaction.guild, self.user_ids)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(
            embed=_brand_embed(interaction.guild, "Pull cancelled", "Nobody was added.", _VAULT_YELLOW),
            view=None,
        )


class VaultIdsModal(discord.ui.Modal, title="Member IDs"):
    ids = discord.ui.TextInput(
        label="User IDs",
        style=discord.TextStyle.paragraph,
        placeholder="123456789012345678, 123456789012345679",
        required=True,
        max_length=1000,
    )

    def __init__(self, owner_id: int, guild_id: int):
        super().__init__()
        self.owner_id = owner_id
        self.guild_id = int(guild_id)

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_id or not _vault_staff(interaction):
            await interaction.response.send_message("This isn't yours.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        await _present_ids(interaction, interaction.guild, _parse_ids(self.ids.value))


class VaultPullSelect(discord.ui.Select):
    def __init__(self, options):
        super().__init__(
            placeholder="Choose members to pull",
            min_values=1,
            max_values=len(options),
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        if interaction.user.id != view.owner_id or not _vault_staff(interaction):
            await interaction.response.send_message("This isn't yours.", ephemeral=True)
            return
        await interaction.response.defer()
        await _present_ids(interaction, interaction.guild, list(self.values))


class VaultPickNav(discord.ui.Button):
    def __init__(self, label: str, delta: int, disabled: bool):
        super().__init__(label=label, style=discord.ButtonStyle.secondary, disabled=disabled)
        self.delta = delta

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        if interaction.user.id != view.owner_id or not _vault_staff(interaction):
            await interaction.response.send_message("This isn't yours.", ephemeral=True)
            return
        pages = max(1, (len(view.rows) + 24) // 25)
        view.page = min(pages - 1, max(0, view.page + self.delta))
        view._render()
        await interaction.response.edit_message(embed=view.embed(), view=view)


class VaultTypeIds(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Type IDs", style=discord.ButtonStyle.primary)

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        if interaction.user.id != view.owner_id or not _vault_staff(interaction):
            await interaction.response.send_message("This isn't yours.", ephemeral=True)
            return
        await interaction.response.send_modal(VaultIdsModal(view.owner_id, view.guild.id))


class VaultPullPick(discord.ui.View):
    def __init__(self, owner_id: int, guild, rows):
        super().__init__(timeout=180)
        self.owner_id = owner_id
        self.guild = guild
        self.rows = [
            {"user_id": str(row.get("user_id")), "name": _safe_name(row.get("name"))}
            for row in rows
            if str(row.get("user_id") or "").isdigit()
        ]
        self.page = 0
        self._render()

    def embed(self) -> discord.Embed:
        pages = max(1, (len(self.rows) + 24) // 25)
        return _brand_embed(
            self.guild,
            "🎯 Pull specific members",
            f"Choose who to add back.\n**{len(self.rows)}** verified members are not in the server.\nPage {self.page + 1} of {pages}.",
        )

    def _render(self) -> None:
        self.clear_items()
        start = self.page * 25
        chunk = self.rows[start:start + 25]
        if chunk:
            self.add_item(VaultPullSelect([
                discord.SelectOption(label=row["name"][:100], description=row["user_id"], value=row["user_id"])
                for row in chunk
            ]))
        if len(self.rows) > 25:
            pages = max(1, (len(self.rows) + 24) // 25)
            self.add_item(VaultPickNav("Prev", -1, self.page <= 0))
            self.add_item(VaultPickNav("Next", 1, self.page >= pages - 1))
        self.add_item(VaultTypeIds())


class VaultLookupPull(discord.ui.View):
    def __init__(self, owner_id: int, user_id: str):
        super().__init__(timeout=120)
        self.owner_id = owner_id
        self.user_id = str(user_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id or not _vault_staff(interaction):
            await interaction.response.send_message("This isn't yours.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Pull", style=discord.ButtonStyle.primary, emoji="📥")
    async def pull(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        _start_pull(interaction, interaction.guild, [self.user_id])


class VaultRemoveConfirm(discord.ui.View):
    def __init__(self, owner_id: int, guild_id: str, user_id: str, name: str):
        super().__init__(timeout=60)
        self.owner_id = owner_id
        self.guild_id = str(guild_id)
        self.user_id = str(user_id)
        self.name = name

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id or not _vault_staff(interaction):
            await interaction.response.send_message("This isn't yours.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Delete record", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        await db.vault_members.delete_one({"guild_id": self.guild_id, "user_id": self.user_id})
        await interaction.response.edit_message(
            embed=_brand_embed(
                interaction.guild,
                "🗑️ Record deleted",
                f"**{self.name}** · `{self.user_id}` was removed from the vault. They were not kicked.",
                _VAULT_RED,
            ),
            view=None,
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(
            embed=_brand_embed(interaction.guild, "Cancelled", "The record was kept.", _VAULT_YELLOW),
            view=None,
        )


class VaultMemberPages(discord.ui.View):
    def __init__(self, owner_id: int, guild, entries, title: str):
        super().__init__(timeout=180)
        self.owner_id = owner_id
        self.guild = guild
        self.entries = entries
        self.title = title
        self.page = 0
        self._sync()

    def _pages(self) -> int:
        return max(1, (len(self.entries) + 9) // 10)

    def embed(self) -> discord.Embed:
        chunk = self.entries[self.page * 10:(self.page + 1) * 10]
        lines = []
        for row in chunk:
            if row["in_server"] is True:
                where = "🟢 In server"
            elif row["in_server"] is False:
                where = "🔴 Left"
            else:
                where = "🟡 Unknown"
            lines.append(f"**{row['name']}**\n`{row['user_id']}` · {row['when']} · {where}")
        embed = _brand_embed(self.guild, self.title, "\n\n".join(lines) or "Nobody on this page.")
        embed.add_field(name="Page", value=f"{self.page + 1}/{self._pages()}", inline=True)
        embed.add_field(name="People", value=str(len(self.entries)), inline=True)
        return embed

    def _sync(self) -> None:
        self.prev.disabled = self.page <= 0
        self.next.disabled = self.page >= self._pages() - 1

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id or not _vault_staff(interaction):
            await interaction.response.send_message("This isn't yours.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Prev", style=discord.ButtonStyle.secondary)
    async def prev(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = max(0, self.page - 1)
        self._sync()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = min(self._pages() - 1, self.page + 1)
        self._sync()
        await interaction.response.edit_message(embed=self.embed(), view=self)


def _member_entry(row, in_server) -> dict:
    return {
        "name": _safe_name(row.get("name")),
        "user_id": str(row.get("user_id") or ""),
        "when": _when_text(row),
        "in_server": in_server,
        "token": _token_state(row),
    }


async def _annotate_rows(guild_id, rows) -> list:
    presence = await _presence_many(guild_id, [row.get("user_id") for row in rows])
    return [_member_entry(row, presence.get(str(row.get("user_id") or ""))) for row in rows]


_PULL_MODES = [
    app_commands.Choice(name="All who left", value="all"),
    app_commands.Choice(name="Specific members", value="specific"),
    app_commands.Choice(name="Recent", value="recent"),
]
_PULL_DAYS = [
    app_commands.Choice(name="1 day", value=1),
    app_commands.Choice(name="7 days", value=7),
    app_commands.Choice(name="30 days", value=30),
    app_commands.Choice(name="All time", value=0),
]
_LIST_FILTERS = [
    app_commands.Choice(name="All", value="all"),
    app_commands.Choice(name="In server", value="in"),
    app_commands.Choice(name="Left", value="left"),
]


@vault_group.command(name="pull", description="Bring verified members who left back into this server.")
@app_commands.describe(
    mode="Who to pull back into this server.",
    days="For a recent pull, how far back to look.",
    users="User IDs for a specific pull. Spaces or commas.",
    dry_run="List who would be pulled, and do not add anyone.",
)
@app_commands.choices(mode=_PULL_MODES, days=_PULL_DAYS)
async def vault_pull_cmd(
    interaction: discord.Interaction,
    mode: str,
    days: Optional[int] = None,
    users: Optional[str] = None,
    dry_run: bool = False,
):
    if interaction.guild is None or not _vault_staff(interaction):
        await interaction.response.send_message("You need Manage Server.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    await interaction.edit_original_response(
        embed=_brand_embed(interaction.guild, "⏳ Checking members", "Looking up who is still in the server."),
    )
    rows = await _guild_rows(interaction.guild.id)
    if mode == "recent":
        rows = _filter_recent(rows, int(days or 0))
    if mode == "specific" and users:
        wanted = set(_parse_ids(users))
        rows = [row for row in rows if str(row.get("user_id")) in wanted]
        absent, skipped = await _split_absent(interaction.guild.id, rows)
        skipped += len(wanted - {str(row.get("user_id")) for row in rows})
        await _present_pull(interaction, interaction.guild, absent, skipped, dry_run)
        return
    absent, skipped = await _split_absent(interaction.guild.id, rows)
    if mode == "specific" and not dry_run:
        if not absent:
            await _present_pull(interaction, interaction.guild, [], skipped, False)
            return
        view = VaultPullPick(interaction.user.id, interaction.guild, absent)
        await interaction.edit_original_response(embed=view.embed(), view=view)
        return
    await _present_pull(interaction, interaction.guild, absent, skipped, dry_run)


@vault_group.command(name="stats", description="Show verify totals, who is here, and token status.")
async def vault_stats_cmd(interaction: discord.Interaction):
    if interaction.guild is None or not _vault_staff(interaction):
        await interaction.response.send_message("You need Manage Server.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    rows = await _guild_rows(interaction.guild.id)
    entries = await _annotate_rows(interaction.guild.id, rows)
    now = datetime.now(timezone.utc).timestamp()

    def _since(seconds: int) -> int:
        cutoff = now - seconds
        return sum(1 for row in rows if (_verified_unix(row) or 0) >= cutoff and _verified_unix(row))

    here = sum(1 for entry in entries if entry["in_server"] is True)
    left = sum(1 for entry in entries if entry["in_server"] is False)
    unknown = sum(1 for entry in entries if entry["in_server"] is None)
    valid = sum(1 for row in rows if _token_state(row) == "valid")
    expired = sum(1 for row in rows if _token_state(row) == "expired")
    embed = _brand_embed(interaction.guild, "📊 Vault stats", "Verified members stored for this server.")
    embed.add_field(name="👥 Total verified", value=str(len(rows)), inline=True)
    embed.add_field(name="🟢 In server", value=str(here), inline=True)
    embed.add_field(name="🔴 Left", value=str(left), inline=True)
    embed.add_field(name="🟡 Unknown", value=str(unknown), inline=True)
    embed.add_field(name="🟢 Tokens valid", value=str(valid), inline=True)
    embed.add_field(name="🔴 Tokens expired", value=str(expired), inline=True)
    embed.add_field(name="🕐 Last 24h", value=str(_since(86400)), inline=True)
    embed.add_field(name="📅 Last 7 days", value=str(_since(7 * 86400)), inline=True)
    embed.add_field(name="🗓️ Last 30 days", value=str(_since(30 * 86400)), inline=True)
    embed.add_field(name="Time", value="New verifications store a time. Older records show as unknown.", inline=False)
    await interaction.edit_original_response(embed=embed)


@vault_group.command(name="list", description="Page through verified members.")
@app_commands.describe(show="All verified members, only people here, or only people who left.")
@app_commands.choices(show=_LIST_FILTERS)
async def vault_list_cmd(interaction: discord.Interaction, show: str = "all"):
    if interaction.guild is None or not _vault_staff(interaction):
        await interaction.response.send_message("You need Manage Server.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    rows = await _guild_rows(interaction.guild.id)
    entries = await _annotate_rows(interaction.guild.id, rows)
    if show == "in":
        entries = [entry for entry in entries if entry["in_server"] is True]
        title = "🟢 In the server"
    elif show == "left":
        entries = [entry for entry in entries if entry["in_server"] is False]
        title = "🔴 Left the server"
    else:
        title = "👥 Verified members"
    if not entries:
        await interaction.edit_original_response(
            embed=_brand_embed(interaction.guild, title, "Nobody matches.", _VAULT_YELLOW),
        )
        return
    view = VaultMemberPages(interaction.user.id, interaction.guild, entries, title)
    await interaction.edit_original_response(embed=view.embed(), view=view)


@vault_group.command(name="lookup", description="Show one verified member.")
@app_commands.describe(user_or_id="A mention or a user ID.")
async def vault_lookup_cmd(interaction: discord.Interaction, user_or_id: str):
    if interaction.guild is None or not _vault_staff(interaction):
        await interaction.response.send_message("You need Manage Server.", ephemeral=True)
        return
    found = _parse_ids(user_or_id)
    if not found:
        await interaction.response.send_message("Give a user ID or a mention.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    rows = await _records_for(interaction.guild.id, found[:1])
    if not rows:
        await interaction.edit_original_response(
            embed=_brand_embed(interaction.guild, "🔎 Lookup", f"`{found[0]}` has not verified in this server.", _VAULT_YELLOW),
        )
        return
    row = rows[0]
    state = await _member_in_guild(str(interaction.guild.id), str(row.get("user_id")))
    token = _token_state(row)
    token_label = {"valid": "🟢 Valid", "expired": "🔴 Expired", "none": "🔴 None"}.get(token, "🟡 Unknown")
    where = "🟢 In server" if state is True else ("🔴 Left" if state is False else "🟡 Unknown")
    embed = _brand_embed(interaction.guild, f"🔎 {_safe_name(row.get('name'))}")
    embed.add_field(name="User ID", value=f"`{row.get('user_id')}`", inline=True)
    embed.add_field(name="Verified", value=_when_text(row), inline=True)
    embed.add_field(name="Token", value=token_label, inline=True)
    embed.add_field(name="Server", value=where, inline=True)
    view = None
    if state is not True:
        view = VaultLookupPull(interaction.user.id, str(row.get("user_id")))
    await interaction.edit_original_response(embed=embed, view=view)


@vault_group.command(name="remove", description="Delete one stored verify record.")
@app_commands.describe(user_or_id="A mention or a user ID.")
async def vault_remove_cmd(interaction: discord.Interaction, user_or_id: str):
    if interaction.guild is None or not _vault_staff(interaction):
        await interaction.response.send_message("You need Manage Server.", ephemeral=True)
        return
    found = _parse_ids(user_or_id)
    if not found:
        await interaction.response.send_message("Give a user ID or a mention.", ephemeral=True)
        return
    rows = await _records_for(interaction.guild.id, found[:1])
    if not rows:
        await interaction.response.send_message(
            embed=_brand_embed(interaction.guild, "🗑️ Remove", f"`{found[0]}` is not stored for this server.", _VAULT_YELLOW),
            ephemeral=True,
        )
        return
    name = _safe_name(rows[0].get("name"))
    embed = _brand_embed(
        interaction.guild,
        "🗑️ Delete this record?",
        f"**{name}** · `{found[0]}`\nThis forgets their verify data. It does not kick them.",
        _VAULT_RED,
    )
    view = VaultRemoveConfirm(interaction.user.id, str(interaction.guild.id), found[0], name)
    await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


@vault_group.command(name="settings", description="Show the verify role, channel, and setup status.")
async def vault_settings_cmd(interaction: discord.Interaction):
    if interaction.guild is None or not _vault_staff(interaction):
        await interaction.response.send_message("You need Manage Server.", ephemeral=True)
        return
    cfg = await db.vault_settings.find_one({"guild_id": str(interaction.guild.id)}, {"_id": 0}) or {}
    role = interaction.guild.get_role(int(cfg["role_id"])) if str(cfg.get("role_id") or "").isdigit() else None
    channel = interaction.guild.get_channel(int(cfg["channel_id"])) if str(cfg.get("channel_id") or "").isdigit() else None
    unverified = interaction.guild.get_role(int(cfg["unverified_role_id"])) if str(cfg.get("unverified_role_id") or "").isdigit() else None
    secret = await _vault_secret()
    ready = bool(role and secret and _vault_public())
    embed = _brand_embed(
        interaction.guild,
        "⚙️ Vault settings",
        "🟢 Ready to verify." if ready else "🟡 Finish the role, the public URL, and the client secret.",
        _VAULT_GREEN if ready else _VAULT_YELLOW,
    )
    embed.add_field(name="🛡️ Verify role", value=role.mention if role else "🔴 Not set", inline=True)
    embed.add_field(name="📢 Channel", value=channel.mention if channel else "🔴 Not set", inline=True)
    embed.add_field(
        name="🚫 Unverified role",
        value=unverified.mention if unverified else "🟡 Name fallback (`Unverified`)",
        inline=True,
    )
    embed.add_field(name="🔑 Client secret", value="🟢 Saved" if secret else "🔴 Not saved", inline=True)
    embed.add_field(name="🌐 Public URL", value="🟢 Set" if _vault_public() else "🔴 Not set", inline=True)
    embed.add_field(name="📋 Panel", value="🟢 Channel saved" if channel else "🟡 Use `/vault verify`", inline=True)
    await interaction.response.send_message(embed=embed, ephemeral=True)


# EDIT PERKS HERE. Placeholder lines the server owner can change.
PREMIUM_PERKS = (
    "Access to premium-only commands",
    "Higher limits on existing commands",
    "Priority support",
)

_PUBLISHED_COMMANDS = {"vault", "premiumpanel", "ticket", "botstats", "welcome", "leaves"}
_STATS_OWNER_ID = 1387643893641777244
_STATS_PAGE = 10
_MAIN_STATS_URL = "https://mod-ctrl-backend.onrender.com/internal/botstats"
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


def _main_stats_url() -> str:
    return (os.environ.get("MAIN_STATS_URL") or "").strip() or _MAIN_STATS_URL


def _main_stats_lines(guilds) -> list:
    lines = []
    for row in guilds or []:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "server").replace("`", "'").replace("\n", " ")[:100]
        gid = str(row.get("id") or "?")
        count = row.get("member_count")
        members = f"{count:,}" if isinstance(count, int) else "?"
        joined = row.get("joined_at")
        stamp = f"<t:{int(joined)}:R>" if isinstance(joined, int) and joined > 0 else "unknown"
        lines.append(f"**{name}** · `{gid}` · {members} members · {stamp}")
    return lines


def _main_stats_embed(payload: dict, page_lines: list, page: int, pages: int) -> discord.Embed:
    user_name = payload.get("user_name")
    title = f"{user_name} stats" if user_name else "Bot stats"
    embed = discord.Embed(title=title, color=0x007AFF)
    display = payload.get("user_display")
    avatar = payload.get("avatar_url")
    if display and avatar:
        embed.set_author(name=str(display), icon_url=str(avatar))
        embed.set_thumbnail(url=str(avatar))
    installs = payload.get("user_installs")
    servers = payload.get("servers")
    members = payload.get("members")
    latency = payload.get("latency_ms")
    embed.add_field(name="📥 User installs", value=str(installs) if installs is not None else "unavailable", inline=True)
    embed.add_field(name="🏠 Servers", value=str(servers) if servers is not None else "0", inline=True)
    embed.add_field(name="👥 Members", value=f"{members:,}" if isinstance(members, int) else "unavailable", inline=True)
    embed.add_field(name="📡 Latency", value=f"{latency} ms" if isinstance(latency, int) else "unavailable", inline=True)
    body = "\n".join(page_lines) if page_lines else "No servers."
    embed.description = f"**Servers**\n{body}"
    embed.set_footer(text=f"Page {page}/{pages}")
    return embed


class MainBotStatsView(discord.ui.View):
    def __init__(self, owner_id: int, payload: dict, lines: list):
        super().__init__(timeout=180)
        self.owner_id = owner_id
        self.payload = payload
        self.lines = lines
        self.pages = max(1, (len(lines) + _STATS_PAGE - 1) // _STATS_PAGE) if lines else 1
        self.index = 0
        self.message = None
        self._sync_buttons()

    def _page_lines(self) -> list:
        start = self.index * _STATS_PAGE
        return self.lines[start:start + _STATS_PAGE]

    def _sync_buttons(self) -> None:
        self.prev.disabled = self.index <= 0
        self.next.disabled = self.index >= self.pages - 1

    def embed(self) -> discord.Embed:
        return _main_stats_embed(self.payload, self._page_lines(), self.index + 1, self.pages)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Owner only.", ephemeral=True)
            return False
        return True

    async def on_timeout(self) -> None:
        for child in self.children:
            child.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except Exception:
                pass

    @discord.ui.button(label="Prev", style=discord.ButtonStyle.secondary)
    async def prev(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.index = max(0, self.index - 1)
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.index = min(self.pages - 1, self.index + 1)
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.embed(), view=self)


@tree.command(name="botstats", description="Owner overview of installs, servers, and members.")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
async def botstats_cmd(interaction: discord.Interaction):
    if interaction.user.id != _STATS_OWNER_ID:
        await interaction.response.send_message("Owner only.", ephemeral=True)
        return
    secret = (os.environ.get("BOTSTATS_SHARED_SECRET") or "").strip()
    url = _main_stats_url()
    if not secret or not url:
        await interaction.response.send_message("Bot stats are not set up on this service yet.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    try:
        async with httpx.AsyncClient(timeout=20) as http:
            resp = await http.get(url, headers={"X-Stats-Key": secret})
    except Exception as exc:
        _log(f"[botstats] fetch failed: {type(exc).__name__}")
        await interaction.followup.send(
            "The main bot could not be reached. It may be waking up. Try again in a moment.",
            ephemeral=True,
        )
        return
    if resp.status_code != 200:
        _log(f"[botstats] fetch status={resp.status_code}")
        await interaction.followup.send(
            "The main bot could not be reached. It may be waking up. Try again in a moment.",
            ephemeral=True,
        )
        return
    try:
        payload = resp.json()
    except Exception:
        payload = None
    if not isinstance(payload, dict) or not isinstance(payload.get("guilds"), list):
        await interaction.followup.send(
            "The main bot could not be reached. It may be waking up. Try again in a moment.",
            ephemeral=True,
        )
        return
    view = MainBotStatsView(interaction.user.id, payload, _main_stats_lines(payload.get("guilds")))
    view.message = await interaction.followup.send(embed=view.embed(), view=view, ephemeral=True)


_GREET_OWNER_ID = 1387643893641777244
_WELCOME_LINES = (
    "{member} just rolled in. Try not to make it weird.",
    "Look who showed up. {member}, grab a seat before someone takes it.",
    "{member} joined. The group chat is no longer safe.",
    "A wild {member} appeared. Nobody panic.",
    "{member} is here. Hide the good snacks.",
    "Welcome in, {member}. We saved you a slightly suspicious chair.",
    "{member} crossed the threshold. The vibes have been notified.",
    "Make some noise for {member}. Or don't. They can feel the silence.",
)
_LEAVE_LINES = (
    "{member} left. The room got quieter and a little less fun.",
    "And just like that, {member} dipped.",
    "{member} has left the building. The building is taking it personally.",
    "Goodbye {member}. We'll pretend we didn't notice.",
    "{member} wandered off. Someone check the snack drawer.",
    "Exit, stage left: {member}.",
    "{member} logged out of this reality.",
    "We lost {member}. Send thoughts, or a better invite.",
)


async def _greet_doc(guild_id) -> dict:
    try:
        doc = await db.greet_settings.find_one({"guild_id": str(guild_id)}, {"_id": 0})
    except Exception as exc:
        _log(f"[greet] settings read failed: {type(exc).__name__}")
        return {}
    return doc or {}


async def _greet_channel(guild, channel_id):
    if not str(channel_id or "").isdigit():
        return None
    channel = guild.get_channel(int(channel_id))
    if channel is None or not hasattr(channel, "send"):
        return None
    return channel


welcome_group = app_commands.Group(name="welcome", description="Turn join greetings on or off.")
leaves_group = app_commands.Group(name="leaves", description="Turn leave messages on or off.")


@welcome_group.command(name="enable", description="Send a welcome when someone joins.")
@app_commands.describe(channel="The text channel for welcome messages.")
async def welcome_enable_cmd(interaction: discord.Interaction, channel: discord.TextChannel):
    if interaction.guild is None or not _vault_staff(interaction):
        await interaction.response.send_message("You need Manage Server.", ephemeral=True)
        return
    await db.greet_settings.update_one(
        {"guild_id": str(interaction.guild.id)},
        {"$set": {"welcome_enabled": True, "welcome_channel_id": str(channel.id)}},
        upsert=True,
    )
    await interaction.response.send_message(
        f"Welcome messages are on in {channel.mention}.",
        ephemeral=True,
    )


@welcome_group.command(name="disable", description="Stop welcome messages.")
async def welcome_disable_cmd(interaction: discord.Interaction):
    if interaction.guild is None or not _vault_staff(interaction):
        await interaction.response.send_message("You need Manage Server.", ephemeral=True)
        return
    await db.greet_settings.update_one(
        {"guild_id": str(interaction.guild.id)},
        {"$set": {"welcome_enabled": False}},
        upsert=True,
    )
    doc = await _greet_doc(interaction.guild.id)
    channel = await _greet_channel(interaction.guild, doc.get("welcome_channel_id"))
    where = f" The channel is {channel.mention}." if channel is not None else ""
    await interaction.response.send_message(f"Welcome messages are off.{where}", ephemeral=True)


@leaves_group.command(name="enable", description="Send a message when someone leaves.")
@app_commands.describe(channel="The text channel for leave messages.")
async def leaves_enable_cmd(interaction: discord.Interaction, channel: discord.TextChannel):
    if interaction.guild is None or not _vault_staff(interaction):
        await interaction.response.send_message("You need Manage Server.", ephemeral=True)
        return
    await db.greet_settings.update_one(
        {"guild_id": str(interaction.guild.id)},
        {"$set": {"leave_enabled": True, "leave_channel_id": str(channel.id)}},
        upsert=True,
    )
    await interaction.response.send_message(
        f"Leave messages are on in {channel.mention}.",
        ephemeral=True,
    )


@leaves_group.command(name="disable", description="Stop leave messages.")
async def leaves_disable_cmd(interaction: discord.Interaction):
    if interaction.guild is None or not _vault_staff(interaction):
        await interaction.response.send_message("You need Manage Server.", ephemeral=True)
        return
    await db.greet_settings.update_one(
        {"guild_id": str(interaction.guild.id)},
        {"$set": {"leave_enabled": False}},
        upsert=True,
    )
    doc = await _greet_doc(interaction.guild.id)
    channel = await _greet_channel(interaction.guild, doc.get("leave_channel_id"))
    where = f" The channel is {channel.mention}." if channel is not None else ""
    await interaction.response.send_message(f"Leave messages are off.{where}", ephemeral=True)


tree.add_command(vault_group)
tree.add_command(ticket_group)
tree.add_command(welcome_group)
tree.add_command(leaves_group)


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


def _bio_text() -> str:
    text = BOT_BIO
    if len(text) > 400:
        _log(f"[bio] description is {len(text)} chars; trimming to 400")
        return text[:400]
    return text


def _retry_after(response) -> float:
    value = 1.0
    try:
        body = response.json()
        if isinstance(body, dict) and body.get("retry_after") is not None:
            value = float(body["retry_after"])
    except Exception:
        value = 1.0
    if value < 0:
        value = 0.0
    if value > 60:
        value = 60.0
    return value


async def _apply_bot_bio() -> None:
    """Set the application bio once. Never raises and never logs the token."""
    global _BIO_DONE
    if _BIO_DONE:
        return
    _BIO_DONE = True
    token = _bot_token()
    if not token:
        _log("[bio] failed: token unset")
        return
    text = _bio_text()
    url = f"{DISCORD_API}/applications/@me"
    headers = {"Authorization": f"Bot {token}", "Content-Type": "application/json"}
    retried = False
    try:
        async with httpx.AsyncClient(timeout=15) as http:
            while True:
                current = await http.get(url, headers=headers)
                if current.status_code == 429 and not retried:
                    retried = True
                    _log("[bio] rate limited, retrying once")
                    await asyncio.sleep(_retry_after(current))
                    continue
                if current.status_code != 200:
                    _log(f"[bio] failed status={current.status_code}")
                    return
                try:
                    description = (current.json() or {}).get("description") or ""
                except Exception:
                    _log("[bio] failed")
                    return
                if description == text:
                    _log("[bio] already set")
                    return
                updated = await http.patch(url, headers=headers, json={"description": text})
                if updated.status_code == 429 and not retried:
                    retried = True
                    _log("[bio] rate limited, retrying once")
                    await asyncio.sleep(_retry_after(updated))
                    continue
                if updated.status_code in (200, 204):
                    _log("[bio] updated")
                else:
                    _log(f"[bio] failed status={updated.status_code}")
                return
    except Exception as exc:
        _log(f"[bio] failed: {type(exc).__name__}")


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
    try:
        asyncio.create_task(_apply_bot_bio())
    except Exception as exc:
        _log(f"[bio] failed: {type(exc).__name__}")


@client.event
async def on_member_join(member: discord.Member):
    try:
        doc = await _greet_doc(member.guild.id)
        if not doc.get("welcome_enabled"):
            return
        channel = await _greet_channel(member.guild, doc.get("welcome_channel_id"))
        if channel is None:
            return
        line = random.choice(_WELCOME_LINES).format(member=member.mention)
        await channel.send(f"<@{_GREET_OWNER_ID}> {line}")
    except Exception as exc:
        _log(f"[welcome] {type(exc).__name__}")


@client.event
async def on_member_remove(member: discord.Member):
    try:
        doc = await _greet_doc(member.guild.id)
        if not doc.get("leave_enabled"):
            return
        channel = await _greet_channel(member.guild, doc.get("leave_channel_id"))
        if channel is None:
            return
        who = f"<@{member.id}>"
        line = random.choice(_LEAVE_LINES).format(member=who)
        await channel.send(f"<@{_GREET_OWNER_ID}> {line}")
    except Exception as exc:
        _log(f"[leave] {type(exc).__name__}")


def _vault_page(title: str, body: str, ok: bool = True) -> HTMLResponse:
    def _escape(value: str) -> str:
        return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    safe_title = _escape(title)
    safe_body = _escape(body)
    accent = "#57F287" if ok else "#ED4245"
    mark = "Verified" if ok else "Notice"
    return HTMLResponse(f"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{safe_title}</title>
<style>
body{{margin:0;background:#111214;color:#f2f3f5;font-family:system-ui,sans-serif;display:flex;min-height:100vh;align-items:center;justify-content:center}}
main{{max-width:440px;margin:24px;padding:32px 28px;background:#1e1f22;border-radius:16px;border-top:4px solid {accent};text-align:center;box-shadow:0 12px 40px rgba(0,0,0,.35)}}
p.mark{{margin:0 0 12px;color:{accent};font-size:.78rem;letter-spacing:.14em;text-transform:uppercase}}
h1{{font-size:1.7rem;margin:0 0 12px}}
p{{color:#b5bac1;line-height:1.5;margin:0}}
</style></head><body><main><p class="mark">{mark}</p><h1>{safe_title}</h1><p>{safe_body}</p></main></body></html>""")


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


_CMDLOG_GUILD_ID = 1487519752816427008
_CMDLOG_CHANNEL_ID: Optional[int] = None


def _cmdlog_secret_ok(presented: str) -> bool:
    expected = (os.environ.get("BOTSTATS_SHARED_SECRET") or "").strip()
    if not expected or not presented:
        return False
    try:
        return hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8"))
    except Exception:
        return False


def _cmdlog_channel() -> Optional[discord.TextChannel]:
    global _CMDLOG_CHANNEL_ID
    guild = client.get_guild(_CMDLOG_GUILD_ID)
    if guild is None:
        _log("[cmdlog] home guild unavailable")
        return None
    if _CMDLOG_CHANNEL_ID:
        cached = guild.get_channel(_CMDLOG_CHANNEL_ID)
        if isinstance(cached, discord.TextChannel) and "bot-logs" in (cached.name or "").lower():
            return cached
        _CMDLOG_CHANNEL_ID = None
    for channel in guild.text_channels:
        if "bot-logs" in (channel.name or "").lower():
            _CMDLOG_CHANNEL_ID = channel.id
            return channel
    _log("[cmdlog] bot-logs channel not found")
    return None


def _cmdlog_clip(value, limit: int = 1000) -> str:
    text = str(value or "")
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


def _cmdlog_when(value) -> datetime:
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed
        except Exception:
            pass
    return datetime.now(timezone.utc)


async def _post_cmdlog(payload: dict) -> None:
    try:
        channel = _cmdlog_channel()
        if channel is None:
            return
        user_id = str(payload.get("user_id") or "")
        user_tag = str(payload.get("user_tag") or "unknown")
        mention = f"<@{user_id}>" if user_id.isdigit() else ""
        ok = bool(payload.get("ok"))
        err = payload.get("error")
        if ok:
            result = "Succeeded"
        elif err:
            result = f"Errored ({err})"
        else:
            result = "Errored"
        guild_id = payload.get("guild_id")
        if not guild_id:
            where = "DM / user app"
        else:
            where = f"{payload.get('guild_name') or 'server'} (`{guild_id}`)"
        options = payload.get("options") or "none"
        embed = discord.Embed(
            title="Slash command",
            color=0x34C759 if ok else 0xED4245,
            timestamp=_cmdlog_when(payload.get("ts")),
        )
        embed.add_field(name="User", value=_cmdlog_clip(f"{user_tag} (`{user_id}`) {mention}", 1024), inline=False)
        embed.add_field(name="Command", value=_cmdlog_clip(f"/{payload.get('command') or 'command'}", 1024), inline=False)
        embed.add_field(name="Options", value=_cmdlog_clip(options) or "none", inline=False)
        embed.add_field(name="Server", value=_cmdlog_clip(where, 1024), inline=False)
        embed.add_field(
            name="Channel",
            value=_cmdlog_clip(f"{payload.get('channel_name') or 'unknown'} (`{payload.get('channel_id') or '?'}`)", 1024),
            inline=False,
        )
        embed.add_field(name="Result", value=_cmdlog_clip(result, 1024), inline=False)
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except discord.Forbidden:
        _log("[cmdlog] missing permission")
    except Exception as exc:
        _log(f"[cmdlog] {type(exc).__name__}")


@app.post("/internal/cmdlog", status_code=204)
async def internal_cmdlog(request: Request):
    if not _cmdlog_secret_ok(request.headers.get("x-stats-key", "")):
        return Response(status_code=403)
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    asyncio.create_task(_post_cmdlog(payload))
    return Response(status_code=204)


@app.get("/vault/go")
async def vault_go(guild: str = ""):
    guild_id = "".join(ch for ch in guild if ch.isdigit())
    client_id = _client_id()
    redirect = _vault_redirect()
    if not guild_id or not client_id or not redirect:
        return _vault_page("Not ready", "Verification is not set up yet. Ask the server owner to finish it.", ok=False)
    secret = await _vault_client_secret()
    if not secret:
        return _vault_page("Not ready", "Verification is not set up yet. Ask the server owner to finish it.", ok=False)
    cfg = await db.vault_settings.find_one({"guild_id": guild_id}, {"_id": 0, "role_id": 1})
    if not cfg:
        return _vault_page("Not ready", "This server has not posted a verify link yet.", ok=False)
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
        return _vault_page("Cancelled", "You closed Discord's Authorize screen. Nothing was saved.", ok=False)
    saved = await db.vault_states.find_one({"state": state}, {"_id": 0}) if state else None
    if not saved:
        return _vault_page("Link expired", "Open the verify message in Discord and press Verify again.", ok=False)
    await db.vault_states.delete_one({"state": state})
    secret = await _vault_client_secret()
    client_id = _client_id()
    token = _bot_token()
    redirect = _vault_redirect()
    if not secret or not token or not client_id or not redirect:
        return _vault_page("Not ready", "Verification is not set up yet.", ok=False)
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
            return _vault_page("Could not verify", "Discord rejected the login. Press Verify and try again.", ok=False)
        tok_data = tok.json()
        access = tok_data.get("access_token") or ""
        me = await http.get(f"{DISCORD_API}/users/@me", headers={"Authorization": f"Bearer {access}"})
        if me.status_code >= 400:
            return _vault_page("Could not verify", "Discord did not return the account. Try again.", ok=False)
        user = me.json()
        name = (user.get("global_name") or user.get("username") or "there").replace("&", "").replace("<", "").replace(">", "")
        expires = int(tok_data.get("expires_in") or 0)
        verified_now = datetime.now(timezone.utc)
        await db.vault_members.update_one(
            {"guild_id": guild_id, "user_id": str(user["id"])},
            {"$set": {
                "name": name,
                "username": user.get("username") or "",
                "access_token": access,
                "refresh_token": tok_data.get("refresh_token") or "",
                "expires_at": verified_now.timestamp() + max(0, expires - 60),
                "at": verified_now.isoformat(),
                "verified_at": int(verified_now.timestamp()),
            }},
            upsert=True,
        )
        role_id = str(cfg.get("role_id") or "")
        already = await http.get(
            f"{DISCORD_API}/guilds/{guild_id}/members/{user['id']}",
            headers={"Authorization": f"Bot {token}"},
        )
        if already.status_code == 200:
            role_applied = False
            if role_id.isdigit():
                gave = await http.put(
                    f"{DISCORD_API}/guilds/{guild_id}/members/{user['id']}/roles/{role_id}",
                    headers={"Authorization": f"Bot {token}"},
                )
                role_applied = gave.status_code == 204
            if role_applied:
                await _rest_remove_unverified(http, token, guild_id, str(user["id"]), cfg, role_id)
        else:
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
