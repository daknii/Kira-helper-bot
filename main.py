from __future__ import annotations

import logging
import os
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

from kira.cogs.tickets import (
    DivisionTicketControlView,
    DivisionTicketOpenView,
    TicketCloseView,
    TicketOpenView,
)
from kira.db.db import Database
from kira.db.shared_pg import SharedPostgres
from kira.core.discord_helpers import DEFAULT_COLOR

_LOG_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}


def resolve_log_level(raw_level: str | None) -> int:
    """Converte LOG_LEVEL em nível do módulo logging (padrão: INFO)."""
    if not raw_level:
        return logging.INFO
    return _LOG_LEVELS.get(raw_level.strip().upper(), logging.INFO)


logging.basicConfig(
    level=resolve_log_level(os.getenv("LOG_LEVEL")),
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
logger = logging.getLogger("kira_bot")


def _safe_log(level: int, msg: str, *args: object, exc_info: object = None) -> None:
    """Log without ever raising back into the global error handler."""
    try:
        logger.log(level, msg, *args, exc_info=exc_info)
    except Exception:
        pass


async def handle_app_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError,
) -> None:
    """Handler global fail-safe para erros de Slash Commands."""
    command_name = (
        interaction.command.qualified_name
        if interaction.command is not None
        else "desconhecido"
    )
    guild_id = interaction.guild_id
    channel_id = interaction.channel_id
    user_id = interaction.user.id if interaction.user is not None else None

    if isinstance(error, app_commands.MissingPermissions):
        user_message = "você não tem permissão para usar este comando."
        _safe_log(
            logging.WARNING,
            "Slash command /%s negado (MissingPermissions) | guild=%s channel=%s user=%s",
            command_name,
            guild_id,
            channel_id,
            user_id,
        )
    elif isinstance(error, app_commands.BotMissingPermissions):
        user_message = "não tenho as permissões necessárias no servidor para executar este comando."
        _safe_log(
            logging.WARNING,
            "Slash command /%s falhou (BotMissingPermissions) | guild=%s channel=%s user=%s",
            command_name,
            guild_id,
            channel_id,
            user_id,
        )
    elif isinstance(error, (app_commands.MissingRole, app_commands.MissingAnyRole)):
        user_message = "você não possui o cargo necessário para usar este comando."
        _safe_log(
            logging.WARNING,
            "Slash command /%s negado (MissingRole) | guild=%s channel=%s user=%s",
            command_name,
            guild_id,
            channel_id,
            user_id,
        )
    elif isinstance(error, app_commands.NoPrivateMessage):
        user_message = "este comando só pode ser usado dentro de um servidor."
        _safe_log(
            logging.WARNING,
            "Slash command /%s bloqueado em DM | user=%s",
            command_name,
            user_id,
        )
    elif isinstance(error, app_commands.CommandOnCooldown):
        retry = max(0.1, float(error.retry_after))
        user_message = f"aguarde `{retry:.1f}s` antes de usar este comando novamente."
        _safe_log(
            logging.WARNING,
            "Slash command /%s em cooldown (%.1fs) | guild=%s user=%s",
            command_name,
            retry,
            guild_id,
            user_id,
        )
    elif isinstance(error, app_commands.CheckFailure):
        user_message = "você não tem permissão para usar este comando."
        _safe_log(
            logging.WARNING,
            "Slash command /%s negado (CheckFailure) | guild=%s channel=%s user=%s",
            command_name,
            guild_id,
            channel_id,
            user_id,
        )
    elif isinstance(error, app_commands.TransformerError):
        user_message = (
            "um dos parâmetros informados é inválido. verifique os valores e tente novamente."
        )
        _safe_log(
            logging.WARNING,
            "Slash command /%s com parâmetro inválido (TransformerError) | guild=%s user=%s",
            command_name,
            guild_id,
            user_id,
        )
    elif isinstance(error, app_commands.CommandNotFound):
        user_message = "este comando não está disponível no momento."
        _safe_log(
            logging.WARNING,
            "Slash command não encontrado (CommandNotFound: %s) | guild=%s user=%s",
            error.name,
            guild_id,
            user_id,
        )
    else:
        original = (
            error.original if isinstance(error, app_commands.CommandInvokeError) else error
        )
        if isinstance(original, discord.Forbidden):
            user_message = "não tenho permissão suficiente para concluir esta ação."
            _safe_log(
                logging.WARNING,
                "Slash command /%s falhou com discord.Forbidden | guild=%s channel=%s user=%s",
                command_name,
                guild_id,
                channel_id,
                user_id,
            )
        else:
            user_message = (
                "ocorreu um erro interno ao executar este comando. tente novamente mais tarde."
            )
            _safe_log(
                logging.ERROR,
                "Erro inesperado no slash command /%s | guild=%s channel=%s user=%s",
                command_name,
                guild_id,
                channel_id,
                user_id,
                exc_info=(type(original), original, original.__traceback__),
            )

    embed = discord.Embed(description=user_message, color=DEFAULT_COLOR)
    try:
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)
    except Exception:
        _safe_log(
            logging.WARNING,
            "Não foi possível responder ao erro do slash command /%s | guild=%s user=%s",
            command_name,
            guild_id,
            user_id,
        )


_TRUE_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_ENV_VALUES = frozenset({"0", "false", "no", "off"})


def parse_sync_config(
    env: dict[str, str] | None = None,
) -> tuple[bool, int | None, bool, bool]:
    """Lê SYNC_COMMANDS_ON_STARTUP e SYNC_GUILD_ID (ou PRIMARY_GUILD_ID).

    Retorna (enabled, guild_id, invalid_enabled, invalid_guild_id).
    """
    source = os.environ if env is None else env
    raw_enabled = (source.get("SYNC_COMMANDS_ON_STARTUP") or "").strip().lower()
    if not raw_enabled or raw_enabled in _TRUE_ENV_VALUES:
        enabled = True
        invalid_enabled = False
    elif raw_enabled in _FALSE_ENV_VALUES:
        enabled = False
        invalid_enabled = False
    else:
        enabled = False
        invalid_enabled = True

    raw_guild = (
        source.get("SYNC_GUILD_ID") or source.get("PRIMARY_GUILD_ID") or ""
    ).strip()
    if not raw_guild:
        return enabled, None, invalid_enabled, False

    if not (raw_guild.isascii() and raw_guild.isdigit()):
        return enabled, None, invalid_enabled, True

    guild_id = int(raw_guild)
    if guild_id <= 0:
        return enabled, None, invalid_enabled, True

    return enabled, guild_id, invalid_enabled, False


async def sync_command_tree(
    tree: app_commands.CommandTree,
    env: dict[str, str] | None = None,
) -> list[app_commands.AppCommand]:
    """Sincroniza a árvore de Slash Commands conforme configuração de ambiente."""
    enabled, guild_id, invalid_enabled, invalid_guild_id = parse_sync_config(env)
    if invalid_enabled:
        logger.warning(
            "SYNC_COMMANDS_ON_STARTUP inválido; sincronização ignorada para evitar fallback global acidental."
        )
        return []

    if not enabled:
        logger.info(
            "Sincronização automática de Slash Commands desativada (SYNC_COMMANDS_ON_STARTUP=false)."
        )
        return []

    if invalid_guild_id:
        logger.warning(
            "SYNC_GUILD_ID inválido; sincronização ignorada para evitar fallback global acidental."
        )
        return []

    if guild_id is not None:
        guild_obj = discord.Object(id=guild_id)
        tree.copy_global_to(guild=guild_obj)
        synced = await tree.sync(guild=guild_obj)
        logger.info(
            "Árvore de comandos sincronizada na guild %s (%d comando(s)).",
            guild_id,
            len(synced),
        )
        return synced

    synced = await tree.sync()
    logger.info("Árvore de comandos sincronizada globalmente (%d comando(s)).", len(synced))
    return synced


class KiraBot(commands.Bot):
    """Subclasse principal do bot com suporte a Slash Commands, Cogs e SQLite assíncrono."""

    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.members = True
        intents.message_content = True

        super().__init__(command_prefix="!", intents=intents)
        shared_dsn = (
            os.getenv("SHARED_DATABASE_URL") or os.getenv("DATABASE_URL") or ""
        ).strip()
        self.db_path = Path((os.getenv("DB_PATH") or "").strip() or "bot.db")
        self.shared_pg: SharedPostgres | None = (
            SharedPostgres(shared_dsn) if shared_dsn else None
        )
        self.db: Database | SharedPostgres = (
            self.shared_pg if self.shared_pg is not None else Database(self.db_path)
        )
        self.tree.on_error = handle_app_command_error

    async def setup_hook(self) -> None:
        # 1. Inicializa PostgreSQL (com migração idempotente de bot.db local, se existir) ou SQLite
        if self.shared_pg is not None:
            await self.shared_pg.connect()
            logger.info("PostgreSQL conectado e schema da Kira verificado com sucesso.")
            if self.db_path.exists():
                legacy_db = Database(self.db_path)
                await legacy_db.init_db()
                try:
                    p_cnt, x_cnt, b_cnt, gc_cnt, w_cnt = (
                        await self.shared_pg.sync_from_local_sqlite(legacy_db)
                    )
                    logger.info(
                        "Sincronização inicial bot.db -> PostgreSQL concluída: %d perfil(is), %d xp, %d badge(s), %d guild_config(s), %d warn(s).",
                        p_cnt,
                        x_cnt,
                        b_cnt,
                        gc_cnt,
                        w_cnt,
                    )
                finally:
                    await legacy_db.close()
        else:
            assert isinstance(self.db, Database)
            await self.db.init_db()
            logger.info("Banco de dados SQLite inicializado com sucesso.")

        # 2. Carrega todos os arquivos .py dentro de cogs/
        cogs_dir = Path(__file__).parent / "kira" / "cogs"
        if cogs_dir.exists():
            for file in sorted(cogs_dir.glob("*.py")):
                if file.name.startswith("_"):
                    continue
                extension = f"kira.cogs.{file.stem}"
                try:
                    await self.load_extension(extension)
                    logger.info("Cog carregado: %s", extension)
                except Exception:
                    logger.exception("Falha ao carregar cog: %s", extension)

        # 3. Registra Views persistentes (timeout=None)
        self.add_view(TicketOpenView())
        self.add_view(DivisionTicketOpenView())
        self.add_view(DivisionTicketControlView())
        self.add_view(TicketCloseView())
        logger.info("Views persistentes registradas com sucesso.")

        # 4. Sincroniza a árvore de Slash Commands conforme variáveis de ambiente
        await sync_command_tree(self.tree)

    async def on_ready(self) -> None:
        if self.user:
            logger.info("Bot conectado como %s (ID: %s)", self.user, self.user.id)

    async def close(self) -> None:
        if self.shared_pg is not None:
            await self.shared_pg.close()
        if self.db is not self.shared_pg:
            await self.db.close()
        await super().close()


def main() -> None:
    load_dotenv()
    logging.getLogger().setLevel(resolve_log_level(os.getenv("LOG_LEVEL")))
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise RuntimeError(
            "DISCORD_TOKEN não encontrado. Crie um arquivo .env baseado em .env.example."
        )

    bot = KiraBot()
    bot.run(token, log_handler=None)


if __name__ == "__main__":
    main()
