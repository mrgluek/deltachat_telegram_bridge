"""Owner-only permissions for the runtime data: the Telegram userbot session (a full login to that
account), the databases and the Delta Chat core's account directory (private key, relay passwords).

Pure leaf module. Everything is best effort: a failure is logged, never raised."""
import logging
import os
import stat

logger = logging.getLogger("tg_dc_bridge")

_SECRET_NAME_MARKERS = (".session", ".db", "-wal", "-shm", "-journal", ".sqlite")


def _chmod(path: str, mode: int) -> bool:
    """chmod a regular file or directory; a symlink is skipped (chmod would change its target)."""
    try:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            return False
        if stat.S_IMODE(st.st_mode) != mode:
            os.chmod(path, mode)
            return True
    except OSError as e:
        logger.debug(f"chmod {oct(mode)} {path} failed: {e}")
    return False


def harden_data_dir(data_dir: str, session_path: str = "", max_entries: int = 20000) -> int:
    """Make data_dir owner-only (0700) and the secret files in it 0600.

    Walks the whole tree (the core's accounts directory holds the key and the relay passwords)
    but never follows symlinks and stops after max_entries entries. Returns how many modes were
    changed. `session_path` is the Telethon session path without the .session suffix."""
    changed = 0
    if not data_dir or not os.path.isdir(data_dir):
        return 0
    changed += _chmod(data_dir, 0o700)
    seen = 0
    for root, dirs, files in os.walk(data_dir, followlinks=False):
        for d in dirs:
            changed += _chmod(os.path.join(root, d), 0o700)
        for f in files:
            seen += 1
            if seen > max_entries:
                logger.warning(f"harden_data_dir: stopped after {max_entries} files in {data_dir}")
                return changed
            changed += _chmod(os.path.join(root, f), 0o600)
    if session_path:
        changed += harden_session_files(session_path)
    if changed:
        logger.info(f"Tightened permissions of {changed} entries under {data_dir} (owner only)")
    return changed


def harden_session_files(session_path: str) -> int:
    """Telethon session (path without the .session suffix) and its journal: mode 0600."""
    changed = 0
    for suffix in (".session", ".session-journal"):
        p = session_path + suffix
        if os.path.isfile(p) and not os.path.islink(p):
            changed += _chmod(p, 0o600)
    return changed
