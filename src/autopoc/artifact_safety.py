"""Inspect the exact bytes staged for Git artifact publication."""

from __future__ import annotations

import ast
import io
import re
import stat
import struct
import tokenize
import zipfile
import zlib
from dataclasses import dataclass
from datetime import date
from pathlib import PurePosixPath
from typing import Any

import yaml

from autopoc.evidence import REDACTED, SECRET_KEY, EvidenceError, _json, sanitize_unstructured_text

# A sealed renderer ZIP is at most 24 MiB and can contain a 20 MiB evidence ZIP.
# Count both compressed payloads and expanded members against one request budget.
MAX_SCAN_BYTES = 64 * 1024 * 1024
MAX_SCAN_MEMBERS = 8192
MAX_ZIP_DEPTH = 2
MAX_ZIP_DIRECTORY_BYTES = 2 * 1024 * 1024
ZIP_END = struct.Struct("<4s4H2LH")
ZIP_LOCAL = struct.Struct("<4s5H3L2H")
SUPPORTED_COMPRESSION = {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}


class ArtifactInspectionError(ValueError):
    """A safe message that omits artifact names, paths and content."""


def _check_text(value: str, *, assignments: bool = True) -> None:
    # Usage metrics are safe. Restrict this exception to a count or the n/a marker.
    assignment_text = (
        re.sub(r"(?im)^[ \t]*tokens[ \t]*:[ \t]*(?:[0-9]+|n/a)[ \t]*$", "", value)
        if assignments
        else value
    )
    try:
        unchanged = (
            assignment_text == value
            or sanitize_unstructured_text(value, assignments=False) == value
        ) and sanitize_unstructured_text(
            assignment_text, assignments=assignments
        ) == assignment_text
    except EvidenceError:
        unchanged = False
    if not unchanged:
        raise ArtifactInspectionError("Artifact publication blocked by secret check")


def _check_secret_field(key: str, value: Any) -> None:
    if SECRET_KEY.search(key) and value not in (None, "", REDACTED, {}, []):
        raise ArtifactInspectionError("Artifact publication blocked by secret check")


def _object_name(value: Any) -> bool:
    return isinstance(value, str) and bool(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", value)
    )


def _kubernetes_reference(key: str, value: Any) -> bool:
    if key == "automountServiceAccountToken":
        return isinstance(value, bool)
    if key == "secretName":
        return _object_name(value)
    return (
        key == "secret"
        and isinstance(value, dict)
        and value.keys() <= {"secretName", "items", "defaultMode", "optional"}
        and _object_name(value.get("secretName"))
    )


def _check_document(document: Any, *, recovery: bool) -> None:
    pending = [document]
    visited = set()
    # The recovery checkpoint stores the Kubernetes object name, not its value.
    launch = document.get("launch") if recovery and isinstance(document, dict) else None
    while pending:
        value = pending.pop()
        if isinstance(value, str):
            _check_text(value)
        elif isinstance(value, (dict, list, set, tuple)):
            if id(value) in visited:
                continue
            visited.add(id(value))
            if not isinstance(value, dict):
                pending.extend(value)
                continue
            for key, child in value.items():
                if not isinstance(key, (str, int, float, bool, type(None))):
                    raise ArtifactInspectionError("Artifact cannot be inspected for secrets")
                _check_text(str(key))
                if value.get("kind") == "Secret" and key in ("data", "stringData"):
                    _check_secret_field("secret", child)
                reference = value is launch and key == "credentials_secret" and _object_name(child)
                if not reference and not _kubernetes_reference(str(key), child):
                    _check_secret_field(str(key), child)
                pending.append(child)
        elif not isinstance(value, (int, float, bool, date, type(None))):
            raise ArtifactInspectionError("Artifact cannot be inspected for secrets")


class _UniqueKeyLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        result = super().construct_mapping(node, deep=deep)
        if len(node.value) != len(result):
            raise ArtifactInspectionError("Artifact cannot be inspected for secrets")
        return result


def _check_python(text: str) -> None:
    """Inspect literals and comments while allowing dynamic credential lookups."""
    for token in tokenize.generate_tokens(io.StringIO(text).readline):
        if token.type == tokenize.COMMENT:
            _check_text(token.string)
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
            _check_text(node.value.decode("utf-8") if isinstance(node.value, bytes) else node.value)
        if isinstance(node, ast.Assign):
            for target in node.targets:
                _check_python_assignment(target, node.value)
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)):
            _check_python_assignment(node.target, node.value)
        elif isinstance(node, ast.keyword) and node.arg is not None:
            _check_python_value(node.arg, node.value)
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    _check_python_value(key.value, value)


def _check_python_assignment(target: ast.expr, value: ast.expr | None) -> None:
    match target:
        case ast.Name(id=key) | ast.Attribute(attr=key):
            _check_python_value(key, value)
        case ast.Subscript(slice=ast.Constant(value=str() as key)):
            _check_python_value(key, value)


def _check_python_value(key: str, value: ast.expr | None) -> None:
    if isinstance(value, ast.Constant):
        literal = value.value.decode("utf-8") if isinstance(value.value, bytes) else value.value
        _check_secret_field(key, literal)


def _zip_directory(data: bytes, remaining_members: int) -> tuple[int, int]:
    end = data.rfind(b"PK\x05\x06", max(0, len(data) - ZIP_END.size - 65535))
    if end < 0 or end + ZIP_END.size > len(data):
        raise ArtifactInspectionError("Artifact cannot be inspected for secrets")
    _, disk, central_disk, disk_entries, entries, size, offset, comment_size = ZIP_END.unpack_from(
        data, end
    )
    if (
        disk != 0
        or central_disk != 0
        or disk_entries != entries
        or offset + size != end
        or end + ZIP_END.size + comment_size != len(data)
    ):
        raise ArtifactInspectionError("Artifact cannot be inspected for secrets")
    if entries > remaining_members or size > MAX_ZIP_DIRECTORY_BYTES:
        raise ArtifactInspectionError("Artifact inspection limit exceeded")
    return offset, entries


def _read_zip_member(data: memoryview, entry: zipfile.ZipInfo) -> bytes:
    if entry.compress_type == zipfile.ZIP_STORED:
        if len(data) != entry.file_size:
            raise ArtifactInspectionError("ZIP member cannot be inspected for secrets")
        content = bytes(data)
    else:
        decoder = zlib.decompressobj(-zlib.MAX_WBITS)
        content = decoder.decompress(data, entry.file_size + 1)
        if not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
            raise ArtifactInspectionError("ZIP member cannot be inspected for secrets")
    if len(content) != entry.file_size or zlib.crc32(content) != entry.CRC:
        raise ArtifactInspectionError("ZIP member cannot be inspected for secrets")
    return content


@dataclass
class ArtifactInspection:
    """Share byte and entry limits across all staged files and nested ZIPs."""

    remaining_bytes: int = MAX_SCAN_BYTES
    remaining_members: int = MAX_SCAN_MEMBERS

    def check(self, name: str, data: bytes, *, recovery: bool = False) -> None:
        try:
            self._check(name, data, depth=0, recovery=recovery)
        except ArtifactInspectionError:
            raise
        except (
            OSError,
            EOFError,
            ValueError,
            RecursionError,
            RuntimeError,
            SyntaxError,
            tokenize.TokenError,
            yaml.YAMLError,
            zipfile.BadZipFile,
            zlib.error,
        ):
            raise ArtifactInspectionError("Artifact cannot be inspected for secrets") from None

    def _check(self, name: str, data: bytes, *, depth: int, recovery: bool = False) -> None:
        self.remaining_bytes -= len(data)
        self.remaining_members -= 1
        if self.remaining_bytes < 0 or self.remaining_members < 0:
            raise ArtifactInspectionError("Artifact inspection limit exceeded")
        _check_text(name)
        extension = PurePosixPath(name).suffix.lower()
        if extension == ".zip" or zipfile.is_zipfile(io.BytesIO(data)):
            self._check_zip(data, depth)
            return
        text = data.decode("utf-8-sig")
        if "\x00" in text:
            raise ArtifactInspectionError("Artifact cannot be inspected for secrets")
        if extension == ".json":
            _check_document(_json(text.encode()), recovery=recovery)
        elif extension in (".yaml", ".yml"):
            _check_text(text, assignments=False)
            for line in text.splitlines():
                _check_text(line.partition("#")[2])
            for document in yaml.load_all(text, Loader=_UniqueKeyLoader):
                _check_document(document, recovery=False)
        elif extension == ".py":
            _check_python(text)
        else:
            _check_text(text)

    def _check_zip(self, data: bytes, depth: int) -> None:
        if depth >= MAX_ZIP_DEPTH:
            raise ArtifactInspectionError("Artifact inspection limit exceeded")
        directory_offset, expected_entries = _zip_directory(data, self.remaining_members)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            _check_text(archive.comment.decode("utf-8"))
            entries = archive.infolist()
            if len(entries) != expected_entries or len(
                {entry.filename for entry in entries}
            ) != len(entries):
                raise ArtifactInspectionError("Artifact cannot be inspected for secrets")
            position = 0
            for entry in sorted(entries, key=lambda item: item.header_offset):
                if (
                    entry.flag_bits & 9  # encryption or a streamed data descriptor
                    or entry.compress_type not in SUPPORTED_COMPRESSION
                    or stat.S_ISLNK(entry.external_attr >> 16)
                    or entry.file_size > self.remaining_bytes
                    or entry.extra
                    or entry.orig_filename != entry.filename
                    or position != entry.header_offset
                    or position + ZIP_LOCAL.size > directory_offset
                ):
                    raise ArtifactInspectionError("ZIP member cannot be inspected for secrets")
                # Standard seekable ZIPs have contiguous local headers and data.
                # Refuse uninspected extra fields or bytes between records.
                header = ZIP_LOCAL.unpack_from(data, position)
                signature, _, flags, compression, _, _, crc, size, unpacked, name_size, extra = (
                    header
                )
                name_offset = position + ZIP_LOCAL.size
                content_offset = name_offset + name_size
                position = content_offset + entry.compress_size
                if (
                    signature != b"PK\x03\x04"
                    or extra
                    or position > directory_offset
                    or (flags, compression, crc, size, unpacked)
                    != (
                        entry.flag_bits,
                        entry.compress_type,
                        entry.CRC,
                        entry.compress_size,
                        entry.file_size,
                    )
                ):
                    raise ArtifactInspectionError("ZIP member cannot be inspected for secrets")
                local_name = data[name_offset:content_offset].decode(
                    "utf-8" if flags & 0x800 else "cp437"
                )
                if local_name != entry.orig_filename:
                    raise ArtifactInspectionError("ZIP member cannot be inspected for secrets")
                _check_text(entry.comment.decode("utf-8"))
                content = _read_zip_member(memoryview(data)[content_offset:position], entry)
                self._check(entry.filename, content, depth=depth + 1)
            if position != directory_offset:
                raise ArtifactInspectionError("Artifact cannot be inspected for secrets")
