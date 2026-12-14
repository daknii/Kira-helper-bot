from __future__ import annotations

import asyncio
import io
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver
from PIL import Image, ImageDraw, ImageFont, ImageOps

CARD_WIDTH = 900
CARD_HEIGHT = 470
BANNER_HEIGHT = 140
AVATAR_SIZE = 124
CARD_RADIUS = 24

BG_COLOR = (24, 25, 28, 255)
SURFACE_COLOR = (22, 23, 27, 175)
BORDER_COLOR = (255, 255, 255, 32)
TEXT_PRIMARY = (242, 243, 245, 255)
TEXT_SECONDARY = (205, 210, 218, 255)
TEXT_MUTED = (158, 163, 174, 255)

ALLOWED_CONTENT_TYPES = {"image/png", "image/jpeg", "image/jpg", "image/webp"}
MAX_IMAGE_BYTES = 5 * 1024 * 1024  # 5 MB
MAX_REDIRECTS = 3
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_NUMERIC_SOCKET_FLAGS = socket.AI_NUMERICHOST | socket.AI_NUMERICSERV


class UnsafeURLError(ValueError):
    """Raised when an image URL or resolved destination violates SSRF policy."""


def is_public_ip(address: str) -> bool:
    """Return True only if address is a globally routable public IPv4/IPv6 address."""
    cleaned = address.split("%", 1)[0].strip()
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return False

    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped

    return bool(
        ip.is_global
        and not (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_unspecified
            or ip.is_reserved
        )
    )


def _is_blocked_hostname(hostname: str) -> bool:
    normalized = hostname.strip().lower().rstrip(".")
    if not normalized:
        return True
    if normalized == "localhost" or normalized.endswith(".localhost"):
        return True
    return False


def validate_static_https_url(url: str | None) -> str | None:
    """Validate URL syntax, HTTPS scheme, absence of credentials, and host/literal IP."""
    if not url or not isinstance(url, str):
        return None
    candidate = url.strip()
    if not candidate:
        return None

    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return None

    if parsed.scheme.lower() != "https":
        return None
    if parsed.username is not None or parsed.password is not None:
        return None

    try:
        _ = parsed.port
    except ValueError:
        return None

    hostname = parsed.hostname
    if not hostname or _is_blocked_hostname(hostname):
        return None

    try:
        ipaddress.ip_address(hostname.split("%", 1)[0])
    except ValueError:
        # Not a literal IP; hostname will be validated after DNS resolution.
        pass
    else:
        if not is_public_ip(hostname):
            return None

    return candidate


async def _default_getaddrinfo(
    host: str,
    port: int,
    family: int,
) -> list[tuple[Any, ...]]:
    loop = asyncio.get_running_loop()
    return await loop.getaddrinfo(
        host,
        port,
        family=family,
        type=socket.SOCK_STREAM,
    )


class SafeResolver(AbstractResolver):
    """aiohttp resolver that validates every resolved IP before TCP connection."""

    def __init__(
        self,
        getaddrinfo_fn: Callable[[str, int, int], Awaitable[list[tuple[Any, ...]]]] | None = None,
    ) -> None:
        self._getaddrinfo = getaddrinfo_fn or _default_getaddrinfo

    async def resolve(
        self,
        host: str,
        port: int = 0,
        family: socket.AddressFamily = socket.AF_UNSPEC,
    ) -> list[dict[str, Any]]:
        if not host or _is_blocked_hostname(host):
            raise UnsafeURLError("Blocked destination host.")

        try:
            infos = await self._getaddrinfo(host, port, int(family))
        except OSError as exc:
            raise UnsafeURLError("Host resolution failed.") from exc

        if not infos:
            raise UnsafeURLError("Host resolution returned no addresses.")

        results: list[dict[str, Any]] = []
        for res_family, _, proto, _, sockaddr in infos:
            if res_family == socket.AF_INET6:
                if len(sockaddr) < 2:
                    continue
                ip_str = str(sockaddr[0])
                res_port = int(sockaddr[1])
                if len(sockaddr) >= 4 and sockaddr[3]:
                    raise UnsafeURLError("Scoped link-local IPv6 destination is not permitted.")
            elif res_family == socket.AF_INET:
                ip_str = str(sockaddr[0])
                res_port = int(sockaddr[1])
            else:
                continue

            if not is_public_ip(ip_str):
                raise UnsafeURLError("Destination resolved to a non-public IP address.")

            results.append(
                {
                    "hostname": host,
                    "host": ip_str,
                    "port": res_port,
                    "family": res_family,
                    "proto": proto,
                    "flags": _NUMERIC_SOCKET_FLAGS,
                }
            )

        if not results:
            raise UnsafeURLError("No valid public IP addresses resolved.")

        return results

    async def close(self) -> None:
        return None


def create_safe_http_session() -> aiohttp.ClientSession:
    """Create an aiohttp ClientSession pinned to SafeResolver with DNS caching disabled."""
    connector = aiohttp.TCPConnector(
        resolver=SafeResolver(),
        use_dns_cache=False,
    )
    return aiohttp.ClientSession(connector=connector, trust_env=False)

FONTS_DIR = Path(__file__).resolve().parent.parent / "assets" / "fonts"

REGULAR_FONT_CANDIDATES = [
    FONTS_DIR / "Inter-Regular.ttf",
    FONTS_DIR / "regular.ttf",
    Path("C:/Windows/Fonts/segoeui.ttf"),
    Path("C:/Windows/Fonts/arial.ttf"),
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    Path("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"),
]

BOLD_FONT_CANDIDATES = [
    FONTS_DIR / "Inter-Bold.ttf",
    FONTS_DIR / "bold.ttf",
    Path("C:/Windows/Fonts/segoeuib.ttf"),
    Path("C:/Windows/Fonts/arialbd.ttf"),
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    Path("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
]


@dataclass(slots=True)
class ProfileCardData:
    display_name: str
    username: str
    rank_name: str
    rank_category: str
    joined_at: str
    created_at: str
    bio: str
    accent_hex: str
    badges: list[str] = field(default_factory=list)
    avatar_bytes: bytes | None = None
    banner_bytes: bytes | None = None
    level: int = 0
    xp: int = 0
    xp_next: int = 100
    rank_pos: int | None = None


def _hex_to_rgb(hex_color: str, fallback: tuple[int, int, int] = (180, 188, 200)) -> tuple[int, int, int]:
    cleaned = hex_color.strip().lstrip("#")
    if len(cleaned) != 6:
        return fallback
    try:
        return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))
    except ValueError:
        return fallback


def _blend(c1: tuple[int, int, int], c2: tuple[int, int, int], alpha: float) -> tuple[int, int, int, int]:
    r = int(c1[0] * (1 - alpha) + c2[0] * alpha)
    g = int(c1[1] * (1 - alpha) + c2[1] * alpha)
    b = int(c1[2] * (1 - alpha) + c2[2] * alpha)
    return (r, g, b, 255)


def _load_font(size: int, *, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = BOLD_FONT_CANDIDATES if bold else REGULAR_FONT_CANDIDATES
    for path in candidates:
        if path.exists():
            try:
                return ImageFont.truetype(str(path), size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _text_width(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont | ImageFont.ImageFont) -> float:
    bbox = draw.textbbox((0, 0), text, font=font)
    return float(bbox[2] - bbox[0])


def _truncate_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: float,
) -> str:
    if _text_width(draw, text, font) <= max_width:
        return text
    ellipsis = "..."
    trimmed = text
    while trimmed and _text_width(draw, trimmed + ellipsis, font) > max_width:
        trimmed = trimmed[:-1]
    return (trimmed.rstrip() + ellipsis) if trimmed else ellipsis


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: float,
    max_lines: int = 2,
) -> list[str]:
    cleaned = " ".join(text.replace("\r", " ").replace("\n", " ").split())
    if not cleaned:
        return []

    words = cleaned.split(" ")
    lines: list[str] = []
    current = ""

    for idx, word in enumerate(words):
        candidate = f"{current} {word}".strip() if current else word
        if _text_width(draw, candidate, font) <= max_width:
            current = candidate
            continue

        if current:
            lines.append(current)
            current = word
        else:
            lines.append(_truncate_text(draw, word, font, max_width))
            current = ""

        if len(lines) == max_lines - 1:
            remaining = " ".join([current, *words[idx + 1 :]]).strip()
            lines.append(_truncate_text(draw, remaining, font, max_width))
            return lines

    if current and len(lines) < max_lines:
        lines.append(_truncate_text(draw, current, font, max_width))

    return lines


def _draw_diamond(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    radius: float,
    fill: tuple[int, int, int, int],
) -> None:
    points = [
        (cx, cy - radius),
        (cx + radius, cy),
        (cx, cy + radius),
        (cx - radius, cy),
    ]
    draw.polygon(points, fill=fill)


def _create_default_banner(accent_rgb: tuple[int, int, int]) -> Image.Image:
    bg = Image.new("RGBA", (CARD_WIDTH, CARD_HEIGHT), BG_COLOR)
    draw = ImageDraw.Draw(bg)

    top_color = _blend((24, 25, 28), accent_rgb, 0.28)
    bottom_color = (18, 19, 22, 255)
    for y in range(CARD_HEIGHT):
        t = y / max(CARD_HEIGHT - 1, 1)
        row_color = _blend(top_color[:3], bottom_color[:3], t)
        draw.line([(0, y), (CARD_WIDTH, y)], fill=row_color)

    # Linhas geométricas discretas no canto direito (em camada RGBA separada para alpha_composite)
    overlay = Image.new("RGBA", (CARD_WIDTH, CARD_HEIGHT), (0, 0, 0, 0))
    ov_draw = ImageDraw.Draw(overlay)
    accent_subtle = (*accent_rgb, 48)
    accent_faint = (*accent_rgb, 22)
    ov_draw.polygon(
        [(620, 0), (900, 0), (900, CARD_HEIGHT), (460, CARD_HEIGHT)],
        fill=accent_faint,
    )
    ov_draw.line([(460, CARD_HEIGHT), (620, 0)], fill=accent_subtle, width=2)
    ov_draw.line([(530, CARD_HEIGHT), (690, 0)], fill=accent_subtle, width=1)
    return Image.alpha_composite(bg, overlay)


def _prepare_banner(banner_bytes: bytes | None, accent_rgb: tuple[int, int, int]) -> Image.Image:
    if banner_bytes:
        try:
            with Image.open(io.BytesIO(banner_bytes)) as raw:
                fitted = ImageOps.fit(
                    raw.convert("RGBA"),
                    (CARD_WIDTH, CARD_HEIGHT),
                    method=Image.Resampling.LANCZOS,
                )
            # Overlay escuro progressivo: foto mais nítida no topo e mais escura no corpo para leitura
            overlay = Image.new("RGBA", (CARD_WIDTH, CARD_HEIGHT), (0, 0, 0, 0))
            ov_draw = ImageDraw.Draw(overlay)
            for y in range(CARD_HEIGHT):
                if y < BANNER_HEIGHT:
                    t = y / max(BANNER_HEIGHT - 1, 1)
                    alpha = int(45 + t * 95)  # 45 -> 140
                else:
                    t = (y - BANNER_HEIGHT) / max(CARD_HEIGHT - BANNER_HEIGHT - 1, 1)
                    alpha = int(155 + t * 40)  # 155 -> 195
                ov_draw.line([(0, y), (CARD_WIDTH, y)], fill=(12, 13, 16, alpha))
            return Image.alpha_composite(fitted, overlay)
        except Exception:
            pass
    return _create_default_banner(accent_rgb)


def _prepare_circular_avatar(
    avatar_bytes: bytes | None,
    display_name: str,
    accent_rgb: tuple[int, int, int],
) -> Image.Image:
    scale = 2
    size_hi = AVATAR_SIZE * scale
    ring_pad = 6 * scale
    outer_pad = 12 * scale
    total_hi = size_hi + outer_pad * 2

    canvas = Image.new("RGBA", (total_hi, total_hi), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)

    # Aro externo escuro (recorte contra o banner)
    draw.ellipse((0, 0, total_hi - 1, total_hi - 1), fill=BG_COLOR)
    # Aro fino na cor de destaque
    ring_start = outer_pad - ring_pad
    ring_end = total_hi - 1 - (outer_pad - ring_pad)
    draw.ellipse((ring_start, ring_start, ring_end, ring_end), fill=(*accent_rgb, 255))

    avatar_img: Image.Image | None = None
    if avatar_bytes:
        try:
            with Image.open(io.BytesIO(avatar_bytes)) as raw:
                avatar_img = ImageOps.fit(
                    raw.convert("RGBA"),
                    (size_hi, size_hi),
                    method=Image.Resampling.LANCZOS,
                )
        except Exception:
            avatar_img = None

    if avatar_img is None:
        avatar_img = Image.new("RGBA", (size_hi, size_hi), SURFACE_COLOR)
        fb_draw = ImageDraw.Draw(avatar_img)
        initial = (display_name.strip()[:1] or "?").upper()
        fb_font = _load_font(84, bold=True)
        bbox = fb_draw.textbbox((0, 0), initial, font=fb_font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        fb_draw.text(
            ((size_hi - tw) / 2 - bbox[0], (size_hi - th) / 2 - bbox[1]),
            initial,
            font=fb_font,
            fill=TEXT_PRIMARY,
        )

    mask = Image.new("L", (size_hi, size_hi), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size_hi - 1, size_hi - 1), fill=255)
    canvas.paste(avatar_img, (outer_pad, outer_pad), mask)

    final_size = AVATAR_SIZE + 12
    return canvas.resize((final_size, final_size), Image.Resampling.LANCZOS)


def _apply_rounded_corners(image: Image.Image, radius: int) -> Image.Image:
    scale = 2
    w, h = image.size
    mask_hi = Image.new("L", (w * scale, h * scale), 0)
    ImageDraw.Draw(mask_hi).rounded_rectangle(
        (0, 0, w * scale - 1, h * scale - 1),
        radius=radius * scale,
        fill=255,
    )
    mask = mask_hi.resize((w, h), Image.Resampling.LANCZOS)
    result = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    result.paste(image, (0, 0), mask)
    return result


def _session_has_safe_resolver(session: aiohttp.ClientSession) -> bool:
    connector = getattr(session, "connector", None)
    resolver = getattr(connector, "_resolver", None)
    return isinstance(resolver, SafeResolver)


async def fetch_image_bytes(
    session: aiohttp.ClientSession,
    url: str | None,
    *,
    max_bytes: int = MAX_IMAGE_BYTES,
    max_redirects: int = MAX_REDIRECTS,
    resolver: SafeResolver | None = None,
) -> bytes | None:
    """Baixa uma imagem HTTPS pública com proteção contra SSRF, redirects manuais e limite de tamanho."""
    current_url = validate_static_https_url(url)
    if current_url is None:
        return None

    use_preflight_resolver = resolver is not None or not _session_has_safe_resolver(session)
    active_resolver = resolver if resolver is not None else (SafeResolver() if use_preflight_resolver else None)

    timeout = aiohttp.ClientTimeout(total=5)
    visited: set[str] = {current_url}

    try:
        for hop in range(max_redirects + 1):
            parsed = urlsplit(current_url)
            hostname = parsed.hostname
            if not hostname:
                return None
            port = parsed.port or 443

            if active_resolver is not None:
                await active_resolver.resolve(hostname, port)

            redirect_location: str | None = None
            async with session.get(
                current_url,
                timeout=timeout,
                allow_redirects=False,
            ) as resp:
                if resp.status in REDIRECT_STATUSES:
                    if hop >= max_redirects:
                        return None
                    redirect_location = resp.headers.get("Location")
                elif resp.status != 200:
                    return None
                else:
                    content_type = (
                        (resp.headers.get("Content-Type") or "")
                        .split(";")[0]
                        .strip()
                        .lower()
                    )
                    if content_type and content_type not in ALLOWED_CONTENT_TYPES:
                        return None

                    content_length = resp.headers.get("Content-Length")
                    if (
                        content_length
                        and content_length.isdigit()
                        and int(content_length) > max_bytes
                    ):
                        return None

                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.content.iter_chunked(65536):
                        total += len(chunk)
                        if total > max_bytes:
                            return None
                        chunks.append(chunk)
                    return b"".join(chunks)

            if not redirect_location:
                return None

            next_url = validate_static_https_url(urljoin(current_url, redirect_location))
            if next_url is None or next_url in visited:
                return None

            visited.add(next_url)
            current_url = next_url

        return None
    except (UnsafeURLError, aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError):
        return None


def render_profile_card(data: ProfileCardData) -> io.BytesIO:
    """Renderiza o card de perfil em PNG (900x470) com estética minimalista escura."""
    accent_rgb = _hex_to_rgb(data.accent_hex)
    accent_rgba = (*accent_rgb, 255)

    card = _prepare_banner(data.banner_bytes, accent_rgb)

    # Camada UI em RGBA para que transparências sejam compostas corretamente sobre a foto
    ui = Image.new("RGBA", (CARD_WIDTH, CARD_HEIGHT), (0, 0, 0, 0))
    draw = ImageDraw.Draw(ui)

    # Linha divisória sutil abaixo da área superior
    draw.rectangle((0, BANNER_HEIGHT - 2, CARD_WIDTH, BANNER_HEIGHT), fill=(*accent_rgb, 140))

    # Avatar circular sobreposto à área superior e à linha divisória
    avatar_widget = _prepare_circular_avatar(data.avatar_bytes, data.display_name, accent_rgb)
    avatar_x = 36
    avatar_y = 70
    ui.alpha_composite(avatar_widget, (avatar_x, avatar_y))

    # Fontes
    font_name = _load_font(28, bold=True)
    font_user = _load_font(15, bold=False)
    font_pill = _load_font(13, bold=True)
    font_label = _load_font(11, bold=True)
    font_value = _load_font(16, bold=True)
    font_bio = _load_font(14, bold=False)
    font_badge = _load_font(13, bold=False)

    # Cabeçalho (à direita do avatar)
    header_x = 192
    header_right = CARD_WIDTH - 36

    # Pill da patente (alinhada à direita no topo do cabeçalho)
    pill_text = data.rank_name.upper()
    pill_text_w = _text_width(draw, pill_text, font_pill)
    pill_w = int(pill_text_w + 38)
    pill_h = 28
    pill_x = header_right - pill_w
    pill_y = 152

    pill_bg = _blend(SURFACE_COLOR[:3], accent_rgb, 0.22)
    draw.rounded_rectangle(
        (pill_x, pill_y, pill_x + pill_w, pill_y + pill_h),
        radius=14,
        fill=pill_bg,
        outline=(*accent_rgb, 200),
        width=1,
    )
    _draw_diamond(draw, pill_x + 15, pill_y + pill_h / 2, 4.5, accent_rgba)
    draw.text((pill_x + 26, pill_y + 6), pill_text, font=font_pill, fill=TEXT_PRIMARY)

    # Nome de exibição (truncado para não encostar na pill)
    max_name_w = max(140.0, pill_x - header_x - 16)
    display_name = _truncate_text(draw, data.display_name, font_name, max_name_w)
    draw.text((header_x, 148), display_name, font=font_name, fill=TEXT_PRIMARY)

    # Subtítulo: @username · categoria da patente
    subtitle = f"@{data.username}"
    if data.rank_category:
        subtitle = f"{subtitle}  ·  {data.rank_category.lower()}"
    subtitle = _truncate_text(draw, subtitle, font_user, header_right - header_x)
    draw.text((header_x, 184), subtitle, font=font_user, fill=TEXT_MUTED)

    # Faixa de 3 blocos informativos
    stats_y = 222
    stats_h = 54
    gap = 12
    total_w = CARD_WIDTH - 72
    box_w = (total_w - gap * 2) // 3
    stats_items = [
        ("PATENTE", data.rank_name),
        ("NO SERVIDOR", data.joined_at),
        ("CONTA CRIADA", data.created_at),
    ]

    for idx, (label, value) in enumerate(stats_items):
        bx = 36 + idx * (box_w + gap)
        draw.rounded_rectangle(
            (bx, stats_y, bx + box_w, stats_y + stats_h),
            radius=12,
            fill=SURFACE_COLOR,
            outline=BORDER_COLOR,
            width=1,
        )
        draw.text((bx + 14, stats_y + 9), label, font=font_label, fill=TEXT_MUTED)
        val_text = _truncate_text(draw, value, font_value, box_w - 28)
        draw.text((bx + 14, stats_y + 26), val_text, font=font_value, fill=TEXT_PRIMARY)

    # Bloco de Bio ("SOBRE MIM")
    bio_y = 288
    bio_h = 64
    draw.rounded_rectangle(
        (36, bio_y, CARD_WIDTH - 36, bio_y + bio_h),
        radius=12,
        fill=SURFACE_COLOR,
        outline=BORDER_COLOR,
        width=1,
    )
    # Barra lateral de destaque dentro do bloco de bio
    draw.rounded_rectangle(
        (44, bio_y + 10, 48, bio_y + bio_h - 10),
        radius=2,
        fill=accent_rgba,
    )
    draw.text((58, bio_y + 8), "SOBRE MIM", font=font_label, fill=TEXT_MUTED)

    bio_max_w = CARD_WIDTH - 36 - 58 - 14
    if data.bio.strip():
        bio_lines = _wrap_text(draw, data.bio, font_bio, bio_max_w, max_lines=2)
        for line_idx, line in enumerate(bio_lines):
            draw.text((58, bio_y + 24 + line_idx * 18), line, font=font_bio, fill=TEXT_SECONDARY)
    else:
        draw.text(
            (58, bio_y + 29),
            "nenhuma bio definida  ·  use /editar-perfil para personalizar",
            font=font_bio,
            fill=TEXT_MUTED,
        )

    # Bloco de Progresso de XP / Nível
    xp_y = 364
    xp_h = 44
    draw.rounded_rectangle(
        (36, xp_y, CARD_WIDTH - 36, xp_y + xp_h),
        radius=12,
        fill=SURFACE_COLOR,
        outline=BORDER_COLOR,
        width=1,
    )
    rank_suffix = f"  ·  #{data.rank_pos}" if data.rank_pos is not None else ""
    left_xp_label = f"NÍVEL {data.level}{rank_suffix}"
    right_xp_label = f"{data.xp} / {max(1, data.xp_next)} XP"
    draw.text((50, xp_y + 8), left_xp_label, font=font_label, fill=TEXT_PRIMARY)
    right_w = _text_width(draw, right_xp_label, font_label)
    draw.text((CARD_WIDTH - 50 - right_w, xp_y + 8), right_xp_label, font=font_label, fill=TEXT_MUTED)

    bar_x1 = 50
    bar_x2 = CARD_WIDTH - 50
    bar_y1 = xp_y + 27
    bar_y2 = xp_y + 35
    draw.rounded_rectangle(
        (bar_x1, bar_y1, bar_x2, bar_y2),
        radius=4,
        fill=(255, 255, 255, 22),
    )
    ratio = min(1.0, max(0.0, data.xp / max(1, data.xp_next)))
    fill_w = int((bar_x2 - bar_x1) * ratio)
    if fill_w >= 6:
        draw.rounded_rectangle(
            (bar_x1, bar_y1, bar_x1 + fill_w, bar_y2),
            radius=4,
            fill=accent_rgba,
        )

    # Rodapé: Conquistas / Badges
    badges_y = 422
    badge_h = 28
    cursor_x = 36
    max_x = CARD_WIDTH - 36

    if not data.badges:
        draw.text((cursor_x, badges_y + 6), "sem conquistas ainda", font=font_badge, fill=TEXT_MUTED)
    else:
        remaining = len(data.badges)
        for idx, badge_name in enumerate(data.badges):
            label = badge_name.strip().lower()
            if not label:
                remaining -= 1
                continue

            tw = _text_width(draw, label, font_badge)
            bw = int(tw + 30)

            # Reserva espaço para o indicador "+N" se houver mais badges depois desta
            reserve = 48 if idx < len(data.badges) - 1 else 0
            if cursor_x + bw + reserve > max_x:
                overflow_text = f"+{remaining}"
                ow = int(_text_width(draw, overflow_text, font_badge) + 20)
                draw.rounded_rectangle(
                    (cursor_x, badges_y, cursor_x + ow, badges_y + badge_h),
                    radius=10,
                    fill=SURFACE_COLOR,
                    outline=BORDER_COLOR,
                    width=1,
                )
                draw.text((cursor_x + 10, badges_y + 6), overflow_text, font=font_badge, fill=TEXT_MUTED)
                break

            badge_bg = _blend(SURFACE_COLOR[:3], accent_rgb, 0.14)
            badge_border = _blend(BORDER_COLOR[:3], accent_rgb, 0.45)
            draw.rounded_rectangle(
                (cursor_x, badges_y, cursor_x + bw, badges_y + badge_h),
                radius=10,
                fill=badge_bg,
                outline=badge_border,
                width=1,
            )
            _draw_diamond(draw, cursor_x + 12, badges_y + badge_h / 2, 3.5, accent_rgba)
            draw.text((cursor_x + 21, badges_y + 6), label, font=font_badge, fill=TEXT_PRIMARY)
            cursor_x += bw + 8
            remaining -= 1

    # Borda externa sutil + composição da camada UI + cantos arredondados
    draw.rounded_rectangle(
        (0, 0, CARD_WIDTH - 1, CARD_HEIGHT - 1),
        radius=CARD_RADIUS,
        outline=BORDER_COLOR,
        width=1,
    )
    card = Image.alpha_composite(card, ui)
    final_card = _apply_rounded_corners(card, CARD_RADIUS)

    buffer = io.BytesIO()
    final_card.save(buffer, format="PNG", optimize=True)
    buffer.seek(0)
    return buffer
