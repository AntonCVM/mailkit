"""The seal's lock and external (in a paddock) mode, without FUSE: the mount
table is a fixture file, the lock a real flock on a /tmp directory, and
gocryptfs a stub. The real gocryptfs is in test_seal.py."""

import contextlib
import fcntl
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mailkit import cli, seal
from mailkit.config import ConfigError, load
from mailkit.util import MailkitError

CONFIG = """
[mailkit]
instance = "x"
root = "{root}"
[secrets]
backend = "command"
command = "printf pass-{{handle}}-{{kind}}"
[defaults]
imap = {{ host = "imap.example.org", port = 993 }}
smtp = {{ host = "smtp.example.org", port = 587, tls = "starttls" }}
[accounts.box]
address = "box@example.org"
[accounts.two]
address = "two@example.org"
paddock_seal = "correo-two"
[accounts.flat]
address = "flat@example.org"
seal = false
"""


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mailkit-ext-"))
        self.root = self.tmp / "Mail"
        self.cfg = self.tmp / "config.toml"
        self.cfg.write_text(CONFIG.format(root=self.root))
        self.mountinfo = self.tmp / "mountinfo"
        self.mountinfo.write_text("")
        self.env = mock.patch.dict(os.environ, {
            "MAILKIT_CONFIG": str(self.cfg),
            "XDG_CONFIG_HOME": str(self.tmp / "xdg"),
            "XDG_RUNTIME_DIR": str(self.tmp / "run"),
        })
        self.env.start()
        self.mi = mock.patch.object(seal, "MOUNTINFO", str(self.mountinfo))
        self.mi.start()
        self.inst = load()
        self.box = self.inst.account("box")
        self.box.mountpoint.mkdir(parents=True)

    def tearDown(self):
        self.mi.stop()
        self.env.stop()
        for p in self.root.glob("*"):
            if p.is_dir():
                os.chmod(p, 0o700)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def mount(self, path: Path, fstype: str, n: int = 40) -> None:
        """Append a mountinfo line for path (escaped as the kernel does)."""
        esc = str(path).replace("\\", "\\134").replace(" ", "\\040")
        with open(self.mountinfo, "a") as f:
            f.write(f"{n} 1 0:{n} / {esc} rw,nosuid master:{n} - {fstype} src rw\n")

    def inside(self, on: bool = True):
        return mock.patch.dict(os.environ, {"MAILKIT_TEST": "1", "MAILKIT_TEST_PADDOCK": "1" if on else "0"})

    def cli(self, *argv) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = cli.main(list(argv))
            except SystemExit as e:
                rc = e.code
        return rc, out.getvalue(), err.getvalue()


class ConfigTest(Base):
    def test_seal_name_default_and_override(self):
        self.assertEqual(self.box.paddock_seal, "mail-box")
        self.assertEqual(self.inst.account("two").paddock_seal, "correo-two")

    def test_seal_name_must_be_a_paddock_name(self):
        for bad in ("-x", "Upper", "a/b", "x" * 33, ""):
            self.cfg.write_text(CONFIG.format(root=self.root).replace('"correo-two"', json.dumps(bad)))
            with self.assertRaises(ConfigError, msg=bad):
                load()


class MountTableTest(Base):
    def test_last_mount_at_a_path_wins(self):
        mp = self.box.mountpoint
        self.assertIsNone(seal.fstype(mp))
        self.mount(mp, "tmpfs")
        self.assertEqual(seal.fstype(mp), "tmpfs")
        self.mount(mp, "fuse.gocryptfs")
        self.assertEqual(seal.fstype(mp), "fuse.gocryptfs")
        self.mount(mp / "mail", "tmpfs")  # below it: not this path
        self.assertEqual(seal.fstype(mp), "fuse.gocryptfs")

    def test_escaped_mount_point(self):
        odd = self.tmp / "a b\\c"
        odd.mkdir()
        self.mount(odd, "fuse.gocryptfs")
        self.assertEqual(seal.fstype(odd), "fuse.gocryptfs")

    def test_unreadable_table_is_nothing_mounted(self):
        self.mountinfo.unlink()
        self.assertIsNone(seal.fstype(self.box.mountpoint))


class DetectTest(unittest.TestCase):
    def test_override(self):
        with mock.patch.dict(os.environ, {"MAILKIT_TEST": "1", "MAILKIT_TEST_PADDOCK": "1"}):
            self.assertTrue(seal.in_paddock())
        with mock.patch.dict(os.environ, {"MAILKIT_TEST": "1", "MAILKIT_TEST_PADDOCK": "0"}):
            self.assertFalse(seal.in_paddock())

    def test_override_is_ignored_outside_the_test_suite(self):
        env = {k: v for k, v in os.environ.items() if k != "MAILKIT_TEST"}
        env["MAILKIT_TEST_PADDOCK"] = "1"
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("os.path.isdir", return_value=False):
            self.assertFalse(seal.in_paddock())

    def test_host_without_run_paddock(self):
        env = {k: v for k, v in os.environ.items() if k != "MAILKIT_TEST_PADDOCK"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("os.path.isdir", return_value=False):
            self.assertFalse(seal.in_paddock())

    def test_full_uid_map_is_the_host(self):
        env = {k: v for k, v in os.environ.items() if k != "MAILKIT_TEST_PADDOCK"}
        real_open = open

        def fake_open(path, *a, **kw):
            if path == "/proc/self/uid_map":
                return io.StringIO(self.uid_map)
            return real_open(path, *a, **kw)

        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("os.path.isdir", return_value=True), \
                mock.patch("os.path.islink", return_value=False), \
                mock.patch("builtins.open", fake_open):
            self.uid_map = "         0          0 4294967295\n"
            self.assertFalse(seal.in_paddock())
            self.uid_map = "         0     100000      65536\n"
            self.assertTrue(seal.in_paddock())


class ExternalTest(Base):
    """In a paddock: the host mounts; mailkit only looks."""

    def test_closed_seal_points_at_paddock(self):
        self.mount(self.box.mountpoint, "tmpfs")  # the empty mount point a closed seal leaves
        with self.inside():
            self.assertEqual(seal.state(self.box), seal.CLOSED)
            with self.assertRaisesRegex(MailkitError, "paddock seal open mail-box"):
                seal.open_(self.box)
            with self.assertRaisesRegex(MailkitError, "paddock seal open mail-box"):
                seal.require_open(self.box)
            self.assertTrue(seal.close(self.box))  # measured: nothing of ours mounted

    def test_undeclared_seal_is_closed_not_uninit(self):
        # No .cipher, no mount point at all: still never "no store yet".
        two = self.inst.account("two")
        with self.inside():
            self.assertEqual(seal.state(two), seal.CLOSED)
            with self.assertRaisesRegex(MailkitError, "paddock seal open correo-two"):
                seal.require_open(two)

    def test_open_seal_is_used_and_never_mounted_again(self):
        self.mount(self.box.mountpoint, "tmpfs")
        self.mount(self.box.mountpoint, "fuse.gocryptfs")
        with self.inside(), mock.patch("subprocess.run") as run:
            self.assertEqual(seal.state(self.box), seal.OPEN)
            self.assertFalse(seal.open_(self.box), "nothing was mounted by this call")
            seal.require_open(self.box)
            run.assert_not_called()  # never gocryptfs, never fusermount
            self.assertTrue((self.box.mirror).is_dir(), "the layout is made inside the open store")
            self.assertTrue((self.box.outbox / "new").is_dir())
            self.assertFalse(seal.close(self.box), "the host closes it; mailkit says so")
            run.assert_not_called()

    def test_init_is_refused_and_writes_nothing(self):
        shutil.rmtree(self.root)
        with self.inside(), mock.patch("subprocess.run") as run:
            with self.assertRaisesRegex(MailkitError, "made on the host"):
                seal.init(self.box)
            run.assert_not_called()
        self.assertFalse(self.root.exists())

    def test_plain_accounts_are_unchanged(self):
        flat = self.inst.account("flat")
        with self.inside():
            seal.init(flat)
            self.assertEqual(seal.state(flat), seal.PLAIN)

    def test_status_and_sync_inside(self):
        self.mount(self.box.mountpoint, "fuse.gocryptfs")
        with self.inside():
            rc, out, err = self.cli("status", "--json")
            self.assertEqual(rc, 0, err)
            rows = {r["account"]: r for r in json.loads(out)["accounts"]}
            self.assertEqual(rows["box"]["state"], "open")
            self.assertEqual(rows["two"]["state"], "closed")
            self.assertEqual(rows["two"]["size"], "-")
            rc, out, err = self.cli("sync", "two")
            self.assertEqual(rc, 1)
            self.assertIn("paddock seal open correo-two", err)
            rc, out, err = self.cli("open", "box")
            self.assertEqual(rc, 0, err)
            self.assertIn("already open", out)
            rc, out, err = self.cli("init", "box")
            self.assertEqual(rc, 1)
            self.assertIn("made on the host", err)


class IndexTest(Base):
    def test_a_failed_first_index_says_why(self):
        # Before: ensure() dropped notmuch's error, and the next call said
        # only "Cannot open database" (seen in a paddock, where the cause was
        # a lock file notmuch could not create).
        from mailkit import index

        failed = subprocess.CompletedProcess([], 1, "", "Unable to get write lock: Permission denied")
        with mock.patch("subprocess.run", return_value=failed):
            with self.assertRaisesRegex(MailkitError, "notmuch new failed: Unable to get write lock"):
                index.ensure(self.box)


class SecretsInsideTest(Base):
    def test_keyrings_check_is_whether_passwords_read(self):
        with self.inside():
            self.assertEqual(self.cli("keyrings", "--check")[0], 0)
            self.cfg.write_text(CONFIG.format(root=self.root).replace("printf", "false"))
            self.assertEqual(self.cli("keyrings", "--check")[0], 1)

    def test_secret_store_is_refused_inside(self):
        self.cfg.write_text(CONFIG.format(root=self.root).replace(
            'backend = "command"', 'backend = "secret-service"').replace(
            "[defaults]", '[defaults]\nkeyring = "kr"'))
        with self.inside():
            rc, _, err = self.cli("secret", "set", "box")
        self.assertEqual(rc, 1)
        self.assertIn("read-only", err)


class HostLockTest(Base):
    """On the host: paddock's lock, an flock on the cipher directory."""

    def setUp(self):
        super().setUp()
        self.box.cipher_dir.mkdir(parents=True)
        (self.box.cipher_dir / "gocryptfs.conf").write_text("{}")

    def hold(self) -> int:
        # A separate open file description: flock conflicts with it even in
        # this process, as it would with paddock's gocryptfs.
        fd = os.open(self.box.cipher_dir, os.O_RDONLY | os.O_DIRECTORY)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.addCleanup(os.close, fd)
        return fd

    def test_free_lock_is_closed(self):
        with self.inside(False):
            self.assertEqual(seal.state(self.box), seal.CLOSED)
            self.assertFalse(seal.held_elsewhere(self.box))

    def test_held_lock_is_open_in_a_paddock(self):
        fd = self.hold()
        with self.inside(False), mock.patch("subprocess.run") as run:
            self.assertEqual(seal.state(self.box), seal.AWAY)
            self.assertFalse(seal.is_open(self.box))
            with self.assertRaisesRegex(MailkitError, "open in a paddock"):
                seal.open_(self.box)
            with self.assertRaisesRegex(MailkitError, "paddock seal close mail-box"):
                seal.require_open(self.box)
            self.assertFalse(seal.close(self.box), "never 'closed' while a paddock has it")
            run.assert_not_called()  # no gocryptfs on a store open elsewhere
            rc, out, err = self.cli("status", "--json")
            self.assertEqual(rc, 0, err)
            self.assertEqual(json.loads(out)["accounts"][0]["state"], "paddock")
        fcntl.flock(fd, fcntl.LOCK_UN)
        with self.inside(False):
            self.assertEqual(seal.state(self.box), seal.CLOSED)

    def test_lock_taken_between_state_and_mount_is_refused(self):
        # state() saw it free; a paddock takes it before mailkit mounts.
        with self.inside(False), mock.patch.object(seal, "held_elsewhere", return_value=False), \
                mock.patch("subprocess.run") as run:
            self.hold()
            with self.assertRaisesRegex(MailkitError, "open elsewhere"):
                seal.open_(self.box)
            run.assert_not_called()

    def test_gocryptfs_gets_the_locked_descriptor(self):
        seen = {}

        def fake_run(argv, **kw):
            fds = kw.get("pass_fds", ())
            seen["argv"], seen["fds"] = argv, fds
            # While gocryptfs runs, the lock is taken (by the fd it inherits).
            probe = os.open(self.box.cipher_dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(probe)
            return subprocess.CompletedProcess(argv, 1)

        with self.inside(False), mock.patch("subprocess.run", fake_run):
            with self.assertRaisesRegex(MailkitError, "mount failed"):
                seal.open_(self.box)
        self.assertEqual(seen["argv"][0], "gocryptfs")
        self.assertEqual(len(seen["fds"]), 1)
        self.assertFalse(seal.held_elsewhere(self.box), "mailkit's own copy is closed after")

    def test_init_locks_while_it_makes_the_store(self):
        shutil.rmtree(self.box.cipher_dir)
        locked = []
        real_run = subprocess.run

        def fake_run(argv, **kw):
            if argv[0] != "gocryptfs":
                return real_run(argv, **kw)  # the secret lookup (command backend)
            probe = os.open(self.box.cipher_dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked.append(False)
            except BlockingIOError:
                locked.append(True)
            finally:
                os.close(probe)
            (self.box.cipher_dir / "gocryptfs.conf").write_text("{}")
            return subprocess.CompletedProcess(argv, 0)

        with self.inside(False), mock.patch("subprocess.run", fake_run), \
                contextlib.redirect_stdout(io.StringIO()):
            seal.init(self.box)
        self.assertEqual(locked, [True])
        self.assertFalse(seal.held_elsewhere(self.box))

    def test_symlinked_cipher_dir_is_refused(self):
        real = self.tmp / "elsewhere"
        shutil.move(self.box.cipher_dir, real)
        self.box.cipher_dir.symlink_to(real)
        with self.inside(False), mock.patch("subprocess.run") as run:
            with self.assertRaisesRegex(MailkitError, "cannot open"):
                seal.open_(self.box)
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
