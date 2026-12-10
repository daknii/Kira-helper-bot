from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING

import discord

if TYPE_CHECKING:
    from database.db import Database

DEFAULT_COLOR = 0x2B2D31
HEX_COLOR_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")


def normalize_hex_color(value: str | None) -> str | None:
    """Valida e normaliza uma cor hex para '#RRGGBB'. Retorna '' se vazio, None se inválido."""
    if not value or not value.strip():
        return ""
    match = HEX_COLOR_RE.match(value.strip())
    if not match:
        return None
    return f"#{match.group(1).upper()}"


def parse_hex_color(value: str | None) -> int | None:
    """Converte uma cor hexadecimal em inteiro, ou retorna DEFAULT_COLOR se vazio."""
    if not value or not value.strip():
        return DEFAULT_COLOR
    match = HEX_COLOR_RE.match(value.strip())
    if not match:
        return None
    return int(match.group(1), 16)


async def is_staff_member(
    db: Database,
    guild: discord.Guild | None,
    member: object,
    *,
    native_perm: str | None = None,
    allow_owner: bool = False,
    config: object | None = None,
) -> bool:
    """Verifica se o membro tem permissão administrativa, permissão nativa opcional ou cargo staff."""
    if guild is None or not isinstance(member, discord.Member):
        return False

    if allow_owner and member.id == guild.owner_id:
        return True

    perms = member.guild_permissions
    if perms.administrator:
        return True

    if native_perm and getattr(perms, native_perm, False):
        return True

    if config is not None:
        staff_ids = db.parse_staff_roles(config["staff_role_ids"])  # type: ignore[index]
    else:
        staff_ids = await db.get_staff_roles(guild.id)

    return bool(staff_ids and any(role.id in staff_ids for role in member.roles))


async def send_log(
    db: Database,
    guild: discord.Guild,
    embed: discord.Embed,
    *,
    config: object | None = None,
) -> bool:
    """Envia um embed de auditoria no canal_logs configurado em guild_config."""
    cfg = config if config is not None else await db.get_guild_config(guild.id)
    if not cfg or not cfg["canal_logs"]:  # type: ignore[index]
        return False

    log_channel = guild.get_channel(cfg["canal_logs"])  # type: ignore[index]
    if not isinstance(log_channel, discord.TextChannel):
        return False

    if embed.timestamp is None:
        embed.timestamp = datetime.now(timezone.utc)
    if not embed.footer.text:
        embed.set_footer(text=guild.name.lower())

    try:
        await log_channel.send(embed=embed)
        return True
    except (discord.Forbidden, discord.HTTPException):
        return False


async def send_punishment(
    db: Database,
    guild: discord.Guild,
    *,
    target_text: str,
    action: str,
    reason: str,
    moderator_text: str,
    duration: str | None = None,
    config: object | None = None,
) -> bool:
    """Envia um embed resumido no canal público de punições (canal_punicoes)."""
    cfg = config if config is not None else await db.get_guild_config(guild.id)
    if not cfg or not cfg["canal_punicoes"]:  # type: ignore[index]
        return False

    channel = guild.get_channel(cfg["canal_punicoes"])  # type: ignore[index]
    if not isinstance(channel, discord.TextChannel):
        return False

    lines = [
        f"membro · {target_text}",
        f"punição · `{action}`",
    ]
    if duration:
        lines.append(f"duração · `{duration}`")
    lines.extend(
        [
            f"motivo · {reason}",
            f"moderador · {moderator_text}",
        ]
    )

    embed = discord.Embed(
        title="registro de punição",
        description="\n".join(lines),
        color=DEFAULT_COLOR,
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_footer(text=guild.name.lower())

    try:
        await channel.send(embed=embed)
        return True
    except (discord.Forbidden, discord.HTTPException):
        return False
