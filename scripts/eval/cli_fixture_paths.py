"""Platform path mapping for isolated CLI fixtures; never touches host state."""
from contextlib import contextmanager
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile


def fixture_metadata(root: Path) -> dict:
    root = root.resolve(strict=True)
    info = root.stat()
    filesystem = None
    if sys.platform.startswith('linux'):
        filesystem = subprocess.check_output(
            ['stat', '-f', '-c', '%T', str(root)], text=True, timeout=5,
        ).strip()
    return {'path': str(root), 'uid': info.st_uid, 'gid': info.st_gid,
            'mode': stat.S_IMODE(info.st_mode), 'filesystem': filesystem}


@contextmanager
def fixture_directory(prefix: str):
    """Keep mutable fixtures off the report volume; fail closed on Linux.

    Callers may set AGENT_BRIDGE_CLI_FIXTURE_ROOT to an existing native-disk
    parent. Otherwise honor the normal TMPDIR choice. Each child is private
    and automatically cleaned; durable reports belong outside this child.
    """
    parent = Path(os.environ.get('AGENT_BRIDGE_CLI_FIXTURE_ROOT', tempfile.gettempdir()))
    metadata = fixture_metadata(parent)
    if sys.platform.startswith('linux') and metadata['filesystem'] not in {
        'ext2/ext3', 'ext4', 'xfs', 'btrfs', 'zfs',
    }:
        raise ValueError('CLI fixtures require native disk; set AGENT_BRIDGE_CLI_FIXTURE_ROOT '
                         f"(found {metadata['filesystem']} at {metadata['path']})")
    with tempfile.TemporaryDirectory(prefix=prefix, dir=metadata['path']) as temporary:
        root = Path(temporary).resolve(strict=True)
        info = root.stat()
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError('CLI fixture directory must be owned by the current user with mode 0700')
        yield str(root)


def database_path(root: Path, platform: str | None = None) -> Path:
    """Mirror ab_store::default_db_path with HOME/XDG rooted in the fixture.

    Resolve the fixture root so macOS /var aliases do not enter SQLite's
    NOFOLLOW boundary. Do not create links or change production path policy.
    """
    root = root.resolve(strict=True)
    platform = sys.platform if platform is None else platform
    if platform == 'darwin':
        return root / 'home/Library/Application Support/agent-bridge/state.db'
    if platform.startswith('linux'):
        return root / 'data/agent-bridge/state.db'
    raise ValueError(f'unsupported CLI fixture platform: {platform}')
