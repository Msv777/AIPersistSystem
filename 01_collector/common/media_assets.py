"""Content-addressed SHA-256 media extraction and LFS-aware verification."""

from __future__ import annotations

import base64
import binascii
import hashlib
import mimetypes
import os
from pathlib import Path
import re
import shutil
from typing import Any


MIN_DATA_URI_B64_LEN = 4096
MIN_STRUCTURED_B64_LEN = 256
SKIP_DATA_URI_MIMES = frozenset({"image/svg+xml"})
MEDIA_BLOCK_TYPES = frozenset({"image", "document", "audio", "video"})

DATA_URI_RE = re.compile(
    r"data:([a-zA-Z0-9.+_-]+/[a-zA-Z0-9.+_-]+)(?:;charset=[^;,]+)?;base64,([A-Za-z0-9+/=_-]{256,})"
)
ARCHIVE_MEDIA_URI_RE = re.compile(
    r"archive-media://(assets/[^\s\"'<>#]+)#mime=([^;\s\"'<>]+);sha256=([0-9a-f]{64});bytes=(\d+)"
)
LFS_POINTER_PREFIX = b"version https://git-lfs.github.com/spec/v1\n"
LFS_OID_RE = re.compile(rb"^oid sha256:([0-9a-f]{64})\r?$", re.M)

MIME_EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
    "image/tiff": ".tiff",
    "image/avif": ".avif",
    "application/pdf": ".pdf",
    "audio/mpeg": ".mp3",
    "audio/wav": ".wav",
    "audio/ogg": ".ogg",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "application/zip": ".zip",
    "application/gzip": ".gz",
}


def _long_path(path: Path) -> str:
    absolute = os.path.abspath(path)
    if os.name == "nt" and not absolute.startswith("\\\\?\\"):
        return "\\\\?\\" + absolute
    return absolute


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(_long_path(path), "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def lfs_pointer_sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        size = os.path.getsize(_long_path(path))
        if size > 1024:
            return None
        with open(_long_path(path), "rb") as stream:
            raw = stream.read(1025)
    except OSError:
        return None
    if len(raw) > 1024 or not raw.startswith(LFS_POINTER_PREFIX):
        return None
    match = LFS_OID_RE.search(raw)
    return match.group(1).decode("ascii") if match else None


def verify_asset_sha256(path: Path, expected_sha256: str) -> bool:
    if not path.is_file() or not expected_sha256:
        return False
    pointer_sha = lfs_pointer_sha256(path)
    if pointer_sha is not None:
        return pointer_sha == expected_sha256
    try:
        return sha256_file(path) == expected_sha256
    except OSError:
        return False


def decode_base64_strict(payload: str) -> bytes | None:
    clean = re.sub(r"\s+", "", payload)
    if not clean:
        return None
    try:
        if ("-" in clean or "_" in clean) and "+" not in clean and "/" not in clean:
            raw = base64.b64decode(clean.replace("-", "+").replace("_", "/"), validate=True)
        else:
            raw = base64.b64decode(clean, validate=True)
    except (binascii.Error, ValueError):
        return None
    return raw if raw else None


def _sniff_magic_extension(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"RIFF") and b"WEBP" in data[:16]:
        return ".webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if data.startswith(b"%PDF-"):
        return ".pdf"
    return ""


def extension_for_mime(media_type: str, data: bytes = b"") -> str:
    mime = (media_type or "").split(";", 1)[0].strip().lower()
    if not mime or mime == "application/octet-stream":
        sniffed = _sniff_magic_extension(data)
        if sniffed:
            return sniffed
    if mime in MIME_EXTENSIONS:
        return MIME_EXTENSIONS[mime]
    guessed = mimetypes.guess_extension(mime) or ""
    if guessed == ".jpe":
        guessed = ".jpg"
    if re.fullmatch(r"\.[a-z0-9]{1,12}", guessed, re.I):
        return guessed.lower()
    return ".bin"


def format_media_uri(entry: dict) -> str:
    return (
        f"archive-media://{entry['archivePath']}"
        f"#mime={entry['mediaType']};sha256={entry['sha256']};bytes={entry['bytes']}"
    )


class MediaAssetStager:
    """Stage deduplicated media assets by SHA-256 into temp before atomic publish."""

    def __init__(self, storage: Path, source: str, machine: str, temp_dir: Path):
        self.storage = Path(storage)
        self.source = source
        self.machine = machine
        self.temp_dir = Path(temp_dir)
        self.pending: dict[Path, Path] = {}
        self.pending_hashes: dict[Path, str] = {}
        self.records: dict[str, dict] = {}
        self.extracted_count = 0

    def stage_bytes(self, data: bytes, media_type: str) -> dict:
        mime = (media_type or "").split(";", 1)[0].strip().lower() or "application/octet-stream"
        checksum = hashlib.sha256(data).hexdigest()
        ext = extension_for_mime(mime, data)
        rel = Path("assets", self.source, self.machine, "media", checksum[:2], checksum + ext)
        target = self.storage / rel
        if target not in self.pending:
            if target.is_file():
                if not verify_asset_sha256(target, checksum):
                    raise ValueError(f"Saved media checksum mismatch: {target}")
            else:
                staged = self.temp_dir / "media_assets" / self.source / self.machine / checksum[:2] / (checksum + ext)
                staged.parent.mkdir(parents=True, exist_ok=True)
                staged.write_bytes(data)
                self.pending[target] = staged
                self.pending_hashes[target] = checksum
        entry = {
            "archivePath": rel.as_posix(),
            "sha256": checksum,
            "bytes": len(data),
            "mediaType": mime,
        }
        self.records[entry["archivePath"]] = entry
        self.extracted_count += 1
        return entry

    def publish(self) -> int:
        published = 0
        for target, staged in self.pending.items():
            if target.is_file():
                if not verify_asset_sha256(target, self.pending_hashes[target]):
                    raise ValueError(f"Saved media checksum mismatch: {target}")
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(f"{target.name}.tmp.{os.getpid()}")
            try:
                shutil.copyfile(_long_path(staged), _long_path(tmp))
                os.replace(_long_path(tmp), _long_path(target))
            except Exception:
                try:
                    if os.path.exists(_long_path(tmp)):
                        os.unlink(_long_path(tmp))
                except OSError:
                    pass
                raise
            published += 1
        return published


def externalize_string_data_uris(
    text: str,
    stager: MediaAssetStager,
    *,
    session_media: dict[str, dict] | None = None,
    min_b64_len: int = MIN_DATA_URI_B64_LEN,
) -> tuple[str, bool]:
    if ";base64," not in text:
        return text, False
    changed = False

    def _replace(match: re.Match[str]) -> str:
        nonlocal changed
        mime = match.group(1).strip().lower()
        payload = match.group(2)
        if mime in SKIP_DATA_URI_MIMES or len(payload) < min_b64_len:
            return match.group(0)
        raw = decode_base64_strict(payload)
        if raw is None:
            return match.group(0)
        entry = stager.stage_bytes(raw, mime)
        if session_media is not None:
            session_media[entry["archivePath"]] = dict(entry)
        changed = True
        return format_media_uri(entry)

    updated = DATA_URI_RE.sub(_replace, text)
    return (updated, True) if changed else (text, False)


def externalize_json_media(
    obj: Any,
    stager: MediaAssetStager,
    *,
    session_media: dict[str, dict] | None = None,
    min_data_uri_b64_len: int = MIN_DATA_URI_B64_LEN,
    min_structured_b64_len: int = MIN_STRUCTURED_B64_LEN,
) -> tuple[Any, bool]:
    if isinstance(obj, str):
        return externalize_string_data_uris(
            obj, stager, session_media=session_media, min_b64_len=min_data_uri_b64_len
        )

    if isinstance(obj, list):
        changed = False
        new_items = []
        for item in obj:
            new_item, item_changed = externalize_json_media(
                item,
                stager,
                session_media=session_media,
                min_data_uri_b64_len=min_data_uri_b64_len,
                min_structured_b64_len=min_structured_b64_len,
            )
            if item_changed:
                changed = True
            new_items.append(new_item)
        return (new_items, True) if changed else (obj, False)

    if isinstance(obj, dict):
        otype = obj.get("type")
        source = obj.get("source")
        if (
            isinstance(otype, str)
            and otype in MEDIA_BLOCK_TYPES
            and isinstance(source, dict)
            and source.get("type") == "base64"
            and isinstance(source.get("data"), str)
            and len(source["data"]) >= min_structured_b64_len
        ):
            raw = decode_base64_strict(source["data"])
            if raw is not None:
                mime = str(source.get("media_type") or source.get("mime_type") or "application/octet-stream")
                entry = stager.stage_bytes(raw, mime)
                if session_media is not None:
                    session_media[entry["archivePath"]] = dict(entry)
                new_source = {k: v for k, v in source.items() if k != "data"}
                new_source.update(
                    {
                        "type": "archive_media_ref",
                        "media_type": entry["mediaType"],
                        "path": entry["archivePath"],
                        "sha256": entry["sha256"],
                        "bytes": entry["bytes"],
                    }
                )
                return {**obj, "source": new_source}, True

        raw_b64 = obj.get("base64")
        raw_type = obj.get("type")
        if (
            "archiveMedia" not in obj
            and isinstance(raw_b64, str)
            and len(raw_b64) >= min_structured_b64_len
            and isinstance(raw_type, str)
            and "/" in raw_type
        ):
            raw = decode_base64_strict(raw_b64)
            if raw is not None:
                entry = stager.stage_bytes(raw, raw_type)
                if session_media is not None:
                    session_media[entry["archivePath"]] = dict(entry)
                new_obj = {k: v for k, v in obj.items() if k != "base64"}
                new_obj["archiveMedia"] = {
                    "path": entry["archivePath"],
                    "sha256": entry["sha256"],
                    "bytes": entry["bytes"],
                    "mediaType": entry["mediaType"],
                }
                return new_obj, True

        changed = False
        new_dict = {}
        for k, v in obj.items():
            new_v, v_changed = externalize_json_media(
                v,
                stager,
                session_media=session_media,
                min_data_uri_b64_len=min_data_uri_b64_len,
                min_structured_b64_len=min_structured_b64_len,
            )
            if v_changed:
                changed = True
            new_dict[k] = new_v
        return (new_dict, True) if changed else (obj, False)

    return obj, False


def iter_media_refs(obj: Any):
    """Yield (archive_rel_path, sha256, bytes_len) for all archive media reference formats."""
    if isinstance(obj, str):
        if "archive-media://" in obj:
            for match in ARCHIVE_MEDIA_URI_RE.finditer(obj):
                yield match.group(1), match.group(3), int(match.group(4))
        return
    if isinstance(obj, list):
        for item in obj:
            yield from iter_media_refs(item)
        return
    if isinstance(obj, dict):
        if obj.get("type") == "archive_media_ref" and obj.get("path") and obj.get("sha256"):
            yield str(obj["path"]), str(obj["sha256"]), int(obj.get("bytes") or 0)
        if obj.get("type") == "image_ref" and obj.get("path") and obj.get("sha256"):
            yield str(obj["path"]), str(obj["sha256"]), int(obj.get("bytes") or 0)
        arch_media = obj.get("archiveMedia")
        if isinstance(arch_media, dict) and arch_media.get("path") and arch_media.get("sha256"):
            yield str(arch_media["path"]), str(arch_media["sha256"]), int(arch_media.get("bytes") or 0)
        for v in obj.values():
            yield from iter_media_refs(v)
