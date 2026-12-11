"""Post-download metadata, playlist, checksum, and safe archive utilities."""

from __future__ import annotations

import hashlib
import mimetypes
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path
from xml.etree import ElementTree


def checksum(path: str | Path, algorithm: str = "sha256") -> str:
    if algorithm.lower() not in {"sha256", "md5"}:
        raise ValueError("Supported checksum algorithms are sha256 and md5")
    digest = hashlib.new(algorithm.lower())
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_checksum(path: str | Path, expected: str, algorithm: str = "sha256") -> bool:
    return checksum(path, algorithm).lower() == expected.strip().lower()


def write_m3u(playlist: str | Path, files: list[str | Path]) -> Path:
    target = Path(playlist)
    target.write_text("#EXTM3U\n" + "".join(f"{Path(item).as_posix()}\n" for item in files), encoding="utf-8")
    return target


def write_nfo(path: str | Path, *, title: str, media_type: str = "movie") -> Path:
    root = ElementTree.Element(media_type)
    ElementTree.SubElement(root, "title").text = title
    ElementTree.SubElement(root, "dateadded").text = ""
    target = Path(path)
    ElementTree.ElementTree(root).write(target, encoding="utf-8", xml_declaration=True)
    return target


def normalize_audio(path: str | Path, *, target_lufs: float = -16.0) -> None:
    source = Path(path)
    executable = shutil.which("ffmpeg")
    if not executable:
        raise RuntimeError("Audio normalization requires ffmpeg")
    temporary = source.with_name(source.stem + ".normalized" + source.suffix)
    result = subprocess.run(
        [executable, "-y", "-i", str(source), "-af", f"loudnorm=I={target_lufs}:TP=-1.5:LRA=11",
         "-map_metadata", "0", str(temporary)],
        check=False, capture_output=True, text=True,
    )
    if result.returncode:
        temporary.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg audio normalization failed: {result.stderr[-1500:]}")
    temporary.replace(source)


def embed_audio_metadata(path: str | Path, *, title: str, artist: str, cover: str | Path | None = None) -> None:
    try:
        from mutagen import File as MutagenFile
    except ImportError as exc:
        raise RuntimeError("Audio metadata embedding requires the 'audio' extra (mutagen)") from exc
    source = Path(path)
    suffix = source.suffix.lower()
    audio = MutagenFile(source, easy=False)
    if audio is None:
        raise ValueError(f"Unsupported audio file: {source}")
    cover_data = Path(cover).read_bytes() if cover else None
    mime = mimetypes.guess_type(str(cover))[0] if cover else None
    if cover and not mime:
        raise ValueError(f"Could not determine cover image type: {cover}")
    if suffix == ".mp3":
        from mutagen.id3 import APIC, ID3, ID3NoHeaderError, TIT2, TPE1

        try:
            tags = ID3(source)
        except ID3NoHeaderError:
            tags = ID3()
        tags.delall("TIT2")
        tags.delall("TPE1")
        tags.add(TIT2(encoding=3, text=title))
        tags.add(TPE1(encoding=3, text=artist))
        if cover_data:
            tags.delall("APIC")
            tags.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=cover_data))
        tags.save(source)
    elif suffix == ".flac":
        from mutagen.flac import FLAC, Picture

        tags = FLAC(source)
        tags["title"] = title
        tags["artist"] = artist
        if cover_data:
            picture = Picture()
            picture.data = cover_data
            picture.type = 3
            picture.mime = mime
            tags.clear_pictures()
            tags.add_picture(picture)
        tags.save()
    elif suffix in {".m4a", ".mp4", ".m4b"}:
        from mutagen.mp4 import MP4, MP4Cover

        tags = audio if isinstance(audio, MP4) else MP4(source)
        tags["\xa9nam"] = [title]
        tags["\xa9ART"] = [artist]
        if cover_data:
            image_format = MP4Cover.FORMAT_PNG if mime == "image/png" else MP4Cover.FORMAT_JPEG
            tags["covr"] = [MP4Cover(cover_data, imageformat=image_format)]
        tags.save()
    else:
        easy_audio = MutagenFile(source, easy=True)
        if easy_audio is None or cover_data:
            raise ValueError(f"Cover art and metadata are not supported for {suffix or 'this audio format'}")
        easy_audio["title"] = title
        easy_audio["artist"] = artist
        easy_audio.save()


def extract_archive(archive: str | Path, destination: str | Path) -> list[Path]:
    archive_path, target = Path(archive), Path(destination).resolve()
    target.mkdir(parents=True, exist_ok=True)
    if zipfile.is_zipfile(archive_path):
        with zipfile.ZipFile(archive_path) as bundle:
            infos = bundle.infolist()
            members = _safe_members(target, (item.filename for item in infos))
            extracted = []
            for info, member in zip(infos, members):
                mode = info.external_attr >> 16
                if mode & 0o170000 == 0o120000:
                    raise ValueError(f"Archive contains a symbolic link: {member}")
                destination = target / member
                if info.is_dir():
                    destination.mkdir(parents=True, exist_ok=True)
                else:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with bundle.open(info) as source, destination.open("wb") as output:
                        shutil.copyfileobj(source, output)
                extracted.append(destination)
            return extracted
    if tarfile.is_tarfile(archive_path):
        with tarfile.open(archive_path) as bundle:
            members = bundle.getmembers()
            names = _safe_members(target, (item.name for item in members))
            extracted = []
            for member, name in zip(members, names):
                destination = target / name
                if member.isdir():
                    destination.mkdir(parents=True, exist_ok=True)
                    extracted.append(destination)
                elif member.isfile():
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    source = bundle.extractfile(member)
                    if source is not None:
                        with source, destination.open("wb") as output:
                            shutil.copyfileobj(source, output)
                        extracted.append(destination)
            return extracted
    if archive_path.suffix.lower() == ".7z":
        try:
            import py7zr
        except ImportError as exc:
            raise RuntimeError("7z extraction requires the 'archive-7z' extra (py7zr)") from exc
        with py7zr.SevenZipFile(archive_path) as bundle:
            names = _safe_members(target, bundle.getnames())
            bundle.extract(path=target, targets=names)
            return [target / item for item in names]
    raise ValueError(f"Unsupported archive format: {archive_path}")


def _safe_members(destination: Path, names) -> list[str]:
    safe = []
    for name in names:
        if "\\" in name:
            raise ValueError(f"Archive entry contains a platform-specific separator: {name}")
        candidate = (destination / name).resolve()
        if candidate != destination and destination not in candidate.parents:
            raise ValueError(f"Archive entry escapes the extraction directory: {name}")
        safe.append(name)
    return safe

