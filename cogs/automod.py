from __future__ import annotations

import re
from collections import OrderedDict, deque
from datetime import datetime, timedelta, timezone
from time import monotonic as _monotonic
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

if TYPE_CHECKING:
    from main import KiraBot

DEFAULT_COLOR = 0x2B2D31
INVITE_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:discord\.gg|discord(?:app)?\.com/invite)/[A-Za-z0-9-]+",
    re.IGNORECASE,
)

FLOOD_MAX_MESSAGES = 5
FLOOD_WINDOW_SECONDS = 5.0
FLOOD_TIMEOUT_MINUTES = 5
FLOOD_BUCKETS_MAXSIZE = 5000
FLOOD_PRUNE_INTERVAL_SECONDS = 30.0


class AutoMod(commands.Cog):
    """Auto-moderação minimalista (anti-convite, anti-flood) e painel /automod."""

    def __init__(
        self,
        bot: KiraBot,
        *,
        max_buckets: int = FLOOD_BUCKETS_MAXSIZE,
        prune_interval: float = FLOOD_PRUNE_INTERVAL_SECONDS,
    ) -> None:
        self.bot = bot
        self._max_buckets = max(1, int(max_buckets))
        self._prune_interval = max(0.0, float(prune_interval))
        self._last_prune: float = _monotonic()
        self._flood_buckets: OrderedDict[
            tuple[int, int], deque[tuple[float, discord.Message]]
        ] = OrderedDict()
        self._flood_handling: set[tuple[int, int]] = set()

    def _prune_flood_buckets(self, now: float) -> None:
        """Remove buckets vazios ou expirados e aplica limite máximo por recência."""
        stale_keys = [
            key
            for key, bucket in self._flood_buckets.items()
            if not bucket or (now - bucket[-1][0]) > FLOOD_WINDOW_SECONDS
        ]
        for key in stale_keys:
            self._flood_buckets.pop(key, None)

        while len(self._flood_buckets) > self._max_buckets:
            self._flood_buckets.popitem(last=False)

        self._last_prune = now

    async def _send_log(self, guild: discord.Guild, config: object, embed: discord.Embed) -> None:
        log_channel_id = config["canal_logs"]  # type: ignore[index]
        if not log_channel_id:
            return
        channel = guild.get_channel(log_channel_id)
        if not isinstance(channel, discord.TextChannel):
            return
        embed.timestamp = datetime.now(timezone.utc)
        if not embed.footer.text:
            embed.set_footer(text=guild.name.lower())
        try:
            await channel.send(embed=embed)
        except (discord.Forbidden, discord.HTTPException):
            pass

    async def _send_punishment(
        self,
        guild: discord.Guild,
        config: object,
        *,
        target_text: str,
        action: str,
        reason: str,
        duration: str | None = None,
    ) -> None:
        pun_channel_id = config["canal_punicoes"]  # type: ignore[index]
        if not pun_channel_id:
            return
        channel = guild.get_channel(pun_channel_id)
        if not isinstance(channel, discord.TextChannel):
            return

        moderator_text = guild.me.mention if guild.me else "automático"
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
        except (discord.Forbidden, discord.HTTPException):
            pass

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if (
            message.guild is None
            or message.author.bot
            or message.webhook_id is not None
            or message.is_system()
        ):
            return

        if not isinstance(message.author, discord.Member):
            return

        guild = message.guild
        member = message.author

        # Dono do servidor e administradores são imunes
        if member.id == guild.owner_id or member.guild_permissions.administrator:
            return

        config = await self.bot.db.get_guild_config(guild.id)
        if not config:
            return

        # Canal armadilha já é tratado em cogs/events.py
        trap_id = config["canal_armadilha"]
        parent_id = getattr(message.channel, "parent_id", None)
        if trap_id and (message.channel.id == trap_id or parent_id == trap_id):
            return

        # Cargos staff são imunes
        staff_ids = self.bot.db.parse_staff_roles(config["staff_role_ids"])
        if staff_ids and any(role.id in staff_ids for role in member.roles):
            return

        # 1. Anti-convite
        if config["automod_anti_invite"] and message.content and INVITE_RE.search(message.content):
            try:
                await message.delete()
            except (discord.Forbidden, discord.HTTPException):
                pass

            if isinstance(message.channel, discord.abc.Messageable):
                try:
                    await message.channel.send(
                        embed=discord.Embed(
                            description=f"{member.mention}, convites de outros servidores não são permitidos aqui.",
                            color=DEFAULT_COLOR,
                        ),
                        delete_after=5,
                    )
                except (discord.Forbidden, discord.HTTPException):
                    pass

            log_embed = discord.Embed(
                title="log · automod (anti-convite)",
                description="\n".join(
                    [
                        f"membro · {member.mention} (`{member.id}`)",
                        f"canal · {message.channel.mention}",
                        "ação · `mensagem apagada`",
                    ]
                ),
                color=DEFAULT_COLOR,
            )
            await self._send_log(guild, config, log_embed)
            return

        # 2. Anti-flood
        if config["automod_anti_flood"]:
            key = (guild.id, member.id)
            now = _monotonic()
            if (
                (now - self._last_prune) >= self._prune_interval
                or len(self._flood_buckets) >= self._max_buckets
            ):
                self._prune_flood_buckets(now)

            bucket = self._flood_buckets.get(key)
            if bucket is None:
                bucket = deque()
                self._flood_buckets[key] = bucket

            bucket.append((now, message))
            while bucket and (now - bucket[0][0]) > FLOOD_WINDOW_SECONDS:
                bucket.popleft()

            self._flood_buckets.move_to_end(key)
            while len(self._flood_buckets) > self._max_buckets:
                self._flood_buckets.popitem(last=False)

            if len(bucket) >= FLOOD_MAX_MESSAGES and key not in self._flood_handling:
                self._flood_handling.add(key)
                flood_messages = [msg for _, msg in bucket]
                self._flood_buckets.pop(key, None)
                try:
                    if guild.me and member.top_role < guild.me.top_role:
                        until = datetime.now(timezone.utc) + timedelta(
                            minutes=FLOOD_TIMEOUT_MINUTES
                        )
                        try:
                            await member.timeout(
                                until,
                                reason="automod: flood de mensagens",
                            )
                        except (discord.Forbidden, discord.HTTPException):
                            pass

                    for msg in flood_messages:
                        try:
                            await msg.delete()
                        except (discord.Forbidden, discord.HTTPException):
                            pass

                    if isinstance(message.channel, discord.abc.Messageable):
                        try:
                            await message.channel.send(
                                embed=discord.Embed(
                                    description=(
                                        f"{member.mention} recebeu timeout de `{FLOOD_TIMEOUT_MINUTES} minuto(s)` "
                                        "por flood de mensagens."
                                    ),
                                    color=DEFAULT_COLOR,
                                ),
                                delete_after=6,
                            )
                        except (discord.Forbidden, discord.HTTPException):
                            pass

                    log_embed = discord.Embed(
                        title="log · automod (anti-flood)",
                        description="\n".join(
                            [
                                f"membro · {member.mention} (`{member.id}`)",
                                f"canal · {message.channel.mention}",
                                f"ação · `timeout {FLOOD_TIMEOUT_MINUTES} minuto(s)`",
                                f"mensagens removidas · `{len(flood_messages)}`",
                            ]
                        ),
                        color=DEFAULT_COLOR,
                    )
                    await self._send_log(guild, config, log_embed)
                    await self._send_punishment(
                        guild,
                        config,
                        target_text=f"{member.mention} (`{member.id}`)",
                        action="timeout (automod)",
                        duration=f"{FLOOD_TIMEOUT_MINUTES} minuto(s)",
                        reason="flood de mensagens",
                    )
                finally:
                    self._flood_handling.discard(key)

    @app_commands.command(
        name="automod",
        description="configura os filtros de auto-moderação e o escalonamento de warns.",
    )
    @app_commands.describe(
        anti_convite="bloqueia links de convite do Discord (true/false)",
        anti_flood="aplica timeout automático em flood de mensagens (true/false)",
        escalonamento_warns="bane automaticamente ao atingir 3 warns (true/false)",
    )
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def automod(
        self,
        interaction: discord.Interaction,
        anti_convite: bool | None = None,
        anti_flood: bool | None = None,
        escalonamento_warns: bool | None = None,
    ) -> None:
        assert interaction.guild is not None

        if any(v is not None for v in (anti_convite, anti_flood, escalonamento_warns)):
            config = await self.bot.db.update_automod_config(
                interaction.guild.id,
                anti_invite=anti_convite,
                anti_flood=anti_flood,
                warn_escalation=escalonamento_warns,
            )
            title = "automod atualizado"
        else:
            config = await self.bot.db.get_guild_config(interaction.guild.id)
            title = "automod atual"

        def fmt_bool(val: object) -> str:
            return "`ativado`" if bool(val) else "`desativado`"

        lines = [
            f"anti-convite · {fmt_bool(config['automod_anti_invite'] if config else 0)}",
            f"anti-flood · {fmt_bool(config['automod_anti_flood'] if config else 0)}",
            f"escalonamento (3 warns = ban) · {fmt_bool(config['warn_escalation_enabled'] if config else 0)}",
        ]
        embed = discord.Embed(
            title=title,
            description="\n".join(lines),
            color=DEFAULT_COLOR,
        )
        embed.set_footer(text=interaction.guild.name.lower())
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot: KiraBot) -> None:
    await bot.add_cog(AutoMod(bot))
