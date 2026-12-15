"""
Discord Moderation Bot — MOD_CTRL
50+ slash commands. See COMMAND_LIST in server.py for the full registry.
"""
import os
import re
import sys
import time
import asyncio
import logging
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Dict, Deque
from collections import defaultdict, deque

import discord
from discord import app_commands
import httpx
from motor.motor_asyncio import AsyncIOMotorClient

# ---------- ENV ----------
TOKEN = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
APP_ID_RAW = os.environ.get("DISCORD_APP_ID", "").strip()
APP_ID = int(APP_ID_RAW) if APP_ID_RAW.isdigit() else None

ALLOWED_ROLE_IDS: List[int] = []
for r in (os.environ.get("ALLOWED_ROLE_IDS", "") or "").split(","):
    r = r.strip()
    if r.isdigit():
        ALLOWED_ROLE_IDS.append(int(r))

BOT_API_URL = os.environ.get("BOT_API_URL", "http://localhost:8001").rstrip("/")
MONGO_URL = os.environ.get("MONGO_URL", "mongodb://localhost:27017")
DB_NAME = os.environ.get("DB_NAME", "test_database")

# Daddy Daddy | Raid Bots. Commands used outside this server require membership here.
_HOME_GUILD_RAW = (os.environ.get("HOME_GUILD_ID") or "").strip()
HOME_GUILD_ID = int(_HOME_GUILD_RAW) if _HOME_GUILD_RAW.isdigit() else 1487519752816427008
JOIN_INVITE_URL = (os.environ.get("JOIN_INVITE_URL") or "").strip() or "https://discord.gg/nsRn7eFKBH"
BOT_OWNER_ID = 1387643893641777244
# Discord error code for "that user is not in this guild".
_UNKNOWN_MEMBER = 10007

BOT_BIO = (
    "👑 Rising Raid Bot — Daddy Daddy Bot Bot\n"
    "⚡ Fast • 🛡️ Reliable • 🕑 24/7 Online\n"
    "➕ 100+ Commands | 💸 Bot is Free & Paid\n"
    "🎮 Fun, Moderation & Utility Tools\n"
    "\n"
    "👤 Owner: @nnxtro\n"
    "🌐 Main: https://discord.gg/nsRn7eFKBH\n"
    "\n"
    "➡️ Add me to your server or apps & use /help to get started!"
)
_BIO_DONE = False

# When running standalone (on bot-hosting.net etc.), the backend is unreachable
STANDALONE = os.environ.get("STANDALONE", "").lower() in ("1", "true", "yes")

# ---------- LOGGING ----------
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s :: %(message)s")
log = logging.getLogger("bot")


def _log(msg: str):
    print(msg, flush=True)


# ---------- MONGO ----------
mongo = AsyncIOMotorClient(MONGO_URL)
db = mongo[DB_NAME]

# ---------- STATE ----------
STARTED_AT = datetime.now(timezone.utc)
SNIPES: Dict[int, Deque] = defaultdict(lambda: deque(maxlen=5))

intents = discord.Intents.default()
intents.guilds = True
intents.messages = True  # needed for on_message_delete
intents.message_content = False  # privileged; we can live without content on snipe
intents.members = True
intents.presences = False
intents.voice_states = False

client = discord.Client(
    intents=intents,
    application_id=APP_ID,
    chunk_guilds_at_startup=False,
    member_cache_flags=discord.MemberCacheFlags.none(),
    max_messages=100,
)
tree = app_commands.CommandTree(client)
tree.allowed_installs = app_commands.AppInstallationType(guild=True, user=True)
tree.allowed_contexts = app_commands.AppCommandContext(guild=True, dm_channel=True, private_channel=True)


# ============= HELPERS =============
async def _post_audit(entry: dict):
    # Always write to Mongo directly (source of truth, works standalone)
    doc = dict(entry)
    import uuid as _uuid
    doc["id"] = str(_uuid.uuid4())
    doc["timestamp"] = datetime.now(timezone.utc).isoformat()
    try:
        await db.audit_log.insert_one(doc)
    except Exception as e:
        _log(f"[audit] mongo insert failed: {e}")
    # Also poke backend if reachable (for live dashboard updates)
    if STANDALONE:
        return
    try:
        async with httpx.AsyncClient(timeout=3) as http:
            await http.post(f"{BOT_API_URL}/api/bot/audit", json=entry)
    except Exception:
        pass


async def _push_runtime():
    if STANDALONE:
        return
    payload = {
        "ready": client.is_ready(),
        "user": str(client.user) if client.user else None,
        "guild_count": len(client.guilds),
        "latency_ms": round(client.latency * 1000, 1) if client.latency else None,
    }
    try:
        async with httpx.AsyncClient(timeout=3) as http:
            await http.post(f"{BOT_API_URL}/api/bot/runtime", json=payload)
    except Exception:
        pass


def _is_authorized(member: discord.Member, category: Optional[str] = None) -> bool:
    """Global authorization: Administrator OR member of any ALLOWED_ROLE_IDS.
    If category is provided AND per-category perms are configured, the member
    must ALSO hold one of the roles configured for that category.
    """
    if member.guild_permissions.administrator:
        return True
    role_ids = {r.id for r in getattr(member, "roles", [])}
    # Global allow-list first
    if not any(rid in role_ids for rid in ALLOWED_ROLE_IDS):
        return False
    # Then optional per-category gate
    if category:
        cat_roles = CATEGORY_ROLE_PERMS.get(category) or []
        if cat_roles:  # if configured, member must be in it
            return any(int(r) in role_ids for r in cat_roles if str(r).isdigit())
    return True


async def _refresh_perms_from_backend():
    """Pull latest per-category role gate from the backend/db so dashboard edits take effect."""
    global CATEGORY_ROLE_PERMS
    try:
        doc = await db.bot_config.find_one({}, {"_id": 0, "command_role_perms": 1})
        CATEGORY_ROLE_PERMS = (doc or {}).get("command_role_perms") or {}
    except Exception as e:
        _log(f"[perms] refresh failed: {e}")


# Loaded at startup + refreshed periodically. Shape: {"moderation": ["roleId", ...], ...}
CATEGORY_ROLE_PERMS: Dict[str, list] = {}


# Which slash-command name belongs to which category (mirrors server.py /bot/commands list)
COMMAND_CATEGORY: Dict[str, str] = {
    # moderation
    "wipe": "moderation", "nuke": "moderation", "ban": "moderation", "unban": "moderation",
    "kick": "moderation", "timeout": "moderation", "untimeout": "moderation",
    "warn": "moderation", "warnings": "moderation", "clearwarnings": "moderation",
    "purge": "moderation", "snipe": "moderation", "banlist": "moderation",
    # channel
    "lock": "channel", "unlock": "channel", "hide": "channel", "show": "channel",
    "slowmode": "channel", "channelinfo": "channel",
    # voice
    "vmute": "voice", "vunmute": "voice", "deafen": "voice", "undeafen": "voice",
    "disconnect": "voice", "move": "voice",
    # info
    "ping": "info", "uptime": "info", "serverinfo": "info", "userinfo": "info",
    "avatar": "info", "membercount": "info", "invites": "info",
    # utility
    "say": "utility", "embed": "utility", "advertisement": "utility", "poll": "utility", "remind": "utility",
    # emoji
    "addemoji": "emoji", "deleteemoji": "emoji",
    # config
    "setmodlog": "config", "modlog": "config", "autorole": "config", "welcome": "config",
    "perms": "config",
    # protection (script/whitelist)
    "panel": "protection", "whitelist": "protection", "revoke": "protection",
    "resethwid": "protection", "forceresethwid": "protection", "keyinfo": "protection",
    "obfuscate": "protection", "unlockkey": "protection",
}


async def _get_modlog_channel(guild: discord.Guild) -> Optional[discord.TextChannel]:
    doc = await db.guild_config.find_one({"guild_id": str(guild.id)}, {"_id": 0})
    if not doc or not doc.get("modlog_channel_id"):
        return None
    try:
        ch = guild.get_channel(int(doc["modlog_channel_id"]))
        if isinstance(ch, discord.TextChannel):
            return ch
    except Exception:
        return None
    return None


async def _modlog(guild: discord.Guild, title: str, description: str, color: int = 0x007AFF,
                  fields: Optional[List[tuple]] = None):
    ch = await _get_modlog_channel(guild)
    if not ch:
        return
    embed = discord.Embed(title=title, description=description, color=color,
                          timestamp=datetime.now(timezone.utc))
    for name, value in (fields or []):
        embed.add_field(name=name, value=value, inline=True)
    try:
        await ch.send(embed=embed)
    except Exception as e:
        _log(f"[modlog] send failed: {e}")


def _human_delta(delta: timedelta) -> str:
    s = int(delta.total_seconds())
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    parts = []
    if d: parts.append(f"{d}d")
    if h: parts.append(f"{h}h")
    if m: parts.append(f"{m}m")
    parts.append(f"{s}s")
    return " ".join(parts)


def _parse_duration(text: str) -> Optional[timedelta]:
    """Parse strings like '10m', '2h', '1d', '30s' into a timedelta. Returns None if invalid."""
    text = (text or "").strip().lower()
    if not text:
        return None
    unit = text[-1]
    if unit not in "smhd":
        try:
            return timedelta(minutes=int(text))
        except Exception:
            return None
    try:
        n = int(text[:-1])
    except Exception:
        return None
    return {
        "s": timedelta(seconds=n),
        "m": timedelta(minutes=n),
        "h": timedelta(hours=n),
        "d": timedelta(days=n),
    }[unit]


async def _reply(interaction: discord.Interaction, content: str, ephemeral: bool = True,
                 embed: Optional[discord.Embed] = None):
    if interaction.response.is_done():
        await interaction.followup.send(content, embed=embed, ephemeral=ephemeral)
    else:
        await interaction.response.send_message(content, embed=embed, ephemeral=ephemeral)


def _err(msg: str) -> str:
    return f"❌ {msg}"


def _ok(msg: str) -> str:
    return f"✅ {msg}"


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
    if not TOKEN:
        _log("[bio] failed: token unset")
        return
    text = _bio_text()
    url = "https://discord.com/api/v10/applications/@me"
    headers = {"Authorization": f"Bot {TOKEN}", "Content-Type": "application/json"}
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


# ============= EVENTS =============
@client.event
async def on_ready():
    _log(f"[ready] logged in as {client.user} ({client.user.id if client.user else '?'})")
    _log(f"[ready] connected to {len(client.guilds)} guild(s)")
    for g in client.guilds:
        _log(f"  - {g.name} ({g.id}) members={g.member_count}")
    # Load per-category role perms from Mongo
    await _refresh_perms_from_backend()
    _log(f"[perms] loaded per-category role gate: {CATEGORY_ROLE_PERMS}")
    # Register persistent script-panel view (buttons survive restarts)
    try:
        client.add_view(ScriptPanel())
    except Exception as e:
        _log(f"[persistent-view] failed: {e}")
    try:
        client.add_view(FakeIpView())
    except Exception as e:
        _log(f"[fakeip-view] failed: {e}")
    try:
        client.add_view(VaultVerify())
    except Exception as e:
        _log(f"[vault-view] failed: {e}")
    await _push_runtime()
    _preload_shot_fonts()
    try:
        await _hub()
    except Exception as exc:
        _log(f"[store] startup failed: {exc}")
    try:
        await client.change_presence(activity=discord.Activity(type=discord.ActivityType.watching, name="Rising Raid Bot | /help"))
    except Exception as exc:
        _log(f"[presence] {exc}")
    try:
        asyncio.create_task(_sync_commands())
    except Exception as exc:
        _log(f"[sync] {exc}")
    try:
        asyncio.create_task(_apply_bot_bio())
    except Exception as exc:
        _log(f"[bio] failed: {type(exc).__name__}")
    
        


_SYNCED = False


async def _sync_commands():
    global _SYNCED
    if _SYNCED:
        return
    _SYNCED = True
    try:
        drop = {
            "ban", "unban", "kick", "timeout", "untimeout", "warn", "warnings", "clearwarnings",
            "purge", "snipe", "wipe", "lock", "unlock", "hide", "show", "slowmode",
            "vmute", "vunmute", "deafen", "undeafen", "disconnect", "move",
            "uptime", "serverinfo", "userinfo", "avatar", "pfp", "membercount", "channelinfo", "banlist", "invites",
            "embed", "poll", "remind", "setmodlog", "modlog", "autorole", "welcome", "addemoji", "deleteemoji",
            "panel", "whitelist", "revoke", "resethwid", "forceresethwid", "unlockkey", "perms", "keyinfo", "obfuscate",
            "eightball", "roast", "rate", "ship", "coinflip", "rps", "joke", "compliment", "wyr", "fortune",
            "choose", "mock", "reverse", "emojify", "password", "stamp",
            "vault",
        }
        for cmd in list(tree.get_commands()):
            if cmd.name.lower() in drop:
                tree.remove_command(cmd.name, type=getattr(cmd, "type", discord.AppCommandType.chat_input))
        synced = await tree.sync()
        _log(f"[sync] {len(synced)} commands")
    except Exception as exc:
        _SYNCED = False
        _log(f"[sync] {exc}")


@client.event
async def on_guild_join(guild):
    _log(f"[guild_join] {guild.name} ({guild.id})")
    await _push_runtime()


@client.event
async def on_guild_remove(guild):
    _log(f"[guild_remove] {guild.name} ({guild.id})")
    await _push_runtime()


@client.event
async def on_member_join(member: discord.Member):
    if member.guild is not None and member.guild.id == HOME_GUILD_ID:
        _home_cache_drop(member.id)


@client.event
async def on_member_remove(member: discord.Member):
    if member.guild is not None and member.guild.id == HOME_GUILD_ID:
        _home_cache_drop(member.id)


@client.event
async def on_raw_member_remove(payload: discord.RawMemberRemoveEvent):
    # member_remove is skipped when the library never cached that member.
    if payload.guild_id == HOME_GUILD_ID and payload.user is not None:
        _home_cache_drop(payload.user.id)


@client.event
async def on_message_delete(message: discord.Message):
    if message.author and message.author.bot:
        return
    if not message.guild:
        return
    SNIPES[message.channel.id].appendleft({
        "author": str(message.author) if message.author else "unknown",
        "author_id": message.author.id if message.author else 0,
        "content": message.content or "[no content — message intent disabled]",
        "at": datetime.now(timezone.utc).isoformat(),
    })


# ============= CHECKS (app_commands.check pattern) =============
class GuildOnlyFail(app_commands.CheckFailure): pass
class AuthFail(app_commands.CheckFailure): pass


# REST results only. Discord's member cache can still list someone after they leave.
_HOME_MEMBER_TTL = 60.0
_HOME_MEMBER_CACHE: Dict[int, tuple] = {}


def _home_cache_drop(user_id: int) -> None:
    _HOME_MEMBER_CACHE.pop(int(user_id), None)


def _home_cache_get(user_id: int) -> Optional[bool]:
    row = _HOME_MEMBER_CACHE.get(int(user_id))
    if not row:
        return None
    value, expiry = row
    if time.monotonic() >= expiry:
        _HOME_MEMBER_CACHE.pop(int(user_id), None)
        return None
    return bool(value)


def _home_cache_put(user_id: int, value: bool) -> None:
    _HOME_MEMBER_CACHE[int(user_id)] = (bool(value), time.monotonic() + _HOME_MEMBER_TTL)


async def _home_member(user_id: int) -> Optional[bool]:
    """True if the user is in the home guild, False if Discord says they are not.

    None means the lookup failed. Callers fail open only for network errors and
    HTTP 5xx. A 404 is not a member, even when the error body has no code.
    Positive and negative answers are kept for at most 60 seconds.
    """
    cached = _home_cache_get(user_id)
    if cached is not None:
        return cached
    if not TOKEN:
        _log("[home] membership lookup skipped, bot token unset")
        return None
    try:
        async with httpx.AsyncClient(timeout=8) as http:
            resp = await http.get(
                f"https://discord.com/api/v10/guilds/{HOME_GUILD_ID}/members/{user_id}",
                headers={"Authorization": f"Bot {TOKEN}"},
            )
    except Exception as exc:
        _log(f"[home] membership lookup failed user={user_id}: {type(exc).__name__}")
        return None
    if resp.status_code == 200:
        _home_cache_put(user_id, True)
        return True
    if resp.status_code == 404:
        _home_cache_put(user_id, False)
        return False
    if resp.status_code >= 500:
        _log(f"[home] membership lookup failed status={resp.status_code} user={user_id}")
        return None
    _log(f"[home] membership lookup inconclusive status={resp.status_code} user={user_id}")
    return None


# Whole tokens only, after the normalizer below. Short words stay exact so
# "grape", "therapist", and "scunthorpe" are not blocked. Edit this list, not the matcher.
BLOCKED_TERMS = (
    "nigger", "niggers", "nigga", "niggas", "niggaz", "niggah", "nigguh", "niggur", "niglet", "nigglet", "nigg",
    "chink", "chinks", "gook", "gooks", "spic", "spics", "spick", "kike", "kikes",
    "wetback", "wetbacks", "beaner", "beaners", "towelhead", "towelheads", "raghead", "ragheads",
    "coon", "coons", "paki", "pakis", "jap",
    "faggot", "faggots", "fag", "fags", "phag", "dyke", "dykes", "tranny", "trannies",
    "retard", "retards", "retarded",
    "porn", "porno", "pornography", "pron", "hentai", "nsfw", "xxx",
    "rape", "raped", "rapist", "raping",
    "cp", "childporn", "pedo", "pedos", "pedophile", "pedophilia", "paedo", "paedophile", "paedophilia",
    "lolicon", "loli", "shotacon", "shota",
    "nude", "nudes", "blowjob", "handjob", "cumshot", "cum", "orgasm",
    "dick", "cock", "pussy", "anal", "whore", "slut",
    "incest", "bestiality", "zoophilia", "necrophilia",
)

_BLOCKED_REPLY = (
    "🚫 **Blocked Content**\n"
    "Your command was blocked because it contained inappropriate language that goes against "
    "Discord's Terms of Service and Community Guidelines.\n\n"
    "In fear of getting the bot and this server taken down, we block inappropriate words like "
    "slurs, sexual content, and other harmful terms. Content like this can get the bot banned "
    "from Discord and the server reported or removed.\n\n"
    "Please rephrase your message and try again. Repeated attempts may be logged. "
    "Thanks for helping keep the bot and the community safe. 💙"
)

# 1->i, 3->e, 4/@->a, 0->o, 5/$->s, 7->t
_LEET = str.maketrans({"1": "i", "3": "e", "4": "a", "@": "a", "0": "o", "5": "s", "$": "s", "7": "t"})
_OPT_SUBCOMMAND = 1
_OPT_SUBCOMMAND_GROUP = 2
_OPT_STRING = 3
_MODAL_TEXT = 4


def _letters(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold().translate(_LEET)
    return "".join(ch for ch in text if "a" <= ch <= "z")


def _term_pattern(term: str) -> Optional[re.Pattern]:
    letters = _letters(term)
    if not letters:
        return None
    parts = []
    index = 0
    while index < len(letters):
        end = index + 1
        while end < len(letters) and letters[end] == letters[index]:
            end += 1
        parts.append(f"{letters[index]}{{{end - index},}}")
        index = end
    return re.compile("".join(parts))


_BLOCK_PATTERNS = tuple(p for p in (_term_pattern(term) for term in BLOCKED_TERMS) if p is not None)


def _candidate_tokens(text: str) -> List[str]:
    """Words, plus a join of single letters so 'n i g g e r' and 'p.o.r.n' are visible."""
    tokens: List[str] = []
    run: List[str] = []

    def flush() -> None:
        if len(run) >= 2:
            tokens.append("".join(run))
        run.clear()

    for part in (text or "").split():
        letters = _letters(part)
        if not letters:
            flush()
            continue
        if len(letters) == 1:
            run.append(letters)
            continue
        flush()
        tokens.append(letters)
    flush()
    return tokens


def _contains_blocked(text: str) -> bool:
    for token in _candidate_tokens(text):
        for pattern in _BLOCK_PATTERNS:
            if pattern.fullmatch(token):
                return True
    return False


def _collect_strings(nodes, out: List[str], modal: bool = False) -> None:
    for node in nodes or []:
        if not isinstance(node, dict):
            continue
        kind = node.get("type")
        if not modal and kind in (_OPT_SUBCOMMAND, _OPT_SUBCOMMAND_GROUP):
            _collect_strings(node.get("options"), out)
            continue
        children = node.get("components")
        if children:
            _collect_strings(children, out, modal=True)
        value = node.get("value")
        if not isinstance(value, str):
            continue
        if kind == _OPT_STRING or (modal and kind == _MODAL_TEXT):
            out.append(value)


def _command_strings(interaction: discord.Interaction) -> List[str]:
    data = interaction.data or {}
    if not isinstance(data, dict):
        return []
    found: List[str] = []
    _collect_strings(data.get("options"), found)
    _collect_strings(data.get("components"), found, modal=True)
    return found


def _command_label(interaction: discord.Interaction) -> str:
    data = interaction.data if isinstance(interaction.data, dict) else {}
    name = str(data.get("name") or "")
    if not name:
        return "modal"
    for opt in data.get("options") or []:
        if isinstance(opt, dict) and opt.get("type") in (_OPT_SUBCOMMAND, _OPT_SUBCOMMAND_GROUP):
            sub = str(opt.get("name") or "")
            name = f"{name} {sub}".strip()
            for nested in opt.get("options") or []:
                if isinstance(nested, dict) and nested.get("type") == _OPT_SUBCOMMAND:
                    name = f"{name} {nested.get('name') or ''}".strip()
            break
    return name


async def _blocked_response(interaction: discord.Interaction, texts: List[str], label: Optional[str] = None) -> bool:
    """Reply and return True when any text hits the blocklist. The text is never logged."""
    try:
        hit = any(_contains_blocked(text) for text in texts)
    except Exception as exc:
        _log(f"[filter] check error: {type(exc).__name__}")
        return False
    if not hit:
        return False
    _log(f"[filter] blocked user={interaction.user.id} command={label or _command_label(interaction)}")
    try:
        await _reply(interaction, _BLOCKED_REPLY)
    except Exception as exc:
        _log(f"[filter] reply failed: {type(exc).__name__}")
    return True


async def _content_allows(interaction: discord.Interaction) -> bool:
    return not await _blocked_response(interaction, _command_strings(interaction))


async def _require_home_membership(interaction: discord.Interaction) -> bool:
    """Block commands from people who are not in the home server.

    Pull-back is intentionally not attempted. vault_members access tokens were
    issued to the vault application (1582267347421364258). guilds.join only
    accepts a token from the same application as the bot calling it, and this
    process is the main bot (1521654504045543578). This service also has no
    DISCORD_CLIENT_SECRET, so those tokens cannot be refreshed here.

    Membership runs first. The word filter runs only after this gate allows
    the command.
    """
    if interaction.type is discord.InteractionType.autocomplete:
        return True
    # The configured owner can use commands from DMs. The word filter still runs.
    if getattr(interaction.user, "id", None) == BOT_OWNER_ID:
        return await _content_allows(interaction)
    try:
        if interaction.guild_id != HOME_GUILD_ID:
            is_member = await _home_member(interaction.user.id)
            if is_member is False:
                text = f"You need to join the discord server in order to use the bot\n{JOIN_INVITE_URL}"

                async def _dm() -> None:
                    try:
                        await interaction.user.send(text)
                    except Exception as exc:
                        _log(f"[home] join DM failed user={interaction.user.id}: {type(exc).__name__}")

                async def _channel() -> None:
                    try:
                        await _reply(interaction, text, ephemeral=True)
                    except Exception as exc:
                        _log(f"[home] join reply failed: {type(exc).__name__}")

                await asyncio.gather(_dm(), _channel())
                return False
    except Exception as exc:
        _log(f"[home] check error: {type(exc).__name__}")
    return await _content_allows(interaction)


tree.interaction_check = _require_home_membership


def guild_only():
    async def predicate(interaction: discord.Interaction):
        if interaction.guild is None:
            raise GuildOnlyFail()
        return True
    return app_commands.check(predicate)


def needs_auth():
    async def predicate(interaction: discord.Interaction):
        if interaction.guild is None:
            raise GuildOnlyFail()
        m = interaction.user
        if not isinstance(m, discord.Member):
            m = interaction.guild.get_member(m.id)
        cmd_name = interaction.command.name if interaction.command else None
        category = COMMAND_CATEGORY.get(cmd_name) if cmd_name else None
        if not m or not _is_authorized(m, category):
            raise AuthFail()
        return True
    return app_commands.check(predicate)


@tree.error
async def on_app_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    try:
        if isinstance(error, GuildOnlyFail):
            await _reply(interaction, _err("This command must be used inside a server."))
        elif isinstance(error, AuthFail):
            await _reply(interaction, _err("You need Administrator or a configured moderator role."))
        else:
            _log(f"[cmd_error] {type(error).__name__}: {error}")
            await _reply(interaction, _err(f"Command error: {error}"))
    except Exception as e:
        _log(f"[cmd_error handler] failed: {e}")


# ============= MODERATION: BANS / KICKS / TIMEOUT =============
@tree.command(name="ban", description="Ban a member from the server.")
@app_commands.describe(user="Member to ban", reason="Reason (shown in audit)",
                       delete_days="Days of messages to delete (0-7)")
@guild_only()
@needs_auth()
async def ban_cmd(interaction: discord.Interaction, user: discord.Member,
                  reason: Optional[str] = None, delete_days: Optional[int] = 0):
    delete_days = max(0, min(7, delete_days or 0))
    try:
        await user.ban(reason=reason or f"Banned by {interaction.user}",
                       delete_message_days=delete_days)
        await _reply(interaction, _ok(f"Banned **{user}** — reason: {reason or 'none'}"), ephemeral=False)
        await _post_audit({
            "guild_id": str(interaction.guild.id), "guild_name": interaction.guild.name,
            "actor_id": str(interaction.user.id), "actor_name": str(interaction.user),
            "action": "ban", "details": {"target_id": str(user.id), "target": str(user), "reason": reason},
        })
        await _modlog(interaction.guild, "Member Banned", f"**{user}** was banned.", 0xFF3B30,
                      fields=[("By", str(interaction.user)), ("Reason", reason or "—")])
    except discord.Forbidden:
        await _reply(interaction, _err("I don't have permission to ban this user."))
    except Exception as e:
        await _reply(interaction, _err(f"Failed to ban: {e}"))


@tree.command(name="unban", description="Unban a user by ID.")
@app_commands.describe(user_id="User ID to unban", reason="Reason")
@guild_only()
@needs_auth()
async def unban_cmd(interaction: discord.Interaction, user_id: str, reason: Optional[str] = None):
    if not user_id.isdigit():
        await _reply(interaction, _err("Invalid user ID."))
        return
    try:
        user = discord.Object(id=int(user_id))
        await interaction.guild.unban(user, reason=reason or f"Unban by {interaction.user}")
        await _reply(interaction, _ok(f"Unbanned user ID `{user_id}`"), ephemeral=False)
        await _modlog(interaction.guild, "Member Unbanned", f"User `{user_id}` unbanned.", 0x34C759,
                      fields=[("By", str(interaction.user)), ("Reason", reason or "—")])
    except discord.NotFound:
        await _reply(interaction, _err("That user is not banned."))
    except Exception as e:
        await _reply(interaction, _err(f"Failed: {e}"))


@tree.command(name="kick", description="Kick a member from the server.")
@app_commands.describe(user="Member to kick", reason="Reason")
@guild_only()
@needs_auth()
async def kick_cmd(interaction: discord.Interaction, user: discord.Member, reason: Optional[str] = None):
    try:
        await user.kick(reason=reason or f"Kicked by {interaction.user}")
        await _reply(interaction, _ok(f"Kicked **{user}** — reason: {reason or 'none'}"), ephemeral=False)
        await _modlog(interaction.guild, "Member Kicked", f"**{user}** was kicked.", 0xFFCC00,
                      fields=[("By", str(interaction.user)), ("Reason", reason or "—")])
    except discord.Forbidden:
        await _reply(interaction, _err("I don't have permission to kick this user."))


@tree.command(name="timeout", description="Timeout (mute) a member for a duration.")
@app_commands.describe(user="Member to timeout", duration="e.g. 10m, 2h, 1d (max 28d)", reason="Reason")
@guild_only()
@needs_auth()
async def timeout_cmd(interaction: discord.Interaction, user: discord.Member,
                      duration: str, reason: Optional[str] = None):
    delta = _parse_duration(duration)
    if not delta or delta.total_seconds() < 1:
        await _reply(interaction, _err("Invalid duration. Use `10m`, `2h`, `1d`, etc."))
        return
    if delta > timedelta(days=28):
        delta = timedelta(days=28)
    try:
        await user.timeout(delta, reason=reason or f"Timeout by {interaction.user}")
        await _reply(interaction, _ok(f"Timed out **{user}** for {_human_delta(delta)}"), ephemeral=False)
        await _modlog(interaction.guild, "Member Timed Out",
                      f"**{user}** for {_human_delta(delta)}", 0xFFCC00,
                      fields=[("By", str(interaction.user)), ("Reason", reason or "—")])
    except discord.Forbidden:
        await _reply(interaction, _err("I don't have permission to timeout this user."))


@tree.command(name="untimeout", description="Remove a timeout from a member.")
@guild_only()
@needs_auth()
async def untimeout_cmd(interaction: discord.Interaction, user: discord.Member):
    try:
        await user.timeout(None, reason=f"Timeout removed by {interaction.user}")
        await _reply(interaction, _ok(f"Removed timeout from **{user}**"), ephemeral=False)
    except discord.Forbidden:
        await _reply(interaction, _err("I don't have permission."))


# ============= WARNINGS =============
@tree.command(name="warn", description="Warn a member (stored in the mod database).")
@app_commands.describe(user="Member to warn", reason="Reason for the warning")
@guild_only()
@needs_auth()
async def warn_cmd(interaction: discord.Interaction, user: discord.Member, reason: str):
    doc = {
        "guild_id": str(interaction.guild.id),
        "user_id": str(user.id),
        "user_name": str(user),
        "actor_id": str(interaction.user.id),
        "actor_name": str(interaction.user),
        "reason": reason,
        "at": datetime.now(timezone.utc).isoformat(),
    }
    await db.warnings.insert_one(doc)
    count = await db.warnings.count_documents({"guild_id": str(interaction.guild.id), "user_id": str(user.id)})
    await _reply(interaction, _ok(f"Warned **{user}** — reason: {reason}\nTotal warnings: **{count}**"),
                 ephemeral=False)
    await _modlog(interaction.guild, "Member Warned", f"**{user}** — {reason}", 0xFFCC00,
                  fields=[("By", str(interaction.user)), ("Total", str(count))])


@tree.command(name="warnings", description="Show all warnings for a member.")
@guild_only()
@needs_auth()
async def warnings_cmd(interaction: discord.Interaction, user: discord.Member):
    cursor = db.warnings.find(
        {"guild_id": str(interaction.guild.id), "user_id": str(user.id)}, {"_id": 0}
    ).sort("at", -1)
    rows = await cursor.to_list(20)
    if not rows:
        await _reply(interaction, _ok(f"**{user}** has no warnings."))
        return
    lines = [f"**{user}** — {len(rows)} warning(s)"]
    for i, w in enumerate(rows, 1):
        ts = w["at"][:19].replace("T", " ")
        lines.append(f"`{i}.` [{ts}] by {w['actor_name']} — {w['reason']}")
    await _reply(interaction, "\n".join(lines))


@tree.command(name="clearwarnings", description="Delete all warnings for a member.")
@guild_only()
@needs_auth()
async def clearwarnings_cmd(interaction: discord.Interaction, user: discord.Member):
    r = await db.warnings.delete_many({"guild_id": str(interaction.guild.id), "user_id": str(user.id)})
    await _reply(interaction, _ok(f"Cleared **{r.deleted_count}** warnings for {user}"), ephemeral=False)


# ============= MESSAGE PURGE =============
@tree.command(name="purge", description="Bulk delete recent messages in this channel.")
@app_commands.describe(amount="How many messages to delete (1-1000)",
                       user="Only delete messages from this user")
@guild_only()
@needs_auth()
async def purge_cmd(interaction: discord.Interaction, amount: int, user: Optional[discord.Member] = None):
    amount = max(1, min(1000, amount))
    if not isinstance(interaction.channel, (discord.TextChannel, discord.Thread)):
        await _reply(interaction, _err("Not a text channel."))
        return
    await interaction.response.defer(ephemeral=True)
    check = (lambda m: m.author.id == user.id) if user else None
    try:
        deleted = await interaction.channel.purge(limit=amount, check=check)
        await interaction.followup.send(_ok(f"Deleted {len(deleted)} messages."), ephemeral=True)
        await _modlog(interaction.guild, "Messages Purged",
                      f"{len(deleted)} in {interaction.channel.mention}", 0xFF3B30,
                      fields=[("By", str(interaction.user)), ("Target", str(user) if user else "any")])
    except Exception as e:
        await interaction.followup.send(_err(f"Failed: {e}"), ephemeral=True)


@tree.command(name="snipe", description="Show the last deleted message in this channel.")
@guild_only()
async def snipe_cmd(interaction: discord.Interaction):
    stack = SNIPES.get(interaction.channel.id)
    if not stack:
        await _reply(interaction, _ok("Nothing to snipe here."))
        return
    s = stack[0]
    e = discord.Embed(description=s["content"], color=0x007AFF,
                      timestamp=datetime.fromisoformat(s["at"]))
    e.set_author(name=s["author"])
    e.set_footer(text=f"in #{interaction.channel.name}")
    await _reply(interaction, "", embed=e, ephemeral=False)


# ============= CHANNEL WIPE / NUKE =============
OWNER_ROLE_NAME = "Owner"


def _has_owner_role(member: discord.Member) -> bool:
    return isinstance(member, discord.Member) and any(
        (r.name or "").lower() == OWNER_ROLE_NAME.lower() for r in member.roles
    )


def _is_premium(member: discord.Member) -> bool:
    """Premium role (any case) or Administrator. Nothing else counts."""
    perms = getattr(member, "guild_permissions", None)
    if perms and perms.administrator:
        return True
    return any((role.name or "").casefold() == "premium" for role in getattr(member, "roles", []))


class WipeConfirmView(discord.ui.View):
    def __init__(self, initiator_id: int, guild_id: int, channel_count: int):
        super().__init__(timeout=120)
        self.initiator_id = initiator_id
        self.guild_id = guild_id
        self.channel_count = channel_count
        self.done = False
        self.message: Optional[discord.Message] = None

    async def on_timeout(self):
        if self.done or not self.message:
            return
        for c in self.children:
            c.disabled = True
        try:
            await self.message.edit(
                content="⌛ **Wipe request timed out.** No action taken.",
                view=self,
            )
        except Exception:
            pass

    @discord.ui.button(label="✓  YES — WIPE EVERYTHING",
                       style=discord.ButtonStyle.danger, custom_id="wipe_confirm_yes")
    async def yes_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.done:
            await interaction.response.send_message(
                "This request has already been resolved.", ephemeral=True)
            return
        member = interaction.user
        if not isinstance(member, discord.Member):
            member = interaction.guild.get_member(member.id) if interaction.guild else None
        if not member or not _has_owner_role(member):
            # PUBLIC denial
            await interaction.response.send_message(
                f"🚫 {interaction.user.mention} tried to confirm the wipe but does **not** "
                f"hold the **{OWNER_ROLE_NAME}** role. Access denied.",
                ephemeral=False,
            )
            return

        self.done = True
        for c in self.children:
            c.disabled = True
        try:
            await interaction.response.edit_message(
                content=(f"💥 **{interaction.user.mention} confirmed the wipe.**\n"
                         f"Deleting **{self.channel_count}** channels now…"),
                view=self,
            )
        except Exception:
            pass

        guild = interaction.guild
        channels = list(guild.channels)
        _log(f"[wipe] confirmed by {member} ({member.id}) on {guild.name} — {len(channels)} channels")
        deleted, failed = 0, 0
        for ch in channels:
            try:
                await ch.delete(reason=f"Wipe confirmed by {member}")
                deleted += 1
                _log(f"  ✓ deleted #{ch.name}")
            except Exception as e:
                failed += 1
                _log(f"  ✗ failed #{ch.name}: {e}")
        _log(f"[wipe] complete — deleted={deleted} failed={failed}")
        await _post_audit({
            "guild_id": str(guild.id), "guild_name": guild.name,
            "actor_id": str(member.id), "actor_name": str(member),
            "action": "wipe_channels",
            "details": {"deleted": deleted, "failed": failed,
                        "trigger": "button_confirm"},
        })

    @discord.ui.button(label="✕  NO — Cancel",
                       style=discord.ButtonStyle.secondary, custom_id="wipe_confirm_no")
    async def no_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.done:
            await interaction.response.send_message(
                "This request has already been resolved.", ephemeral=True)
            return
        member = interaction.user
        if not isinstance(member, discord.Member):
            member = interaction.guild.get_member(member.id) if interaction.guild else None
        if not member or not _has_owner_role(member):
            await interaction.response.send_message(
                f"🚫 {interaction.user.mention} tried to cancel the wipe but does **not** "
                f"hold the **{OWNER_ROLE_NAME}** role. Only the Owner can decide.",
                ephemeral=False,
            )
            return

        self.done = True
        for c in self.children:
            c.disabled = True
        await interaction.response.edit_message(
            content=f"✅ **Wipe canceled** by {interaction.user.mention}.",
            view=self,
        )


@tree.command(name="wipe",
              description="⚠️  Public confirmation to delete EVERY channel. Owner role only.")
@guild_only()
@needs_auth()
async def wipe_cmd(interaction: discord.Interaction):
    guild = interaction.guild
    channels = list(guild.channels)
    view = WipeConfirmView(interaction.user.id, guild.id, len(channels))
    content = (
        f"⚠️  **SERVER WIPE REQUESTED** — by {interaction.user.mention}\n"
        f"This will delete **{len(channels)}** channels in **{guild.name}**. "
        f"This action is **irreversible**.\n\n"
        f"🔒 Only a member with the **{OWNER_ROLE_NAME}** role can confirm or cancel. "
        f"Anyone else who clicks will be publicly denied.\n"
        f"⌛ Request auto-expires in 2 minutes."
    )
    # PUBLIC — everyone in the channel sees this
    await interaction.response.send_message(content=content, view=view, ephemeral=False)
    try:
        view.message = await interaction.original_response()
    except Exception:
        pass
    _log(f"[wipe] request opened by {interaction.user} on {guild.name} "
         f"({len(channels)} channels) — awaiting Owner confirmation")


@tree.command(name="nuke", description="Premium command.")
@guild_only()
async def nuke_cmd(interaction: discord.Interaction):
    member = interaction.user
    if not isinstance(member, discord.Member) and interaction.guild is not None:
        member = interaction.guild.get_member(interaction.user.id)
    if not isinstance(member, discord.Member) or not _is_premium(member):
        await _reply(interaction, "Premium only.")
        return
    await _reply(interaction, "Done.")


# ============= CHANNEL MANAGEMENT =============
@tree.command(name="lock", description="Lock this channel (deny @everyone from sending).")
@guild_only()
@needs_auth()
async def lock_cmd(interaction: discord.Interaction):
    ch = interaction.channel
    if not isinstance(ch, discord.TextChannel):
        await _reply(interaction, _err("Not a text channel."))
        return
    ow = ch.overwrites_for(interaction.guild.default_role)
    ow.send_messages = False
    await ch.set_permissions(interaction.guild.default_role, overwrite=ow,
                             reason=f"Lock by {interaction.user}")
    await _reply(interaction, _ok(f"🔒 Locked {ch.mention}"), ephemeral=False)


@tree.command(name="unlock", description="Unlock this channel.")
@guild_only()
@needs_auth()
async def unlock_cmd(interaction: discord.Interaction):
    ch = interaction.channel
    if not isinstance(ch, discord.TextChannel):
        await _reply(interaction, _err("Not a text channel."))
        return
    ow = ch.overwrites_for(interaction.guild.default_role)
    ow.send_messages = None
    await ch.set_permissions(interaction.guild.default_role, overwrite=ow,
                             reason=f"Unlock by {interaction.user}")
    await _reply(interaction, _ok(f"🔓 Unlocked {ch.mention}"), ephemeral=False)


@tree.command(name="hide", description="Hide this channel from @everyone.")
@guild_only()
@needs_auth()
async def hide_cmd(interaction: discord.Interaction):
    ch = interaction.channel
    ow = ch.overwrites_for(interaction.guild.default_role)
    ow.view_channel = False
    await ch.set_permissions(interaction.guild.default_role, overwrite=ow)
    await _reply(interaction, _ok(f"Channel hidden."))


@tree.command(name="show", description="Reveal this channel to @everyone.")
@guild_only()
@needs_auth()
async def show_cmd(interaction: discord.Interaction):
    ch = interaction.channel
    ow = ch.overwrites_for(interaction.guild.default_role)
    ow.view_channel = None
    await ch.set_permissions(interaction.guild.default_role, overwrite=ow)
    await _reply(interaction, _ok(f"Channel visible."))


@tree.command(name="slowmode", description="Set channel slowmode (seconds; 0 disables).")
@guild_only()
@needs_auth()
async def slowmode_cmd(interaction: discord.Interaction, seconds: int):
    seconds = max(0, min(21600, seconds))
    if not isinstance(interaction.channel, discord.TextChannel):
        await _reply(interaction, _err("Not a text channel."))
        return
    await interaction.channel.edit(slowmode_delay=seconds)
    await _reply(interaction, _ok(f"Slowmode set to {seconds}s."), ephemeral=False)


# ---------- /setupchannels layout ----------
import unicodedata as _unicodedata
import re as _re

_SETUP_CATEGORY_DOT = "\u30fb"          # katakana middle dot
_SETUP_CHANNEL_PREFIX = "\u00bb\u02dd"  # "»˝"
# Discord turns a normal space in a text channel name into "-", so a Unicode
# space (U+2005, four-per-em space) separates the prefix from the name.
_SETUP_SEPARATOR = "\u2005"
_SETUP_LAYOUT = [
    ("IMPORTANT", [("News", "text"), ("SupTickets", "text"), ("Backup", "text"),
                   ("StaffPost", "text"), ("HallOfShame", "text")]),
    ("BOT/TOOLS", [("FAQ", "forum"), ("Bot", "text"), ("BotStatus", "text"),
                   ("Premium", "text"), ("GithubLogs", "text")]),
    ("CHAT", [("Suggestions", "forum"), ("Bugs", "forum"), ("Reviews", "text"),
              ("Talking", "text"), ("Media", "text"), ("Cmds", "text")]),
]


def _setup_category_name(label: str) -> str:
    return f"{_SETUP_CATEGORY_DOT}{label}{_SETUP_CATEGORY_DOT}"


def _setup_channel_name(label: str) -> str:
    return f"{_SETUP_CHANNEL_PREFIX}{_SETUP_SEPARATOR}{label}"


def _setup_norm(name: str) -> str:
    """Normalise a name for comparison (case, dashes and unicode spaces ignored)."""
    s = _unicodedata.normalize("NFKC", name).casefold()
    return _re.sub(r"[\s\-_]+", " ", s).strip()


@tree.command(name="setupchannels", description="Create all the server's categories and channels.")
@guild_only()
@app_commands.guild_only()
@app_commands.default_permissions(manage_channels=True)
async def setupchannels_cmd(interaction: discord.Interaction):
    guild = interaction.guild
    await interaction.response.defer(ephemeral=True, thinking=True)

    if not interaction.permissions.manage_channels:
        await _reply(interaction, _err("You need the **Manage Channels** permission to use this."))
        return
    me = guild.me
    if me is None or not me.guild_permissions.manage_channels:
        await _reply(interaction, _err(
            "I need the **Manage Channels** permission in this server. "
            "Give my role that permission and try again."))
        return

    created: List[str] = []
    skipped: List[str] = []
    failed: List[str] = []
    notes: List[str] = []
    reason = f"/setupchannels by {interaction.user}"

    try:
        for cat_label, channels in _SETUP_LAYOUT:
            cat_name = _setup_category_name(cat_label)
            category = next((c for c in guild.categories if _setup_norm(c.name) == _setup_norm(cat_name)), None)
            if category is not None:
                skipped.append(f"category {category.name}")
            else:
                try:
                    category = await guild.create_category(cat_name, reason=reason)
                    created.append(f"category {category.name}")
                except discord.HTTPException as e:
                    failed.append(f"category {cat_name}: {e.text or e}")
                    continue

            for label, kind in channels:
                wanted = _setup_channel_name(label)
                if any(_setup_norm(c.name) == _setup_norm(wanted) for c in category.channels):
                    skipped.append(wanted)
                    continue
                try:
                    if kind == "forum":
                        try:
                            ch = await guild.create_forum(wanted, category=category, reason=reason)
                        except (discord.HTTPException, discord.Forbidden) as fe:
                            if isinstance(fe, discord.Forbidden) and "permission" in str(fe).lower():
                                raise
                            # Servers without Community enabled can't have forums: fall back to text.
                            ch = await guild.create_text_channel(wanted, category=category, reason=reason)
                            notes.append(f"{label}: forum not available ({fe.text or fe}), made a text channel instead")
                    else:
                        ch = await guild.create_text_channel(wanted, category=category, reason=reason)
                    created.append(f"{ch.name} ({'forum' if isinstance(ch, discord.ForumChannel) else 'text'})")
                except discord.Forbidden:
                    failed.append(f"{wanted}: missing permissions")
                except discord.HTTPException as e:
                    failed.append(f"{wanted}: {e.text or e}")
    except Exception as e:
        _log(f"[setupchannels] unexpected error: {e}")
        failed.append("unexpected error (see bot log)")

    def _block(title: str, items: List[str]) -> str:
        return f"**{title} ({len(items)})**\n" + ("\n".join(f"• {i}" for i in items) if items else "• none")

    text = "\n\n".join([_block("Created", created), _block("Skipped (already exist)", skipped),
                        _block("Failed", failed)])
    if notes:
        text += "\n\n" + _block("Notes", notes)
    if len(text) > 3900:
        text = text[:3900] + "\n…(truncated)"
    e = discord.Embed(title="Setup channels", description=text,
                      color=0xFF3B30 if failed else 0x007AFF)
    await _reply(interaction, "", embed=e)


# ============= VOICE =============
@tree.command(name="vmute", description="Server-mute a member in voice.")
@guild_only()
@needs_auth()
async def vmute_cmd(interaction: discord.Interaction, user: discord.Member):
    await user.edit(mute=True, reason=f"By {interaction.user}")
    await _reply(interaction, _ok(f"Voice-muted {user.mention}"), ephemeral=False)


@tree.command(name="vunmute", description="Un-mute a member in voice.")
@guild_only()
@needs_auth()
async def vunmute_cmd(interaction: discord.Interaction, user: discord.Member):
    await user.edit(mute=False, reason=f"By {interaction.user}")
    await _reply(interaction, _ok(f"Voice-unmuted {user.mention}"), ephemeral=False)


@tree.command(name="deafen", description="Server-deafen a member in voice.")
@guild_only()
@needs_auth()
async def deafen_cmd(interaction: discord.Interaction, user: discord.Member):
    await user.edit(deafen=True, reason=f"By {interaction.user}")
    await _reply(interaction, _ok(f"Deafened {user.mention}"), ephemeral=False)


@tree.command(name="undeafen", description="Un-deafen a member in voice.")
@guild_only()
@needs_auth()
async def undeafen_cmd(interaction: discord.Interaction, user: discord.Member):
    await user.edit(deafen=False, reason=f"By {interaction.user}")
    await _reply(interaction, _ok(f"Un-deafened {user.mention}"), ephemeral=False)


@tree.command(name="disconnect", description="Disconnect a member from voice.")
@guild_only()
@needs_auth()
async def disconnect_cmd(interaction: discord.Interaction, user: discord.Member):
    if not user.voice or not user.voice.channel:
        await _reply(interaction, _err("Member is not in a voice channel."))
        return
    await user.move_to(None, reason=f"By {interaction.user}")
    await _reply(interaction, _ok(f"Disconnected {user.mention}"), ephemeral=False)


@tree.command(name="move", description="Move a member to another voice channel.")
@guild_only()
@needs_auth()
async def move_cmd(interaction: discord.Interaction, user: discord.Member,
                   channel: discord.VoiceChannel):
    if not user.voice or not user.voice.channel:
        await _reply(interaction, _err("Member is not in a voice channel."))
        return
    await user.move_to(channel, reason=f"By {interaction.user}")
    await _reply(interaction, _ok(f"Moved {user.mention} → {channel.mention}"), ephemeral=False)


# ============= INFO =============
_STATS_PAGE = 10


def _stats_owner_ids(info) -> set:
    ids = {BOT_OWNER_ID}
    if info is None:
        return ids
    owner = getattr(info, "owner", None)
    if getattr(owner, "id", None):
        ids.add(owner.id)
    team = getattr(info, "team", None)
    if team is not None:
        if getattr(team, "owner_id", None):
            ids.add(team.owner_id)
        for member in getattr(team, "members", []) or []:
            if getattr(member, "id", None):
                ids.add(member.id)
    return ids


def _joined_stamp(guild) -> str:
    me = getattr(guild, "me", None)
    joined = getattr(me, "joined_at", None) if me is not None else None
    if joined is None:
        return "unknown"
    try:
        return f"<t:{int(joined.timestamp())}:R>"
    except Exception:
        return "unknown"


def _server_lines(guilds) -> List[str]:
    ordered = sorted(guilds, key=lambda guild: guild.member_count or 0, reverse=True)
    lines = []
    for guild in ordered:
        name = (getattr(guild, "name", None) or "server").replace("`", "'").replace("\n", " ")[:100]
        count = guild.member_count
        members = f"{count:,}" if isinstance(count, int) else "?"
        lines.append(f"**{name}** · `{guild.id}` · {members} members · {_joined_stamp(guild)}")
    return lines


def _stats_embed(bot, info, page_lines: List[str], page: int, pages: int) -> discord.Embed:
    user = getattr(bot, "user", None)
    title = f"{user.name} stats" if user is not None else "Bot stats"
    embed = discord.Embed(title=title, color=0x007AFF)
    if user is not None:
        avatar = user.display_avatar.url
        embed.set_author(name=str(user), icon_url=avatar)
        embed.set_thumbnail(url=avatar)
    installs = getattr(info, "approximate_user_install_count", None) if info is not None else None
    guild_count = getattr(info, "approximate_guild_count", None) if info is not None else None
    if not guild_count:
        guild_count = len(getattr(bot, "guilds", []) or [])
    total = 0
    known = False
    for guild in getattr(bot, "guilds", []) or []:
        if isinstance(guild.member_count, int):
            total += guild.member_count
            known = True
    try:
        latency = f"{round(float(bot.latency) * 1000)} ms"
    except Exception:
        latency = "unavailable"
    embed.add_field(name="📥 User installs", value=str(installs) if installs is not None else "unavailable", inline=True)
    embed.add_field(name="🏠 Servers", value=str(guild_count), inline=True)
    embed.add_field(name="👥 Members", value=f"{total:,}" if known else "unavailable", inline=True)
    embed.add_field(name="📡 Latency", value=latency, inline=True)
    body = "\n".join(page_lines) if page_lines else "No servers."
    embed.description = f"**Servers**\n{body}"
    embed.set_footer(text=f"Page {page}/{pages}")
    return embed


class BotStatsView(discord.ui.View):
    def __init__(self, owner_id: int, bot, info, lines: List[str]):
        super().__init__(timeout=180)
        self.owner_id = owner_id
        self.bot = bot
        self.info = info
        self.lines = lines
        self.pages = max(1, (len(lines) + _STATS_PAGE - 1) // _STATS_PAGE) if lines else 1
        self.index = 0
        self.message = None
        self._sync_buttons()

    def _page_lines(self) -> List[str]:
        start = self.index * _STATS_PAGE
        return self.lines[start:start + _STATS_PAGE]

    def _sync_buttons(self) -> None:
        self.prev.disabled = self.index <= 0
        self.next.disabled = self.index >= self.pages - 1

    def embed(self) -> discord.Embed:
        return _stats_embed(self.bot, self.info, self._page_lines(), self.index + 1, self.pages)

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
    await interaction.response.defer(ephemeral=True)
    info = None
    try:
        info = await interaction.client.application_info()
    except Exception as exc:
        _log(f"[botstats] application info failed: {type(exc).__name__}")
    if interaction.user.id not in _stats_owner_ids(info):
        await interaction.followup.send("Owner only.", ephemeral=True)
        return
    lines = _server_lines(list(interaction.client.guilds))
    view = BotStatsView(interaction.user.id, interaction.client, info, lines)
    view.message = await interaction.followup.send(embed=view.embed(), view=view, ephemeral=True)


@tree.command(name="uptime", description="Show bot uptime.")
async def uptime_cmd(interaction: discord.Interaction):
    await _reply(interaction, f"⏱ Uptime: **{_human_delta(datetime.now(timezone.utc) - STARTED_AT)}**",
                 ephemeral=False)


@tree.command(name="serverinfo", description="Show information about this server.")
@guild_only()
async def serverinfo_cmd(interaction: discord.Interaction):
    g = interaction.guild
    e = discord.Embed(title=g.name, color=0x007AFF, timestamp=g.created_at)
    if g.icon: e.set_thumbnail(url=g.icon.url)
    e.add_field(name="ID", value=str(g.id))
    e.add_field(name="Owner", value=str(g.owner))
    e.add_field(name="Members", value=str(g.member_count))
    e.add_field(name="Channels", value=str(len(g.channels)))
    e.add_field(name="Roles", value=str(len(g.roles)))
    e.add_field(name="Boosts", value=str(g.premium_subscription_count))
    e.set_footer(text="Created")
    await _reply(interaction, "", embed=e, ephemeral=False)


@tree.command(name="userinfo", description="Show someone's info, including their user ID. Only you see it.")
@app_commands.describe(user="The person. Leave empty to use yourself.")
async def userinfo_cmd(interaction: discord.Interaction, user: Optional[discord.User] = None):
    person = user or interaction.user
    member = person if isinstance(person, discord.Member) else None
    if member is None and interaction.guild is not None:
        member = interaction.guild.get_member(person.id)
    embed = discord.Embed(title=_who(person), color=0x5865F2)
    embed.set_thumbnail(url=person.display_avatar.replace(size=256).url)
    embed.add_field(name="User ID", value=f"`{person.id}`", inline=False)
    embed.add_field(name="Username", value=getattr(person, "name", None) or "—", inline=True)
    embed.add_field(name="Account created", value=person.created_at.strftime("%Y-%m-%d"), inline=True)
    if member is not None:
        embed.add_field(name="Nickname", value=member.nick or "—", inline=True)
        embed.add_field(name="Joined", value=member.joined_at.strftime("%Y-%m-%d") if member.joined_at else "—", inline=True)
        embed.add_field(name="Top role", value=member.top_role.mention if member.top_role else "—", inline=True)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@tree.command(name="avatar", description="Show someone's profile picture. Only you see it.")
@app_commands.describe(user="The person. Leave empty to use yourself.")
async def avatar_cmd(interaction: discord.Interaction, user: Optional[discord.User] = None):
    await _send_pfp(interaction, user or interaction.user)


@tree.command(name="membercount", description="Total members in this server.")
@guild_only()
async def membercount_cmd(interaction: discord.Interaction):
    await _reply(interaction, f"👥 **{interaction.guild.member_count}** members",
                 ephemeral=False)


@tree.command(name="channelinfo", description="Show information about the current channel.")
@guild_only()
async def channelinfo_cmd(interaction: discord.Interaction):
    ch = interaction.channel
    e = discord.Embed(title=f"#{ch.name}", color=0x007AFF)
    e.add_field(name="ID", value=str(ch.id))
    e.add_field(name="Type", value=str(ch.type))
    e.add_field(name="Category", value=ch.category.name if ch.category else "—")
    if isinstance(ch, discord.TextChannel):
        e.add_field(name="NSFW", value=str(ch.is_nsfw()))
        e.add_field(name="Slowmode", value=f"{ch.slowmode_delay}s")
        e.add_field(name="Topic", value=ch.topic or "—", inline=False)
    e.add_field(name="Created", value=ch.created_at.strftime("%Y-%m-%d"))
    await _reply(interaction, "", embed=e, ephemeral=False)


@tree.command(name="banlist", description="Show up to 20 recent bans.")
@guild_only()
@needs_auth()
async def banlist_cmd(interaction: discord.Interaction):
    bans = []
    async for b in interaction.guild.bans(limit=20):
        bans.append(f"• `{b.user.id}` — {b.user} ({b.reason or 'no reason'})")
    text = "\n".join(bans) or "(no bans)"
    await _reply(interaction, text)


@tree.command(name="invites", description="Show active guild invites.")
@guild_only()
@needs_auth()
async def invites_cmd(interaction: discord.Interaction):
    try:
        invs = await interaction.guild.invites()
    except discord.Forbidden:
        await _reply(interaction, _err("Missing Manage Server permission."))
        return
    lines = [f"• `{i.code}` — uses: {i.uses}, by {i.inviter}" for i in invs[:20]]
    await _reply(interaction, "\n".join(lines) or "(no invites)")


# ============= UTILITY =============
# say command is defined with the new commands below


@tree.command(name="embed", description="Post an embed in this channel.")
@guild_only()
@needs_auth()
async def embed_cmd(interaction: discord.Interaction, title: str, description: str,
                    color: Optional[str] = "#007AFF"):
    try:
        c = discord.Colour(int((color or "#007AFF").lstrip("#"), 16))
    except Exception:
        c = discord.Colour(0x007AFF)
    e = discord.Embed(title=title, description=description, color=c)
    await interaction.channel.send(embed=e)
    await _reply(interaction, _ok("Embed sent."))


_ADVERTISEMENT_DESCRIPTION = (
    "> `⚡` **Fast & Reliable**\n"
    "> `💸` **Free & Premium Plans**\n"
    "> `➕` **100+ Commands**\n"
    "> `🕑` **24/7 Support**\n"
    "> `🦾` **High-Quality Features**\n"
    "> `🎮` **Fun & Interactive Commands**\n"
    "\n"
    "**Use [Daddy Raid Bot](https://discord.gg/nsRn7eFKBH) Today!**"
)


def _advertisement_embed() -> discord.Embed:
    return discord.Embed(
        title="👑 Daddy Raid Bot",
        description=_ADVERTISEMENT_DESCRIPTION,
        color=0x007AFF,
    )


class AdvertisementView(discord.ui.View):
    def __init__(self, owner_id: int):
        super().__init__(timeout=120)
        self.owner_id = owner_id
        self.used = False
        self.message = None

    async def on_timeout(self) -> None:
        if self.used or self.message is None:
            return
        self.used = True
        for child in self.children:
            child.disabled = True
        try:
            await self.message.edit(view=self)
        except Exception:
            pass

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("This isn't yours.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Send", style=discord.ButtonStyle.success)
    async def send(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.used:
            await interaction.response.send_message("Already used.", ephemeral=True)
            return
        self.used = True
        self.stop()
        await interaction.response.defer()
        try:
            await interaction.followup.send(embed=_advertisement_embed(), ephemeral=False)
        except Exception as exc:
            _log(f"[advertisement] post failed: {type(exc).__name__}")
            try:
                await interaction.edit_original_response(content="Could not post.", embed=None, view=None)
            except Exception as edit_exc:
                _log(f"[advertisement] preview edit failed: {type(edit_exc).__name__}")
            return
        try:
            await interaction.edit_original_response(content="Sent ✅", embed=None, view=None)
        except Exception as exc:
            _log(f"[advertisement] preview edit failed: {type(exc).__name__}")

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.used:
            await interaction.response.send_message("Already used.", ephemeral=True)
            return
        self.used = True
        self.stop()
        await interaction.response.edit_message(content="Cancelled", embed=None, view=None)


@tree.command(name="advertisement", description="Preview the promo embed, then post it once.")
async def advertisement_cmd(interaction: discord.Interaction):
    view = AdvertisementView(interaction.user.id)
    await interaction.response.send_message(embed=_advertisement_embed(), view=view, ephemeral=True)
    try:
        view.message = await interaction.original_response()
    except Exception:
        pass


@tree.command(name="poll", description="Post a yes or no poll. It does not say who made it.")
@app_commands.describe(question="The question.")
async def poll_cmd(interaction: discord.Interaction, question: str):
    question = question.strip()
    if not question:
        await interaction.response.send_message("Type a question.", ephemeral=True)
        return
    text = f"**Poll**\n{question[:500]}"
    channel = interaction.channel if interaction.guild is not None else None
    if channel is not None:
        try:
            msg = await channel.send(text)
            await msg.add_reaction("✅")
            await msg.add_reaction("❌")
            await interaction.response.send_message("Poll posted. Only you can see this.", ephemeral=True)
            return
        except Exception as exc:
            _log(f"[poll] {exc}")
    await _preview(interaction, text + "\n\nYes or no.")


@tree.command(name="remind", description="DM you a reminder after a duration (e.g. 10m).")
async def remind_cmd(interaction: discord.Interaction, duration: str, message: str):
    d = _parse_duration(duration)
    if not d:
        await _reply(interaction, _err("Invalid duration."))
        return
    await _reply(interaction, _ok(f"I'll remind you in {_human_delta(d)}."))
    async def _later():
        await asyncio.sleep(d.total_seconds())
        try:
            await interaction.user.send(f"⏰ Reminder: {message}")
        except Exception:
            pass
    asyncio.create_task(_later())


# ============= CONFIG (per-guild) =============
@tree.command(name="setmodlog", description="Set the moderation log channel for this server.")
@guild_only()
@needs_auth()
async def setmodlog_cmd(interaction: discord.Interaction, channel: discord.TextChannel):
    await db.guild_config.update_one(
        {"guild_id": str(interaction.guild.id)},
        {"$set": {"modlog_channel_id": str(channel.id), "guild_id": str(interaction.guild.id)}},
        upsert=True,
    )
    await _reply(interaction, _ok(f"Mod log channel set to {channel.mention}"))


@tree.command(name="modlog", description="Show the current mod log channel.")
@guild_only()
async def modlog_cmd(interaction: discord.Interaction):
    ch = await _get_modlog_channel(interaction.guild)
    await _reply(interaction, f"Mod log channel: {ch.mention if ch else '_not set_'}")


@tree.command(name="autorole", description="Set a role automatically added to new members.")
@guild_only()
@needs_auth()
async def autorole_cmd(interaction: discord.Interaction, role: Optional[discord.Role] = None):
    if role is None:
        await db.guild_config.update_one(
            {"guild_id": str(interaction.guild.id)},
            {"$set": {"autorole_id": None}}, upsert=True,
        )
        await _reply(interaction, _ok("Autorole cleared."))
        return
    await db.guild_config.update_one(
        {"guild_id": str(interaction.guild.id)},
        {"$set": {"autorole_id": str(role.id), "guild_id": str(interaction.guild.id)}},
        upsert=True,
    )
    await _reply(interaction, _ok(f"Autorole set to {role.mention}"))


@tree.command(name="welcome", description="Set welcome channel (posts a message on join).")
@guild_only()
@needs_auth()
async def welcome_cmd(interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None):
    if channel is None:
        await db.guild_config.update_one(
            {"guild_id": str(interaction.guild.id)},
            {"$set": {"welcome_channel_id": None}}, upsert=True,
        )
        await _reply(interaction, _ok("Welcome channel cleared."))
        return
    await db.guild_config.update_one(
        {"guild_id": str(interaction.guild.id)},
        {"$set": {"welcome_channel_id": str(channel.id), "guild_id": str(interaction.guild.id)}},
        upsert=True,
    )
    await _reply(interaction, _ok(f"Welcome channel set to {channel.mention}"))


@client.event
async def on_member_join(member: discord.Member):
    doc = await db.guild_config.find_one({"guild_id": str(member.guild.id)}, {"_id": 0})
    if not doc:
        return
    if doc.get("autorole_id"):
        try:
            r = member.guild.get_role(int(doc["autorole_id"]))
            if r: await member.add_roles(r, reason="Autorole")
        except Exception as e:
            _log(f"[autorole] failed: {e}")
    if doc.get("welcome_channel_id"):
        try:
            ch = member.guild.get_channel(int(doc["welcome_channel_id"]))
            if ch:
                await ch.send(f"👋 Welcome {member.mention} to **{member.guild.name}**!")
        except Exception as e:
            _log(f"[welcome] failed: {e}")


# ============= EMOJI =============
@tree.command(name="addemoji", description="Add a new emoji from a URL.")
@guild_only()
@needs_auth()
async def addemoji_cmd(interaction: discord.Interaction, name: str, url: str):
    try:
        async with httpx.AsyncClient(timeout=10) as http:
            r = await http.get(url)
            r.raise_for_status()
            emoji = await interaction.guild.create_custom_emoji(name=name, image=r.content)
            await _reply(interaction, _ok(f"Added emoji {emoji}"))
    except Exception as e:
        await _reply(interaction, _err(f"Failed: {e}"))


@tree.command(name="deleteemoji", description="Delete a custom emoji by name.")
@guild_only()
@needs_auth()
async def deleteemoji_cmd(interaction: discord.Interaction, name: str):
    emoji = discord.utils.get(interaction.guild.emojis, name=name)
    if not emoji:
        await _reply(interaction, _err("Emoji not found."))
        return
    await emoji.delete(reason=f"By {interaction.user}")
    await _reply(interaction, _ok(f"Deleted `:{name}:`"))


# ============= AUTOCOMPLETE HELPERS =============
async def target_autocomplete(interaction: discord.Interaction, current: str):
    """Autocomplete for target_id: shows loaders + standalone scripts.
    Discord slash-command dropdown, max 25 items."""
    cur = (current or "").lower()
    choices = []
    try:
        async for l in db.loaders.find({}, {"_id": 0, "id": 1, "name": 1}).sort("created_at", -1).limit(25):
            name = (l.get("name") or "?")
            if not cur or cur in name.lower() or cur in (l.get("id") or ""):
                label = f"📦 {name} — loader"[:100]
                choices.append(app_commands.Choice(name=label, value=l["id"]))
        # Standalone scripts (no loader attached)
        async for s in db.scripts.find(
            {"$or": [{"loader_id": None}, {"loader_id": {"$exists": False}}]},
            {"_id": 0, "id": 1, "name": 1, "level": 1},
        ).sort("created_at", -1).limit(25):
            name = s.get("name") or "?"
            if not cur or cur in name.lower() or cur in (s.get("id") or ""):
                label = f"📄 {name} — script ({s.get('level','?')})"[:100]
                choices.append(app_commands.Choice(name=label, value=s["id"]))
    except Exception as e:
        _log(f"[autocomplete target] {e}")
    return choices[:25]


async def key_autocomplete(interaction: discord.Interaction, current: str):
    """Autocomplete for a whitelist-key string. Shows keys matching input (last-8, discord id, or note)."""
    cur = (current or "").strip().lower()
    choices = []
    try:
        q = {}
        if cur:
            q = {"$or": [
                {"key": {"$regex": cur, "$options": "i"}},
                {"discord_id": cur},
                {"note": {"$regex": cur, "$options": "i"}},
                {"script_name": {"$regex": cur, "$options": "i"}},
                {"loader_name": {"$regex": cur, "$options": "i"}},
            ]}
        async for k in db.wl_keys.find(q, {"_id": 0}).sort("created_at", -1).limit(25):
            scope = k.get("loader_name") or k.get("script_name") or "?"
            key = k.get("key") or ""
            preview = f"{key[:6]}…{key[-4:]}" if len(key) > 12 else key
            note = (k.get("note") or "")[:20]
            label = f"{preview} — {scope}"
            if note: label += f" · {note}"
            if k.get("status") == "locked": label = f"🔒 {label}"
            label = label[:100]
            choices.append(app_commands.Choice(name=label, value=key))
    except Exception as e:
        _log(f"[autocomplete key] {e}")
    return choices[:25]


# ============= SCRIPT PROTECTION (MOD_CTRL native) =============
# These commands use YOUR local database (wl_keys / scripts / mc_panels collections).
# No external service, no affiliation with anyone.
import secrets as _secrets_lib

PUBLIC_API_URL = os.environ.get("PUBLIC_API_URL", "").strip() or BOT_API_URL


async def _find_key(user_key: str) -> Optional[dict]:
    return await db.wl_keys.find_one({"key": user_key}, {"_id": 0})


async def _find_key_by_discord(discord_id: str, script_id: Optional[str] = None,
                               loader_id: Optional[str] = None) -> Optional[dict]:
    """Look up any key linked to a Discord user, optionally scoped to a script OR a loader."""
    q: dict = {"discord_id": discord_id}
    if loader_id:
        q["loader_id"] = loader_id
    elif script_id:
        q["script_id"] = script_id
    return await db.wl_keys.find_one(q, {"_id": 0})


async def _resolve_target(target_id: str) -> tuple[Optional[dict], str]:
    """Given an id, return (doc, kind) where kind is 'script', 'loader', or 'none'."""
    doc = await db.scripts.find_one({"id": target_id}, {"_id": 0, "obfuscated": 0, "source": 0})
    if doc:
        return doc, "script"
    doc = await db.loaders.find_one({"id": target_id}, {"_id": 0})
    if doc:
        return doc, "loader"
    return None, "none"


class RedeemModal(discord.ui.Modal, title="Redeem Your Key"):
    key_input = discord.ui.TextInput(label="Enter your key", min_length=8, max_length=64,
                                     placeholder="paste the key you were given")

    def __init__(self, panel_cfg: dict):
        super().__init__()
        self.panel_cfg = panel_cfg

    async def on_submit(self, interaction: discord.Interaction):
        key_str = str(self.key_input.value).strip()
        if await _blocked_response(interaction, [key_str], "redeem"):
            return
        row = await _find_key(key_str)
        if not row:
            await interaction.response.send_message(_err("Invalid key."), ephemeral=True)
            return
        # A key must be for either this panel's script or this panel's loader
        panel_script = self.panel_cfg.get("script_id")
        panel_loader = self.panel_cfg.get("loader_id")
        matches = False
        if panel_loader and row.get("loader_id") == panel_loader:
            matches = True
        if panel_script and row.get("script_id") == panel_script:
            matches = True
        if not matches:
            await interaction.response.send_message(
                _err("This key is not for this script/loader."), ephemeral=True)
            return
        # Link discord id
        await db.wl_keys.update_one(
            {"key": key_str},
            {"$set": {"discord_id": str(interaction.user.id)}},
        )
        # Grant role
        role_id = self.panel_cfg.get("customer_role_id")
        if role_id and interaction.guild:
            role = interaction.guild.get_role(int(role_id))
            if role and isinstance(interaction.user, discord.Member):
                try:
                    await interaction.user.add_roles(role, reason="MOD_CTRL: key redeemed")
                except Exception:
                    pass
        await interaction.response.send_message(
            _ok("Key linked to your Discord account. You can now click **Get Script**."),
            ephemeral=True,
        )


class ResetHwidModal(discord.ui.Modal, title="Reset HWID"):
    key_input = discord.ui.TextInput(label="Your key", min_length=8, max_length=64)

    async def on_submit(self, interaction: discord.Interaction):
        key_str = str(self.key_input.value).strip()
        if await _blocked_response(interaction, [key_str], "resethwid"):
            return
        # Hit the backend which enforces the configured cooldown + logs the event
        try:
            async with httpx.AsyncClient(timeout=6) as http:
                r = await http.post(f"{BOT_API_URL}/api/keys/user/resethwid",
                                    json={"key": key_str})
        except Exception as e:
            # Backend unreachable → fall back to direct Mongo write WITH cooldown check
            row = await _find_key(key_str)
            if not row:
                await interaction.response.send_message(_err("Invalid key."), ephemeral=True); return
            if row.get("status") == "locked":
                await interaction.response.send_message(
                    _err("Key is locked. Ask an admin to reset it."), ephemeral=True); return
            cfg = await db.bot_config.find_one({}, {"_id": 0}) or {}
            cooldown_h = int(cfg.get("hwid_reset_cooldown_hours") or 24)
            last_reset = row.get("hwid_reset_at")
            if last_reset and cooldown_h > 0:
                try:
                    elapsed = datetime.now(timezone.utc) - datetime.fromisoformat(last_reset)
                    remaining = timedelta(hours=cooldown_h) - elapsed
                    if remaining.total_seconds() > 0:
                        total = int(remaining.total_seconds())
                        h, rem = divmod(total, 3600); m, _ = divmod(rem, 60)
                        await interaction.response.send_message(
                            _err(f"Cooldown active. Try again in {h}h {m}m."), ephemeral=True); return
                except Exception:
                    pass
            now = datetime.now(timezone.utc).isoformat()
            await db.wl_keys.update_one(
                {"key": key_str},
                {"$set": {"hwid": None, "hwid_reset_at": now, "hwid_mismatch_count": 0}},
            )
            await interaction.response.send_message(
                _ok("HWID reset. Re-run the script to bind fresh."), ephemeral=True)
            return
        # Success/failure path when backend was reached
        if r.status_code == 200:
            await interaction.response.send_message(
                _ok("HWID reset. Re-run the script to bind fresh."), ephemeral=True)
        elif r.status_code == 404:
            await interaction.response.send_message(_err("Invalid key."), ephemeral=True)
        elif r.status_code == 429:
            try:
                detail = r.json().get("detail", "Cooldown active. Try again later.")
            except Exception:
                detail = "Cooldown active. Try again later."
            await interaction.response.send_message(_err(detail), ephemeral=True)
        elif r.status_code == 403:
            try:
                detail = r.json().get("detail", "Key is locked.")
            except Exception:
                detail = "Key is locked."
            await interaction.response.send_message(_err(detail), ephemeral=True)
        else:
            await interaction.response.send_message(
                _err(f"Reset failed ({r.status_code})."), ephemeral=True)


class ScriptPanel(discord.ui.View):
    """Persistent panel view. Config lookup by message_id from mc_panels collection."""
    def __init__(self):
        super().__init__(timeout=None)

    async def _cfg(self, interaction: discord.Interaction) -> Optional[dict]:
        msg = interaction.message
        if not msg:
            return None
        cfg = await db.mc_panels.find_one({"message_id": str(msg.id)}, {"_id": 0})
        if not cfg:
            await interaction.response.send_message(
                _err("Panel config missing. Ask an admin to re-run /panel."),
                ephemeral=True)
        return cfg

    @discord.ui.button(label="Redeem Key", style=discord.ButtonStyle.primary,
                       emoji="🔑", custom_id="mc_redeem")
    async def redeem(self, interaction: discord.Interaction, button: discord.ui.Button):
        cfg = await self._cfg(interaction)
        if not cfg: return
        await interaction.response.send_modal(RedeemModal(cfg))

    @discord.ui.button(label="Get Script", style=discord.ButtonStyle.primary,
                       emoji="📥", custom_id="mc_getscript")
    async def getscript(self, interaction: discord.Interaction, button: discord.ui.Button):
        cfg = await self._cfg(interaction)
        if not cfg: return
        row = await _find_key_by_discord(
            str(interaction.user.id),
            script_id=cfg.get("script_id"),
            loader_id=cfg.get("loader_id"),
        )
        if not row:
            await interaction.response.send_message(
                _err("No key linked to your Discord. Click **Redeem Key** first."),
                ephemeral=True)
            return
        if cfg.get("loader_id"):
            # Loader panel → give the all-in-one bundle URL (runs every script in the loader)
            loader_url = f"{PUBLIC_API_URL}/api/loader/{cfg['loader_id']}/bundle.lua"
            footer = "Bundle loader — runs every script in this loader. Key is bound to your account & HWID."
        else:
            loader_url = f"{PUBLIC_API_URL}/api/loader/{cfg['script_id']}.lua"
            footer = "Paste into your executor. Key is bound to your account & HWID."
        snippet = f'script_key = "{row["key"]}"\nloadstring(game:HttpGet("{loader_url}"))()'
        e = discord.Embed(
            title="📥 Your Script",
            description=f"```lua\n{snippet}\n```",
            color=0x007AFF,
        )
        e.set_footer(text=footer)
        await interaction.response.send_message(embed=e, ephemeral=True)

    @discord.ui.button(label="Get Role", style=discord.ButtonStyle.success,
                       emoji="👤", custom_id="mc_getrole")
    async def getrole(self, interaction: discord.Interaction, button: discord.ui.Button):
        cfg = await self._cfg(interaction)
        if not cfg: return
        row = await _find_key_by_discord(
            str(interaction.user.id),
            script_id=cfg.get("script_id"),
            loader_id=cfg.get("loader_id"),
        )
        if not row:
            await interaction.response.send_message(
                _err("No key linked. Redeem a key first."), ephemeral=True)
            return
        role_id = cfg.get("customer_role_id")
        if not role_id or not interaction.guild:
            await interaction.response.send_message(_err("Customer role not configured."),
                                                    ephemeral=True)
            return
        role = interaction.guild.get_role(int(role_id))
        if not role:
            await interaction.response.send_message(_err("Customer role missing."),
                                                    ephemeral=True)
            return
        try:
            await interaction.user.add_roles(role, reason="MOD_CTRL: role claim")
            await interaction.response.send_message(_ok(f"Granted {role.mention}"),
                                                    ephemeral=True)
        except Exception as e:
            await interaction.response.send_message(_err(f"Failed: {e}"), ephemeral=True)

    @discord.ui.button(label="Reset HWID", style=discord.ButtonStyle.danger,
                       emoji="🔄", custom_id="mc_resethwid")
    async def resethwid(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(ResetHwidModal())

    @discord.ui.button(label="Get Stats", style=discord.ButtonStyle.secondary,
                       emoji="📊", custom_id="mc_getstats")
    async def getstats(self, interaction: discord.Interaction, button: discord.ui.Button):
        cfg = await self._cfg(interaction)
        if not cfg: return
        row = await _find_key_by_discord(
            str(interaction.user.id),
            script_id=cfg.get("script_id"),
            loader_id=cfg.get("loader_id"),
        )
        if not row:
            await interaction.response.send_message(
                _err("No key linked to your Discord."), ephemeral=True)
            return
        # Cooldown calc
        bot_cfg = await db.bot_config.find_one({}, {"_id": 0}) or {}
        cooldown_h = int(bot_cfg.get("hwid_reset_cooldown_hours") or 24)
        cd_line = "ready"
        last_reset = row.get("hwid_reset_at")
        if last_reset and cooldown_h > 0:
            try:
                elapsed = datetime.now(timezone.utc) - datetime.fromisoformat(last_reset)
                remaining = timedelta(hours=cooldown_h) - elapsed
                if remaining.total_seconds() > 0:
                    total = int(remaining.total_seconds())
                    h, rem = divmod(total, 3600); m, _ = divmod(rem, 60)
                    cd_line = f"{h}h {m}m left"
            except Exception:
                pass
        e = discord.Embed(title="📊 Your Stats", color=0x007AFF)
        e.add_field(name="Key", value=f"||`{row.get('key', '?')}`||", inline=False)
        e.add_field(name="Status", value=str(row.get("status", "active")))
        e.add_field(name="Executions", value=str(row.get("executions", 0)))
        e.add_field(name="HWID", value="🔒 locked" if row.get("hwid") else "🔓 unbound")
        e.add_field(name="Reset cooldown", value=cd_line)
        e.add_field(name="Mismatches", value=str(row.get("hwid_mismatch_count", 0)))
        e.add_field(name="Expires", value=str(row.get("expires_at") or "never"))
        e.add_field(name="Last used", value=str(row.get("last_used") or "never"))
        e.add_field(name="Note", value=str(row.get("note") or "—"), inline=False)
        await interaction.response.send_message(embed=e, ephemeral=True)


@tree.command(name="panel", description="Create your MOD_CTRL script panel with 5 buttons.")
@app_commands.describe(
    display_name="Display name shown on the panel (e.g. 'Yuna - Custom Loader')",
    target_id="Your MOD_CTRL script ID OR loader ID (from the dashboard)",
    customer_role="Role granted to users after redeeming a key",
)
@guild_only()
@needs_auth()
async def panel_cmd(interaction: discord.Interaction, display_name: str,
                    target_id: str, customer_role: discord.Role):
    target_id = target_id.strip()
    target, kind = await _resolve_target(target_id)
    if not target:
        await _reply(interaction, _err(
            "ID not found. Paste a Script ID from the Scripts page OR a Loader ID from the Loaders page."))
        return

    if kind == "loader":
        scripts_in_loader = await db.scripts.count_documents({"loader_id": target_id})
        subtitle = f"Loader • {scripts_in_loader} script(s) bundled"
    else:
        subtitle = f"Script • {target.get('level', '?').upper()}"

    description = (
        f"**{display_name}**\n_{subtitle}_\n\n"
        "Use the buttons below to manage your account:\n"
        "• **Redeem Key** — link your key to your Discord\n"
        "• **Get Script** — copy the loader snippet for your executor\n"
        "• **Get Role** — receive your customer role\n"
        "• **Reset HWID** — bind a new device (cooldown enforced)\n"
        "• **Get Stats** — view your account info"
    )
    embed = discord.Embed(
        title=f"{display_name} — Panel",
        description=description,
        color=0x007AFF,
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_footer(text=f"MOD_CTRL • {kind}")

    await interaction.response.send_message(embed=embed, view=ScriptPanel())
    msg = await interaction.original_response()

    panel_doc = {
        "message_id": str(msg.id),
        "channel_id": str(interaction.channel.id),
        "guild_id": str(interaction.guild.id),
        "script_name": display_name,
        "customer_role_id": str(customer_role.id),
        "kind": kind,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    if kind == "loader":
        panel_doc["loader_id"] = target_id
        panel_doc["script_id"] = None
    else:
        panel_doc["script_id"] = target_id
        panel_doc["loader_id"] = None
    await db.mc_panels.update_one(
        {"message_id": str(msg.id)},
        {"$set": panel_doc},
        upsert=True,
    )
    _log(f"[panel] created: guild={interaction.guild.id} kind={kind} target={target_id}")


@panel_cmd.autocomplete("target_id")
async def _ac_panel_target(interaction, current):
    return await target_autocomplete(interaction, current)


@tree.command(name="whitelist", description="Whitelist a user for a script/loader and grant them a role. No key is DM'd.")
@app_commands.describe(
    user="Discord user to whitelist",
    target_id="Script ID OR Loader ID (from the dashboard)",
    role="Role to grant the user (this is the role that unlocks the panel for them)",
    days="Days until access expires (0 = never)",
    note="Optional note",
)
@guild_only()
@needs_auth()
async def whitelist_cmd(interaction: discord.Interaction, user: discord.Member,
                        target_id: str, role: discord.Role,
                        days: Optional[int] = 0, note: Optional[str] = None):
    target_id = target_id.strip()
    target, kind = await _resolve_target(target_id)
    if not target:
        await _reply(interaction, _err(
            "ID not found. Paste a Script ID or a Loader ID from the dashboard."))
        return

    now = datetime.now(timezone.utc)
    expires_at = None
    if days and days > 0:
        expires_at = (now + timedelta(days=int(days))).isoformat()

    # Grant the role first
    role_ok = True
    role_err = ""
    try:
        await user.add_roles(role, reason=f"MOD_CTRL: whitelisted by {interaction.user}")
    except discord.Forbidden:
        role_ok = False
        role_err = "role hierarchy — the bot's top role must be above the target role"
    except Exception as e:
        role_ok = False
        role_err = str(e)

    # Check for existing whitelist to prevent duplicates
    scope_filter = ({"loader_id": target_id} if kind == "loader"
                    else {"script_id": target_id})
    existing = await db.wl_keys.find_one(
        {"discord_id": str(user.id), **scope_filter, "status": "active"},
        {"_id": 0},
    )
    if existing:
        # Refresh expiry and note, but keep the same silent key
        upd = {"note": note, "granted_role_id": str(role.id)}
        if expires_at:
            upd["expires_at"] = expires_at
        await db.wl_keys.update_one({"id": existing["id"]}, {"$set": upd})
        msg = f"Already whitelisted for **{target.get('name') or target_id}** ({kind}); refreshed expiry."
    else:
        key_str = _secrets_lib.token_urlsafe(24)
        doc = {
            "id": str(_secrets_lib.token_hex(16)),
            "key": key_str,
            "script_id": target_id if kind == "script" else None,
            "script_name": target.get("name") if kind == "script" else None,
            "loader_id": target_id if kind == "loader" else None,
            "loader_name": target.get("name") if kind == "loader" else None,
            "discord_id": str(user.id),
            "granted_role_id": str(role.id),
            "note": note,
            "hwid": None,
            "status": "active",
            "executions": 0,
            "created_at": now.isoformat(),
            "expires_at": expires_at,
            "last_used": None,
            "silent": True,  # Marker: key was never shown to the user
        }
        await db.wl_keys.insert_one(doc)
        msg = f"Whitelisted for **{target.get('name') or target_id}** ({kind})."

    if role_ok:
        role_line = f"Role granted: {role.mention}"
    else:
        role_line = f"⚠️  Could not grant {role.mention}: {role_err}"

    await _reply(
        interaction,
        _ok(f"{user.mention}: {msg}\n{role_line}\n"
            f"They can now click **Get Script** on the panel to receive their loader."),
        ephemeral=False,
    )
    await _post_audit({
        "guild_id": str(interaction.guild.id), "guild_name": interaction.guild.name,
        "actor_id": str(interaction.user.id), "actor_name": str(interaction.user),
        "action": "whitelist",
        "details": {"target_id": target_id, "kind": kind, "user": str(user),
                    "role": str(role), "expires_at": expires_at},
    })


@whitelist_cmd.autocomplete("target_id")
async def _ac_whitelist_target(interaction, current):
    return await target_autocomplete(interaction, current)


@tree.command(name="revoke", description="Revoke a key (immediate).")
@app_commands.describe(user_key="The whitelist key to revoke")
@guild_only()
@needs_auth()
async def revoke_cmd(interaction: discord.Interaction, user_key: str):
    r = await db.wl_keys.delete_one({"key": user_key})
    if r.deleted_count:
        await _reply(interaction, _ok("Key revoked."))
    else:
        await _reply(interaction, _err("Key not found."))


@revoke_cmd.autocomplete("user_key")
async def _ac_revoke_key(interaction, current):
    return await key_autocomplete(interaction, current)


@tree.command(name="resethwid", description="Force-reset HWID for a key (admin — bypasses cooldown & unlocks).")
@app_commands.describe(user_key="The whitelist key to reset")
@guild_only()
@needs_auth()
async def resethwid_cmd(interaction: discord.Interaction, user_key: str):
    row = await db.wl_keys.find_one({"key": user_key}, {"_id": 0})
    if not row:
        await _reply(interaction, _err("Key not found."))
        return
    now = datetime.now(timezone.utc).isoformat()
    await db.wl_keys.update_one(
        {"key": user_key},
        {"$set": {"hwid": None, "hwid_reset_at": now,
                  "hwid_mismatch_count": 0, "status": "active"}},
    )
    try:
        await db.hwid_events.insert_one({
            "id": _secrets_lib.token_hex(16),
            "key_id": row.get("id"), "key": user_key,
            "event": "admin_force_reset",
            "actor": str(interaction.user.id),
            "actor_name": str(interaction.user),
            "ts": now,
        })
    except Exception:
        pass
    await _reply(interaction, _ok(f"Force-reset HWID for key. Cooldown cleared, mismatch counter zeroed, key unlocked."))


@resethwid_cmd.autocomplete("user_key")
async def _ac_reset_key(interaction, current):
    return await key_autocomplete(interaction, current)


@tree.command(name="forceresethwid", description="Alias of /resethwid — force-reset a user's HWID and unlock.")
@app_commands.describe(user_key="The whitelist key to reset")
@guild_only()
@needs_auth()
async def forceresethwid_cmd(interaction: discord.Interaction, user_key: str):
    await resethwid_cmd.callback(interaction, user_key)


@forceresethwid_cmd.autocomplete("user_key")
async def _ac_force_reset_key(interaction, current):
    return await key_autocomplete(interaction, current)


@tree.command(name="unlockkey", description="Unlock a key that got auto-locked from HWID mismatches.")
@app_commands.describe(user_key="The whitelist key to unlock")
@guild_only()
@needs_auth()
async def unlockkey_cmd(interaction: discord.Interaction, user_key: str):
    r = await db.wl_keys.update_one(
        {"key": user_key},
        {"$set": {"status": "active", "hwid_mismatch_count": 0}},
    )
    if r.matched_count:
        try:
            await db.hwid_events.insert_one({
                "id": _secrets_lib.token_hex(16),
                "key": user_key, "event": "admin_unlock",
                "actor": str(interaction.user.id),
                "actor_name": str(interaction.user),
                "ts": datetime.now(timezone.utc).isoformat(),
            })
        except Exception:
            pass
        await _reply(interaction, _ok("Key unlocked."))
    else:
        await _reply(interaction, _err("Key not found."))


@unlockkey_cmd.autocomplete("user_key")
async def _ac_unlock_key(interaction, current):
    return await key_autocomplete(interaction, current)


@tree.command(name="perms", description="View or set per-category role permissions for this bot.")
@app_commands.describe(category="e.g. moderation, protection, channel, role, voice, config",
                       role="Role required to use commands in this category (omit to clear)")
@guild_only()
@needs_auth()
async def perms_cmd(interaction: discord.Interaction, category: Optional[str] = None,
                    role: Optional[discord.Role] = None):
    doc = await db.bot_config.find_one({}, {"_id": 0}) or {}
    perms = doc.get("command_role_perms") or {}
    if not category:
        if not perms:
            await _reply(interaction, "_No per-category role gate configured (using global allow-list only)._")
            return
        lines = ["**Per-category role gate:**"]
        for cat, ids in perms.items():
            mentions = ", ".join(f"<@&{rid}>" for rid in ids) or "_none_"
            lines.append(f"• `{cat}` → {mentions}")
        await _reply(interaction, "\n".join(lines))
        return
    category = category.strip().lower()
    cur = list(perms.get(category, []))
    if role is None:
        # Clear the category
        perms.pop(category, None)
        await db.bot_config.update_one({}, {"$set": {"command_role_perms": perms}})
        await _refresh_perms_from_backend()
        await _reply(interaction, _ok(f"Cleared role gate for `{category}` (falls back to global)."))
        return
    rid = str(role.id)
    if rid in cur:
        cur.remove(rid)
        msg = f"Removed {role.mention} from `{category}` gate."
    else:
        cur.append(rid)
        msg = f"Added {role.mention} to `{category}` gate."
    perms[category] = cur
    await db.bot_config.update_one({}, {"$set": {"command_role_perms": perms}})
    await _refresh_perms_from_backend()
    await _reply(interaction, _ok(msg))


@tree.command(name="keyinfo", description="Look up details of a key.")
@guild_only()
@needs_auth()
async def keyinfo_cmd(interaction: discord.Interaction, user_key: str):
    row = await _find_key(user_key)
    if not row:
        await _reply(interaction, _err("Key not found."))
        return
    scope = (
        f"Loader: {row.get('loader_name') or row.get('loader_id')}"
        if row.get("loader_id")
        else f"Script: {row.get('script_name') or row.get('script_id')}"
    )
    e = discord.Embed(title="🔑 Key Details", color=0x007AFF)
    e.add_field(name="Scope", value=scope, inline=False)
    e.add_field(name="Discord", value=str(row.get("discord_id") or "—"))
    e.add_field(name="Status", value=str(row.get("status", "active")))
    e.add_field(name="Executions", value=str(row.get("executions", 0)))
    e.add_field(name="HWID", value="🔒 locked" if row.get("hwid") else "🔓 unbound")
    e.add_field(name="Mismatches", value=str(row.get("hwid_mismatch_count", 0)))
    e.add_field(name="Expires", value=str(row.get("expires_at") or "never"))
    e.add_field(name="Last used", value=str(row.get("last_used") or "never"))
    await _reply(interaction, "", embed=e, ephemeral=False)


@keyinfo_cmd.autocomplete("user_key")
async def _ac_keyinfo_key(interaction, current):
    return await key_autocomplete(interaction, current)


@tree.command(name="obfuscate", description="Obfuscate an attached .lua file.")
@app_commands.describe(file="Your .lua file (max 500 KB)", level="Protection intensity")
@app_commands.choices(level=[
    app_commands.Choice(name="Light — strings only", value="light"),
    app_commands.Choice(name="Medium — strings + numbers", value="medium"),
    app_commands.Choice(name="Heavy — 3 layers + anti-hook", value="heavy"),
])
@guild_only()
@needs_auth()
async def obfuscate_cmd(interaction: discord.Interaction, file: discord.Attachment,
                        level: Optional[app_commands.Choice[str]] = None):
    lvl = level.value if level else "medium"
    if file.size > 500_000:
        await _reply(interaction, _err("File too large (max 500 KB)."))
        return
    if not (file.filename.endswith(".lua") or file.filename.endswith(".txt")):
        await _reply(interaction, _err("Attach a `.lua` or `.txt` file."))
        return
    await interaction.response.defer(ephemeral=True)
    try:
        raw = await file.read()
        code = raw.decode("utf-8", errors="replace")
    except Exception as e:
        await interaction.followup.send(_err(f"Failed to read file: {e}"), ephemeral=True)
        return
    try:
        async with httpx.AsyncClient(timeout=45) as http:
            r = await http.post(f"{BOT_API_URL}/api/obfuscate",
                                json={"code": code, "level": lvl})
            if r.status_code >= 400:
                await interaction.followup.send(
                    _err(f"Obfuscator API returned {r.status_code}: {r.text[:300]}"),
                    ephemeral=True)
                return
            data = r.json()
            output = data.get("output", "")
            engine = data.get("engine", "?")
    except Exception as e:
        await interaction.followup.send(_err(f"Failed to reach obfuscator: {e}"), ephemeral=True)
        return

    import io as _io
    out_name = file.filename.rsplit(".", 1)[0] + f"_obf_{lvl}.lua"
    buf = _io.BytesIO(output.encode("utf-8"))
    discord_file = discord.File(buf, filename=out_name)
    embed = discord.Embed(title="✨ Obfuscation Complete", color=0x34C759)
    embed.add_field(name="Level", value=lvl.upper(), inline=True)
    embed.add_field(name="Engine", value=engine, inline=True)
    embed.add_field(name="Input", value=f"{len(code)} bytes", inline=True)
    embed.add_field(name="Output", value=f"{len(output)} bytes", inline=True)
    embed.add_field(name="Inflation", value=f"×{len(output)/max(1,len(code)):.1f}", inline=True)
    await interaction.followup.send(embed=embed, file=discord_file, ephemeral=True)


# ============= NEW COMMANDS =============
import io as _io
import json as _json
import random as _random
import re as _re
import time as _time

_STORE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hub_store.json")
_HUB = None


def _blank_store():
    return {"inbox": None, "convos": {}, "contacted": {}}


def _norm_ts(value):
    try:
        n = int(value)
    except Exception:
        return int(_time.time())
    if n > 10_000_000_000:
        n //= 1000
    return n


def _seed_store():
    log = [
        {"dir": "out", "text": "yo", "at": _norm_ts(1792379892482)},
        {"dir": "in", "text": "Yoo", "at": _norm_ts(1792379903767)},
        {"dir": "out", "text": "wsp", "at": _norm_ts(1792379910734)},
        {"dir": "in", "text": "Who the tf is this 🤣🤣🤣?", "at": _norm_ts(1792379928068)},
        {"dir": "out", "text": "lmao i’m just a bot made by nxtro", "at": _norm_ts(1792379944954)},
        {"dir": "in", "text": "Ohh bet", "at": _norm_ts(1792379962558)},
        {"dir": "out", "text": "i’m just gathering your information while he does stuff", "at": _norm_ts(1792379988585)},
        {"dir": "in", "text": "Wym", "at": _norm_ts(1792380158322)},
        {"dir": "out", "text": "hey", "at": _norm_ts(1792413443241)},
    ]
    uid = "1261164075979898970"
    outs = sum(1 for entry in log if entry["dir"] == "out")
    ins = sum(1 for entry in log if entry["dir"] == "in")
    store = _blank_store()
    store["inbox"] = "1387643893641777244"
    store["convos"][uid] = {"owner": "1387643893641777244", "log": log}
    store["contacted"][uid] = {
        "name": "thugginjeff",
        "username": ".d.b.j",
        "count": outs + ins,
        "out": outs,
        "in": ins,
        "last": log[-1]["at"],
    }
    return store


async def _hub():
    global _HUB
    if _HUB is not None:
        return _HUB
    try:
        doc = await db.dm_hub.find_one({"_id": "store"})
        data = (doc or {}).get("data")
        if isinstance(data, dict) and (data.get("contacted") or data.get("convos")):
            _HUB = data
            return _HUB
    except Exception as exc:
        _log(f"[store] load failed: {exc}")
    _HUB = _seed_store()
    await _save_store()
    return _HUB


async def _save_store():
    if _HUB is None:
        return
    try:
        await db.dm_hub.update_one({"_id": "store"}, {"$set": {"data": _HUB}}, upsert=True)
    except Exception as exc:
        _log(f"[store] mongo save failed: {exc}")
    try:
        with open(_STORE_PATH, "w", encoding="utf-8") as fh:
            _json.dump(_HUB, fh)
    except Exception as exc:
        _log(f"[store] file save failed: {exc}")


def _opt(interaction: discord.Interaction, name: str):
    for opt in (interaction.data or {}).get("options") or []:
        if opt.get("name") == name:
            return opt.get("value")
    return None


def _parse_ref(text: str, fallback_channel):
    match = _re.search(r"channels/\d+/(\d+)/(\d+)", text or "")
    if match:
        return int(match.group(1)), int(match.group(2))
    digits = _re.sub(r"\D", "", text or "")
    if digits and fallback_channel:
        return int(fallback_channel), int(digits)
    return None


async def _person(interaction: discord.Interaction, user: Optional[discord.User], raw_id: Optional[str]):
    if user is not None:
        return user
    digits = _re.sub(r"\D", "", raw_id or "")
    if not digits:
        return None
    try:
        return await interaction.client.fetch_user(int(digits))
    except Exception:
        return None


async def _file_from(attachment: Optional[discord.Attachment]):
    if attachment is None:
        return None
    raw = await attachment.read()
    return discord.File(_io.BytesIO(raw), filename=attachment.filename)


async def _post_quiet(interaction: discord.Interaction, content: Optional[str], channel_id, attachment=None, reference_id=None):
    channel_id = int(channel_id)
    kwargs = {"allowed_mentions": discord.AllowedMentions.none()}
    if content:
        kwargs["content"] = content[:2000]
    if reference_id:
        kwargs["reference"] = discord.MessageReference(
            message_id=int(reference_id), channel_id=channel_id, fail_if_not_exists=False
        )
    channel = interaction.client.get_channel(channel_id)
    if channel is not None:
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
        try:
            discord_file = await _file_from(attachment)
            if discord_file:
                await channel.send(file=discord_file, **kwargs)
            else:
                await channel.send(**kwargs)
            try:
                await interaction.delete_original_response()
            except Exception:
                pass
            return
        except Exception as exc:
            _log(f"[post] {exc}")
            await interaction.followup.send("Couldn't send that.", ephemeral=True)
            return
    discord_file = await _file_from(attachment)
    if interaction.response.is_done():
        return
    payload = {"allowed_mentions": discord.AllowedMentions.none()}
    if content:
        payload["content"] = content[:2000]
    if discord_file is not None and reference_id is None:
        payload["file"] = discord_file
        await interaction.response.send_message(**payload)
        return
    data = {"allowed_mentions": {"parse": [], "replied_user": bool(reference_id)}}
    if content:
        data["content"] = content[:2000]
    if reference_id:
        data["message_reference"] = {
            "message_id": str(reference_id),
            "channel_id": str(channel_id),
            "fail_if_not_exists": False,
        }
    route = discord.http.Route(
        "POST",
        "/interactions/{interaction_id}/{interaction_token}/callback",
        interaction_id=interaction.id,
        interaction_token=interaction.token,
    )
    await interaction.client.http.request(route, json={"type": 4, "data": data})


_BASES = [
    (1, 1, 13335, "Cloudflare", "Sydney", "New South Wales", "AU", "Australia/Sydney", -33.8688, 151.2093, "CDN"),
    (8, 8, 15169, "Google", "Mountain View", "California", "US", "America/Los_Angeles", 37.386, -122.0838, "Corporate"),
    (9, 9, 19281, "Quad9", "Berkeley", "California", "US", "America/Los_Angeles", 37.8715, -122.273, "Corporate"),
    (4, 2, 3356, "Level 3", "Broomfield", "Colorado", "US", "America/Denver", 39.9205, -105.0867, "Hosting"),
    (23, 21, 7922, "Comcast", "Philadelphia", "Pennsylvania", "US", "America/New_York", 39.9526, -75.1652, "Residential"),
    (24, 15, 7922, "Comcast", "Chicago", "Illinois", "US", "America/Chicago", 41.8781, -87.6298, "Residential"),
    (50, 16, 7922, "Comcast", "Houston", "Texas", "US", "America/Chicago", 29.7604, -95.3698, "Residential"),
    (68, 40, 7018, "AT&T", "Dallas", "Texas", "US", "America/Chicago", 32.7767, -96.797, "Residential"),
    (69, 15, 701, "Verizon", "Ashburn", "Virginia", "US", "America/New_York", 39.0438, -77.4874, "Residential"),
    (71, 16, 21928, "T-Mobile", "Bellevue", "Washington", "US", "America/Los_Angeles", 47.6101, -122.2015, "Mobile"),
    (72, 80, 6167, "Verizon", "New York", "New York", "US", "America/New_York", 40.7128, -74.006, "Residential"),
    (73, 50, 7922, "Comcast", "Denver", "Colorado", "US", "America/Denver", 39.7392, -104.9903, "Residential"),
    (74, 90, 20115, "Charter", "Stamford", "Connecticut", "US", "America/New_York", 41.0534, -73.5387, "Residential"),
    (75, 80, 22773, "Cox", "Atlanta", "Georgia", "US", "America/New_York", 33.749, -84.388, "Residential"),
    (76, 20, 20001, "Charter", "Los Angeles", "California", "US", "America/Los_Angeles", 34.0522, -118.2437, "Residential"),
    (96, 40, 6167, "Verizon", "Boston", "Massachusetts", "US", "America/New_York", 42.3601, -71.0589, "Residential"),
    (98, 20, 7018, "AT&T", "Miami", "Florida", "US", "America/New_York", 25.7617, -80.1918, "Residential"),
    (99, 10, 11427, "Charter", "Seattle", "Washington", "US", "America/Los_Angeles", 47.6062, -122.3321, "Residential"),
    (104, 16, 13335, "Cloudflare", "San Francisco", "California", "US", "America/Los_Angeles", 37.7749, -122.4194, "CDN"),
    (108, 20, 16509, "Amazon", "Ashburn", "Virginia", "US", "America/New_York", 39.0438, -77.4874, "Hosting"),
    (136, 20, 8075, "Microsoft", "Des Moines", "Iowa", "US", "America/Chicago", 41.5868, -93.625, "Hosting"),
    (142, 250, 209, "CenturyLink", "Monroe", "Louisiana", "US", "America/Chicago", 32.5093, -92.1193, "Residential"),
    (151, 101, 20940, "Akamai", "Cambridge", "Massachusetts", "US", "America/New_York", 42.3736, -71.1097, "CDN"),
    (157, 240, 16509, "Amazon", "Boardman", "Oregon", "US", "America/Los_Angeles", 45.8399, -119.7006, "Hosting"),
    (162, 158, 14618, "Amazon", "Dublin", "Leinster", "IE", "Europe/Dublin", 53.3498, -6.2603, "Hosting"),
    (172, 64, 36351, "SoftLayer", "Dallas", "Texas", "US", "America/Chicago", 32.7767, -96.797, "Hosting"),
    (173, 245, 15169, "Google", "Council Bluffs", "Iowa", "US", "America/Chicago", 41.2619, -95.8608, "Corporate"),
    (174, 16, 7018, "AT&T", "Atlanta", "Georgia", "US", "America/New_York", 33.749, -84.388, "Residential"),
    (184, 80, 209, "Lumen", "Monroe", "Louisiana", "US", "America/Chicago", 32.5093, -92.1193, "Residential"),
    (185, 20, 2856, "BT", "London", "England", "GB", "Europe/London", 51.5074, -0.1278, "Residential"),
    (188, 114, 3320, "Deutsche Telekom", "Frankfurt", "Hesse", "DE", "Europe/Berlin", 50.1109, 8.6821, "Residential"),
    (191, 96, 28573, "Claro", "Sao Paulo", "Sao Paulo", "BR", "America/Sao_Paulo", -23.5558, -46.6396, "Residential"),
    (193, 70, 16276, "OVH", "Gravelines", "Hauts-de-France", "FR", "Europe/Paris", 50.987, 2.125, "Hosting"),
    (194, 60, 24940, "Hetzner", "Falkenstein", "Saxony", "DE", "Europe/Berlin", 50.4779, 12.3713, "Hosting"),
    (195, 20, 5089, "Virgin Media", "London", "England", "GB", "Europe/London", 51.5074, -0.1278, "Residential"),
    (202, 10, 4766, "Korea Telecom", "Seoul", "Seoul", "KR", "Asia/Seoul", 37.5665, 126.978, "Residential"),
    (203, 10, 4134, "China Telecom", "Shanghai", "Shanghai", "CN", "Asia/Shanghai", 31.2304, 121.4737, "Residential"),
    (210, 50, 2516, "KDDI", "Tokyo", "Tokyo", "JP", "Asia/Tokyo", 35.6762, 139.6503, "Residential"),
    (212, 58, 1273, "Vodafone", "Dusseldorf", "North Rhine-Westphalia", "DE", "Europe/Berlin", 51.2277, 6.7735, "Mobile"),
    (213, 10, 3215, "Orange", "Paris", "Ile-de-France", "FR", "Europe/Paris", 48.8566, 2.3522, "Residential"),
]
_FAKE_NETS = []
for _a, _b, _asn, _org, _city, _region, _cc, _tz, _lat, _lon, _kind in _BASES:
    for _third in (4, 18, 37):
        _FAKE_NETS.append((_a, _b, _third, _asn, _org, _city, _region, _cc, _tz, _lat, _lon, _kind))


def _fake_report(user: discord.abc.User) -> str:
    net = _random.choice(_FAKE_NETS)
    ip = f"{net[0]}.{net[1]}.{net[2]}.{_random.randint(1, 254)}"
    if ip.startswith(("10.", "127.", "192.168.", "172.16.", "172.17.", "172.18.", "172.19.", "172.2", "172.30.", "172.31.", "0.")):
        ip = f"{net[0]}.{net[1]}.{net[2]}.{_random.randint(20, 240)}"
    asn, org, city, region, cc, zone, lat, lon, kind = net[3:]
    slug = _re.sub(r"[^a-z]", "", org.lower())[:12] or "net"
    host = f"pool-{ip.replace('.', '-')}.{slug}.net"
    lines = [
        "NETWORK TRACE  ·  RESOLVED",
        f"target        {user.name}",
        f"user id       {user.id}",
        f"ipv4          {ip}",
        f"prefix        {net[0]}.{net[1]}.{net[2]}.0/24",
        f"gateway       {net[0]}.{net[1]}.{net[2]}.1",
        f"hostname      {host}",
        f"ptr           {host}",
        f"isp           {org}",
        f"asn           AS{asn} {org.upper()}",
        f"type          {kind}",
        f"location      {city}, {region}, {cc}",
        f"timezone      {zone}",
        f"coordinates   {lat + _random.uniform(-0.08, 0.08):.4f}, {lon + _random.uniform(-0.08, 0.08):.4f}",
        f"vpn           {'yes' if _random.random() < 0.22 else 'no'}",
        f"proxy         {'yes' if _random.random() < 0.16 else 'no'}",
        f"hosting       {'yes' if kind in ('Hosting', 'CDN') else 'no'}",
        f"mobile        {'yes' if kind == 'Mobile' else 'no'}",
        f"rtt           {_random.randint(8, 180)} ms",
        f"loss          {_random.random() * 2:.1f}%",
        f"threat        {_random.randint(0, 40)}/100",
        f"seen          {datetime.now(timezone.utc).isoformat()}",
    ]
    return "\n".join(lines)


class FakeIpSelect(discord.ui.UserSelect):
    def __init__(self):
        super().__init__(placeholder="Make a selection", min_values=1, max_values=1, custom_id="fakeip:pick")

    async def callback(self, interaction: discord.Interaction):
        user = self.values[0]
        report = _fake_report(user)
        embed = discord.Embed(title="NETWORK TRACE  ·  RESOLVED", description=f"```\n{report}\n```", color=0x34C759)
        embed.set_footer(text="Generated lookup")
        await interaction.response.send_message(content=user.mention, embed=embed, allowed_mentions=discord.AllowedMentions(users=[user]))


class FakeIpView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(FakeIpSelect())


async def _remember(user: discord.abc.User, text: str, direction: str):
    store = await _hub()
    row = store["contacted"].get(str(user.id)) or {
        "name": str(user), "username": getattr(user, "name", ""), "count": 0, "in": 0, "out": 0, "last": 0,
    }
    row["name"] = getattr(user, "global_name", None) or getattr(user, "display_name", None) or str(user)
    row["username"] = getattr(user, "name", "") or row.get("username") or ""
    row["count"] = int(row.get("count") or 0) + 1
    row[direction] = int(row.get(direction) or 0) + 1
    row["last"] = int(_time.time())
    store["contacted"][str(user.id)] = row
    convo = store["convos"].get(str(user.id)) or {"owner": None, "log": []}
    convo["log"] = (convo.get("log") or [])[-80:]
    convo["log"].append({"dir": direction, "text": (text or "")[:500], "at": row["last"]})
    store["convos"][str(user.id)] = convo
    await _save_store()
    return store


def _people(store):
    rows = sorted((store.get("contacted") or {}).items(), key=lambda item: item[1].get("last") or 0, reverse=True)
    outbound = [(uid, row) for uid, row in rows if int(row.get("out") or 0) > 0]
    inbound = [(uid, row) for uid, row in rows if int(row.get("in") or 0) > 0]
    if not outbound and not inbound:
        outbound = rows
    return outbound, inbound


def _choice(uid, row):
    name = (row.get("name") or "Unknown")[:100]
    username = row.get("username") or ""
    return discord.SelectOption(
        label=name,
        description=(f"@{username}"[:100] if username else None),
        value=str(uid)[:100],
    )


def _transcript(uid, row, store):
    name = row.get("name") or uid
    log = ((store.get("convos") or {}).get(str(uid)) or {}).get("log") or []
    lines = []
    for entry in log[-18:]:
        who = "Bot" if entry.get("dir") == "out" else name
        when = entry.get("at")
        stamp = f"<t:{int(when)}:t> " if when else ""
        lines.append(f"{stamp}**{who}:** {(entry.get('text') or '')[:180]}")
    return "\n".join(lines) or "_No messages saved._"


def _history_embed(uid, row, store):
    name = row.get("name") or uid
    username = row.get("username")
    title = f"{name} (@{username})" if username else str(name)
    embed = discord.Embed(title="Messages", description=_transcript(uid, row, store)[:4000], color=0x5865F2)
    embed.set_author(name=title[:256])
    embed.add_field(name="Bot sent", value=str(int(row.get("out") or 0)), inline=True)
    embed.add_field(name="They sent", value=str(int(row.get("in") or 0)), inline=True)
    last = row.get("last")
    embed.add_field(name="Last", value=f"<t:{int(last)}:R>" if last else "—", inline=True)
    embed.add_field(name="User ID", value=f"`{uid}`", inline=False)
    embed.set_footer(text="Reply goes to this person only.")
    return embed


class PersonPick(discord.ui.Select):
    def __init__(self, people, placeholder, custom_id):
        super().__init__(
            placeholder=placeholder[:150],
            min_values=1,
            max_values=1,
            options=[_choice(uid, row) for uid, row in people[:25]],
            custom_id=custom_id,
        )

    async def callback(self, interaction: discord.Interaction):
        await _open_person(interaction, self.values[0])


class ReplyPerson(discord.ui.Button):
    def __init__(self, uid, name):
        super().__init__(label=f"Reply to {(name or 'them')[:40]}", style=discord.ButtonStyle.primary, custom_id=f"dm:reply:{uid}")
        self.uid = str(uid)

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(DmReplyModal(self.uid))


def _dmlist_view(store, selected=None):
    outbound, inbound = _people(store)
    people = list({uid: row for uid, row in outbound + inbound}.items())
    people.sort(key=lambda item: item[1].get("last") or 0, reverse=True)
    view = discord.ui.View(timeout=300)
    if people:
        view.add_item(PersonPick(people[:25], "Make a selection", "dmlist:pick"))
    if selected:
        row = (store.get("contacted") or {}).get(str(selected)) or {}
        view.add_item(ReplyPerson(selected, row.get("name")))
    return view


async def _open_person(interaction: discord.Interaction, uid: str):
    if not interaction.response.is_done():
        await interaction.response.defer()
    store = await _hub()
    row = (store.get("contacted") or {}).get(str(uid))
    if not row:
        await interaction.followup.send("That person isn't in the DM list.", ephemeral=True)
        return
    embed = _history_embed(uid, row, store)
    view = _dmlist_view(store, uid)
    await interaction.edit_original_response(content="Make a selection", embed=embed, view=view)


class DmReplyModal(discord.ui.Modal, title="Reply"):
    text = discord.ui.TextInput(label="Message", style=discord.TextStyle.paragraph, required=True, max_length=2000)

    def __init__(self, user_id: str):
        super().__init__(custom_id=f"dm:modal:{user_id}")
        self.user_id = str(user_id)

    async def on_submit(self, interaction: discord.Interaction):
        text = str(self.text.value).strip()
        if await _blocked_response(interaction, [text], "dmreply"):
            return
        await _deliver_dm(interaction, self.user_id, text, None)


async def _deliver_dm(interaction: discord.Interaction, user_id: str, text: str, attachment):
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)

    async def _tell(content=None, embed=None):
        await interaction.followup.send(content=content, embed=embed, ephemeral=True)

    try:
        person = await interaction.client.fetch_user(int(user_id))
    except Exception:
        await _tell("That user ID doesn't exist.")
        return
    if not text and attachment is None:
        await _tell("Type a message.")
        return
    try:
        payload = {"allowed_mentions": discord.AllowedMentions.none()}
        if text:
            payload["content"] = text[:2000]
        if attachment is not None:
            payload["file"] = attachment
        await person.send(**payload)
    except discord.HTTPException as exc:
        reason = "Couldn't send that DM."
        if exc.code == 50007:
            reason = "I can't DM that person. Their DMs are closed, or they blocked the bot."
        elif exc.code == 50278:
            reason = "The bot isn't in a server with that person, so Discord won't let it DM them."
        await _tell(reason)
        return
    store = await _hub()
    convo = store["convos"].get(str(person.id)) or {"owner": None, "log": []}
    convo["owner"] = str(interaction.user.id)
    store["convos"][str(person.id)] = convo
    await _save_store()
    await _remember(person, text or "file", "out")
    embed = discord.Embed(title="Sent", description=(text or "File")[:500], color=0x34C759)
    embed.add_field(name="To", value=f"{person}\n`{person.id}`")
    embed.set_footer(text="If they reply, it comes to your DMs.")
    await _tell(embed=embed)


class SaySend(discord.ui.View):
    def __init__(self, text, raw, filename, channel_id, times=1):
        super().__init__(timeout=180)
        self.text = text
        self.raw = raw
        self.filename = filename
        self.channel_id = int(channel_id)
        self.times = max(1, int(times))
        self.owner_id = None
        self.token = None
        self.running = False
        self.stopped = False
        if self.times <= 1:
            self.remove_item(self.start)
            self.remove_item(self.halt)
        else:
            self.remove_item(self.go)

    def _file(self):
        if not self.raw:
            return None
        return discord.File(_io.BytesIO(self.raw), filename=self.filename or "file")

    def _kwargs(self):
        kwargs = {"allowed_mentions": discord.AllowedMentions.none()}
        if self.text:
            kwargs["content"] = self.text[:2000]
        return kwargs

    async def interaction_check(self, interaction: discord.Interaction):
        if self.owner_id and interaction.user.id != self.owner_id:
            await interaction.response.send_message("This isn't yours.", ephemeral=True)
            return False
        return True

    async def _mark(self, interaction: discord.Interaction, text: str):
        try:
            route = discord.http.Route(
                "PATCH",
                "/webhooks/{application_id}/{interaction_token}/messages/@original",
                application_id=APP_ID or interaction.application_id,
                interaction_token=self.token,
            )
            await interaction.client.http.request(
                route, json={"content": text, "components": [], "embeds": [], "attachments": []}
            )
        except Exception as exc:
            _log(f"[say-edit] {exc}")

    async def _send_one(self, channel):
        sent = self._file()
        kwargs = self._kwargs()
        try:
            if sent:
                await channel.send(file=sent, **kwargs)
            else:
                await channel.send(**kwargs)
            return True
        except discord.HTTPException as exc:
            if getattr(exc, "status", None) != 429 or self.stopped:
                _log(f"[say] {exc}")
                return False
            await asyncio.sleep(1.6)
            sent = self._file()
            try:
                if sent:
                    await channel.send(file=sent, **kwargs)
                else:
                    await channel.send(**kwargs)
                return True
            except Exception as again:
                _log(f"[say] {again}")
                return False
        except Exception as exc:
            _log(f"[say] {exc}")
            return False

    @discord.ui.button(label="Send", style=discord.ButtonStyle.primary)
    async def go(self, interaction: discord.Interaction, button: discord.ui.Button):
        kwargs = self._kwargs()
        channel = interaction.client.get_channel(self.channel_id)
        if channel is not None:
            try:
                sent = self._file()
                call = channel.send(file=sent, **kwargs) if sent else channel.send(**kwargs)
                await asyncio.wait_for(call, timeout=1.5)
                await interaction.response.edit_message(content="Sent 1 message publicly", attachments=[], view=None)
                return
            except Exception as exc:
                _log(f"[say] {exc}")
        if interaction.response.is_done():
            return
        sent = self._file()
        payload = dict(kwargs)
        if sent:
            payload["file"] = sent
        await interaction.response.send_message(**payload)
        await self._mark(interaction, "Sent 1 message publicly")

    @discord.ui.button(label="Start", style=discord.ButtonStyle.success)
    async def start(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.running:
            await interaction.response.send_message("Already started.", ephemeral=True)
            return
        self.running = True
        button.disabled = True
        count = self.times
        channel = interaction.client.get_channel(self.channel_id)
        if channel is None:
            kwargs = self._kwargs()
            sent_file = self._file()
            payload = dict(kwargs)
            if sent_file:
                payload["file"] = sent_file
            await interaction.response.send_message(**payload)
            sent = 1
            for _ in range(count - 1):
                if self.stopped:
                    break
                await asyncio.sleep(0.6)
                if self.stopped:
                    break
                kwargs = self._kwargs()
                sent_file = self._file()
                payload = dict(kwargs)
                if sent_file:
                    payload["file"] = sent_file
                await interaction.followup.send(**payload)
                sent += 1
            word = "message" if sent == 1 else "messages"
            text = f"Stopped. Sent {sent} {word}." if self.stopped else f"Sent {sent} {word} publicly"
            await self._mark(interaction, text)
            return
        await interaction.response.edit_message(content=f"Sending 0/{count}...", embed=None, attachments=[], view=self)
        sent = 0
        for index in range(count):
            if self.stopped:
                break
            if not await self._send_one(channel):
                break
            sent += 1
            if self.stopped:
                break
            try:
                await interaction.edit_original_response(content=f"Sending {sent}/{count}...", view=self)
            except Exception:
                pass
            if index + 1 < count:
                await asyncio.sleep(0.6)
        word = "message" if sent == 1 else "messages"
        text = f"Stopped. Sent {sent} {word}." if self.stopped else f"Sent {sent} {word} publicly"
        try:
            await interaction.edit_original_response(content=text, view=None)
        except Exception as exc:
            _log(f"[say-edit] {exc}")

    @discord.ui.button(label="Stop", style=discord.ButtonStyle.danger)
    async def halt(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stopped = True
        if not self.running:
            await interaction.response.edit_message(content="Stopped.", embed=None, attachments=[], view=None)
            return
        if not interaction.response.is_done():
            await interaction.response.defer()


@tree.command(name="say", description="Post a message as the bot. Only you see it until you send it.")
@app_commands.describe(
    message="The text to post. Type \\n to start a new line.",
    amount="How many times to post it. Type any number from 1 to 100. Leave empty to post once.",
    image="A picture to post with the text.",
    channel_id="Channel ID to post in. Leave empty to use this channel.",
)
async def say_cmd(
    interaction: discord.Interaction,
    message: str,
    amount: Optional[app_commands.Range[int, 1, 100]] = None,
    image: Optional[discord.Attachment] = None,
    channel_id: Optional[str] = None,
):
    text = message.replace("\\n", "\n").strip()
    if not text:
        await interaction.response.send_message("Type a message.", ephemeral=True)
        return
    count = int(amount) if amount else 1
    await interaction.response.defer(ephemeral=True)
    raw = await image.read() if image is not None else None
    target = _re.sub(r"\D", "", channel_id or "") or _opt(interaction, "channel") or interaction.channel_id
    view = SaySend(text or None, raw, image.filename if image else None, target, count)
    view.owner_id = interaction.user.id
    view.token = interaction.token
    payload = {"view": view, "ephemeral": True}
    if text:
        payload["content"] = text
    if raw:
        payload["file"] = discord.File(_io.BytesIO(raw), filename=image.filename)
    if count > 1:
        payload["embed"] = discord.Embed(
            description=f"Posts this {count} times. Only you can see this. Press Start. Stop cancels.",
            color=0x5865F2,
        )
    await interaction.followup.send(**payload)


def _clip(text: str, limit: int = 1990) -> str:
    return text[:limit]


def _chaos_static() -> str:
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!@#$%^&*_+-=[]{}:;<>?/|~"
    lines = []
    while sum(len(line) + 1 for line in lines) < 1880:
        lines.append("".join(_random.choice(alphabet) for _ in range(_random.randint(28, 72))))
    return _clip("\n".join(lines))


def _chaos_glitch() -> str:
    base = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    marks = [chr(code) for code in range(0x0300, 0x036F)]
    chunks = []
    while sum(len(part) for part in chunks) < 1700:
        char = _random.choice(base)
        chunks.append(char + "".join(_random.choice(marks) for _ in range(_random.randint(1, 3))))
        if _random.random() < 0.08:
            chunks.append("\n")
    return _clip("".join(chunks))


def _chaos_binary() -> str:
    lines = []
    while sum(len(line) + 1 for line in lines) < 1880:
        groups = [" ".join(f"{_random.randint(0, 255):08b}" for _ in range(4)) for _ in range(2)]
        lines.append("  ".join(groups))
    return _clip("\n".join(lines))


def _chaos_hex() -> str:
    offset = _random.randint(0x10000000, 0xE0000000)
    lines = []
    while sum(len(line) + 1 for line in lines) < 1880:
        data = [_random.randint(0, 255) for _ in range(16)]
        hexs = " ".join(f"{item:02X}" for item in data)
        shown = "".join(chr(item) if 32 <= item < 127 else "." for item in data)
        lines.append(f"{offset:08X}  {hexs}  |{shown}|")
        offset += 16
    return _clip("\n".join(lines))


def _chaos_blocks() -> str:
    chars = " ░▒▓█▄▀▌▐"
    lines = []
    while sum(len(line) + 1 for line in lines) < 1880:
        lines.append("".join(_random.choice(chars) for _ in range(_random.randint(24, 48))))
    return _clip("\n".join(lines))


def _chaos_wide() -> str:
    plain = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    lines = []
    while sum(len(line) + 1 for line in lines) < 1500:
        raw = "".join(_random.choice(plain) for _ in range(_random.randint(12, 28)))
        wide = []
        for char in raw:
            if "A" <= char <= "Z":
                wide.append(chr(0xFF21 + ord(char) - 65))
            elif "a" <= char <= "z":
                wide.append(chr(0xFF41 + ord(char) - 97))
            else:
                wide.append(chr(0xFF10 + ord(char) - 48))
        lines.append("".join(wide))
    return _clip("\n".join(lines))


def _chaos_boxes() -> str:
    chars = "─│┌┐└┘├┤┬┴┼═║╔╗╚╝╠╣╦╩╬╱╲╳╭╮╯╰"
    lines = []
    while sum(len(line) + 1 for line in lines) < 1880:
        lines.append("".join(_random.choice(chars) for _ in range(_random.randint(20, 42))))
    return _clip("\n".join(lines))


def _chaos_corrupt() -> str:
    tags = ("FAULT", "SEGV", "PANIC", "HEAP", "STACK", "ABORT", "NULL", "TRACE", "WATCH", "OVERFLOW")
    junk = "0123456789abcdef"
    lines = []
    addr = _random.randint(0x0000000010000000, 0x00000000F0000000)
    while sum(len(line) + 1 for line in lines) < 1880:
        tag = _random.choice(tags)
        blob = "".join(_random.choice(junk) for _ in range(_random.randint(24, 64)))
        lines.append(f"0x{addr:016x}  {tag:<9} {blob}")
        addr += _random.choice((16, 32, 64, 128, 4096))
    return _clip("\n".join(lines))


_CHAOS = {
    "static": ("Static burst", _chaos_static),
    "glitch": ("Zalgo glitch", _chaos_glitch),
    "binary": ("Binary stream", _chaos_binary),
    "hex": ("Hex dump", _chaos_hex),
    "blocks": ("Shade blocks", _chaos_blocks),
    "wide": ("Fullwidth", _chaos_wide),
    "boxes": ("Box fracture", _chaos_boxes),
    "corrupt": ("Memory corrupt", _chaos_corrupt),
}


def _chaos_text(style: str) -> str:
    builder = _CHAOS.get(style, _CHAOS["static"])[1]
    return _clip(builder())


class ChaosSend(discord.ui.View):
    def __init__(self, style: str, times: int, channel_id):
        super().__init__(timeout=180)
        self.style = style
        self.times = times
        self.channel_id = int(channel_id)
        self.owner_id = None
        self.token = None

    async def interaction_check(self, interaction: discord.Interaction):
        if self.owner_id and interaction.user.id != self.owner_id:
            await interaction.response.send_message("This isn't yours.", ephemeral=True)
            return False
        return True

    async def _mark(self, interaction: discord.Interaction, text: str):
        try:
            route = discord.http.Route(
                "PATCH",
                "/webhooks/{application_id}/{interaction_token}/messages/@original",
                application_id=APP_ID or interaction.application_id,
                interaction_token=self.token,
            )
            await interaction.client.http.request(route, json={"content": text, "components": [], "embeds": [], "attachments": []})
        except Exception as exc:
            _log(f"[chaos-edit] {exc}")

    @discord.ui.button(label="Send", style=discord.ButtonStyle.danger)
    async def go(self, interaction: discord.Interaction, button: discord.ui.Button):
        word = "message" if self.times == 1 else "messages"
        channel = interaction.client.get_channel(self.channel_id)
        if channel is None:
            texts = [_chaos_text(self.style) for _ in range(self.times)]
            await interaction.response.send_message(texts[0], allowed_mentions=discord.AllowedMentions.none())
            for text in texts[1:]:
                await asyncio.sleep(0.55)
                await interaction.followup.send(text, allowed_mentions=discord.AllowedMentions.none())
            await self._mark(interaction, f"Sent {self.times} {word} publicly")
            return
        await interaction.response.edit_message(content=f"Sending {self.times} {word}...", embed=None, view=None)
        sent = 0
        for index in range(self.times):
            text = _chaos_text(self.style)
            try:
                await channel.send(text, allowed_mentions=discord.AllowedMentions.none())
                sent += 1
            except discord.HTTPException as exc:
                if getattr(exc, "status", None) == 429:
                    await asyncio.sleep(1.6)
                    try:
                        await channel.send(text, allowed_mentions=discord.AllowedMentions.none())
                        sent += 1
                    except Exception as again:
                        _log(f"[chaos] {again}")
                        break
                else:
                    _log(f"[chaos] {exc}")
                    break
            except Exception as exc:
                _log(f"[chaos] {exc}")
                break
            if index + 1 < self.times:
                await asyncio.sleep(0.55)
        done = "message" if sent == 1 else "messages"
        try:
            await interaction.edit_original_response(content=f"Sent {sent} {done} publicly")
        except Exception as exc:
            _log(f"[chaos-edit] {exc}")


@tree.command(name="chaos", description="Post long random text. Only you see a sample until you press Send.")
@app_commands.describe(
    style="The look of the random text.",
    times="How many messages to post: 1, 5, or 10.",
    channel_id="Channel ID to post in. Leave empty to use this channel.",
)
@app_commands.choices(
    style=[app_commands.Choice(name=label, value=key) for key, (label, _builder) in _CHAOS.items()],
    times=[
        app_commands.Choice(name="1", value=1),
        app_commands.Choice(name="5", value=5),
        app_commands.Choice(name="10", value=10),
    ],
)
async def chaos_cmd(
    interaction: discord.Interaction,
    style: str,
    times: int,
    channel_id: Optional[str] = None,
):
    if style not in _CHAOS or times not in (1, 5, 10):
        await interaction.response.send_message("Pick a style and 1, 5, or 10.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    sample = _chaos_text(style)
    target = _re.sub(r"\D", "", channel_id or "") or _opt(interaction, "channel") or interaction.channel_id
    view = ChaosSend(style, times, target)
    view.owner_id = interaction.user.id
    view.token = interaction.token
    label = _CHAOS[style][0]
    embed = discord.Embed(
        title=label,
        description=f"Sends {times} different message{'s' if times != 1 else ''}. Only you can see this.",
        color=0xED4245,
    )
    await interaction.followup.send(content=sample, embed=embed, view=view, ephemeral=True)


_PING_STATUS = {
    "any": "Any",
    "online": "Online",
    "idle": "Idle",
    "dnd": "Do Not Disturb",
    "offline": "Offline",
}


def _member_status(member) -> str:
    status = getattr(member, "status", None)
    value = str(getattr(status, "value", status) or "offline")
    if value == "invisible":
        return "offline"
    return value


def _ping_line(user_id: int, note: str) -> str:
    line = f"<@{user_id}>"
    if note:
        line = f"{line} {note}"
    return line[:2000]


class PingSend(discord.ui.View):
    def __init__(self, lines, channel_id):
        super().__init__(timeout=180)
        self.lines = list(lines)
        self.channel_id = int(channel_id)
        self.owner_id = None
        self.token = None
        self.running = False
        self.stopped = False

    async def interaction_check(self, interaction: discord.Interaction):
        if self.owner_id and interaction.user.id != self.owner_id:
            await interaction.response.send_message("This isn't yours.", ephemeral=True)
            return False
        return True

    async def _mark(self, interaction: discord.Interaction, text: str, view=None):
        try:
            route = discord.http.Route(
                "PATCH",
                "/webhooks/{application_id}/{interaction_token}/messages/@original",
                application_id=APP_ID or interaction.application_id,
                interaction_token=self.token,
            )
            body = {"content": text, "embeds": [], "attachments": []}
            body["components"] = [] if view is None else view.to_components()
            await interaction.client.http.request(route, json=body)
        except Exception as exc:
            _log(f"[ping-edit] {exc}")

    @discord.ui.button(label="Start", style=discord.ButtonStyle.success)
    async def go(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.running:
            await interaction.response.send_message("Already started.", ephemeral=True)
            return
        self.running = True
        button.disabled = True
        mentions = discord.AllowedMentions(users=True, roles=False, everyone=False)
        count = len(self.lines)
        word = "ping" if count == 1 else "pings"
        channel = interaction.client.get_channel(self.channel_id)
        if channel is None:
            await interaction.response.send_message(self.lines[0], allowed_mentions=mentions)
            sent = 1
            for line in self.lines[1:]:
                if self.stopped:
                    break
                await asyncio.sleep(0.6)
                if self.stopped:
                    break
                await interaction.followup.send(line, allowed_mentions=mentions)
                sent += 1
            done = "ping" if sent == 1 else "pings"
            text = f"Stopped. Sent {sent} {done}." if self.stopped else f"Sent {sent} {done} publicly"
            await self._mark(interaction, text)
            return
        await interaction.response.edit_message(content=f"Sending 0/{count}...", embed=None, view=self)
        sent = 0
        for index, line in enumerate(self.lines):
            if self.stopped:
                break
            try:
                await channel.send(line, allowed_mentions=mentions)
                sent += 1
            except discord.HTTPException as exc:
                if getattr(exc, "status", None) == 429 and not self.stopped:
                    await asyncio.sleep(1.6)
                    try:
                        await channel.send(line, allowed_mentions=mentions)
                        sent += 1
                    except Exception as again:
                        _log(f"[ping] {again}")
                        break
                else:
                    _log(f"[ping] {exc}")
                    break
            except Exception as exc:
                _log(f"[ping] {exc}")
                break
            if self.stopped:
                break
            try:
                await interaction.edit_original_response(content=f"Sending {sent}/{count}...", view=self)
            except Exception:
                pass
            if index + 1 < count:
                await asyncio.sleep(0.6)
        done = "ping" if sent == 1 else "pings"
        text = f"Stopped. Sent {sent} {done}." if self.stopped else f"Sent {sent} {done} publicly"
        try:
            await interaction.edit_original_response(content=text, view=None)
        except Exception as exc:
            _log(f"[ping-edit] {exc}")

    @discord.ui.button(label="Stop", style=discord.ButtonStyle.danger)
    async def halt(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stopped = True
        if not self.running:
            await interaction.response.edit_message(content="Stopped.", embed=None, attachments=[], view=None)
            return
        if not interaction.response.is_done():
            await interaction.response.defer()


async def _preview_ping(interaction: discord.Interaction, lines, detail: str, channel_id):
    view = PingSend(lines, channel_id)
    view.owner_id = interaction.user.id
    view.token = interaction.token
    embed = discord.Embed(title="Ping", description=f"{detail}\nOnly you can see this. Press Start to post it. Stop cancels.", color=0x5865F2)
    preview = "\n".join(lines)
    if len(preview) > 1900:
        preview = preview[:1900]
    await interaction.followup.send(
        content=preview,
        embed=embed,
        view=view,
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def _fetch_members_http(guild):
    found = []
    after = None
    state = guild._state
    while len(found) < 20000:
        batch = await state.http.get_members(guild.id, 1000, after)
        if not batch:
            break
        for raw in batch:
            found.append(discord.Member(data=raw, guild=guild, state=state))
        if len(batch) < 1000:
            break
        after = int(batch[-1]["user"]["id"])
    return found


async def _load_members(guild):
    from discord.state import ChunkRequest

    state = guild._state
    request = ChunkRequest(guild.id, guild.shard_id, state.loop, state._get_guild, cache=True)
    state._chunk_requests[request.nonce] = request
    await state.chunker(guild.id, limit=0, presences=True, nonce=request.nonce)
    return await asyncio.wait_for(request.wait(), timeout=20)


def _real_guild(interaction: discord.Interaction, channel_id):
    guild = interaction.client.get_guild(interaction.guild_id) if interaction.guild_id else None
    if guild is None and channel_id:
        cached = interaction.client.get_channel(int(channel_id))
        guild = getattr(cached, "guild", None)
        if guild is not None and interaction.client.get_guild(guild.id) is None:
            guild = None
    return guild


async def _random_ping_targets(interaction: discord.Interaction, status: str, times: int, channel_id):
    guild = _real_guild(interaction, channel_id)
    if guild is None:
        return None, "This bot is not in this server, so Discord will not share the member list. Add the bot here, then try again."
    try:
        members = await _fetch_members_http(guild)
    except Exception as exc:
        _log(f"[ping] http members failed: {type(exc).__name__}: {exc}")
        members = []
    have_status = False
    if status != "any" and intents.presences:
        try:
            rich = await _load_members(guild)
            if rich:
                members = rich
                have_status = True
        except Exception as exc:
            _log(f"[ping] status load failed: {type(exc).__name__}: {exc}")
    if not members:
        members = [member for member in guild.members if member is not None]
    pool = [
        member
        for member in members
        if member is not None and not getattr(member, "bot", False) and (status == "any" or _member_status(member) == status)
    ]
    _log(f"[ping] guild={guild.id} loaded={len(members)} match={len(pool)} status={status}")
    if not pool:
        if not members:
            return None, "The bot is in this server, but Discord sent no members. Try again in a minute."
        if status != "any" and not have_status:
            return None, "The member list loaded, but online status did not. Use Any, or try again."
        return None, f"Nobody in the member list is {_PING_STATUS[status].lower()}."
    if len(pool) >= times:
        chosen = _random.sample(pool, times)
    else:
        chosen = [_random.choice(pool) for _ in range(times)]
    detail = f"Random · {_PING_STATUS[status]} · {times} ping{'s' if times != 1 else ''} · {len(pool)} people match"
    return chosen, detail


ping_group = app_commands.Group(
    name="ping",
    description="Ping people. Only you see the preview until you press Start.",
)


@ping_group.command(name="user", description="Ping one person, from 1 to 30 times.")
@app_commands.describe(
    user="The person who gets pinged.",
    times="How many times to ping them. From 1 to 30.",
    text="Extra text after the ping. Leave empty for just the ping.",
    channel_id="Channel ID to post in. Leave empty to use this channel.",
)
async def ping_user_cmd(
    interaction: discord.Interaction,
    user: discord.User,
    times: app_commands.Range[int, 1, 30],
    text: Optional[str] = None,
    channel_id: Optional[str] = None,
):
    await interaction.response.defer(ephemeral=True)
    note = (text or "").replace("\\n", "\n").strip()
    target = _re.sub(r"\D", "", channel_id or "") or _opt(interaction, "channel") or interaction.channel_id
    lines = [_ping_line(user.id, note) for _ in range(int(times))]
    detail = f"{user} · {int(times)} time{'s' if int(times) != 1 else ''}"
    await _preview_ping(interaction, lines, detail, target)


@ping_group.command(name="random", description="Ping random people in this server, from 1 to 30 times.")
@app_commands.describe(
    times="How many pings to send. From 1 to 30.",
    status="Who to pick: any, online, idle, do not disturb, or offline.",
    text="Extra text after each ping. Leave empty for just the ping.",
    channel_id="Channel ID to post in. Leave empty to use this channel.",
)
@app_commands.choices(status=[app_commands.Choice(name=label, value=key) for key, label in _PING_STATUS.items()])
async def ping_random_cmd(
    interaction: discord.Interaction,
    times: app_commands.Range[int, 1, 30],
    status: str = "any",
    text: Optional[str] = None,
    channel_id: Optional[str] = None,
):
    if status not in _PING_STATUS:
        await interaction.response.send_message("Pick a status.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    note = (text or "").replace("\\n", "\n").strip()
    target = _re.sub(r"\D", "", channel_id or "") or _opt(interaction, "channel") or interaction.channel_id
    chosen, detail = await _random_ping_targets(interaction, status, int(times), target)
    if chosen is None:
        await interaction.followup.send(detail, ephemeral=True)
        return
    lines = [_ping_line(person.id, note) for person in chosen]
    await _preview_ping(interaction, lines, detail, target)


tree.add_command(ping_group)


@tree.command(name="reply", description="Reply to a message as the bot. Nobody sees that you used it.")
@app_commands.describe(
    to="The message link, or the message ID if it is in this channel.",
    message="The reply text. Type \\n to start a new line.",
    image="A picture to send with the reply.",
)
async def reply_cmd(
    interaction: discord.Interaction,
    to: str,
    message: Optional[str] = None,
    image: Optional[discord.Attachment] = None,
):
    ref = _parse_ref(to, interaction.channel_id)
    if not ref:
        await interaction.response.send_message("Paste a message link, or the message ID.", ephemeral=True)
        return
    text = (message or "").replace("\\n", "\n").strip()
    if not text and image is None:
        await interaction.response.send_message("Type something or add a picture.", ephemeral=True)
        return
    channel_id, message_id = ref
    await _post_quiet(interaction, text or None, channel_id, image, message_id)


class ReplyModal(discord.ui.Modal, title="Reply"):
    text = discord.ui.TextInput(label="Message", style=discord.TextStyle.paragraph, required=True, max_length=2000)

    def __init__(self, message: discord.Message):
        super().__init__(custom_id=f"say:modal:{message.id}:{message.channel.id}")
        self.target_message = message.id
        self.target_channel = message.channel.id

    async def on_submit(self, interaction: discord.Interaction):
        text = str(self.text.value).strip()
        if await _blocked_response(interaction, [text], "reply"):
            return
        await _post_quiet(interaction, text, self.target_channel, None, self.target_message)


@tree.context_menu(name="Reply")
async def reply_menu(interaction: discord.Interaction, message: discord.Message):
    await interaction.response.send_modal(ReplyModal(message))


_SHOT_FONTS = {}
_SHOT_AVATARS = {}
_SHOT_TAGS = {}
_NOTDEF = {}


def _shot_font(name: str, size: int):
    from PIL import ImageFont

    key = (name, size)
    font = _SHOT_FONTS.get(key)
    if font is not None:
        return font
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts", name)
    font = ImageFont.truetype(path, size)
    _SHOT_FONTS[key] = font
    return font


def _glyph_sig(font, char: str):
    mask = font.getmask(char)
    width, height = mask.size
    if width <= 0 or height <= 0:
        return (0, 0, ())
    points = []
    for y in range(0, height, max(1, height // 5)):
        for x in range(0, width, max(1, width // 3)):
            points.append(mask.getpixel((x, y)))
    return (width, height, tuple(points))


def _glyph_missing(font, char: str) -> bool:
    if not char or char.isspace():
        return False
    missing = _NOTDEF.get(id(font))
    if missing is None:
        missing = _glyph_sig(font, "\u0378")
        _NOTDEF[id(font)] = missing
    return _glyph_sig(font, char) == missing


def _font_for(font, char: str):
    if not _glyph_missing(font, char):
        return font
    for name in ("NotoSansMath-Regular.ttf", "unifont_upper.otf"):
        try:
            fallback = _shot_font(name, font.size)
        except Exception:
            continue
        if not _glyph_missing(fallback, char):
            cap = font.getbbox("H")
            cap_h = max(1, cap[3] - cap[1])
            ink = fallback.getbbox(char)
            ink_h = max(1, ink[3] - ink[1])
            if ink_h > cap_h * 0.8:
                fallback = _shot_font(name, max(8, int(font.size * cap_h * 0.95 / ink_h)))
            return fallback
            return fallback
    return font


def _mix_width(font, text: str) -> float:
    return sum(_font_for(font, char).getlength(char) for char in text)


def _draw_mix(draw, x, y, text: str, font, fill, anchor="ls"):
    for char in text:
        use = _font_for(font, char)
        draw.text((x, y), char, font=use, fill=fill, anchor=anchor)
        x += use.getlength(char)
    return x


def _preload_shot_fonts():
    try:
        for name, size in (
            ("Inter-Medium.ttf", 32),
            ("Inter-Regular.ttf", 32),
            ("Inter-Medium.ttf", 24),
            ("Inter-SemiBold.ttf", 20),
            ("Inter-Italic.ttf", 32),
            ("Inter-SemiBold.ttf", 24),
        ):
            _shot_font(name, size)
    except Exception as exc:
        _log(f"[screenshot] font preload failed: {exc}")


def _shot_clock(hour: int, minute: int, mer: str):
    minute = max(0, min(59, int(minute or 0)))
    hour = int(hour)
    mer = (mer or "").upper().replace(".", "")
    if mer in ("AM", "PM"):
        if hour == 0:
            hour, mer = 12, "AM"
        elif hour > 12:
            hour -= 12
            mer = "PM"
    elif hour == 0:
        hour, mer = 12, "AM"
    elif 1 <= hour <= 11:
        mer = "AM"
    elif hour == 12:
        mer = "PM"
    elif 13 <= hour <= 23:
        hour -= 12
        mer = "PM"
    else:
        return None
    return f"{hour}:{minute:02d} {mer}"


def _shot_time(raw: str, period: str = "") -> str:
    text = (raw or "").strip()
    if not text:
        return "12:00 AM"
    chosen = "" if _re.search(r"[AaPp]\.?[Mm]\.?", text) else (period or "").upper()
    prefix = ""
    body = text
    low = text.lower()
    if low.startswith("today at "):
        prefix, body = "Today at ", text[9:].strip()
    elif low.startswith("yesterday at "):
        prefix, body = "Yesterday at ", text[13:].strip()
    match = _re.search(r"(\d{1,2}):(\d{2})(?::\d{2})?\s*([AaPp]\.?[Mm]\.?)?", body)
    if match:
        clock = _shot_clock(int(match.group(1)), int(match.group(2) or 0), match.group(3) or chosen)
    else:
        match = _re.search(r"\b(\d{1,2})\s*([AaPp]\.?[Mm]\.?)\b", body)
        clock = _shot_clock(int(match.group(1)), 0, match.group(2)) if match else None
        if clock is None and "/" not in body and not _re.search(r"\d{4}", body):
            match = _re.search(r"\b(\d{1,2})\b", body)
            clock = _shot_clock(int(match.group(1)), 0, chosen) if match else None
    if not match or not clock:
        return text
    replaced = f"{body[:match.start()]}{clock}{body[match.end():]}"
    replaced = " ".join(replaced.split())
    if prefix:
        return f"{prefix}{replaced}"
    if "/" in text or _re.search(r"\d{4}", text):
        return replaced
    return replaced


def _shot_wrap(text: str, font, width: int):
    lines = []
    for para in text.split("\n"):
        if para == "":
            lines.append("")
            continue
        current = ""
        for word in para.split(" "):
            trial = word if not current else f"{current} {word}"
            if font.getlength(trial) <= width:
                current = trial
                continue
            if current:
                lines.append(current)
            if font.getlength(word) <= width:
                current = word
                continue
            chunk = ""
            for char in word:
                if font.getlength(chunk + char) <= width:
                    chunk += char
                else:
                    lines.append(chunk)
                    chunk = char
            current = chunk
        lines.append(current)
    return lines or [""]


def _shot_token_color(token: str):
    low = token.lower()
    if low.startswith("http://") or low.startswith("https://") or low.startswith("www."):
        return (0, 168, 252, 255)
    if token.startswith("@") or token.startswith("<@"):
        return (201, 205, 251, 255)
    return (219, 222, 225, 255)


def _mix_tag(color):
    bg = (49, 51, 56)
    amount = 0.24
    return tuple(int(color[i] * amount + bg[i] * (1 - amount)) for i in range(3)) + (255,)


def _hex_color(value):
    if not isinstance(value, str):
        return None
    raw = value.strip().lstrip("#")
    if len(raw) != 6:
        return None
    try:
        return tuple(int(raw[i : i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return None


def _sample_color(raw):
    from PIL import Image

    image = Image.open(_io.BytesIO(raw)).convert("RGBA").resize((12, 12))
    pixels = [pixel[:3] for pixel in image.getdata() if pixel[3] > 80]
    if not pixels:
        return None
    red = sum(pixel[0] for pixel in pixels) // len(pixels)
    green = sum(pixel[1] for pixel in pixels) // len(pixels)
    blue = sum(pixel[2] for pixel in pixels) // len(pixels)
    if red + green + blue < 90:
        return None
    return (red, green, blue)


async def _shot_tag(user):
    cached = _SHOT_TAGS.get(user.id)
    now = asyncio.get_running_loop().time()
    if cached and now - cached[0] < 900:
        return cached[1], cached[2], cached[3]
    tag = None
    icon = None
    color = None
    try:
        data = await asyncio.wait_for(user._state.http.get_user(user.id), timeout=2)
        guild = data.get("primary_guild") or {}
        if guild.get("identity_enabled") is True and str(guild.get("tag") or "").strip():
            tag = str(guild["tag"])[:4]
            guild_id = guild.get("identity_guild_id")
            badge = guild.get("badge")
            if guild_id and badge:
                for path in ("guild-tag-badges", "clan-badges"):
                    url = f"https://cdn.discordapp.com/{path}/{guild_id}/{badge}.png?size=64"
                    async with user._state.http.session.get(url) as resp:
                        if resp.status == 200:
                            icon = await resp.read()
                            break
            if guild_id:
                try:
                    route = discord.http.Route("GET", "/guilds/{guild_id}/profile", guild_id=int(guild_id))
                    profile = await user._state.http.request(route)
                    color = _hex_color(profile.get("badge_color_primary") or profile.get("tag_color"))
                    if color is None:
                        for value in profile.values():
                            if isinstance(value, dict):
                                color = _hex_color(value.get("badge_color_primary") or value.get("tag_color"))
                                if color:
                                    break
                except Exception as exc:
                    _log(f"[screenshot] tag color {type(exc).__name__}")
            if color is None and icon:
                color = _sample_color(icon)
    except Exception as exc:
        _log(f"[screenshot] tag {exc}")
    _SHOT_TAGS[user.id] = (now, tag, icon, color)
    if len(_SHOT_TAGS) > 300:
        _SHOT_TAGS.pop(next(iter(_SHOT_TAGS)))
    return tag, icon, color


_SHOT_MARK = _re.compile(
    r"\*\*\*(.+?)\*\*\*|\*\*(.+?)\*\*|__(.+?)__|(?<!\*)\*(?!\*)(.+?)\*(?!\*)|(?<!_)_(?!_)(.+?)_(?!_)|~~(.+?)~~|`([^`\n]+)`|\|\|(.+?)\|\||https?://\S+|www\.\S+|<@!?\d+>|@\S+"
)


def _shot_runs(text: str):
    runs = []
    cursor = 0
    for match in _SHOT_MARK.finditer(text):
        if match.start() > cursor:
            runs.append((text[cursor : match.start()], ""))
        kind = ""
        body = match.group(0)
        groups = (
            (1, "bolditalic"),
            (2, "bold"),
            (3, "bold"),
            (4, "italic"),
            (5, "italic"),
            (6, "strike"),
            (7, "code"),
            (8, "spoiler"),
        )
        for index, name in groups:
            if match.group(index) is not None:
                kind = name
                body = match.group(index)
                break
        if not kind:
            low = body.lower()
            kind = "link" if low.startswith("http") or low.startswith("www.") else "mention"
        runs.append((body, kind))
        cursor = match.end()
    if cursor < len(text):
        runs.append((text[cursor:], ""))
    return runs or [("", "")]


def _shot_style_font(kind: str, scale: int):
    if kind in ("bold", "bolditalic"):
        return _shot_font("Inter-SemiBold.ttf", 16 * scale)
    if kind == "italic":
        return _shot_font("Inter-Italic.ttf", 16 * scale)
    if kind == "code":
        return _shot_font("Inter-Regular.ttf", 14 * scale)
    return _shot_font("Inter-Regular.ttf", 16 * scale)


def _shot_styled_lines(text: str, scale: int, max_w: int):
    lines = []
    line = []
    width = 0
    for raw, kind in _shot_runs(text):
        pieces = _re.split(r"(\n)", raw)
        for piece in pieces:
            if piece == "":
                continue
            if piece == "\n":
                lines.append(line)
                line = []
                width = 0
                continue
            font = _shot_style_font(kind, scale)
            pad = 6 * scale if kind in ("code", "spoiler", "mention") else 0
            bits = _re.findall(r"\s+|\S+", piece)
            for bit in bits:
                bit_w = _mix_width(font, bit) + (pad if bit.strip() else 0)
                if width + bit_w > max_w and line and not bit.isspace():
                    lines.append(line)
                    line = []
                    width = 0
                if bit.isspace() and not line:
                    continue
                line.append((bit, kind))
                width += bit_w
    if line or not lines:
        lines.append(line)
    return lines


async def _fake_screenshot(user: discord.abc.User, text: str, when: str, period: str = "") -> bytes:
    from PIL import Image, ImageDraw

    scale = 2
    name_font = _shot_font("Inter-Medium.ttf", 16 * scale)
    body_font = _shot_font("Inter-Regular.ttf", 16 * scale)
    time_font = _shot_font("Inter-Medium.ttf", 12 * scale)
    badge_font = _shot_font("Inter-SemiBold.ttf", 10 * scale)
    tag_font = _shot_font("Inter-SemiBold.ttf", 12 * scale)
    if isinstance(user, discord.Member):
        label = user.display_name
    else:
        label = getattr(user, "global_name", None) or getattr(user, "name", None) or str(user)
    tag_text, tag_raw, tag_color = await _shot_tag(user)
    stamp = _shot_time(when, period)
    body = text.replace("\\n", "\n").strip()[:2000]
    max_w = 260 * scale
    styled = _shot_styled_lines(body, scale, max_w)
    avatar_size = 40 * scale
    pad_x = 16 * scale
    gap = 16 * scale
    top = 4 * scale
    line_h = 22 * scale
    name_w = _mix_width(name_font, label)
    time_w = time_font.getlength(stamp)
    is_bot = bool(getattr(user, "bot", False))
    badge_w = int(badge_font.getlength("APP") + 8 * scale) if is_bot else 0
    badge_gap = 4 * scale if is_bot else 0
    tag_w = 0
    tag_icon_size = 12 * scale
    if tag_text:
        icon_slot = tag_icon_size + 3 * scale if tag_raw else 0
        tag_w = int(3 * scale + icon_slot + _mix_width(tag_font, tag_text) + 4 * scale)
    text_w = 0
    for styled_line in styled:
        used = 0
        for bit, kind in styled_line:
            used += _mix_width(_shot_style_font(kind, scale), bit)
            if kind in ("code", "spoiler", "mention") and bit.strip():
                used += 6 * scale
        text_w = max(text_w, used)
    content_w = max(int(name_w + (4 * scale if tag_w else 0) + tag_w + badge_gap + badge_w + 6 * scale + time_w), int(text_w))
    width = pad_x + avatar_size + gap + content_w + 12 * scale
    height = top + max(avatar_size, line_h + line_h * max(1, len(styled))) + 6 * scale
    image = Image.new("RGBA", (width, height), (41, 44, 51, 255))
    draw = ImageDraw.Draw(image)
    try:
        cached = _SHOT_AVATARS.get(user.id)
        now = asyncio.get_running_loop().time()
        if cached and now - cached[0] < 900:
            raw = cached[1]
        else:
            raw = await asyncio.wait_for(user.display_avatar.replace(size=128).read(), timeout=2)
            _SHOT_AVATARS[user.id] = (now, raw)
            if len(_SHOT_AVATARS) > 300:
                _SHOT_AVATARS.pop(next(iter(_SHOT_AVATARS)))
        avatar = Image.open(_io.BytesIO(raw)).convert("RGBA").resize((avatar_size, avatar_size), Image.Resampling.LANCZOS)
    except Exception:
        avatar = Image.new("RGBA", (avatar_size, avatar_size), (88, 101, 242, 255))
        letter = (label or "?")[:1].upper()
        box = ImageDraw.Draw(avatar).textbbox((0, 0), letter, font=name_font)
        ImageDraw.Draw(avatar).text(
            ((avatar_size - (box[2] - box[0])) / 2, (avatar_size - (box[3] - box[1])) / 2 - 2 * scale),
            letter,
            font=name_font,
            fill=(255, 255, 255, 255),
        )
    mask = Image.new("L", (avatar_size, avatar_size), 0)
    ImageDraw.Draw(mask).ellipse((1, 1, avatar_size - 2, avatar_size - 2), fill=255)
    image.paste(avatar, (pad_x, top + scale), mask)
    text_x = pad_x + avatar_size + gap
    name_color = (242, 243, 245, 255)
    color = getattr(user, "color", None)
    if color is not None and getattr(color, "value", 0):
        name_color = color.to_rgb() + (255,)
    ascent, _descent = name_font.getmetrics()
    baseline = top + ascent
    cursor = _draw_mix(draw, text_x, baseline, label, name_font, name_color)
    if tag_text:
        cursor += 4 * scale
        chip_h = 16 * scale
        ink = name_font.getbbox(label or "A")
        ink_top = baseline + ink[1]
        ink_h = max(1, ink[3] - ink[1])
        chip_y = ink_top + (ink_h - chip_h) / 2
        draw.rounded_rectangle(
            (cursor, chip_y, cursor + tag_w, chip_y + chip_h),
            radius=4 * scale,
            fill=(78, 80, 88, 255),
        )
        inner = cursor + 3 * scale
        if tag_raw:
            icon = Image.open(_io.BytesIO(tag_raw)).convert("RGBA")
            bounds = icon.getchannel("A").getbbox()
            if bounds:
                icon = icon.crop(bounds)
            icon = icon.resize((tag_icon_size, tag_icon_size), Image.Resampling.LANCZOS)
            icon_y = int(chip_y + (chip_h - tag_icon_size) / 2)
            image.paste(icon, (int(inner), icon_y), icon)
            inner += tag_icon_size + 3 * scale
        _draw_mix(draw, inner, chip_y + chip_h / 2, tag_text, tag_font, (255, 255, 255, 255), anchor="lm")
        cursor += tag_w
    if is_bot:
        badge_h = 16 * scale
        badge_y = baseline - badge_h + 2 * scale
        bx = cursor + badge_gap
        draw.rounded_rectangle((bx, badge_y, bx + badge_w, badge_y + badge_h), radius=3 * scale, fill=(88, 101, 242, 255))
        draw.text((bx + badge_w / 2, badge_y + badge_h / 2), "APP", font=badge_font, fill=(255, 255, 255, 255), anchor="mm")
        cursor = bx + badge_w
    draw.text((cursor + 4 * scale, baseline), stamp, font=time_font, fill=(148, 155, 164, 255), anchor="ls")
    y = top + line_h
    normal = (219, 222, 225, 255)
    link_c = (0, 168, 252, 255)
    mention_c = (201, 205, 251, 255)
    for styled_line in styled:
        x = text_x
        if not styled_line:
            y += line_h
            continue
        for bit, kind in styled_line:
            font = _shot_style_font(kind, scale)
            fill = link_c if kind == "link" else mention_c if kind == "mention" else normal
            if kind == "spoiler":
                fill = (32, 34, 37, 255)
            if kind in ("code", "spoiler", "mention") and bit.strip():
                pad = 3 * scale
                chip_w = _mix_width(font, bit) + pad * 2
                chip_h = 18 * scale
                chip_bg = (32, 34, 37, 255) if kind == "spoiler" else (61, 66, 112, 255) if kind == "mention" else (43, 45, 49, 255)
                draw.rounded_rectangle((x, y + 2 * scale, x + chip_w, y + 2 * scale + chip_h), radius=3 * scale, fill=chip_bg)
                _draw_mix(draw, x + pad, y + (2 * scale if kind == "code" else 0), bit, font, fill, anchor="lt")
                if kind == "strike":
                    mid = y + 12 * scale
                    draw.line((x + pad, mid, x + chip_w - pad, mid), fill=fill, width=max(1, scale // 2))
                x += chip_w
                continue
            _draw_mix(draw, x, y, bit, font, fill, anchor="lt")
            bit_w = _mix_width(font, bit)
            if kind == "link" and bit.strip():
                draw.line((x, y + 18 * scale, x + bit_w, y + 18 * scale), fill=fill, width=max(1, scale // 2))
            if kind == "strike":
                mid = y + 11 * scale
                draw.line((x, mid, x + bit_w, mid), fill=fill, width=max(1, scale // 2))
            x += bit_w
        y += line_h
    out = _io.BytesIO()
    image.convert("RGB").save(out, format="PNG", compress_level=1)
    return out.getvalue()


@tree.command(name="fakescreenshot", description="Send a message that looks like that person. Only you can see it.")
@app_commands.describe(
    user="The person the message looks like it is from.",
    text="What the message says. Type \\n for a new line.",
)
async def fakescreenshot_cmd(
    interaction: discord.Interaction,
    user: discord.User,
    text: str,
):
    body = text.replace("\\n", "\n").strip()
    if not body:
        await interaction.response.send_message("Type the message.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    from datetime import datetime
    from zoneinfo import ZoneInfo

    now = datetime.now(ZoneInfo("America/New_York"))
    hour = now.strftime("%I").lstrip("0") or "12"
    stamp = f"{hour}:{now.minute:02d} {now.strftime('%p')}"
    try:
        png = await _fake_screenshot(user, body, stamp, "")
    except Exception as exc:
        _log(f"[screenshot] {exc}")
        await interaction.followup.send("Couldn't make that message.", ephemeral=True)
        return
    await interaction.followup.send(file=discord.File(_io.BytesIO(png), filename="message.png"), ephemeral=True)


@tree.command(name="fakeip", description="Show a fake network lookup. Only you see the person picker.")
async def fakeip_cmd(interaction: discord.Interaction):
    await interaction.response.send_message("Make a selection", view=FakeIpView(), ephemeral=True)


@tree.command(name="dm", description="Send a DM from the bot. If they reply, it comes back to you.")
@app_commands.describe(
    user="The person to message.",
    id="Their user ID, if they are not in the picker.",
    message="What the bot should send. Type \\n for a new line.",
    file="A file to send with the DM.",
)
async def dm_cmd(
    interaction: discord.Interaction,
    message: str,
    user: Optional[discord.User] = None,
    id: Optional[str] = None,
    file: Optional[discord.Attachment] = None,
):
    await interaction.response.defer(ephemeral=True)
    person = await _person(interaction, user, id)
    text = message.replace("\\n", "\n").strip()
    if person is None:
        await interaction.followup.send("Pick a person or paste their ID.", ephemeral=True)
        return
    if person.bot or person.id == interaction.user.id:
        await interaction.followup.send("Pick someone else.", ephemeral=True)
        return
    attachment = await _file_from(file) if file is not None else None
    await _deliver_dm(interaction, str(person.id), text, attachment)


@tree.command(name="dmreply", description="Pick someone from the DM list and send them a reply.")
async def dmreply_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    store = await _hub()
    outbound, inbound = _people(store)
    people = list({uid: row for uid, row in outbound + inbound}.items())
    if not people:
        await interaction.followup.send("No DMs yet.", ephemeral=True)
        return
    view = discord.ui.View(timeout=300)
    view.add_item(PersonPick(people[:25], "Make a selection", "dmreply:pick"))
    await interaction.followup.send("Make a selection", view=view, ephemeral=True)


@tree.command(name="dmlist", description="See everyone the bot has DMed, and everyone who has DMed the bot.")
async def dmlist_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    store = await _hub()
    outbound, inbound = _people(store)
    people = {uid: row for uid, row in outbound + inbound}
    if not people:
        await interaction.followup.send("No DMs yet.", ephemeral=True)
        return
    embed = discord.Embed(title="DM list", description="Make a selection.", color=0x5865F2)
    embed.set_footer(text=f"{len(people)} people")
    await interaction.followup.send("Make a selection", embed=embed, view=_dmlist_view(store), ephemeral=True)


@tree.command(name="inbox", description="Choose who gets a copy when someone messages the bot.")
@app_commands.describe(enabled="Turn it on or off. Leave empty to see if it is on.")
async def inbox_cmd(interaction: discord.Interaction, enabled: Optional[bool] = None):
    await interaction.response.defer(ephemeral=True)
    store = await _hub()
    mine = str(store.get("inbox")) == str(interaction.user.id)
    if enabled is None:
        embed = discord.Embed(title="Inbox", color=0x5865F2 if mine else 0x99AAB5)
        embed.description = "On. Anyone who DMs the bot is sent to you." if mine else "Off. Turn it on to get their messages."
        await interaction.followup.send(embed=embed, ephemeral=True)
        return
    if enabled:
        store["inbox"] = str(interaction.user.id)
        await _save_store()
        embed = discord.Embed(title="Inbox on", description="I'll DM you when someone messages the bot, with a Reply button.", color=0x34C759)
        await interaction.followup.send(embed=embed, ephemeral=True)
        return
    if not mine:
        await interaction.followup.send("Inbox isn't pointed at you.", ephemeral=True)
        return
    store["inbox"] = None
    await _save_store()
    await interaction.followup.send(embed=discord.Embed(title="Inbox off", color=0xED4245), ephemeral=True)


@client.event
async def on_message(message: discord.Message):
    if message.guild is not None or message.author.bot:
        return
    store = await _hub()
    text = (message.content or "").strip()
    files = [item.url for item in message.attachments]
    if files:
        text = (text + "\n" + "\n".join(files)).strip()
    if not text:
        text = "(empty message)"
    await _remember(message.author, text, "in")
    convo = (store.get("convos") or {}).get(str(message.author.id)) or {"owner": None, "log": []}
    owner_id = str(convo.get("owner") or store.get("inbox") or "1387643893641777244")
    if owner_id == str(message.author.id):
        return
    if str(convo.get("owner") or "") != owner_id:
        convo["owner"] = owner_id
        store["convos"][str(message.author.id)] = convo
        if not store.get("inbox"):
            store["inbox"] = owner_id
        await _save_store()
    try:
        owner = await client.fetch_user(int(owner_id))
        embed = discord.Embed(description=text[:4000], color=0x5865F2, timestamp=datetime.now(timezone.utc))
        embed.set_author(name=str(message.author), icon_url=message.author.display_avatar.url)
        embed.set_thumbnail(url=message.author.display_avatar.url)
        embed.add_field(name="User", value=f"{message.author}\n`{message.author.id}`", inline=True)
        embed.add_field(name="When", value=f"<t:{int(_time.time())}:F>", inline=True)
        embed.set_footer(text="Tap Reply. It goes to this person only.")
        view = discord.ui.View(timeout=None)
        view.add_item(ReplyPerson(message.author.id, str(message.author)))
        await owner.send(embed=embed, view=view)
    except Exception as exc:
        _log(f"[inbox] {exc}")



# ============= EXTRA COMMANDS =============
_EIGHT = (
    "Yes.", "No.", "Ask again later.", "It is certain.", "Don't count on it.",
    "Signs point to yes.", "My reply is no.", "Without a doubt.", "Very doubtful.",
    "Yes, definitely.", "Better not tell you now.", "Outlook good.", "Concentrate and ask again.",
    "You may rely on it.", "Outlook not so good.",
)
_ROASTS = (
    "Your secrets are safe with me. I never even listen when you tell me them.",
    "You have something on your chin. No, the third one down.",
    "If I wanted to kill myself I'd climb your ego and jump to your IQ.",
    "You bring everyone so much joy. When you leave the room.",
    "I'd agree with you but then we'd both be wrong.",
    "You are the reason the gene pool needs a lifeguard.",
    "Somewhere a village is missing its idiot.",
    "I would roast you but my mom said I am not allowed to burn trash.",
    "You have the perfect face for radio.",
    "I am not saying you are stupid. I am just saying you have bad luck thinking.",
    "You look like you peaked in a tutorial.",
    "Even your mirror asks for a different angle.",
    "You type like autocorrect gave up.",
    "I bet your password is the word password.",
    "You have main character energy. The one who dies in the first scene.",
)
_COMPLIMENTS = (
    "You make rooms feel easier to be in.",
    "Your timing is better than you think.",
    "People remember how you made them feel, and you do that well.",
    "You are sharper than you give yourself credit for.",
    "You have a good eye. It shows.",
    "You are the kind of person people text when it actually matters.",
    "You wear confidence better than most people wear clothes.",
    "Your laugh does more work than most speeches.",
    "You are hard to forget, in a good way.",
    "You make ordinary stuff feel like a plan.",
)
_JOKES = (
    "I told my computer I needed a break. It said no problem, it crashes all the time.",
    "Why do programmers prefer dark mode? Because light attracts bugs.",
    "I asked the dog what is two minus two. He said nothing.",
    "Parallel lines have so much in common. It is a shame they will never meet.",
    "I used to hate facial hair, but then it grew on me.",
    "Why did the scarecrow win an award? He was outstanding in his field.",
    "I have a joke about construction, but I am still working on it.",
    "Why don't eggs tell jokes? They would crack each other up.",
    "I am reading a book about anti-gravity. It is impossible to put down.",
    "Why did the math book look sad? It had too many problems.",
)
_WYRS = (
    ("Know every language", "Play every instrument"),
    ("Never use a phone again", "Never use a computer again"),
    ("Always be 10 minutes late", "Always be 2 hours early"),
    ("Have no internet for a year", "Have no music for a year"),
    ("Live without AC", "Live without heat"),
    ("Only whisper", "Only yell"),
    ("Be famous and broke", "Be rich and unknown"),
    ("Replay one day forever", "Skip the next year"),
    ("Never lose", "Never win"),
    ("Talk to animals", "Talk to the past version of you"),
)
_FORTUNES = (
    "A small risk today saves you a bigger one later.",
    "Someone you have not talked to is about to be useful.",
    "Stop rewriting the plan. Send it.",
    "The thing you are avoiding is shorter than you think.",
    "Do the boring part first. The rest gets easy.",
    "You are closer than the last time you checked.",
    "Leave one thing unfinished on purpose. Finish the one that matters.",
    "A quiet hour tonight pays you back tomorrow.",
    "Say the short version. They already know the long one.",
    "Check the detail everyone else skipped.",
)


def _who(user: discord.abc.User) -> str:
    return " ".join(str(getattr(user, "display_name", None) or user).split()) or str(user)


def _pick_channel(interaction: discord.Interaction):
    raw = _opt(interaction, "channel") or interaction.channel_id
    digits = _re.sub(r"\D", "", str(raw or ""))
    return int(digits) if digits else interaction.channel_id


async def _preview(interaction: discord.Interaction, text: str, times: int = 1):
    body = (text or "").replace("\\n", "\n").strip()
    if not body:
        await interaction.response.send_message("Type something.", ephemeral=True)
        return
    if interaction.response.is_done():
        send = interaction.followup.send
    else:
        await interaction.response.defer(ephemeral=True)
        send = interaction.followup.send
    view = SaySend(body[:2000], None, None, _pick_channel(interaction), times)
    view.owner_id = interaction.user.id
    view.token = interaction.token
    payload = {"content": body[:2000], "view": view, "ephemeral": True}
    if times > 1:
        payload["embed"] = discord.Embed(
            description=f"Posts this {times} times. Only you can see this. Press Start. Stop cancels.",
            color=0xED4245,
        )
    await send(**payload)


def _nuke_log() -> str:
    names = ["general", "chat", "memes", "media", "staff", "bots", "commands", "vc", "spoilers", "off-topic"]
    picked = _random.sample(names, 6)
    lines = ["**Nuke complete**", ""]
    for name in picked:
        lines.append(f"Deleted #{name}")
    lines.append(f"Banned {_random.randint(20, 240)} members")
    lines.append(f"Roles removed {_random.randint(4, 30)}")
    lines.append("Audit log cleared")
    return "\n".join(lines)


def _mock_text(text: str) -> str:
    out = []
    upper = False
    for char in text:
        if char.isalpha():
            out.append(char.upper() if upper else char.lower())
            upper = not upper
        else:
            out.append(char)
    return "".join(out)


def _emoji_text(text: str) -> str:
    parts = []
    for char in text.lower():
        if "a" <= char <= "z":
            parts.append(chr(0x1F1E6 + ord(char) - 97))
        elif char == " ":
            parts.append("  ")
        else:
            parts.append(char)
    return " ".join(parts) if parts else text


@tree.command(name="eightball", description="Ask a yes or no question. Only you see the answer.")
@app_commands.describe(question="The question.")
async def eightball_cmd(interaction: discord.Interaction, question: str):
    embed = discord.Embed(title="8 ball", description=_random.choice(_EIGHT), color=0x5865F2)
    embed.add_field(name="Question", value=question[:1024])
    await interaction.response.send_message(embed=embed, ephemeral=True)


@tree.command(name="roast", description="Get a roast for someone. Only you see it.")
@app_commands.describe(user="The person to roast.")
async def roast_cmd(interaction: discord.Interaction, user: discord.User):
    embed = discord.Embed(description=f"**{_who(user)}**\n{_random.choice(_ROASTS)}", color=0xED4245)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@tree.command(name="rate", description="Rate anything from 0 to 100. Only you see it.")
@app_commands.describe(thing="What to rate.")
async def rate_cmd(interaction: discord.Interaction, thing: str):
    score = sum(ord(char) for char in thing.lower()) % 101
    embed = discord.Embed(title=f"{score}/100", description=thing[:1000], color=0xFEE75C)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@tree.command(name="ship", description="See how well two people match. Only you see it.")
@app_commands.describe(first="The first person.", second="The second person.")
async def ship_cmd(interaction: discord.Interaction, first: discord.User, second: discord.User):
    score = (first.id + second.id) % 101
    bar = "█" * (score // 10) + "░" * (10 - score // 10)
    embed = discord.Embed(title=f"{score}%", description=f"{_who(first)} + {_who(second)}\n{bar}", color=0xEB459E)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@tree.command(name="coinflip", description="Flip a coin. Only you see it.")
async def coinflip_cmd(interaction: discord.Interaction):
    await interaction.response.send_message(_random.choice(("Heads", "Tails")), ephemeral=True)


@tree.command(name="rps", description="Play rock, paper, scissors against the bot. Only you see it.")
@app_commands.describe(move="Your move.")
@app_commands.choices(move=[
    app_commands.Choice(name="Rock", value="rock"),
    app_commands.Choice(name="Paper", value="paper"),
    app_commands.Choice(name="Scissors", value="scissors"),
])
async def rps_cmd(interaction: discord.Interaction, move: str):
    bot = _random.choice(("rock", "paper", "scissors"))
    beats = {"rock": "scissors", "paper": "rock", "scissors": "paper"}
    if move == bot:
        result = "Tie."
    elif beats[move] == bot:
        result = "You win."
    else:
        result = "You lose."
    await interaction.response.send_message(f"You: {move}\nBot: {bot}\n{result}", ephemeral=True)


@tree.command(name="joke", description="Get a joke. Only you see it.")
async def joke_cmd(interaction: discord.Interaction):
    await interaction.response.send_message(_random.choice(_JOKES), ephemeral=True)


@tree.command(name="compliment", description="Get a compliment for someone. Only you see it.")
@app_commands.describe(user="The person.")
async def compliment_cmd(interaction: discord.Interaction, user: discord.User):
    embed = discord.Embed(description=f"**{_who(user)}**\n{_random.choice(_COMPLIMENTS)}", color=0x57F287)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@tree.command(name="wyr", description="Would you rather. Only you see it.")
async def wyr_cmd(interaction: discord.Interaction):
    left, right = _random.choice(_WYRS)
    embed = discord.Embed(title="Would you rather", description=f"**A.** {left}\n**B.** {right}", color=0x5865F2)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@tree.command(name="fortune", description="Get a short fortune. Only you see it.")
async def fortune_cmd(interaction: discord.Interaction):
    await interaction.response.send_message(_random.choice(_FORTUNES), ephemeral=True)


@tree.command(name="fakeban", description="Preview a ban message. Only you see it until you press Send.")
@app_commands.describe(user="The person it looks like got banned.", reason="The reason shown on the message.")
async def fakeban_cmd(interaction: discord.Interaction, user: discord.User, reason: str):
    text = f"**{_who(user)} was banned.**\nReason: {reason.strip()[:300]}"
    await _preview(interaction, text)


@tree.command(name="ghostping", description="Ping someone, then delete it. They get the ping. The message does not stay.")
@app_commands.describe(user="The person to ping.")
async def ghostping_cmd(interaction: discord.Interaction, user: discord.User):
    if user.id == interaction.client.user.id:
        await interaction.response.send_message("Pick someone else.", ephemeral=True)
        return
    await interaction.response.send_message(
        user.mention,
        allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
    )
    await asyncio.sleep(0.4)
    try:
        await interaction.delete_original_response()
    except Exception as exc:
        _log(f"[ghostping] {exc}")
    await interaction.followup.send("Ghost ping sent. Only you can see this.", ephemeral=True)


@tree.command(name="flood", description="Preview your text, then post it more than once. Press Start to send. Stop cancels.")
@app_commands.describe(message="The text to repeat.", amount="How many times. From 2 to 10.")
async def flood_cmd(
    interaction: discord.Interaction,
    message: str,
    amount: app_commands.Range[int, 2, 10],
):
    await _preview(interaction, message, int(amount))


@tree.command(name="fakenuke", description="Preview a fake wipe log. Nothing is deleted. Only you see it until you press Send.")
async def fakenuke_cmd(interaction: discord.Interaction):
    await _preview(interaction, _nuke_log())


@tree.command(name="fakemute", description="Preview a timeout message. Only you see it until you press Send.")
@app_commands.describe(user="The person it looks like got timed out.", length="How long it says. Example: 10 minutes.")
async def fakemute_cmd(interaction: discord.Interaction, user: discord.User, length: str):
    text = f"**{_who(user)} was timed out.**\nLength: {length.strip()[:100]}"
    await _preview(interaction, text)


@tree.command(name="fakeannounce", description="Preview an announcement. Only you see it until you press Send.")
@app_commands.describe(title="The title.", message="The announcement.")
async def fakeannounce_cmd(interaction: discord.Interaction, title: str, message: str):
    text = f"**{title.strip()[:120]}**\n{message.strip()[:1800]}"
    await _preview(interaction, text)


@tree.command(name="spoof", description="Preview text that looks like a system note. Only you see it until you press Send.")
@app_commands.describe(message="The note.")
async def spoof_cmd(interaction: discord.Interaction, message: str):
    await _preview(interaction, f"System\n{message.strip()[:1900]}")


@tree.command(name="choose", description="Pick one option. Separate them with commas. Only you see it.")
@app_commands.describe(options="The choices, separated by commas.")
async def choose_cmd(interaction: discord.Interaction, options: str):
    items = [part.strip() for part in options.split(",") if part.strip()]
    if len(items) < 2:
        await interaction.response.send_message("Give at least two choices, separated by commas.", ephemeral=True)
        return
    await interaction.response.send_message(_random.choice(items)[:2000], ephemeral=True)


@tree.command(name="mock", description="Preview mocking text. Only you see it until you press Send.")
@app_commands.describe(message="The text to mock.")
async def mock_cmd(interaction: discord.Interaction, message: str):
    await _preview(interaction, _mock_text(message)[:2000])


@tree.command(name="reverse", description="Preview the text backwards. Only you see it until you press Send.")
@app_commands.describe(message="The text.")
async def reverse_cmd(interaction: discord.Interaction, message: str):
    await _preview(interaction, message.strip()[::-1][:2000])


@tree.command(name="emojify", description="Preview text as letter emojis. Only you see it until you press Send.")
@app_commands.describe(message="The text. Letters become emojis.")
async def emojify_cmd(interaction: discord.Interaction, message: str):
    await _preview(interaction, _emoji_text(message)[:2000])


@tree.command(name="password", description="Make a random password. Only you see it.")
@app_commands.describe(length="How many characters. From 8 to 64. Leave empty for 20.")
async def password_cmd(interaction: discord.Interaction, length: Optional[app_commands.Range[int, 8, 64]] = None):
    import secrets
    import string
    size = int(length or 20)
    alphabet = string.ascii_letters + string.digits
    await interaction.response.send_message(f"`{''.join(secrets.choice(alphabet) for _ in range(size))}`", ephemeral=True)


@tree.command(name="stamp", description="Copy Discord time tags for right now. Only you see them.")
async def stamp_cmd(interaction: discord.Interaction):
    unix = int(datetime.now(timezone.utc).timestamp())
    lines = [
        f"Short time: `<t:{unix}:t>`",
        f"Long time: `<t:{unix}:T>`",
        f"Short date: `<t:{unix}:d>`",
        f"Long date: `<t:{unix}:D>`",
        f"Date and time: `<t:{unix}:f>`",
        f"Relative: `<t:{unix}:R>`",
    ]
    await interaction.response.send_message("\n".join(lines), ephemeral=True)


async def _send_pfp(interaction: discord.Interaction, user: discord.abc.User):
    embed = discord.Embed(title=_who(user), color=0x5865F2)
    embed.set_image(url=user.display_avatar.replace(size=512).url)
    embed.add_field(name="User ID", value=f"`{user.id}`")
    await interaction.response.send_message(embed=embed, ephemeral=True)


@tree.command(name="pfp", description="Show someone's profile picture. Only you see it.")
@app_commands.describe(user="The person. Leave empty to use yourself.")
async def pfp_cmd(interaction: discord.Interaction, user: Optional[discord.User] = None):
    await _send_pfp(interaction, user or interaction.user)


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
        row = {
            "name": channel.name,
            "type": kind,
            "category": channel.category.name if channel.category else None,
            "position": channel.position,
            "topic": (getattr(channel, "topic", None) or "")[:1000],
            "nsfw": bool(getattr(channel, "is_nsfw", lambda: False)()),
            "slowmode": int(getattr(channel, "slowmode_delay", 0) or 0),
            "overwrites": overwrites[:30],
        }
        channels.append(row)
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
    import uuid as _uuid
    doc["id"] = str(_uuid.uuid4())
    doc["by"] = str(interaction.user.id)
    await db.vault_backups.insert_one(doc)
    saved = await db.vault_backups.find({"guild_id": str(interaction.guild.id)}, {"_id": 0, "id": 1, "created_at": 1}).sort("created_at", -1).to_list(20)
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


VAULT_PUBLIC = "https://mod-ctrl-backend.onrender.com"
VAULT_REDIRECT = f"{VAULT_PUBLIC}/vault/callback"
_PULLS = set()


async def _vault_secret() -> str:
    env = os.environ.get("DISCORD_CLIENT_SECRET", "").strip()
    if env:
        return env
    doc = await db.bot_config.find_one({}, {"_id": 0, "discord_client_secret": 1})
    return ((doc or {}).get("discord_client_secret") or "").strip()


def _vault_link(guild_id) -> str:
    return f"{VAULT_PUBLIC}/vault/go?guild={guild_id}"


async def _post_verify_link(channel, guild_id):
    embed = discord.Embed(
        title="Verify",
        description="Press Verify, then press Authorize.\nThat is what lets the bot add you back later.",
        color=0x57F287,
    )
    view = discord.ui.View()
    view.add_item(discord.ui.Button(label="Verify", url=_vault_link(guild_id)))
    await channel.send(embed=embed, view=view)


async def _refresh_join_token(http, row: dict, secret: str):
    refresh = row.get("refresh_token") or ""
    access = row.get("access_token") or ""
    expires = float(row.get("expires_at") or 0)
    if access and expires > datetime.now(timezone.utc).timestamp():
        return access, refresh
    if not refresh or not APP_ID or not secret:
        return "", refresh
    tok = await http.post(
        "https://discord.com/api/v10/oauth2/token",
        data={
            "client_id": str(APP_ID),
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
        f"`{VAULT_REDIRECT}`\n"
        "Then use /vault verify in the channel.",
        ephemeral=True,
    )


@vault_group.command(name="verify", description="Set the verified role and post the Authorize link in this channel.")
@app_commands.describe(role="The role people get after they press Authorize.")
async def vault_verify_cmd(interaction: discord.Interaction, role: discord.Role):
    if interaction.guild is None or not _vault_staff(interaction):
        await interaction.response.send_message("You need Manage Server.", ephemeral=True)
        return
    if role.managed or role.is_default():
        await interaction.response.send_message("Pick a normal role.", ephemeral=True)
        return
    secret = await _vault_secret()
    if not secret:
        await interaction.response.send_message(
            "Save the client secret first with /vault secret.\n"
            f"Then add this redirect in the Developer Portal:\n`{VAULT_REDIRECT}`",
            ephemeral=True,
        )
        return
    await db.vault_settings.update_one(
        {"guild_id": str(interaction.guild.id)},
        {"$set": {"role_id": str(role.id), "channel_id": str(interaction.channel_id)}},
        upsert=True,
    )
    try:
        await _post_verify_link(interaction.channel, interaction.guild.id)
    except discord.Forbidden:
        await interaction.response.send_message("I need Send Messages in this channel, and the bot has to be in the server.", ephemeral=True)
        return
    await interaction.response.send_message(
        f"Verify link posted. The role is {role.mention}. People must press Authorize, not just close the page.",
        ephemeral=True,
    )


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
            f"Save the client secret with /vault secret, and add this redirect:\n`{VAULT_REDIRECT}`",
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
    gid = _re.sub(r"\D", "", server_id or "") or str(interaction.guild.id)
    rows = await db.vault_members.find({"guild_id": gid}, {"_id": 0, "name": 1, "user_id": 1, "refresh_token": 1}).sort("at", -1).to_list(20)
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
    await interaction.response.send_message(f"**{count} verified · {ready} can be force-added**\n" + "\n".join(lines) + extra, ephemeral=True)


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
    source = _re.sub(r"\D", "", server_id or "") or str(interaction.guild.id)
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
                    f"https://discord.com/api/v10/guilds/{target}/members/{uid}",
                    json=body,
                    headers={"Authorization": f"Bot {TOKEN}", "Content-Type": "application/json"},
                )
                if result.status_code not in (201, 204) and role_id:
                    result = await http.put(
                        f"https://discord.com/api/v10/guilds/{target}/members/{uid}",
                        json={"access_token": access},
                        headers={"Authorization": f"Bot {TOKEN}", "Content-Type": "application/json"},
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


tree.add_command(vault_group)


# ============= HEARTBEAT =============
async def _heartbeat_loop():
    await client.wait_until_ready()
    while not client.is_closed():
        await _push_runtime()
        await asyncio.sleep(15)


async def main():
    if not TOKEN:
        _log("[fatal] DISCORD_BOT_TOKEN not set")
        sys.exit(2)
    _log(f"[boot] starting Discord bot, app_id={APP_ID}, allowed_role_ids={ALLOWED_ROLE_IDS}")
    _log(f"[home] guild={HOME_GUILD_ID} pull-back=off")
    async with client:
        asyncio.create_task(_heartbeat_loop())
        await client.start(TOKEN)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except discord.LoginFailure as e:
        _log(f"[fatal] login failed — invalid bot token: {e}")
        sys.exit(3)
    except KeyboardInterrupt:
        _log("[stop] keyboard interrupt")
    except Exception as e:
        _log(f"[fatal] {type(e).__name__}: {e}")
        raise
