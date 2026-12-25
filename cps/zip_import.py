# -*- coding: utf-8 -*-

#  This file is part of the Calibre-Web (https://github.com/janeczku/calibre-web)
#    Copyright (C) 2026 THC Labs
#
#  This program is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with this program. If not, see <http://www.gnu.org/licenses/>.

import hashlib
import json
import os
import posixpath
import re
import shutil
import stat
import tempfile
import time
import zipfile
from typing import Dict, List, Optional, Set, Tuple

from lxml import etree
from markupsafe import Markup

from . import calibre_db, config, db, epub_helper, helper, isoLanguages, logger, uploader
from .binary_helper import SUPPORTED_UNRAR_BINARIES, resolve_binary_path
from .file_helper import get_temp_dir
from .string_helper import strip_whitespaces

log = logger.create()

MAX_EBOOK_ENTRY_BYTES = 512 * 1024 * 1024
MAX_META_ENTRY_BYTES = 15 * 1024 * 1024
STALE_STAGE_SECONDS = 6 * 3600
IGNORED_BASENAMES = {
    "metadata.db",
    "metadata_db_prefs_backup.json",
    "thumbs.db",
    "desktop.ini",
}
COVER_BASENAMES = ("cover.jpg", "cover.jpeg", "cover.png", "cover.webp")
UPLOAD_ID_RE = re.compile(r"^[a-fA-F0-9]{16,64}$")
HASH_CHUNK_BYTES = 64 * 1024

OPF_NS = {
    "pkg": "http://www.idpf.org/2007/opf",
    "dc": "http://purl.org/dc/elements/1.1/",
}


def get_uploader_tag_name(user) -> Optional[str]:
    """Return 'Subido por: <username>' for an authenticated non-anonymous user."""
    if not user:
        return None
    if not getattr(user, "is_authenticated", False) or getattr(user, "is_anonymous", False):
        return None
    raw_name = getattr(user, "name", "") or ""
    clean_name = strip_whitespaces(str(raw_name).replace(",", " "))
    if not clean_name:
        return None
    return f"Subido por: {clean_name}"


def user_can_delete_book(user, book) -> bool:
    """Return True if user has global delete rights or uploaded this book ('Subido por: <user>')."""
    if not user or not getattr(user, "is_authenticated", False) or getattr(user, "is_anonymous", False):
        return False
    if hasattr(user, "role_delete_books") and user.role_delete_books():
        return True
    if not book:
        return False
    uploader_tag = get_uploader_tag_name(user)
    if not uploader_tag:
        return False
    tags = getattr(book, "tags", None) or []
    return any((getattr(t, "name", None) or "").casefold() == uploader_tag.casefold() for t in tags)


def sha256_file(path: str) -> str:
    """Compute SHA-256 hex digest of a file in 64 KB chunks."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(HASH_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def find_exact_binary_duplicate(file_path: str, ext_without_dot: str):
    """Return existing db.Books row only if format, byte size, and SHA-256 match on disk."""
    if getattr(config, "config_use_google_drive", False):
        return None
    if not file_path or not os.path.isfile(file_path):
        return None
    fmt_upper = (ext_without_dot or "").lstrip(".").upper()
    if not fmt_upper:
        return None

    file_size = os.path.getsize(file_path)
    candidates = (
        calibre_db.session.query(db.Data)
        .filter(db.Data.format == fmt_upper, db.Data.uncompressed_size == file_size)
        .all()
    )
    if not candidates:
        return None

    target_hash = sha256_file(file_path)
    book_root = config.get_book_path()
    for cand in candidates:
        book = calibre_db.session.query(db.Books).filter(db.Books.id == cand.book).first()
        if not book or not book.path:
            continue
        cand_path = os.path.join(book_root, book.path, cand.name + "." + cand.format.lower())
        if not os.path.isfile(cand_path):
            continue
        try:
            if sha256_file(cand_path) == target_hash:
                return book
        except OSError as exc:
            log.warning("Could not hash candidate file %s: %s", cand_path, exc)
    return None


def ensure_book_has_tag(db_book, tag_name: Optional[str]) -> bool:
    """Append tag_name to db_book without removing existing tags."""
    if not db_book or not tag_name:
        return False
    existing_tags = [t.name for t in db_book.tags if t.name]
    if any(t.casefold() == tag_name.casefold() for t in existing_tags):
        return False
    existing_tags.append(tag_name)
    from .editbooks import edit_book_tags
    return edit_book_tags(",".join(existing_tags), db_book)


def _normalize_zip_path(name: str) -> Optional[str]:
    """Normalize archive member path and reject Zip-Slip, dotfiles, and __MACOSX entries."""
    if not name or "\x00" in name:
        return None
    replaced = name.replace("\\", "/")
    if replaced.startswith("/") or re.match(r"^[A-Za-z]:", replaced):
        return None
    parts = [p for p in replaced.split("/") if p != ""]
    if not parts:
        return None
    for part in parts:
        if part in (".", "..") or part == "__MACOSX" or part.startswith("."):
            return None
    norm = posixpath.normpath("/".join(parts))
    if norm.startswith("..") or norm.startswith("/"):
        return None
    if os.path.basename(norm).lower() in IGNORED_BASENAMES:
        return None
    return norm


def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0o170000
    return mode == stat.S_IFLNK


def _extract_cover_href_from_opf(opf_bytes: bytes) -> Optional[str]:
    """Read optional cover reference href from an OPF <guide> section."""
    try:
        tree = etree.fromstring(opf_bytes, parser=epub_helper._safe_parser)
    except etree.XMLSyntaxError:
        return None
    refs = tree.xpath(
        "//*[local-name()='guide']/*[local-name()='reference' and @type='cover']/@href"
    )
    if refs:
        return os.path.basename(refs[0].replace("\\", "/")).lower()
    return None


def scan_zip_book_groups(zip_path: str, allowed_ebook_exts: Set[str]) -> List[Dict]:
    """Inspect a ZIP archive safely and group Calibre folders (with .opf) or loose ebooks."""
    clean_exts = {
        ext.strip().lower().lstrip(".")
        for ext in allowed_ebook_exts
        if ext and ext.strip().lower().lstrip(".") != "zip"
    }
    allow_all = not clean_exts or "" in {ext.strip() for ext in allowed_ebook_exts}

    folders: Dict[str, Dict[str, List[Tuple[str, str]]]] = {}
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir() or _is_zip_symlink(info):
                continue
            norm = _normalize_zip_path(info.filename)
            if not norm:
                continue

            base_lower = posixpath.basename(norm).lower()
            ext = posixpath.splitext(base_lower)[1].lstrip(".")
            is_opf = ext == "opf"
            is_cover = base_lower in COVER_BASENAMES or ext in ("jpg", "jpeg", "png", "webp")
            is_ebook = (ext in clean_exts) if (not allow_all and ext) else (bool(ext) and not is_opf and not is_cover)

            if is_ebook:
                if info.file_size > MAX_EBOOK_ENTRY_BYTES:
                    log.warning("Skipping oversized ebook in ZIP (%d bytes): %s", info.file_size, norm)
                    continue
                kind = "ebooks"
            elif is_opf or is_cover:
                if info.file_size > MAX_META_ENTRY_BYTES:
                    continue
                kind = "opfs" if is_opf else "covers"
            else:
                continue

            folder = posixpath.dirname(norm)
            bucket = folders.setdefault(folder, {"ebooks": [], "opfs": [], "covers": []})
            bucket[kind].append((info.filename, base_lower))

        groups: List[Dict] = []
        for folder in sorted(folders.keys()):
            bucket = folders[folder]
            ebooks = bucket["ebooks"]
            if not ebooks:
                continue

            opfs = bucket["opfs"]
            if opfs:
                # Prefer metadata.opf when multiple .opf files sit in the same folder
                opfs_sorted = sorted(opfs, key=lambda item: (0 if item[1] == "metadata.opf" else 1, item[1]))
                opf_entry = opfs_sorted[0][0]

                cover_entry = None
                covers_by_name = {base_l: raw for raw, base_l in bucket["covers"]}
                for candidate in COVER_BASENAMES:
                    if candidate in covers_by_name:
                        cover_entry = covers_by_name[candidate]
                        break
                if cover_entry is None and bucket["covers"]:
                    try:
                        opf_cover = _extract_cover_href_from_opf(zf.read(opf_entry))
                        if opf_cover and opf_cover in covers_by_name:
                            cover_entry = covers_by_name[opf_cover]
                    except (KeyError, OSError, zipfile.BadZipFile):
                        pass

                ebooks_sorted = sorted(
                    [raw for raw, _ in ebooks],
                    key=lambda raw: (0 if posixpath.splitext(raw)[1].lower() == ".epub" else 1, raw.lower()),
                )
                groups.append({
                    "ebook_entries": ebooks_sorted,
                    "opf_entry": opf_entry,
                    "cover_entry": cover_entry,
                })
            else:
                for raw, _ in sorted(ebooks, key=lambda item: item[0].lower()):
                    groups.append({
                        "ebook_entries": [raw],
                        "opf_entry": None,
                        "cover_entry": None,
                    })
    return groups


def _parse_calibre_rating(metadata_el) -> Optional[int]:
    vals = metadata_el.xpath("pkg:meta[@name='calibre:rating']/@content", namespaces=OPF_NS)
    if not vals:
        vals = metadata_el.xpath("*[local-name()='meta' and @name='calibre:rating']/@content")
    if not vals:
        return None
    try:
        num = int(round(float(str(vals[0]).strip())))
    except (TypeError, ValueError):
        return None
    if 2 <= num <= 10 and num % 2 == 0:
        return num
    return None


def parse_calibre_opf(opf_bytes: bytes, base_meta, extracted_cover_path: Optional[str] = None):
    """Enrich a BookMeta namedtuple using Calibre metadata.opf bytes and optional cover path."""
    calibre_rating = None
    meta = base_meta
    try:
        tree = etree.fromstring(opf_bytes, parser=epub_helper._safe_parser)
        metadata_nodes = tree.xpath("/*[local-name()='package']/*[local-name()='metadata']")
        if metadata_nodes:
            p = metadata_nodes[0]
            titles = [strip_whitespaces(t) for t in p.xpath("dc:title/text()", namespaces=OPF_NS) if strip_whitespaces(t)]
            if titles:
                meta = meta._replace(title=titles[0])

            creators = [strip_whitespaces(c) for c in p.xpath("dc:creator/text()", namespaces=OPF_NS) if strip_whitespaces(c)]
            if creators:
                meta = meta._replace(author=" & ".join(helper.split_authors(creators)))

            descriptions = [d for d in p.xpath("dc:description/text()", namespaces=OPF_NS) if d and d.strip()]
            if descriptions:
                meta = meta._replace(description="\n".join(descriptions))

            subjects = [strip_whitespaces(s) for s in p.xpath("dc:subject/text()", namespaces=OPF_NS) if strip_whitespaces(s)]
            if subjects:
                meta = meta._replace(tags=", ".join(subjects))

            publishers = [
                strip_whitespaces(pb)
                for pb in p.xpath("dc:publisher/text()", namespaces=OPF_NS)
                if strip_whitespaces(pb)
            ]
            if publishers:
                meta = meta._replace(publisher=publishers[0])

            dates = [strip_whitespaces(dt) for dt in p.xpath("dc:date/text()", namespaces=OPF_NS) if strip_whitespaces(dt)]
            if dates and not dates[0].startswith("0101-01-01"):
                meta = meta._replace(pubdate=dates[0][:10])

            raw_langs = [
                strip_whitespaces(lg)
                for lg in p.xpath("dc:language/text()", namespaces=OPF_NS)
                if strip_whitespaces(lg)
            ]
            langs = []
            for raw_lang in raw_langs:
                lang_code = isoLanguages.get_lang3(raw_lang.split("-", 1)[0].lower())
                if lang_code and lang_code != "und" and lang_code not in langs:
                    langs.append(lang_code)
            if langs:
                meta = meta._replace(languages=",".join(langs))

            identifiers = []
            opf_scheme_key = "{http://www.idpf.org/2007/opf}scheme"
            for node in p.xpath("dc:identifier", namespaces=OPF_NS):
                val = strip_whitespaces(node.text or "")
                scheme = (
                    node.attrib.get(opf_scheme_key)
                    or node.attrib.get("scheme")
                    or (list(node.attrib.values())[-1] if node.attrib else "")
                )
                scheme_clean = strip_whitespaces(str(scheme)).lower()
                if not val or not scheme_clean or scheme_clean in ("uuid", "calibre"):
                    continue
                identifiers.append([scheme_clean, val])
            if identifiers:
                meta = meta._replace(identifiers=identifiers)

            series = p.xpath("*[local-name()='meta' and @name='calibre:series']/@content")
            if series and strip_whitespaces(series[0]):
                meta = meta._replace(series=strip_whitespaces(series[0]))

            series_idx = p.xpath("*[local-name()='meta' and @name='calibre:series_index']/@content")
            if series_idx and strip_whitespaces(series_idx[0]):
                meta = meta._replace(series_id=strip_whitespaces(series_idx[0]))

            calibre_rating = _parse_calibre_rating(p)
    except etree.XMLSyntaxError as exc:
        log.warning("Could not parse OPF metadata: %s", exc)

    if extracted_cover_path and os.path.isfile(extracted_cover_path):
        old_cover = meta.cover
        if old_cover and old_cover != extracted_cover_path and os.path.isfile(old_cover):
            try:
                os.unlink(old_cover)
            except OSError:
                pass
        meta = meta._replace(cover=extracted_cover_path)

    return meta, calibre_rating


def _extract_member(zf: zipfile.ZipFile, member_name: str, dest_dir: str, prefix: str) -> str:
    ext = os.path.splitext(member_name)[1].lower()
    dest_path = os.path.join(dest_dir, f"{prefix}{ext}")
    with zf.open(member_name, "r") as src, open(dest_path, "wb") as dst:
        shutil.copyfileobj(src, dst)
    return dest_path


def _apply_calibre_rating(db_book, rating_x2: Optional[int]) -> bool:
    if not rating_x2 or rating_x2 < 2 or rating_x2 > 10:
        return False
    rating_obj = calibre_db.session.query(db.Ratings).filter(db.Ratings.rating == rating_x2).first()
    if not rating_obj:
        rating_obj = db.Ratings(rating=rating_x2)
    if db_book.ratings:
        db_book.ratings[0] = rating_obj
    else:
        db_book.ratings.append(rating_obj)
    return True


def _attach_extra_format(db_book, file_path: str, ext_with_dot: str) -> bool:
    """Attach an additional format file from the same Calibre folder to db_book."""
    fmt_upper = ext_with_dot.lstrip(".").upper()
    if not fmt_upper:
        return False
    if any(existing.format.upper() == fmt_upper for existing in db_book.data):
        return False
    if getattr(config, "config_use_google_drive", False):
        return False
    if not db_book.data:
        return False

    base_filename = db_book.data[0].name
    target_dir = os.path.join(config.get_book_path(), db_book.path)
    os.makedirs(target_dir, exist_ok=True)
    dest_path = os.path.join(target_dir, base_filename + ext_with_dot.lower())
    shutil.copyfile(file_path, dest_path)
    file_size = os.path.getsize(dest_path)
    calibre_db.session.add(db.Data(db_book.id, fmt_upper, file_size, base_filename))
    return True


def import_book_group(zf: zipfile.ZipFile, group: Dict, uploader_tag: Optional[str]) -> str:
    """Import one grouped book entry from an open ZipFile.

    Returns 'added', 'skipped_identical', or 'failed'.
    """
    from .editbooks import create_book_on_upload, edit_book_comments, move_coverfile

    ebook_entries = group.get("ebook_entries") or []
    if not ebook_entries:
        return "failed"

    item_tmp_dir = tempfile.mkdtemp(dir=get_temp_dir(), prefix="zipitem_")
    try:
        extracted_ebooks: List[Tuple[str, str, str]] = []
        for idx, member in enumerate(ebook_entries):
            orig_base = posixpath.basename(member.replace("\\", "/"))
            orig_root, orig_ext = os.path.splitext(orig_base)
            local_path = _extract_member(zf, member, item_tmp_dir, f"book_{idx}")
            extracted_ebooks.append((local_path, orig_root, orig_ext))

        primary_path, primary_root, primary_ext = extracted_ebooks[0]
        existing_book = find_exact_binary_duplicate(primary_path, primary_ext)
        if existing_book:
            ensure_book_has_tag(existing_book, uploader_tag)
            for extra_path, _, extra_ext in extracted_ebooks[1:]:
                if not find_exact_binary_duplicate(extra_path, extra_ext):
                    _attach_extra_format(existing_book, extra_path, extra_ext)
            calibre_db.session.commit()
            return "skipped_identical"

        rar_exec = resolve_binary_path(config.config_rarfile_location, SUPPORTED_UNRAR_BINARIES)
        meta = uploader.process(primary_path, primary_root, primary_ext, rar_exec)
        calibre_rating = None

        opf_entry = group.get("opf_entry")
        if opf_entry:
            extracted_cover = None
            cover_entry = group.get("cover_entry")
            if cover_entry:
                extracted_cover = _extract_member(zf, cover_entry, item_tmp_dir, "cover")
            opf_bytes = zf.read(opf_entry)
            meta, calibre_rating = parse_calibre_opf(opf_bytes, meta, extracted_cover)

        if isinstance(meta.description, list):
            meta = meta._replace(description="\n".join(str(x) for x in meta.description))

        calibre_db.create_functions(config)
        modify_date = False
        db_book, input_authors, title_dir = create_book_on_upload(modify_date, meta, silent=True)
        description_text = str(Markup(meta.description or "").unescape())
        modify_date |= edit_book_comments(description_text, db_book)
        if calibre_rating:
            modify_date |= _apply_calibre_rating(db_book, calibre_rating)
        modify_date |= ensure_book_has_tag(db_book, uploader_tag)

        book_id = db_book.id
        title = db_book.title
        if config.config_use_google_drive:
            helper.upload_new_file_gdrive(
                book_id,
                input_authors[0],
                title,
                title_dir,
                meta.file_path,
                meta.extension.lower(),
            )
            for file_format in db_book.data:
                file_format.name = (
                    helper.get_valid_filename(title, chars=42)
                    + " - "
                    + helper.get_valid_filename(input_authors[0], chars=42)
                )
        else:
            helper.update_dir_structure(
                book_id,
                config.get_book_path(),
                input_authors[0],
                meta.file_path,
                title_dir + meta.extension.lower(),
            )

        move_coverfile(meta, db_book)

        for extra_path, _, extra_ext in extracted_ebooks[1:]:
            _attach_extra_format(db_book, extra_path, extra_ext)

        if modify_date:
            calibre_db.set_metadata_dirty(book_id)
        calibre_db.session.commit()

        if config.config_use_google_drive:
            from . import gdriveutils
            gdriveutils.updateGdriveCalibreFromLocal()
        helper.add_book_to_thumbnail_cache(book_id)
        return "added"
    except Exception as exc:
        calibre_db.session.rollback()
        log.error_or_exception(f"Failed importing ZIP book group {ebook_entries}: {exc}")
        return "failed"
    finally:
        shutil.rmtree(item_tmp_dir, ignore_errors=True)


def get_allowed_ebook_extensions() -> Set[str]:
    raw = config.config_upload_formats or ""
    return {x.strip().lower().lstrip(".") for x in raw.split(",") if x.strip() and x.strip().lower() != "zip"}


def import_zip_archive(zip_path: str, user) -> Dict[str, int]:
    """Scan and import every book group from zip_path."""
    uploader_tag = get_uploader_tag_name(user)
    groups = scan_zip_book_groups(zip_path, get_allowed_ebook_extensions())
    stats = {"added": 0, "skipped": 0, "failed": 0, "total": len(groups)}
    if not groups:
        return stats

    with zipfile.ZipFile(zip_path, "r") as zf:
        for group in groups:
            result = import_book_group(zf, group, uploader_tag)
            if result == "added":
                stats["added"] += 1
            elif result == "skipped_identical":
                stats["skipped"] += 1
            else:
                stats["failed"] += 1
    return stats


def _validate_upload_id(upload_id: str) -> str:
    if not upload_id or not UPLOAD_ID_RE.match(upload_id):
        raise ValueError("Invalid upload_id")
    return upload_id


def _stage_paths(user_id, upload_id: str) -> Tuple[str, str]:
    clean_id = _validate_upload_id(upload_id)
    uid = re.sub(r"[^a-zA-Z0-9_-]", "", str(user_id or "anon"))
    tmp_dir = get_temp_dir()
    base = os.path.join(tmp_dir, f"zipstage_{uid}_{clean_id}")
    return base + ".zip", base + ".json"


def cleanup_stale_staged_uploads() -> None:
    tmp_dir = get_temp_dir()
    now = time.time()
    try:
        for entry in os.listdir(tmp_dir):
            if not entry.startswith("zipstage_"):
                continue
            full_path = os.path.join(tmp_dir, entry)
            try:
                if os.path.isfile(full_path) and (now - os.path.getmtime(full_path)) > STALE_STAGE_SECONDS:
                    os.unlink(full_path)
            except OSError:
                pass
    except OSError:
        pass


def append_zip_chunk(user_id, upload_id: str, chunk_index: int, total_chunks: int, chunk_stream) -> str:
    """Append one uploaded slice to a user-scoped staged ZIP file."""
    cleanup_stale_staged_uploads()
    if total_chunks < 1 or total_chunks > 2048 or chunk_index < 0 or chunk_index >= total_chunks:
        raise ValueError("Invalid chunk index or total chunks")
    zip_path, _ = _stage_paths(user_id, upload_id)
    if chunk_index > 0 and not os.path.isfile(zip_path):
        raise ValueError("Missing initial upload chunk")
    mode = "wb" if chunk_index == 0 else "ab"
    with open(zip_path, mode) as out:
        shutil.copyfileobj(chunk_stream, out)
    return zip_path


def finalize_staged_zip(user_id, upload_id: str) -> int:
    """Validate completed staged ZIP and write its book-group manifest JSON."""
    zip_path, manifest_path = _stage_paths(user_id, upload_id)
    if not os.path.isfile(zip_path) or not zipfile.is_zipfile(zip_path):
        for p in (zip_path, manifest_path):
            if os.path.isfile(p):
                os.unlink(p)
        raise ValueError("Uploaded file is not a valid ZIP archive")

    groups = scan_zip_book_groups(zip_path, get_allowed_ebook_extensions())
    manifest = {
        "zip_path": zip_path,
        "groups": groups,
        "processed": 0,
        "added": 0,
        "skipped": 0,
        "failed": 0,
        "total": len(groups),
    }
    with open(manifest_path, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle)
    return len(groups)


def process_next_zip_batch(user_id, upload_id: str, user, batch_size: int = 10) -> Dict:
    """Process the next batch of staged ZIP book groups and clean up when finished."""
    zip_path, manifest_path = _stage_paths(user_id, upload_id)
    if not os.path.isfile(manifest_path) or not os.path.isfile(zip_path):
        raise FileNotFoundError("Staged upload manifest not found")

    size = max(1, min(int(batch_size or 10), 25))
    with open(manifest_path, "r", encoding="utf-8") as handle:
        manifest = json.load(handle)

    groups = manifest.get("groups", [])
    start = int(manifest.get("processed", 0))
    end = min(start + size, len(groups))
    uploader_tag = get_uploader_tag_name(user)

    with zipfile.ZipFile(zip_path, "r") as zf:
        for group in groups[start:end]:
            result = import_book_group(zf, group, uploader_tag)
            if result == "added":
                manifest["added"] += 1
            elif result == "skipped_identical":
                manifest["skipped"] += 1
            else:
                manifest["failed"] += 1

    manifest["processed"] = end
    done = end >= len(groups)

    if done:
        for p in (zip_path, manifest_path):
            if os.path.isfile(p):
                try:
                    os.unlink(p)
                except OSError:
                    pass
    else:
        with open(manifest_path, "w", encoding="utf-8") as handle:
            json.dump(manifest, handle)

    return {
        "done": done,
        "processed": manifest["processed"],
        "total": manifest["total"],
        "added": manifest["added"],
        "skipped": manifest["skipped"],
        "failed": manifest["failed"],
    }
