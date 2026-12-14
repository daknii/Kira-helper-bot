from __future__ import annotations

import asyncio
import re
import unicodedata
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from kira.cogs.leveling import xp_for_next_level
from kira.db.db import Database
from kira.core.discord_helpers import (
    DEFAULT_COLOR,
    is_staff_member,
    normalize_hex_color as _normalize_hex,
    send_log,
)
from kira.ui.cards.profile_card import (
    ProfileCardData,
    create_safe_http_session,
    fetch_image_bytes,
    render_profile_card,
    validate_static_https_url,
)

if TYPE_CHECKING:
    from main import KiraBot

MAX_BADGES_PER_USER = 12

# Mapeamento dos achievement_id da Kurumi (user_achievements) para nomes de exibição.
KURUMI_ACHIEVEMENT_NAMES: dict[str, str] = {
    "first_level": "primeiros passos",
    "level_5": "presença constante",
    "level_10": "veterano da comunidade",
    "first_daily": "rotina diária",
    "daily_streak_7": "semana perfeita",
    "first_purchase": "cliente vip",
    "generous_soul": "coração generoso",
    "social_butterfly": "coração acolhedor",
    "charisma_5": "querido da galera",
    "married_life": "laço eterno",
    "starboard_star": "estrela do mural",
    "first_shift": "primeiro expediente",
    "master_crafter": "mestre forjador",
    "lottery_winner": "sortudo da loteria",
    "first_pet": "primeiro companheiro",
    "legendary_tamer": "domador lendário",
    "shiny_hunter": "caçador brilhante",
    "pet_level_10": "laço fortalecido",
    "trivia_genius": "mente brilhante",
    "minigame_champ": "campeão dos minigames",
    "boss_slayer": "caçador de chefes",
}


def _resolve_achievement_name(achievement_id: str) -> str:
    """Resolve o nome de exibição de uma conquista da Kurumi."""
    key = achievement_id.strip()
    return KURUMI_ACHIEVEMENT_NAMES.get(key, key.replace("_", " ").lower())


def _combine_profile_badges(
    badge_rows: list[Any],
    achievement_rows: list[Any],
) -> list[str]:
    """Combina badges da staff e conquistas da Kurumi preservando ordem e sem duplicatas."""
    combined: list[str] = []
    seen: set[str] = set()
    for row in badge_rows:
        name = str(row["name"]).strip()
        key = name.lower()
        if name and key not in seen:
            seen.add(key)
            combined.append(name)
    for row in achievement_rows:
        name = _resolve_achievement_name(str(row["achievement_id"]))
        key = name.lower()
        if name and key not in seen:
            seen.add(key)
            combined.append(name)
    return combined

# Hierarquia oficial de patentes do servidor (da mais alta para a mais baixa)
# Patentes de "Mensageiro" para cima são cargos individuais / alto escalão.
RANK_HIERARCHY: list[tuple[str, str, str, str]] = [
    # (chave_normalizada, nome_exibicao, categoria, cor_padrao_hex)
    ("imperador", "Imperador", "alto escalão", "#D4AF37"),
    ("imperatriz", "Imperatriz", "alto escalão", "#5CE1E6"),
    ("monarca", "Monarca", "alto escalão", "#E02847"),
    ("fundadores", "Fundadores", "alto escalão", "#D32F2F"),
    ("conselheiro", "Conselheiro", "alto escalão", "#C5CCD6"),
    ("mensageiro", "Mensageiro", "alto escalão", "#B388FF"),
    ("shogun", "Shogun", "divisão", "#B9383C"),
    ("samurai", "Samurai", "divisão", "#9CA3AF"),
    ("aprendiz", "Aprendiz", "divisão", "#8B95A5"),
    ("recrutados", "Recrutados", "divisão", "#E2E8F0"),
    ("aliados", "Aliados", "aliado", "#C22B78"),
]


def _normalize_role_name(name: str) -> str:
    """Normaliza nomes de cargos (inclusive fontes Unicode estilizadas como 𝐌𝐨𝐧𝐚𝐫𝐜𝐚)."""
    decomposed = unicodedata.normalize("NFKD", name)
    without_accents = "".join(
        ch for ch in decomposed if not unicodedata.combining(ch)
    )
    cleaned = re.sub(r"[^a-zA-Z0-9\s]", " ", without_accents)
    return " ".join(cleaned.lower().split())


def _resolve_member_rank(
    member: discord.Member,
    config: object | None,
) -> tuple[str, str, str]:
    """Resolve (nome_patente, categoria, cor_hex_padrao) do membro segundo a hierarquia."""
    member_roles_by_id: dict[int, discord.Role] = {
        role.id: role for role in member.roles if not role.is_default()
    }
    roles_by_norm: dict[str, discord.Role] = {}
    for role in member.roles:
        if role.is_default():
            continue
        norm = _normalize_role_name(role.name)
        if norm and norm not in roles_by_norm:
            roles_by_norm[norm] = role

    # IDs configurados via /configurar-patentes e /setup-divisoes
    config_role_map: dict[str, int | None] = {}
    if config is not None:
        config_role_map = {
            "samurai": config["cargo_samurai"],  # type: ignore[index]
            "aprendiz": config["cargo_aprendiz"],  # type: ignore[index]
            "recrutados": config["cargo_recrutados"],  # type: ignore[index]
        }
        custom_ranks = Database.parse_rank_roles(config["rank_role_ids"])  # type: ignore[index]
        for rank_key, role_id in custom_ranks.items():
            config_role_map[rank_key] = role_id

    for key, display_name, category, default_hex in RANK_HIERARCHY:
        matched_role: discord.Role | None = None

        cfg_id = config_role_map.get(key)
        if cfg_id and cfg_id in member_roles_by_id:
            matched_role = member_roles_by_id[cfg_id]

        if matched_role is None:
            matched_role = roles_by_norm.get(key)

        if matched_role is not None:
            role_hex = (
                f"#{matched_role.color.value:06X}"
                if matched_role.color.value != 0
                else default_hex
            )
            return display_name, category, role_hex

    # Fallback: cargo mais alto que não seja @everyone
    if member.top_role and not member.top_role.is_default():
        role_hex = (
            f"#{member.top_role.color.value:06X}"
            if member.top_role.color.value != 0
            else "#A0A6B2"
        )
        return member.top_role.name, "membro", role_hex

    return "Membro", "comunidade", "#A0A6B2"


class ProfileEditModal(discord.ui.Modal, title="editar perfil"):
    """Modal minimalista para personalização do /perfil."""

    def __init__(
        self,
        bot: KiraBot,
        *,
        current_bio: str = "",
        current_color: str = "",
        current_banner: str = "",
    ) -> None:
        super().__init__()
        self.bot = bot

        self.bio_input: discord.ui.TextInput[ProfileEditModal] = discord.ui.TextInput(
            label="bio / sobre mim (opcional)",
            placeholder="escreva uma frase curta sobre você...",
            style=discord.TextStyle.paragraph,
            default=current_bio,
            max_length=180,
            required=False,
        )
        self.color_input: discord.ui.TextInput[ProfileEditModal] = discord.ui.TextInput(
            label="cor de destaque hex (opcional)",
            placeholder="#d4af37 (vazio = cor da patente)",
            default=current_color,
            max_length=7,
            required=False,
        )
        self.banner_input: discord.ui.TextInput[ProfileEditModal] = discord.ui.TextInput(
            label="url do banner (opcional)",
            placeholder="https://exemplo.com/banner.png (vazio = padrão)",
            default=current_banner,
            max_length=512,
            required=False,
        )

        self.add_item(self.bio_input)
        self.add_item(self.color_input)
        self.add_item(self.banner_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        assert interaction.guild is not None

        normalized_color = _normalize_hex(self.color_input.value)
        if normalized_color is None:
            await interaction.response.send_message(
                embed=discord.Embed(
                    description="cor hex inválida. use o formato `#d4af37` ou deixe vazio.",
                    color=DEFAULT_COLOR,
                ),
                ephemeral=True,
            )
            return

        banner_url = self.banner_input.value.strip()
        if banner_url and validate_static_https_url(banner_url) is None:
            await interaction.response.send_message(
                embed=discord.Embed(
                    description="url de banner inválida. informe um link público iniciado por `https://`.",
                    color=DEFAULT_COLOR,
                ),
                ephemeral=True,
            )
            return

        bio = " ".join(self.bio_input.value.strip().split())

        await interaction.response.defer(ephemeral=True, thinking=True)
        store: Any = getattr(self.bot, "shared_pg", None) or self.bot.db
        await store.upsert_user_profile(
            interaction.guild.id,
            interaction.user.id,
            bio=bio,
            accent_color=normalized_color,
            banner_url=banner_url,
        )

        lines = [
            f"bio · {bio if bio else 'padrão (vazia)'}",
            f"cor · `{normalized_color}`" if normalized_color else "cor · automática da patente",
            f"banner · definido" if banner_url else "banner · padrão",
        ]
        embed = discord.Embed(
            title="perfil atualizado",
            description="\n".join(lines),
            color=DEFAULT_COLOR,
        )
        embed.set_footer(text="use /perfil para visualizar seu card")
        await interaction.followup.send(embed=embed, ephemeral=True)

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
    ) -> None:
        embed = discord.Embed(
            description="ocorreu um erro interno ao salvar seu perfil. tente novamente.",
            color=DEFAULT_COLOR,
        )
        try:
            if interaction.response.is_done():
                await interaction.followup.send(embed=embed, ephemeral=True)
            else:
                await interaction.response.send_message(embed=embed, ephemeral=True)
        except Exception:
            pass


class Profile(commands.Cog):
    """Sistema de card de perfil em PNG, personalização e badges da staff."""

    def __init__(self, bot: KiraBot) -> None:
        self.bot = bot
        self._http_session: aiohttp.ClientSession | None = None

    async def cog_load(self) -> None:
        self._http_session = create_safe_http_session()

    async def cog_unload(self) -> None:
        if self._http_session is not None and not self._http_session.closed:
            await self._http_session.close()
            self._http_session = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._http_session is None or self._http_session.closed:
            self._http_session = create_safe_http_session()
        return self._http_session

    async def _is_staff(self, interaction: discord.Interaction) -> bool:
        return await is_staff_member(
            self.bot.db, interaction.guild, interaction.user
        )

    async def _send_log(self, guild: discord.Guild, embed: discord.Embed) -> None:
        await send_log(self.bot.db, guild, embed)

    @app_commands.command(
        name="perfil",
        description="exibe o card de perfil em imagem de um membro.",
    )
    @app_commands.describe(membro="membro para visualizar o perfil (opcional)")
    @app_commands.guild_only()
    async def perfil(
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

        store: Any = getattr(self.bot, "shared_pg", None) or self.bot.db
        config = await self.bot.db.get_guild_config(interaction.guild.id)
        profile_row = await store.get_user_profile(interaction.guild.id, target.id)
        badge_rows = await store.get_user_badges(interaction.guild.id, target.id)
        achievement_rows = await store.get_user_achievements(interaction.guild.id, target.id)
        xp_row = await store.get_user_xp(interaction.guild.id, target.id)
        rank_pos = await store.get_user_rank(interaction.guild.id, target.id)
        level = int(xp_row["level"]) if xp_row else 0
        xp_val = int(xp_row["xp"]) if xp_row else 0
        xp_next = xp_for_next_level(level)

        rank_name, rank_category, rank_hex = _resolve_member_rank(target, config)

        bio = str(profile_row["bio"]) if profile_row and profile_row["bio"] else ""
        accent_hex = (
            str(profile_row["accent_color"])
            if profile_row and profile_row["accent_color"]
            else rank_hex
        )
        custom_banner_url = (
            str(profile_row["banner_url"])
            if profile_row and profile_row["banner_url"]
            else ""
        )

        banner_url = custom_banner_url
        if not banner_url:
            try:
                fetched_user = await self.bot.fetch_user(target.id)
                if fetched_user.banner:
                    banner_url = fetched_user.banner.with_size(1024).url
            except (discord.HTTPException, discord.NotFound):
                pass

        avatar_url = target.display_avatar.with_size(256).url
        session = await self._get_session()
        avatar_bytes, banner_bytes = await asyncio.gather(
            fetch_image_bytes(session, avatar_url),
            fetch_image_bytes(session, banner_url),
        )

        joined_str = (
            target.joined_at.strftime("%d/%m/%Y") if target.joined_at else "desconhecido"
        )
        created_str = target.created_at.strftime("%d/%m/%Y")

        card_data = ProfileCardData(
            display_name=target.display_name,
            username=target.name,
            rank_name=rank_name,
            rank_category=rank_category,
            joined_at=joined_str,
            created_at=created_str,
            bio=bio,
            accent_hex=accent_hex,
            badges=_combine_profile_badges(badge_rows, achievement_rows),
            avatar_bytes=avatar_bytes,
            banner_bytes=banner_bytes,
            level=level,
            xp=xp_val,
            xp_next=xp_next,
            rank_pos=rank_pos,
        )

        buffer = await asyncio.to_thread(render_profile_card, card_data)
        file = discord.File(fp=buffer, filename=f"perfil-{target.id}.png")
        await interaction.followup.send(file=file)

    @app_commands.command(
        name="editar-perfil",
        description="personaliza sua bio, cor de destaque e banner do /perfil.",
    )
    @app_commands.guild_only()
    async def editar_perfil(self, interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        store: Any = getattr(self.bot, "shared_pg", None) or self.bot.db
        profile_row: Any = None
        try:
            profile_row = await asyncio.wait_for(
                store.get_user_profile(interaction.guild.id, interaction.user.id),
                timeout=1.8,
            )
        except TimeoutError:
            profile_row = None
        modal = ProfileEditModal(
            self.bot,
            current_bio=str(profile_row["bio"]) if profile_row and profile_row["bio"] else "",
            current_color=str(profile_row["accent_color"])
            if profile_row and profile_row["accent_color"]
            else "",
            current_banner=str(profile_row["banner_url"])
            if profile_row and profile_row["banner_url"]
            else "",
        )
        await interaction.response.send_modal(modal)

    @app_commands.command(
        name="dar-badge",
        description="concede uma conquista/badge para o perfil de um membro (staff).",
    )
    @app_commands.describe(
        membro="membro que receberá a badge",
        nome="nome da badge/conquista (1 a 24 caracteres)",
    )
    @app_commands.guild_only()
    async def dar_badge(
        self,
        interaction: discord.Interaction,
        membro: discord.Member,
        nome: app_commands.Range[str, 1, 24],
    ) -> None:
        assert interaction.guild is not None
        if membro.bot:
            await interaction.response.send_message(
                embed=discord.Embed(
                    description="não é possível conceder badges para bots.",
                    color=DEFAULT_COLOR,
                ),
                ephemeral=True,
            )
            return

        cleaned = " ".join(nome.strip().lower().split())
        if not cleaned:
            await interaction.response.send_message(
                embed=discord.Embed(
                    description="informe um nome válido para a badge.",
                    color=DEFAULT_COLOR,
                ),
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        if not await self._is_staff(interaction):
            await interaction.followup.send(
                embed=discord.Embed(
                    description="apenas administradores ou membros da staff podem conceder badges.",
                    color=DEFAULT_COLOR,
                ),
                ephemeral=True,
            )
            return

        store: Any = getattr(self.bot, "shared_pg", None) or self.bot.db
        existing = await store.get_user_badges(interaction.guild.id, membro.id)
        if len(existing) >= MAX_BADGES_PER_USER:
            await interaction.followup.send(
                embed=discord.Embed(
                    description=f"{membro.mention} já atingiu o limite de `{MAX_BADGES_PER_USER}` badges.",
                    color=DEFAULT_COLOR,
                ),
                ephemeral=True,
            )
            return

        created, total = await store.add_user_badge(
            interaction.guild.id,
            membro.id,
            cleaned,
            interaction.user.id,
        )
        if not created:
            await interaction.followup.send(
                embed=discord.Embed(
                    description=f"{membro.mention} já possui a badge `{cleaned}`.",
                    color=DEFAULT_COLOR,
                ),
                ephemeral=True,
            )
            return

        await interaction.followup.send(
            embed=discord.Embed(
                title="badge concedida",
                description="\n".join(
                    [
                        f"membro · {membro.mention}",
                        f"badge · `{cleaned}`",
                        f"total de badges · `{total}`",
                    ]
                ),
                color=DEFAULT_COLOR,
            ),
            ephemeral=True,
        )

        log_embed = discord.Embed(
            title="log · badge concedida",
            description="\n".join(
                [
                    f"membro · {membro.mention} (`{membro.id}`)",
                    f"badge · `{cleaned}`",
                    f"concedida por · {interaction.user.mention} (`{interaction.user.id}`)",
                ]
            ),
            color=DEFAULT_COLOR,
        )
        await self._send_log(interaction.guild, log_embed)

    async def _badge_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        if interaction.guild is None:
            return []
        membro = getattr(interaction.namespace, "membro", None)
        if membro is None:
            return []
        member_id = membro.id if hasattr(membro, "id") else None
        if not isinstance(member_id, int):
            return []
        store: Any = getattr(self.bot, "shared_pg", None) or self.bot.db
        rows = await store.get_user_badges(interaction.guild.id, member_id)
        query = current.strip().lower()
        choices = [
            app_commands.Choice(name=str(row["name"]), value=str(row["name"]))
            for row in rows
            if query in str(row["name"]).lower()
        ]
        return choices[:25]

    @app_commands.command(
        name="remover-badge",
        description="remove uma badge/conquista do perfil de um membro (staff).",
    )
    @app_commands.describe(
        membro="membro que perderá a badge",
        nome="nome da badge a remover",
    )
    @app_commands.autocomplete(nome=_badge_autocomplete)
    @app_commands.guild_only()
    async def remover_badge(
        self,
        interaction: discord.Interaction,
        membro: discord.Member,
        nome: str,
    ) -> None:
        assert interaction.guild is not None
        await interaction.response.defer(ephemeral=True, thinking=True)
        if not await self._is_staff(interaction):
            await interaction.followup.send(
                embed=discord.Embed(
                    description="apenas administradores ou membros da staff podem remover badges.",
                    color=DEFAULT_COLOR,
                ),
                ephemeral=True,
            )
            return

        cleaned = " ".join(nome.strip().lower().split())
        store: Any = getattr(self.bot, "shared_pg", None) or self.bot.db
        removed = await store.remove_user_badge(
            interaction.guild.id, membro.id, cleaned
        )
        if not removed:
            await interaction.followup.send(
                embed=discord.Embed(
                    description=f"badge `{cleaned}` não encontrada no perfil de {membro.mention}.",
                    color=DEFAULT_COLOR,
                ),
                ephemeral=True,
            )
            return

        await interaction.followup.send(
            embed=discord.Embed(
                title="badge removida",
                description="\n".join(
                    [
                        f"membro · {membro.mention}",
                        f"badge · `{cleaned}`",
                    ]
                ),
                color=DEFAULT_COLOR,
            ),
            ephemeral=True,
        )

        log_embed = discord.Embed(
            title="log · badge removida",
            description="\n".join(
                [
                    f"membro · {membro.mention} (`{membro.id}`)",
                    f"badge · `{cleaned}`",
                    f"removida por · {interaction.user.mention} (`{interaction.user.id}`)",
                ]
            ),
            color=DEFAULT_COLOR,
        )
        await self._send_log(interaction.guild, log_embed)

    @app_commands.command(
        name="badges",
        description="lista todas as badges/conquistas de um membro.",
    )
    @app_commands.describe(membro="membro para consultar as badges (opcional)")
    @app_commands.guild_only()
    async def badges(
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

        await interaction.response.defer(ephemeral=True, thinking=True)
        store: Any = getattr(self.bot, "shared_pg", None) or self.bot.db
        badge_rows = await store.get_user_badges(interaction.guild.id, target.id)
        achievement_rows = await store.get_user_achievements(interaction.guild.id, target.id)
        if not badge_rows and not achievement_rows:
            embed = discord.Embed(
                title=f"conquistas · {target.display_name.lower()}",
                description="nenhuma badge registrada.",
                color=DEFAULT_COLOR,
            )
        else:
            lines = [
                f"❖ `{row['name']}` · concedida por <@{row['granted_by']}>"
                for row in badge_rows
            ]
            lines.extend(
                f"✦ `{_resolve_achievement_name(str(row['achievement_id']))}` · conquista (kurumi)"
                for row in achievement_rows
            )
            embed = discord.Embed(
                title=f"conquistas · {target.display_name.lower()}",
                description="\n".join(lines),
                color=DEFAULT_COLOR,
            )
            total = len(badge_rows) + len(achievement_rows)
            embed.set_footer(text=f"total · {total} conquista(s)")

        await interaction.followup.send(embed=embed, ephemeral=True)


async def setup(bot: KiraBot) -> None:
    await bot.add_cog(Profile(bot))
