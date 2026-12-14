from __future__ import annotations

from collections import OrderedDict
import random
from time import monotonic as _monotonic
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from kira.core.discord_helpers import DEFAULT_COLOR, is_staff_member

if TYPE_CHECKING:
    from main import KiraBot

XP_COOLDOWN_SECONDS = 60.0
XP_MIN_GAIN = 15
XP_MAX_GAIN = 25
COOLDOWNS_MAXSIZE = 10000
COOLDOWN_PRUNE_INTERVAL_SECONDS = 120.0


def xp_for_next_level(level: int) -> int:
    """XP necessário para avançar do nível atual para o próximo."""
    lvl = max(0, level)
    return 5 * (lvl * lvl) + 50 * lvl + 100


def apply_xp_gain(
    current_xp: int, current_level: int, gain: int
) -> tuple[int, int, int]:
    """Aplica ganho de XP e retorna (novo_xp, novo_nivel, niveis_ganhos)."""
    xp = max(0, current_xp) + max(0, gain)
    level = max(0, current_level)
    gained_levels = 0

    while True:
        needed = xp_for_next_level(level)
        if xp < needed:
            break
        xp -= needed
        level += 1
        gained_levels += 1

    return xp, level, gained_levels


def apply_xp_loss(
    current_xp: int, current_level: int, loss: int
) -> tuple[int, int, int, int]:
    """Aplica remoção de XP (podendo reduzir níveis) e retorna (novo_xp, novo_nivel, niveis_perdidos, xp_removido)."""
    xp = max(0, current_xp)
    level = max(0, current_level)
    remaining = max(0, loss)
    lost_levels = 0
    removed = 0

    while remaining > 0:
        if xp >= remaining:
            xp -= remaining
            removed += remaining
            remaining = 0
        else:
            removed += xp
            remaining -= xp
            xp = 0
            if level == 0:
                break
            level -= 1
            lost_levels += 1
            xp = xp_for_next_level(level)

    return xp, level, lost_levels, removed


def _build_progress_bar(xp: int, xp_next: int, width: int = 12) -> str:
    ratio = min(1.0, max(0.0, xp / max(1, xp_next)))
    filled = round(ratio * width)
    return "█" * filled + "░" * (width - filled)


class Leveling(commands.Cog):
    """Sistema minimalista de XP por mensagens, níveis e ranking."""

    def __init__(
        self,
        bot: KiraBot,
        *,
        max_cooldowns: int = COOLDOWNS_MAXSIZE,
        prune_interval: float = COOLDOWN_PRUNE_INTERVAL_SECONDS,
    ) -> None:
        self.bot = bot
        self._max_cooldowns = max(1, int(max_cooldowns))
        self._prune_interval = max(0.0, float(prune_interval))
        self._last_prune: float = _monotonic()
        self._cooldowns: OrderedDict[tuple[int, int], float] = OrderedDict()

    def _prune_cooldowns(self, now: float) -> None:
        """Remove cooldowns expirados e aplica limite máximo por recência."""
        expired_keys = [
            key
            for key, ts in self._cooldowns.items()
            if (now - ts) >= XP_COOLDOWN_SECONDS
        ]
        for key in expired_keys:
            self._cooldowns.pop(key, None)

        while len(self._cooldowns) > self._max_cooldowns:
            self._cooldowns.popitem(last=False)

        self._last_prune = now

    async def _is_staff(self, interaction: discord.Interaction) -> bool:
        return await is_staff_member(
            self.bot.db, interaction.guild, interaction.user
        )

    async def _notify_level_up(
        self,
        guild: discord.Guild,
        member: discord.Member,
        new_level: int,
        config: object | None,
    ) -> None:
        if not config or not config["canal_levelup"]:  # type: ignore[index]
            return

        channel = guild.get_channel(config["canal_levelup"])  # type: ignore[index]
        if not isinstance(channel, discord.TextChannel):
            return

        embed = discord.Embed(
            title="subiu de nível",
            description=(
                f"{member.mention} alcançou o **nível {new_level}**.\n"
                f"próximo nível · `{xp_for_next_level(new_level)} xp`"
            ),
            color=DEFAULT_COLOR,
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_thumbnail(url=member.display_avatar.url)
        embed.set_footer(text=guild.name.lower())

        try:
            await channel.send(embed=embed)
        except (discord.Forbidden, discord.HTTPException):
            pass

    def _xp_store(self) -> object:
        shared = getattr(self.bot, "shared_pg", None)
        return shared if shared is not None else self.bot.db

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        # Quando conectado ao PostgreSQL compartilhado, a Kurumi é a única responsável pelo XP de chat
        if getattr(self.bot, "shared_pg", None) is not None:
            return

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
        config = await self.bot.db.get_guild_config(guild.id)
        if config and config["canal_armadilha"]:
            trap_id = config["canal_armadilha"]
            parent_id = getattr(message.channel, "parent_id", None)
            if message.channel.id == trap_id or parent_id == trap_id:
                return

        key = (guild.id, message.author.id)
        now = _monotonic()
        last_time = self._cooldowns.get(key)
        if last_time is not None and (now - last_time) < XP_COOLDOWN_SECONDS:
            return

        if (
            (now - self._last_prune) >= self._prune_interval
            or len(self._cooldowns) >= self._max_cooldowns
        ):
            self._prune_cooldowns(now)

        self._cooldowns[key] = now
        self._cooldowns.move_to_end(key)
        while len(self._cooldowns) > self._max_cooldowns:
            self._cooldowns.popitem(last=False)

        row = await self.bot.db.get_user_xp(guild.id, message.author.id)
        current_xp = int(row["xp"]) if row else 0
        current_level = int(row["level"]) if row else 0

        gain = random.randint(XP_MIN_GAIN, XP_MAX_GAIN)
        new_xp, new_level, gained_levels = apply_xp_gain(
            current_xp, current_level, gain
        )

        await self.bot.db.upsert_user_xp(
            guild.id,
            message.author.id,
            xp=new_xp,
            level=new_level,
            messages_delta=1,
        )

        if gained_levels > 0:
            await self._notify_level_up(guild, message.author, new_level, config)

    @app_commands.command(
        name="xp",
        description="exibe o nível, xp atual e posição no ranking de um membro.",
    )
    @app_commands.describe(membro="membro para consultar o xp (opcional)")
    @app_commands.guild_only()
    async def xp(
        self,
        interaction: discord.Interaction,
        membro: discord.Member | None = None,
    ) -> None:
        assert interaction.guild is not None
        target = membro or interaction.user
        if not isinstance(target, discord.Member):
            await interaction.response.send_message(
                embed=discord.Embed(
                    description="não foi possível localizar este membro no servidor.",
                    color=DEFAULT_COLOR,
                ),
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True)
        store: Any = self._xp_store()
        row = await store.get_user_xp(interaction.guild.id, target.id)
        level = int(row["level"]) if row else 0
        current_xp = int(row["xp"]) if row else 0
        messages = int(row["messages"]) if row else 0
        xp_next = xp_for_next_level(level)
        rank_pos = await store.get_user_rank(interaction.guild.id, target.id)

        bar = _build_progress_bar(current_xp, xp_next)
        rank_label = f"#{rank_pos}" if rank_pos is not None else "sem posição"

        embed = discord.Embed(
            title=f"xp · {target.display_name.lower()}",
            description="\n".join(
                [
                    f"nível · `{level}` · ranking · `{rank_label}`",
                    f"progresso · `{bar}` `{current_xp}/{xp_next} xp`",
                    f"mensagens contabilizadas · `{messages}`",
                ]
            ),
            color=DEFAULT_COLOR,
        )
        embed.set_thumbnail(url=target.display_avatar.url)
        embed.set_footer(text=interaction.guild.name.lower())
        await interaction.followup.send(embed=embed)

    @app_commands.command(
        name="ranking",
        description="exibe o top 10 de membros com mais nível e xp no servidor.",
    )
    @app_commands.guild_only()
    async def ranking(self, interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        await interaction.response.defer(thinking=True)
        store: Any = self._xp_store()
        rows = await store.get_xp_leaderboard(interaction.guild.id, limit=10)

        if not rows:
            await interaction.followup.send(
                embed=discord.Embed(
                    title="ranking de xp",
                    description="ainda não há membros com xp registrado neste servidor.",
                    color=DEFAULT_COLOR,
                ),
            )
            return

        lines: list[str] = []
        for idx, row in enumerate(rows, start=1):
            uid = int(row["user_id"])
            lvl = int(row["level"])
            xp_val = int(row["xp"])
            xp_next = xp_for_next_level(lvl)
            lines.append(
                f"`#{idx:02d}` · <@{uid}> — nv. `{lvl}` · `{xp_val}/{xp_next} xp`"
            )

        caller_rank = await store.get_user_rank(
            interaction.guild.id, interaction.user.id
        )
        footer_text = (
            f"sua posição · #{caller_rank}"
            if caller_rank is not None
            else f"{interaction.guild.name.lower()}"
        )

        embed = discord.Embed(
            title=f"ranking · {interaction.guild.name.lower()}",
            description="\n".join(lines),
            color=DEFAULT_COLOR,
        )
        embed.set_footer(text=footer_text)
        await interaction.followup.send(embed=embed)

    @app_commands.command(
        name="dar-xp",
        description="adiciona xp manualmente a um membro (staff).",
    )
    @app_commands.describe(
        membro="membro que receberá o xp",
        quantidade="quantidade de xp a adicionar (1 a 100000)",
    )
    @app_commands.guild_only()
    async def dar_xp(
        self,
        interaction: discord.Interaction,
        membro: discord.Member,
        quantidade: app_commands.Range[int, 1, 100000],
    ) -> None:
        assert interaction.guild is not None
        if membro.bot:
            await interaction.response.send_message(
                embed=discord.Embed(
                    description="não é possível conceder xp para bots.",
                    color=DEFAULT_COLOR,
                ),
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        if not await self._is_staff(interaction):
            await interaction.followup.send(
                embed=discord.Embed(
                    description="apenas administradores ou membros da staff podem conceder xp.",
                    color=DEFAULT_COLOR,
                ),
                ephemeral=True,
            )
            return

        store: Any = self._xp_store()
        row = await store.get_user_xp(interaction.guild.id, membro.id)
        current_xp = int(row["xp"]) if row else 0
        current_level = int(row["level"]) if row else 0

        new_xp, new_level, gained_levels = apply_xp_gain(
            current_xp, current_level, quantidade
        )
        if getattr(self.bot, "shared_pg", None) is not None:
            reached = (
                list(range(current_level + 1, new_level + 1)) if gained_levels > 0 else []
            )
            await store.upsert_user_xp(
                interaction.guild.id,
                membro.id,
                xp=new_xp,
                level=new_level,
                messages_delta=0,
                xp_delta=quantidade,
                reached_levels=reached,
            )
        else:
            await store.upsert_user_xp(
                interaction.guild.id,
                membro.id,
                xp=new_xp,
                level=new_level,
                messages_delta=0,
            )

        if gained_levels > 0:
            config = await self.bot.db.get_guild_config(interaction.guild.id)
            await self._notify_level_up(interaction.guild, membro, new_level, config)

        await interaction.followup.send(
            embed=discord.Embed(
                title="xp concedido",
                description="\n".join(
                    [
                        f"membro · {membro.mention}",
                        f"adicionado · `+{quantidade} xp`",
                        f"atual · nv. `{new_level}` · `{new_xp}/{xp_for_next_level(new_level)} xp`",
                    ]
                ),
                color=DEFAULT_COLOR,
            ),
            ephemeral=True,
        )

    @app_commands.command(
        name="remover-xp",
        description="remove xp manualmente de um membro (staff).",
    )
    @app_commands.describe(
        membro="membro que perderá o xp",
        quantidade="quantidade de xp a remover (1 a 100000)",
    )
    @app_commands.guild_only()
    async def remover_xp(
        self,
        interaction: discord.Interaction,
        membro: discord.Member,
        quantidade: app_commands.Range[int, 1, 100000],
    ) -> None:
        assert interaction.guild is not None
        if membro.bot:
            await interaction.response.send_message(
                embed=discord.Embed(
                    description="não é possível remover xp de bots.",
                    color=DEFAULT_COLOR,
                ),
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        if not await self._is_staff(interaction):
            await interaction.followup.send(
                embed=discord.Embed(
                    description="apenas administradores ou membros da staff podem remover xp.",
                    color=DEFAULT_COLOR,
                ),
                ephemeral=True,
            )
            return

        store: Any = self._xp_store()
        row = await store.get_user_xp(interaction.guild.id, membro.id)
        current_xp = int(row["xp"]) if row else 0
        current_level = int(row["level"]) if row else 0

        if current_level == 0 and current_xp == 0:
            await interaction.followup.send(
                embed=discord.Embed(
                    description=f"{membro.mention} não possui xp para remover.",
                    color=DEFAULT_COLOR,
                ),
                ephemeral=True,
            )
            return

        new_xp, new_level, _, actual_removed = apply_xp_loss(
            current_xp, current_level, quantidade
        )
        if getattr(self.bot, "shared_pg", None) is not None:
            await store.upsert_user_xp(
                interaction.guild.id,
                membro.id,
                xp=new_xp,
                level=new_level,
                messages_delta=0,
                xp_delta=-actual_removed,
            )
        else:
            await store.upsert_user_xp(
                interaction.guild.id,
                membro.id,
                xp=new_xp,
                level=new_level,
                messages_delta=0,
            )

        await interaction.followup.send(
            embed=discord.Embed(
                title="xp removido",
                description="\n".join(
                    [
                        f"membro · {membro.mention}",
                        f"removido · `-{actual_removed} xp`",
                        f"atual · nv. `{new_level}` · `{new_xp}/{xp_for_next_level(new_level)} xp`",
                    ]
                ),
                color=DEFAULT_COLOR,
            ),
            ephemeral=True,
        )

    @app_commands.command(
        name="resetar-xp",
        description="zera o xp e nível de um membro no servidor (admin).",
    )
    @app_commands.describe(membro="membro que terá o xp zerado")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def resetar_xp(
        self,
        interaction: discord.Interaction,
        membro: discord.Member,
    ) -> None:
        assert interaction.guild is not None
        await interaction.response.defer(ephemeral=True, thinking=True)
        store: Any = self._xp_store()
        removed = await store.reset_user_xp(interaction.guild.id, membro.id)
        if not removed:
            await interaction.followup.send(
                embed=discord.Embed(
                    description=f"{membro.mention} não possui xp registrado.",
                    color=DEFAULT_COLOR,
                ),
                ephemeral=True,
            )
            return

        await interaction.followup.send(
            embed=discord.Embed(
                title="xp resetado",
                description=f"o xp e nível de {membro.mention} foram zerados.",
                color=DEFAULT_COLOR,
            ),
            ephemeral=True,
        )


async def setup(bot: KiraBot) -> None:
    await bot.add_cog(Leveling(bot))
