# -*- coding: utf-8 -*-
"""3-tier media resolution, magic-byte sniffing, asset optimization, and pruning."""

from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable, Mapping, Sequence

import httpx
from PIL import Image, ImageOps, ImageSequence

from ..config import AppSettings, MediaSettings
from ..ingest.qce_client import QceClient, QceError
from ..models import (
    MediaKind,
    MediaRef,
    MediaStatus,
    NormalizedMessage,
    ResolvedMedia,
    SHANGHAI_TZ,
)
from ..paths import DigestPaths, atomic_write_bytes, resolve_qq_nt_data_root

_MD5_STEM_RE = re.compile(r"^([0-9a-f]{32})")
_DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass(frozen=True)
class SniffedImage:
    """Verified image metadata obtained from magic bytes + Pillow decoding."""

    format_name: str
    is_animated: bool
    width: int
    height: int
    byte_size: int
    sha256: str


def _detect_magic_format(header: bytes) -> str | None:
    if len(header) < 6:
        return None
    if header.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if header.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "webp"
    if header.startswith(b"BM"):
        return "bmp"
    return None


def sniff_image_bytes(data: bytes) -> SniffedImage | None:
    """Sniff magic bytes and verify decodability with Pillow (ignores filename extensions)."""
    if not data:
        return None
    magic_fmt = _detect_magic_format(data[:16])
    if magic_fmt is None:
        return None

    try:
        with Image.open(io.BytesIO(data)) as probe:
            probe.verify()
        with Image.open(io.BytesIO(data)) as im:
            im.load()
            width, height = im.size
            if width <= 0 or height <= 0:
                return None
            pil_fmt = (im.format or magic_fmt).lower()
            n_frames = int(getattr(im, "n_frames", 1) or 1)
            is_animated = n_frames > 1
    except Exception:
        return None

    sha256 = hashlib.sha256(data).hexdigest()
    return SniffedImage(
        format_name=magic_fmt if magic_fmt in ("gif", "png", "jpeg", "webp") else pil_fmt,
        is_animated=is_animated,
        width=width,
        height=height,
        byte_size=len(data),
        sha256=sha256,
    )


def sniff_image_file(path: Path) -> SniffedImage | None:
    """Read and validate an image file on disk via magic bytes + Pillow."""
    try:
        if not path.is_file() or path.stat().st_size <= 0:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    return sniff_image_bytes(data)


def _thumb_priority(path: Path) -> tuple[int, str]:
    name = path.name.lower()
    if "_720" in name:
        return (0, name)
    if "_0" in name:
        return (1, name)
    if "_198" in name:
        return (2, name)
    return (3, name)


class NtDataIndex:
    """Index of QQ NT local ``Pic`` and ``Emoji`` cache files keyed by lowercase MD5."""

    def __init__(self, nt_data_root: Path | None) -> None:
        self.nt_data_root = nt_data_root
        self._ori_by_md5: dict[str, list[Path]] = defaultdict(list)
        self._thumb_by_md5: dict[str, list[Path]] = defaultdict(list)
        self._by_filename: dict[str, list[Path]] = defaultdict(list)
        self._built = False

    def invalidate(self) -> None:
        self._ori_by_md5.clear()
        self._thumb_by_md5.clear()
        self._by_filename.clear()
        self._built = False

    def build(self) -> None:
        if self._built:
            return
        self._built = True
        if self.nt_data_root is None or not self.nt_data_root.is_dir():
            return

        scan_dirs = [
            self.nt_data_root / "Pic",
            self.nt_data_root / "Emoji" / "emoji-recv",
            self.nt_data_root / "Emoji" / "personal_emoji",
            self.nt_data_root / "Emoji" / "marketface",
        ]
        for base in scan_dirs:
            if not base.is_dir():
                continue
            is_marketface = base.name.lower() == "marketface"
            for root, dirs, files in os.walk(base):
                root_path = Path(root)
                lower_parts = {p.lower() for p in root_path.parts}
                if "oritemp" in lower_parts or "thumbtemp" in lower_parts:
                    continue
                if is_marketface and root_path.name.lower() == "json":
                    continue

                is_thumb = "thumb" in lower_parts
                for fn in files:
                    fn_lower = fn.lower()
                    if is_marketface and not fn_lower.endswith("_aio.png"):
                        # Bare <md5> in marketface is encrypted proprietary data; only index *_aio.png.
                        continue
                    fp = root_path / fn
                    self._by_filename[fn_lower].append(fp)
                    match = _MD5_STEM_RE.match(Path(fn_lower).stem)
                    if match:
                        md5 = match.group(1)
                        if is_thumb:
                            self._thumb_by_md5[md5].append(fp)
                        else:
                            self._ori_by_md5[md5].append(fp)

    def find_candidates(self, ref: MediaRef) -> list[Path]:
        """Return candidate disk paths ordered from highest quality (Ori) to thumbnails."""
        self.build()
        candidates: list[Path] = []
        seen: set[Path] = set()

        def _add(paths: Iterable[Path]) -> None:
            for p in paths:
                if p not in seen:
                    seen.add(p)
                    candidates.append(p)

        if ref.local_hint_path:
            hint = Path(ref.local_hint_path)
            if hint.is_file():
                _add([hint])

        md5 = ref.md5.lower()
        if not md5 and ref.file_name:
            m = _MD5_STEM_RE.match(Path(ref.file_name.lower()).stem)
            if m:
                md5 = m.group(1)
        if not md5 and ref.emoji_id and len(ref.emoji_id) == 32:
            md5 = ref.emoji_id.lower()

        if md5:
            _add(sorted(self._ori_by_md5.get(md5, [])))
            _add(sorted(self._thumb_by_md5.get(md5, []), key=_thumb_priority))

        if ref.file_name:
            _add(self._by_filename.get(ref.file_name.lower(), []))
        if ref.emoji_id:
            _add(self._by_filename.get(f"{ref.emoji_id.lower()}_aio.png", []))

        return candidates


def _save_resized_gif(src_bytes: bytes, max_edge: int, max_bytes: int) -> bytes | None:
    """Attempt to shrink an animated GIF to stay within ``max_bytes``."""
    try:
        with Image.open(io.BytesIO(src_bytes)) as im:
            frames: list[Image.Image] = []
            durations: list[int] = []
            for frame in ImageSequence.Iterator(im):
                durations.append(int(frame.info.get("duration", 100)))
                rgba = frame.convert("RGBA")
                rgba.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
                frames.append(rgba.convert("P", palette=Image.Palette.ADAPTIVE, colors=128))
            if not frames:
                return None
            buf = io.BytesIO()
            frames[0].save(
                buf,
                format="GIF",
                save_all=True,
                append_images=frames[1:],
                duration=durations,
                loop=int(im.info.get("loop", 0)),
                optimize=True,
            )
            out = buf.getvalue()
            if len(out) <= max_bytes:
                return out
    except Exception:
        return None
    return None


def _encode_static_image(
    src_bytes: bytes,
    *,
    max_width: int,
    quality: int,
    target_format: str,
) -> tuple[bytes, str, int, int]:
    """Normalize EXIF orientation, resize oversized photos, and encode to WebP or JPEG."""
    with Image.open(io.BytesIO(src_bytes)) as im:
        im = ImageOps.exif_transpose(im)
        if getattr(im, "is_animated", False):
            im.seek(0)
        if im.width > max_width:
            new_h = max(1, round(im.height * (max_width / im.width)))
            im = im.resize((max_width, new_h), Image.Resampling.LANCZOS)

        buf = io.BytesIO()
        fmt = target_format.lower()
        has_alpha = "A" in im.getbands() or (im.mode == "P" and "transparency" in im.info)
        if fmt == "webp":
            if has_alpha:
                im = im.convert("RGBA")
            elif im.mode != "RGB":
                im = im.convert("RGB")
            im.save(buf, format="WEBP", quality=quality, method=4)
            return buf.getvalue(), "webp", im.width, im.height

        if has_alpha or im.mode in ("RGBA", "LA", "P"):
            bg = Image.new("RGB", im.size, (255, 255, 255))
            rgba = im.convert("RGBA")
            bg.paste(rgba, mask=rgba.split()[3])
            im = bg
        elif im.mode != "RGB":
            im = im.convert("RGB")
        im.save(buf, format="JPEG", quality=quality, optimize=True)
        return buf.getvalue(), "jpeg", im.width, im.height


def materialize_asset(
    src_path: Path,
    ref: MediaRef,
    assets_dir: Path,
    asset_rel_prefix: str,
    media_settings: MediaSettings,
    *,
    tier: str,
) -> ResolvedMedia:
    """Validate, optimize, deduplicate by SHA-256, and write an asset into ``assets_dir``."""
    try:
        raw_bytes = src_path.read_bytes()
    except OSError as exc:
        return ResolvedMedia(
            media_id=ref.media_id,
            kind=ref.kind,
            status=MediaStatus.UNAVAILABLE,
            tier="none",
            reason=f"读取媒体文件失败: {exc}",
        )

    sniffed = sniff_image_bytes(raw_bytes)
    if sniffed is None:
        return ResolvedMedia(
            media_id=ref.media_id,
            kind=ref.kind,
            status=MediaStatus.UNAVAILABLE,
            tier="none",
            reason="图片文件损坏或魔数校验失败",
        )

    sha12 = sniffed.sha256[:12]
    assets_dir.mkdir(parents=True, exist_ok=True)

    if sniffed.is_animated and sniffed.format_name in ("gif", "webp"):
        ext = sniffed.format_name
        out_bytes: bytes | None = None
        final_animated = True
        out_w, out_h = sniffed.width, sniffed.height
        out_fmt = sniffed.format_name

        if sniffed.byte_size <= media_settings.max_gif_bytes:
            out_bytes = raw_bytes
        elif sniffed.format_name == "gif":
            shrunk = _save_resized_gif(raw_bytes, min(640, media_settings.max_image_width), media_settings.max_gif_bytes)
            if shrunk is not None:
                out_bytes = shrunk

        if out_bytes is None:
            # Oversized animation falls back safely to frame-0 static image.
            out_bytes, out_fmt, out_w, out_h = _encode_static_image(
                raw_bytes,
                max_width=media_settings.max_image_width,
                quality=media_settings.static_quality,
                target_format=media_settings.static_format,
            )
            ext = "jpg" if out_fmt == "jpeg" else out_fmt
            final_animated = False
    else:
        out_bytes, out_fmt, out_w, out_h = _encode_static_image(
            raw_bytes,
            max_width=media_settings.max_image_width,
            quality=media_settings.static_quality,
            target_format=media_settings.static_format,
        )
        ext = "jpg" if out_fmt == "jpeg" else out_fmt
        final_animated = False

    if not out_bytes or sniff_image_bytes(out_bytes) is None:
        return ResolvedMedia(
            media_id=ref.media_id,
            kind=ref.kind,
            status=MediaStatus.UNAVAILABLE,
            tier="none",
            reason="图片转码校验失败",
        )

    filename = f"{sha12}.{ext}"
    target_path = (assets_dir / filename).resolve()
    if not target_path.is_file() or target_path.stat().st_size == 0 or sniff_image_file(target_path) is None:
        atomic_write_bytes(target_path, out_bytes)

    rel_prefix = asset_rel_prefix.strip("/").rstrip("/")
    rel_path = f"{rel_prefix}/{filename}" if rel_prefix else filename

    return ResolvedMedia(
        media_id=ref.media_id,
        kind=ref.kind,
        status=MediaStatus.RESOLVED,
        tier=tier,  # type: ignore[arg-type]
        sha256=sniffed.sha256,
        detected_format=out_fmt,
        is_animated=final_animated,
        width=out_w,
        height=out_h,
        byte_size=target_path.stat().st_size,
        staging_path=str(src_path),
        asset_rel_path=rel_path,
        asset_abs_path=str(target_path),
    )


def _cluster_timestamps(timestamps: Sequence[int], gap_seconds: int = 30) -> list[tuple[int, int]]:
    if not timestamps:
        return []
    ordered = sorted(set(timestamps))
    windows: list[tuple[int, int]] = []
    start = ordered[0]
    end = ordered[0]
    for ts in ordered[1:]:
        if ts - end <= gap_seconds:
            end = ts
        else:
            windows.append((max(0, start - 2), end + 2))
            start = ts
            end = ts
    windows.append((max(0, start - 2), end + 2))
    return windows


class MediaResolver:
    """3-tier media resolver: local NT cache -> QCE export / marketface CDN -> UNAVAILABLE."""

    def __init__(
        self,
        settings: AppSettings,
        paths: DigestPaths,
        qce_client: QceClient | None = None,
        nt_data_root: Path | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.settings = settings
        self.paths = paths
        self.qce_client = qce_client
        resolved_nt = nt_data_root or resolve_qq_nt_data_root(settings.ingest.qq_nt_data_root)
        self.nt_index = NtDataIndex(resolved_nt)
        self._owns_http = http_client is None
        self._http = http_client or httpx.Client(timeout=12.0, follow_redirects=True)

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> "MediaResolver":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _download_marketface_cdn(self, ref: MediaRef) -> Path | None:
        if not ref.source_url or not ref.source_url.startswith("https://gxh.vip.qq.com/"):
            return None
        urls = [ref.source_url]
        if ref.source_url.endswith(".gif"):
            urls.append(ref.source_url[:-4] + ".png")
        staging_dir = self.paths.media_staging_dir / "marketface"
        staging_dir.mkdir(parents=True, exist_ok=True)
        for url in urls:
            try:
                resp = self._http.get(url)
                if resp.status_code != 200 or not resp.content:
                    continue
                sniffed = sniff_image_bytes(resp.content)
                if sniffed is None:
                    continue
                dst = staging_dir / f"{ref.emoji_id or sniffed.sha256[:12]}.{sniffed.format_name}"
                if not dst.is_file() or dst.stat().st_size == 0:
                    atomic_write_bytes(dst, resp.content)
                return dst
            except httpx.HTTPError:
                continue
        return None

    def _try_tier1_local(self, ref: MediaRef) -> Path | None:
        for cand in self.nt_index.find_candidates(ref):
            if sniff_image_file(cand) is not None:
                return cand
        return None

    def resolve_messages_media(
        self,
        messages: Sequence[NormalizedMessage],
        digest_date: str,
        *,
        selected_media_ids: set[str] | None = None,
        preview_mode: bool = False,
        max_export_windows_per_group: int = 12,
        existing_media: Mapping[str, ResolvedMedia] | None = None,
        max_images_override: int | None = None,
        qce_timeout_seconds: float | None = None,
    ) -> dict[str, ResolvedMedia]:
        """Resolve visual ``MediaRef``s across ``messages`` and return ``{media_id: ResolvedMedia}``."""
        assets_dir = (
            self.paths.preview_dir / "assets" / digest_date
            if preview_mode
            else self.paths.assets_dir_for(digest_date)
        )
        rel_prefix = f"assets/{digest_date}"
        cap_val = max_images_override if max_images_override is not None else self.settings.media.max_images_per_digest
        max_cap = max(0, cap_val)

        resolved: dict[str, ResolvedMedia] = {}
        resolved_by_md5: dict[str, ResolvedMedia] = {}
        if existing_media:
            for msg in messages:
                for ref in msg.media_refs:
                    if not ref.md5:
                        continue
                    prev = existing_media.get(ref.media_id)
                    if prev is not None and prev.status == MediaStatus.RESOLVED:
                        resolved_by_md5.setdefault(ref.md5.lower(), prev)

        def _remember_resolved(ref: MediaRef, item: ResolvedMedia) -> ResolvedMedia:
            resolved[ref.media_id] = item
            if ref.md5 and item.status == MediaStatus.RESOLVED:
                resolved_by_md5.setdefault(ref.md5.lower(), item)
            return item

        unresolved_by_group: dict[str, list[tuple[NormalizedMessage, MediaRef]]] = defaultdict(list)
        accepted_count = 0

        for msg in messages:
            for ref in msg.media_refs:
                if ref.kind not in (MediaKind.IMAGE, MediaKind.STICKER, MediaKind.MARKETFACE):
                    continue
                md5_key = ref.md5.lower() if ref.md5 else ""
                if existing_media and ref.media_id in existing_media and existing_media[ref.media_id].status == MediaStatus.RESOLVED:
                    _remember_resolved(ref, existing_media[ref.media_id])
                    continue
                if md5_key and md5_key in resolved_by_md5:
                    _remember_resolved(ref, resolved_by_md5[md5_key].model_copy(update={"media_id": ref.media_id}))
                    continue

                if selected_media_ids is not None and ref.media_id not in selected_media_ids:
                    resolved[ref.media_id] = ResolvedMedia(
                        media_id=ref.media_id,
                        kind=ref.kind,
                        status=MediaStatus.SKIPPED,
                        tier="none",
                        reason="未入选精选配图",
                    )
                    continue
                if accepted_count >= max_cap:
                    resolved[ref.media_id] = ResolvedMedia(
                        media_id=ref.media_id,
                        kind=ref.kind,
                        status=MediaStatus.SKIPPED,
                        tier="none",
                        reason="超出单日配图数量上限",
                    )
                    continue

                accepted_count += 1
                local_path = self._try_tier1_local(ref)
                if local_path is not None:
                    _remember_resolved(
                        ref,
                        materialize_asset(
                            local_path,
                            ref,
                            assets_dir,
                            rel_prefix,
                            self.settings.media,
                            tier="local_cache",
                        ),
                    )
                    continue

                if ref.kind == MediaKind.MARKETFACE:
                    mf_path = self._download_marketface_cdn(ref)
                    if mf_path is not None:
                        _remember_resolved(
                            ref,
                            materialize_asset(
                                mf_path,
                                ref,
                                assets_dir,
                                rel_prefix,
                                self.settings.media,
                                tier="remote_url",
                            ),
                        )
                        continue
                    resolved[ref.media_id] = ResolvedMedia(
                        media_id=ref.media_id,
                        kind=ref.kind,
                        status=MediaStatus.UNAVAILABLE,
                        tier="none",
                        reason="商城表情未缓存在本地且CDN拉取失败",
                    )
                    continue

                unresolved_by_group[msg.chat_id].append((msg, ref))

        # Tier 2: targeted QCE export per group for uncached muted-group images.
        for chat_id, items in unresolved_by_group.items():
            if self.qce_client is None:
                for _, ref in items:
                    resolved[ref.media_id] = ResolvedMedia(
                        media_id=ref.media_id,
                        kind=ref.kind,
                        status=MediaStatus.UNAVAILABLE,
                        tier="none",
                        reason="图片未缓存在本地且QCE客户端未启用",
                    )
                continue

            windows = _cluster_timestamps([int(m.timestamp.timestamp()) for m, _ in items])
            if len(windows) > max_export_windows_per_group:
                # Merge broadly only across selected items or cap windows cleanly.
                windows = windows[:max_export_windows_per_group]

            staging_group_dir = self.paths.media_staging_dir / f"{digest_date}_{chat_id}"
            md5_map: dict[str, Path] = {}
            name_map: dict[str, Path] = {}
            export_error: str | None = None

            export_kwargs: dict[str, object] = {"session_name": f"digest_{chat_id}"}
            if qce_timeout_seconds is not None:
                export_kwargs["timeout_seconds"] = qce_timeout_seconds

            for start_sec, end_sec in windows:
                try:
                    exp = self.qce_client.export_media_for_window(
                        chat_id,
                        start_sec,
                        end_sec,
                        staging_group_dir,
                        **export_kwargs,  # type: ignore[arg-type]
                    )
                    md5_map.update(exp.exported_files_by_md5)
                    name_map.update(exp.exported_files_by_name)
                except QceError as exc:
                    export_error = str(exc)

            for _, ref in items:
                hit_path = (
                    (md5_map.get(ref.md5.lower()) if ref.md5 else None)
                    or (name_map.get(ref.file_name.lower()) if ref.file_name else None)
                )
                if hit_path is not None and sniff_image_file(hit_path) is not None:
                    _remember_resolved(
                        ref,
                        materialize_asset(
                            hit_path,
                            ref,
                            assets_dir,
                            rel_prefix,
                            self.settings.media,
                            tier="qce_export",
                        ),
                    )
                else:
                    # Re-check Tier 1 in case QCE export populated QQ's nt_data cache.
                    if hit_path is None:
                        self.nt_index.invalidate()
                        recheck = self._try_tier1_local(ref)
                    else:
                        recheck = None
                    if recheck is not None:
                        _remember_resolved(
                            ref,
                            materialize_asset(
                                recheck,
                                ref,
                                assets_dir,
                                rel_prefix,
                                self.settings.media,
                                tier="qce_export",
                            ),
                        )
                    else:
                        reason = f"QCE导出拉取失败: {export_error}" if export_error else "图片未缓存且QCE未导出到资源"
                        resolved[ref.media_id] = ResolvedMedia(
                            media_id=ref.media_id,
                            kind=ref.kind,
                            status=MediaStatus.UNAVAILABLE,
                            tier="none",
                            reason=reason[:120],
                        )

        return resolved


def _dir_size_bytes(folder: Path) -> int:
    total = 0
    for root, _, files in os.walk(folder):
        for fn in files:
            try:
                total += (Path(root) / fn).stat().st_size
            except OSError:
                pass
    return total


def prune_vault_assets(
    assets_root: Path,
    *,
    retention_days: int = 21,
    max_assets_mb: int = 150,
    keep_dates: set[str] | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """Prune aged or oversized ``YYYY-MM-DD`` folders under ``digests/assets/``."""
    if not assets_root.is_dir():
        return {"removed_dirs": 0, "freed_bytes": 0}

    ref_now = (now or datetime.now(SHANGHAI_TZ)).date()
    cutoff = ref_now - timedelta(days=max(1, retention_days))
    protected = set(keep_dates or set())
    removed_dirs = 0
    freed_bytes = 0

    date_dirs: list[tuple[date, Path]] = []
    for child in sorted(assets_root.iterdir()):
        if not child.is_dir() or not _DATE_DIR_RE.match(child.name):
            continue
        try:
            d = datetime.strptime(child.name, "%Y-%m-%d").date()
        except ValueError:
            continue
        if d < cutoff and child.name not in protected:
            sz = _dir_size_bytes(child)
            shutil.rmtree(child, ignore_errors=True)
            removed_dirs += 1
            freed_bytes += sz
        else:
            date_dirs.append((d, child))

    budget_bytes = max(1, max_assets_mb) * 1024 * 1024
    date_dirs.sort(key=lambda pair: pair[0])
    total_size = sum(_dir_size_bytes(p) for _, p in date_dirs)

    for _, folder in date_dirs:
        if total_size <= budget_bytes:
            break
        if folder.name in protected:
            continue
        sz = _dir_size_bytes(folder)
        shutil.rmtree(folder, ignore_errors=True)
        total_size -= sz
        removed_dirs += 1
        freed_bytes += sz

    return {"removed_dirs": removed_dirs, "freed_bytes": freed_bytes}


def prune_external_runtime(
    paths: DigestPaths,
    *,
    raw_retention_days: int = 7,
    staging_retention_days: int = 7,
    max_staging_mb: int = 500,
    now: datetime | None = None,
) -> dict[str, int]:
    """Clean expired external ``raw/``, ``media_staging/``, and old ``preview/`` artifacts."""
    now_ts = (now or datetime.now(SHANGHAI_TZ)).timestamp()
    removed_files = 0
    freed_bytes = 0

    def _prune_by_age(root_dir: Path, max_age_days: int) -> None:
        nonlocal removed_files, freed_bytes
        if not root_dir.is_dir():
            return
        cutoff_ts = now_ts - max(1, max_age_days) * 86400
        for root, dirs, files in os.walk(root_dir, topdown=False):
            for fn in files:
                fp = Path(root) / fn
                try:
                    st = fp.stat()
                    if st.st_mtime < cutoff_ts:
                        fp.unlink(missing_ok=True)
                        removed_files += 1
                        freed_bytes += st.st_size
                except OSError:
                    pass
            for dn in dirs:
                dp = Path(root) / dn
                try:
                    if not any(dp.iterdir()):
                        dp.rmdir()
                except OSError:
                    pass

    _prune_by_age(paths.raw_dir, raw_retention_days)
    _prune_by_age(paths.media_staging_dir, staging_retention_days)
    _prune_by_age(paths.preview_dir, staging_retention_days)

    if paths.media_staging_dir.is_dir():
        budget = max(1, max_staging_mb) * 1024 * 1024
        all_files: list[tuple[float, int, Path]] = []
        total = 0
        for root, _, files in os.walk(paths.media_staging_dir):
            for fn in files:
                fp = Path(root) / fn
                try:
                    st = fp.stat()
                    all_files.append((st.st_mtime, st.st_size, fp))
                    total += st.st_size
                except OSError:
                    pass
        all_files.sort(key=lambda item: item[0])
        for _, sz, fp in all_files:
            if total <= budget:
                break
            try:
                fp.unlink(missing_ok=True)
                total -= sz
                removed_files += 1
                freed_bytes += sz
            except OSError:
                pass

    return {"removed_files": removed_files, "freed_bytes": freed_bytes}
