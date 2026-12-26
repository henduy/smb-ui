"""Functional smoke tests for smb-ui startup helpers and GUI workflows."""

import ctypes
import importlib.util
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["_SMB_UI_GTHREAD_COMPAT"] = "1"

spec = importlib.util.spec_from_file_location("smb_ui", ROOT / "smb-ui.py")
smb_ui = importlib.util.module_from_spec(spec)
sys.modules["smb_ui"] = smb_ui
spec.loader.exec_module(smb_ui)

from PySide6.QtWidgets import (  # noqa: E402
    QApplication, QDialog, QInputDialog, QMessageBox,
)


app = QApplication.instance() or QApplication([])


def fail_on_critical(*args, **kwargs):
    raise AssertionError(f"Unexpected error dialog: {args[1:]}")


class StartupFunctionTests(unittest.TestCase):
    def test_restore_sudo_session_env_is_noop_for_non_root(self):
        if os.geteuid() != 0:
            smb_ui._restore_sudo_session_env()  # must not raise

    def test_compat_alias_creates_private_dir_and_library_path(self):
        uid = os.getuid()
        runtime = f"/run/user/{uid}"
        if not smb_ui._is_private_dir(runtime, uid):
            self.skipTest(f"no private runtime directory at {runtime}")

        real_cdll = ctypes.CDLL

        def fake_cdll(name, *args, **kwargs):
            if name == "libgthread-2.0.so.0":
                raise OSError("soname missing")
            return real_cdll(name, *args, **kwargs)

        env = os.environ.copy()
        env.pop("_SMB_UI_GTHREAD_COMPAT", None)
        env.pop("_SMB_UI_GTHREAD_DIR", None)
        env["XDG_RUNTIME_DIR"] = runtime

        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(ctypes, "CDLL", side_effect=fake_cdll),
            mock.patch.object(os, "execve") as execve,
        ):
            smb_ui._ensure_libgthread_alias()
            execve.assert_called_once()
            called_env = execve.call_args.args[2]

        compat_dir = called_env["_SMB_UI_GTHREAD_DIR"]
        self.assertEqual(called_env["_SMB_UI_GTHREAD_COMPAT"], "1")
        self.assertTrue(compat_dir.startswith(runtime + "/smb-ui-gthread-"))
        self.assertEqual(stat.S_IMODE(os.lstat(compat_dir).st_mode), 0o700)
        self.assertEqual(os.lstat(compat_dir).st_uid, uid)
        self.assertEqual(
            called_env["LD_LIBRARY_PATH"].split(os.pathsep)[0], compat_dir
        )

        alias = Path(compat_dir) / "libgthread-2.0.so.0"
        self.assertFalse(alias.is_symlink() and not os.path.isabs(os.readlink(alias)))
        target = os.readlink(alias)
        self.assertTrue(os.path.isabs(target))
        self.assertTrue(smb_ui._is_root_owned_file(target))

        # Cleanup must remove only the exact private directory.
        dir_fd = os.open(
            compat_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        )
        smb_ui._cleanup_compat_dir(compat_dir, dir_fd)
        self.assertFalse(os.path.exists(compat_dir))


class FunctionalGuiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.conf = root / "smb.conf"
        self.conf.write_text(
            "[global]\n   workgroup = WORKGROUP\n\n[docs]\n"
            "   path = /srv/docs\n   read only = yes\n",
            encoding="utf-8",
        )
        self.backup_dir = root / "backups"

        bin_dir = root / "bin"
        bin_dir.mkdir()
        testparm = bin_dir / "testparm"
        testparm.write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
        testparm.chmod(0o755)

        self.env_patch = mock.patch.dict(
            os.environ, {"PATH": str(bin_dir) + os.pathsep + os.environ["PATH"]}
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

        self.config_patch = mock.patch.object(smb_ui, "CONFIG_FILE", str(self.conf))
        self.config_patch.start()
        self.addCleanup(self.config_patch.stop)
        self.backup_patch = mock.patch.object(
            smb_ui, "DEFAULT_BACKUP_DIR", str(self.backup_dir)
        )
        self.backup_patch.start()
        self.addCleanup(self.backup_patch.stop)

        self.dialog_patches = [
            mock.patch.object(QMessageBox, "critical", side_effect=fail_on_critical),
            mock.patch.object(QMessageBox, "information"),
            mock.patch.object(QMessageBox, "warning"),
            mock.patch.object(
                QMessageBox, "question",
                return_value=QMessageBox.StandardButton.Yes,
            ),
        ]
        for patch in self.dialog_patches:
            patch.start()
            self.addCleanup(patch.stop)

        self.manager = smb_ui.SambaManager()

    def test_load_sections_and_options(self):
        self.assertEqual(
            self.manager.section_list.count(), 2
        )
        self.assertEqual(self.manager.current_section, "global")
        self.assertEqual(
            self.manager.samba.get_options("global")["workgroup"],
            "WORKGROUP",
        )
        self.assertFalse(self.manager.btn_delete_share.isEnabled())
        self.assertFalse(self.manager.btn_edit_share.isEnabled())
        self.manager.select_share("docs")
        self.assertEqual(self.manager.current_section, "docs")
        self.assertTrue(self.manager.btn_delete_share.isEnabled())
        self.assertTrue(self.manager.btn_edit_share.isEnabled())

    def test_add_edit_remove_option_and_save(self):
        self.manager.select_share("docs")
        with mock.patch.object(
            QInputDialog, "getText",
            side_effect=[("valid users", True), ("alice,bob", True)],
        ):
            self.manager.add_option()
        self.assertEqual(
            self.manager.samba.get_options("docs")["valid users"],
            "alice,bob",
        )

        row = self.manager.table.rowCount() - 1
        self.manager.table.setCurrentCell(row, 0)
        self.manager.table.setCurrentCell(row, 0)
        with mock.patch.object(
            QInputDialog, "getText",
            return_value=("alice", True),
        ):
            self.manager.edit_option()
        self.assertEqual(
            self.manager.samba.get_options("docs")["valid users"], "alice"
        )

        self.manager.table.setCurrentCell(row, 0)
        with (
            mock.patch.object(
                QInputDialog, "getText",
                return_value=("injected\n\tguest ok = yes", True),
            ),
            mock.patch.object(QMessageBox, "critical") as critical,
        ):
            self.manager.edit_option()
        # Injection must be rejected with an error, leaving the value intact.
        self.assertEqual(
            self.manager.samba.get_options("docs")["valid users"], "alice"
        )
        self.assertIn("Ungültiger Parameterwert", critical.call_args.args[2])

        self.manager.save()
        saved = smb_ui.SambaConfig(str(self.conf))
        self.assertEqual(saved.get_options("docs")["valid users"], "alice")
        self.assertTrue(list(self.backup_dir.glob("smb.conf.*.bak")))

        self.manager.table.setCurrentCell(row, 0)
        self.manager.remove_option()
        self.assertNotIn("valid users", self.manager.samba.get_options("docs"))

    def test_share_wizard_add_rename_delete(self):
        options = {
            "path": "/srv/media",
            "read only": "no",
            "guest ok": "no",
            "browseable": "yes",
            "create mask": "0775",
            "directory mask": "0775",
            "comment": "Media share",
        }
        with (
            mock.patch.object(
                smb_ui.ShareDialog, "exec",
                return_value=QDialog.DialogCode.Accepted,
            ),
            mock.patch.object(
                smb_ui.ShareDialog, "name",
                new_callable=mock.PropertyMock, return_value="media",
            ),
            mock.patch.object(
                smb_ui.ShareDialog, "options", return_value=options,
            ),
        ):
            self.manager.add_share()
        self.assertIn("media", self.manager.samba.config.sections())
        self.assertEqual(
            self.manager.samba.get_options("media")["path"], "/srv/media"
        )

        # Rename via the wizard while keeping unmanaged options intact.
        self.manager.samba.set_option("media", "custom option", "keep")
        with (
            mock.patch.object(
                smb_ui.ShareDialog, "exec",
                return_value=QDialog.DialogCode.Accepted,
            ),
            mock.patch.object(
                smb_ui.ShareDialog, "name",
                new_callable=mock.PropertyMock, return_value="media2",
            ),
            mock.patch.object(
                smb_ui.ShareDialog, "options", return_value=options,
            ),
        ):
            self.manager.edit_share()
        self.assertIn("media2", self.manager.samba.config.sections())
        self.assertEqual(
            self.manager.samba.get_options("media2")["custom option"], "keep"
        )

        self.manager.delete_share()
        self.assertNotIn("media2", self.manager.samba.config.sections())

    def test_save_cancelled_leaves_file_unchanged(self):
        original = self.conf.read_text(encoding="utf-8")
        self.manager.samba.set_option("docs", "comment", "new comment")
        with mock.patch.object(
            QMessageBox, "question",
            return_value=QMessageBox.StandardButton.No,
        ):
            self.manager.save()
        self.assertEqual(self.conf.read_text(encoding="utf-8"), original)
        self.assertFalse(self.backup_dir.exists())


if __name__ == "__main__":
    unittest.main()
