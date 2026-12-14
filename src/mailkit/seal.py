"""Per-account seal: a gocryptfs container with its own passphrase.

What it buys: the disk is presumably already encrypted (LUKS), so a second
layer only matters while the machine is up — against processes running as
this user (coding agents, a bad postinstall). Closed, they see ciphertext;
open, they see everything. Hence: open for a session, close after.

gocryptfs because it needs no root, grows on its own, and its ciphertext
directory rsyncs incrementally. Not `-fido2`: gocryptfs.conf holds ONE
credential, so a backup key could never open it.

`seal = false` accounts have a plain directory instead and every verb here is
a no-op for them: always "open".

Inside a paddock (a per-project sandbox, with paddock's `[[seal]]`) the
store is the host's business ("external" mode): the host mounts it at the
account's mount point with `paddock seal open <name>` (gocryptfs runs on the
host as the user; the passphrase never enters), and mailkit in there never
runs gocryptfs and never sees `.cipher`. An account is open when its mount
point is a gocryptfs mount; init, open and close point at paddock instead.

Both sides take one lock, paddock's: an exclusive flock on the cipher
directory itself, held by the gocryptfs that serves it for as long as it
serves. Two gocryptfs on one cipher directory corrupt it, and two notmuch
writers one Xapian index, so on the host `mailkit open` refuses a store a
paddock has open, and `status` says where it is.
"""

from __future__ import annotations

import fcntl
import os
import re
import secrets as pysecrets
import subprocess
from pathlib import Path

from . import secrets
from .config import Account
from .util import MailkitError, child_env, in_paddock, log, self_cmd

OPEN, CLOSED, UNINIT, PLAIN = "open", "closed", "uninit", "plain"
# On the host: the cipher directory is locked and nothing is mounted here,
# i.e. the store is open in a paddock. Not readable from here.
AWAY = "paddock"

# Where the mount table is read; tests point it at a fixture.
MOUNTINFO = "/proc/self/mountinfo"
GOCRYPTFS = "fuse.gocryptfs"


def is_mounted(p: Path) -> bool:
    try:
        return os.path.ismount(p)
    except OSError:
        return False


def fstype(p: Path) -> str | None:
    """The type of the topmost mount exactly at p (the last line naming it:
    a later mount covers an earlier one), or None if nothing is mounted
    there. From the mount table, so a dead FUSE server cannot hang it."""
    try:
        with open(MOUNTINFO, encoding="utf-8", errors="surrogateescape") as f:
            lines = f.readlines()
    except OSError:
        return None
    target = os.path.realpath(p)
    found = None
    for line in lines:
        left, sep, right = line.partition(" - ")
        fields, rest = left.split(), right.split()
        if not sep or len(fields) < 5 or not rest:
            continue
        # mountinfo writes space, tab, newline and backslash as \ooo.
        point = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[4])
        if point == target:
            found = rest[0]
    return found


def _open_dir(p: Path) -> int:
    return os.open(p, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)


def _lock(a: Account) -> int:
    """paddock's lock on a cipher directory (its sealrt.rs): an exclusive,
    non-blocking flock on the directory itself. Returns the locked fd."""
    try:
        fd = _open_dir(a.cipher_dir)
    except OSError as e:
        raise MailkitError(f"{a.handle}: cannot open {a.cipher_dir}: {e.strerror}") from None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise MailkitError(
            f"{a.handle}: its store is open elsewhere (in a paddock? there: paddock seal close "
            f"{a.paddock_seal}) — close it there first"
        ) from None
    return fd


def held_elsewhere(a: Account) -> bool:
    """Locked, and not mounted here: open in a paddock (or by a gocryptfs
    this mount namespace does not see)."""
    try:
        fd = _open_dir(a.cipher_dir)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return not is_mounted(a.mountpoint)
    finally:
        os.close(fd)


def state(a: Account) -> str:
    if not a.seal:
        return PLAIN if a.mountpoint.is_dir() else UNINIT
    if in_paddock():
        # The seal's mount point is always a mount in there (an empty tmpfs
        # while closed), so mounted is not enough: open is a gocryptfs. The
        # cipher directory stays on the host: never UNINIT in here.
        return OPEN if fstype(a.mountpoint) == GOCRYPTFS else CLOSED
    if not (a.cipher_dir / "gocryptfs.conf").is_file():
        return UNINIT
    if is_mounted(a.mountpoint):
        return OPEN
    return AWAY if held_elsewhere(a) else CLOSED


def _usable(a: Account, s: str) -> str:
    """Inside a paddock a store is opened by the host, so no `mailkit open`
    ever made its tree: make it the first time an open store is used (as
    `open` does on the host; empty directories only)."""
    if s == OPEN and in_paddock():
        _layout(a)
    return s


def is_open(a: Account) -> bool:
    return _usable(a, state(a)) in (OPEN, PLAIN)


def require_open(a: Account) -> None:
    s = _usable(a, state(a))
    if s == CLOSED and in_paddock():
        raise MailkitError(f"{a.handle} is closed — run: paddock seal open {a.paddock_seal}")
    if s == CLOSED:
        raise MailkitError(f"{a.handle} is closed — run: mailkit open {a.handle}")
    if s == AWAY:
        raise MailkitError(f"{a.handle} is open in a paddock — use it there, or close it there "
                           f"(paddock seal close {a.paddock_seal})")
    if s == UNINIT:
        raise MailkitError(f"{a.handle} has no store yet — run: mailkit init {a.handle}")


def _layout(a: Account) -> None:
    """The tree inside the (open) store. Created on every open: cheap, and a
    store made by an older version gets what it lacks."""
    for d in (a.mirror, a.mountpoint / ".notmuch"):
        d.mkdir(parents=True, exist_ok=True)
    for box in (a.outbox, a.sent_local):
        for sub in ("cur", "new", "tmp"):
            (box / sub).mkdir(parents=True, exist_ok=True)


def _seal_dir(a: Account) -> None:
    # Closed mount points stay mode 500: a stray mbsync against the empty
    # directory fails with EACCES instead of writing plaintext to disk.
    # (Inside a paddock this is never reached: the empty mount point there is
    # root's, which does the same.)
    os.chmod(a.mountpoint, 0o500)


def init(a: Account) -> None:
    if a.seal and in_paddock():
        raise MailkitError(f"{a.handle}: a sealed store is made on the host, never in a paddock "
                           f"(on the host: mailkit init {a.handle})")
    a.instance.root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not a.seal:
        a.mountpoint.mkdir(mode=0o700, exist_ok=True)
        _layout(a)
        print(f"{a.handle}: plain store at {a.mountpoint} (seal = false)")
        return
    if state(a) != UNINIT:
        print(f"{a.handle}: already initialised")
        return
    if not secrets.exists(a, "cipher"):
        print(f"{a.handle}: generating a container passphrase → {a.keyring}")
        secrets.store(a, "cipher", pysecrets.token_urlsafe(48))
    a.cipher_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(a.cipher_dir.parent, 0o700)
    # Locked while it is made: a paddock must not open a half-made store.
    lock = _lock(a)
    try:
        r = subprocess.run(["gocryptfs", "-q", "-init", *_extpass(a), str(a.cipher_dir)],
                           env=child_env(a.instance.config_path))
    finally:
        os.close(lock)
    if r.returncode != 0:
        raise MailkitError(f"{a.handle}: gocryptfs -init failed")
    a.mountpoint.mkdir(mode=0o700, exist_ok=True)
    _seal_dir(a)
    print(f"{a.handle}: container created at {a.cipher_dir}")


def _extpass(a: Account) -> list[str]:
    # One -extpass per argv element, in the `=` form: Go's flag parser would
    # take a separate value starting with '-' (`-m`, of `python -m`) for a flag.
    argv = [*self_cmd(), "secret", "get", a.handle, "cipher"]
    return [f"-extpass={arg}" for arg in argv]


def open_(a: Account) -> bool:
    """Returns True if this call mounted it (so the caller may close it later)."""
    s = state(a)
    if s == UNINIT:
        raise MailkitError(f"{a.handle}: no store yet — run: mailkit init {a.handle}")
    if s in (OPEN, PLAIN):
        _layout(a)
        if s == OPEN:
            print(f"{a.handle}: already open")
        return False
    if in_paddock():
        # The host opens it; the passphrase never enters.
        raise MailkitError(f"{a.handle} is closed; in a paddock the host opens it — run: "
                           f"paddock seal open {a.paddock_seal}")
    if s == AWAY:
        raise MailkitError(f"{a.handle} is open in a paddock — use it there, or close it there first "
                           f"(paddock seal close {a.paddock_seal})")
    lock = _lock(a)
    try:
        # fusermount refuses to mount on a directory the user cannot write.
        os.chmod(a.mountpoint, 0o700)
        # gocryptfs inherits the locked descriptor and keeps it while it
        # serves (measured: across its self-daemonisation; released at
        # unmount), so the lock lives exactly as long as the mount.
        r = subprocess.run(["gocryptfs", "-q", *_extpass(a), str(a.cipher_dir), str(a.mountpoint)],
                           env=child_env(a.instance.config_path), pass_fds=(lock,))
    finally:
        os.close(lock)
    if r.returncode != 0 or not is_mounted(a.mountpoint):
        _seal_dir(a)
        raise MailkitError(f"{a.handle}: mount failed")
    _layout(a)
    print(f"{a.handle}: open")
    return True


def close(a: Account) -> bool:
    """Teardown verifies, it does not assume: a busy mount (aerc still inside,
    a shell cd'd there) stays mounted and says so. Returns True if closed."""
    if not a.seal:
        print(f"{a.handle}: plain store, nothing to close")
        return True
    if in_paddock():
        if fstype(a.mountpoint) != GOCRYPTFS:
            print(f"{a.handle}: closed")
            return True
        log(f"{a.handle}: STILL OPEN — in a paddock the host closes it: paddock seal close {a.paddock_seal}")
        return False
    if not is_mounted(a.mountpoint):
        if held_elsewhere(a):
            log(f"{a.handle}: not mounted here, but OPEN in a paddock — close it there: "
                f"paddock seal close {a.paddock_seal}")
            return False
        print(f"{a.handle}: closed")
        return True
    for tool in ("fusermount3", "fusermount"):
        try:
            subprocess.run([tool, "-u", str(a.mountpoint)], capture_output=True)
        except FileNotFoundError:
            continue
        if not is_mounted(a.mountpoint):
            break
    if is_mounted(a.mountpoint):
        log(f"{a.handle}: STILL MOUNTED (busy? something has it open)")
        return False
    _seal_dir(a)
    print(f"{a.handle}: closed")
    return True


def du(p: Path) -> str:
    r = subprocess.run(["du", "-sh", str(p)], capture_output=True, text=True)
    return r.stdout.split("\t")[0] if r.returncode == 0 and r.stdout else "-"
