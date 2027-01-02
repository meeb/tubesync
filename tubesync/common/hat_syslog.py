import json
import os
import re
import tempfile

from dataclasses import dataclass
from pathlib import Path

from django.conf import settings


ARCHIVE_POLICY_FILENAME = 'archive-policy.json'
ARCHIVE_FILE_PATTERN = re.compile(r'^syslog\.db\.(\d+)$')


@dataclass(frozen=True, slots=True)
class ArchivePolicy:
    archive_enabled: bool = True
    keep_archives: int | None = None


def get_hat_syslog_dir() -> Path:
    return Path(settings.HAT_SYSLOG_DIR)


def get_archive_policy_file() -> Path:
    return get_hat_syslog_dir() / ARCHIVE_POLICY_FILENAME


def read_archive_policy(policy_file: Path | None = None) -> ArchivePolicy | None:
    path = Path(policy_file) if policy_file is not None else get_archive_policy_file()
    try:
        raw = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        return None
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise TypeError('archive policy must be a JSON object')
    archive_enabled = data.get('archive_enabled', True)
    if not isinstance(archive_enabled, bool):
        raise TypeError('archive_enabled must be a boolean')
    keep_archives = data.get('keep_archives')
    if keep_archives is not None:
        if isinstance(keep_archives, bool) or not isinstance(keep_archives, int):
            raise TypeError('keep_archives must be an integer or null')
        if keep_archives < 0:
            raise ValueError('keep_archives must not be negative')
    return ArchivePolicy(
        archive_enabled=archive_enabled,
        keep_archives=keep_archives,
    )


def write_archive_policy(
    policy: ArchivePolicy, policy_file: Path | None = None
) -> None:
    path = Path(policy_file) if policy_file is not None else get_archive_policy_file()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    payload = {
        'archive_enabled': policy.archive_enabled,
        'keep_archives': policy.keep_archives,
    }
    fd, temp_name = tempfile.mkstemp(
        prefix=f'.{path.name}.',
        suffix='.tmp',
        dir=path.parent,
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(json.dumps(payload, indent=2) + '\n')
        temp_path.chmod(0o600)
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)


def find_archive_files(hat_dir: Path | None = None) -> list[Path]:
    directory = Path(hat_dir) if hat_dir is not None else get_hat_syslog_dir()
    if not directory.is_dir():
        return []
    archives = []
    for entry in directory.iterdir():
        match = ARCHIVE_FILE_PATTERN.fullmatch(entry.name)
        if not match or not entry.is_file():
            continue
        try:
            mtime_ns = entry.stat().st_mtime_ns
        except FileNotFoundError:
            continue
        archives.append((mtime_ns, int(match.group(1)), entry))
    archives.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [entry for _mtime_ns, _index, entry in archives]


def prune_archive_files(keep_archives: int, hat_dir: Path | None = None) -> list[Path]:
    if (
        isinstance(keep_archives, bool)
        or not isinstance(keep_archives, int)
        or keep_archives < 0
    ):
        raise ValueError('keep_archives must be a non-negative integer')
    archives = find_archive_files(hat_dir)
    to_delete = archives[keep_archives:] if keep_archives else archives
    deleted = []
    for archive in to_delete:
        try:
            archive.unlink()
        except FileNotFoundError:
            continue
        deleted.append(archive)
    return deleted
