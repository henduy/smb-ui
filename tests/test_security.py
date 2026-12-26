"""Security regression tests for smb-ui (stdlib unittest, headless Qt)."""

import configparser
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
# Do not let the module's startup compatibility shim re-exec the test runner.
os.environ["_SMB_UI_GTHREAD_COMPAT"] = "1"

spec = importlib.util.spec_from_file_location("smb_ui", ROOT / "smb-ui.py")
smb_ui = importlib.util.module_from_spec(spec)
sys.modules["smb_ui"] = smb_ui
spec.loader.exec_module(smb_ui)

from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402


app = QApplication.instance() or QApplication([])


class OptionValidationTests(unittest.TestCase):
    def setUp(self):
        cfg = smb_ui.SambaConfig.__new__(smb_ui.SambaConfig)
        self.cfg = cfg
        cfg.config = configparser.ConfigParser(
            interpolation=None, strict=False, allow_no_value=True
        )
        cfg.config.optionxform = str
        cfg.config.add_section("share")

    def test_rejects_injection_keys(self):
        for key in (
            "comment\n[global]", "comment\rguest ok", "comment\0x",
            "guest ok = yes", "[evil]", "comment:", " leading",
            "trailing ",
        ):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.cfg.set_option("share", key, "yes")

    def test_rejects_injection_values(self):
        for value in (
            "ok\n\tguest ok = yes", "ok\rguest ok = yes", "ok\0bad",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.cfg.set_option("share", "comment", value)

    def test_accepts_normal_pairs(self):
        self.cfg.set_option("share", "valid users", "alice,bob")
        self.cfg.set_option("share", "comment", "My share")
        self.assertEqual(self.cfg.get_options("share")["valid users"], "alice,bob")


class ShareDialogValidationTests(unittest.TestCase):
    def _dialog(self):
        return smb_ui.ShareDialog(
            options={"path": "/srv/share", "create mask": "0775",
                     "directory mask": "0775"}
        )

    def test_rejects_newline_in_comment(self):
        dialog = self._dialog()
        dialog.name_edit.setText("share")
        dialog.comment_edit.setText("x\n\tguest ok = yes")
        with mock.patch.object(QMessageBox, "warning") as warning:
            self.assertFalse(dialog._validate_fields())
            warning.assert_called_once()

    def test_rejects_bad_path_and_mask(self):
        dialog = self._dialog()
        dialog.name_edit.setText("share")
        dialog.path_edit.setText("relative/path")
        with mock.patch.object(QMessageBox, "warning"):
            self.assertFalse(dialog._validate_fields())
        dialog.path_edit.setText("/srv/share")
        dialog.create_mask_edit.setText("0778")
        with mock.patch.object(QMessageBox, "warning"):
            self.assertFalse(dialog._validate_fields())

    def test_rejects_invalid_share_name(self):
        dialog = self._dialog()
        for name in ("global", "a:b", "a\rb", "a[b]"):
            with self.subTest(name=name):
                dialog.name_edit.setText(name)
                with mock.patch.object(QMessageBox, "warning"):
                    self.assertFalse(dialog._validate_fields())

    def test_accepts_valid_fields(self):
        dialog = self._dialog()
        dialog.name_edit.setText("freigabe")
        dialog.comment_edit.setText("Safe share")
        dialog.users_edit.setText("alice,bob")
        with mock.patch.object(QMessageBox, "warning") as warning:
            self.assertTrue(dialog._validate_fields())
            warning.assert_not_called()


class DiffTests(unittest.TestCase):
    def test_diff_lists_changes_and_risky_warnings(self):
        old = configparser.ConfigParser(interpolation=None, allow_no_value=True)
        old.optionxform = str
        old.read_string("[global]\n[share]\npath = /srv/old\n")
        new = configparser.ConfigParser(interpolation=None, allow_no_value=True)
        new.optionxform = str
        new.read_string("[global]\n[share]\npath = /srv/new\nguest ok = yes\n")
        lines, warnings = smb_ui._config_diff(old, new)
        self.assertTrue(any("[share] path" in line for line in lines))
        self.assertTrue(any("[share] guest ok = yes" in line for line in lines))
        self.assertTrue(any("guest ok" in w for w in warnings))
        self.assertEqual(smb_ui._config_diff(old, old), ([], []))


class EnvironmentValidationTests(unittest.TestCase):
    def test_display_and_platform(self):
        uid = os.geteuid()
        self.assertTrue(smb_ui._is_valid_session_env("DISPLAY", ":0", uid))
        self.assertTrue(smb_ui._is_valid_session_env("DISPLAY", "localhost:10.0", uid))
        self.assertFalse(smb_ui._is_valid_session_env("DISPLAY", ":0;evil", uid))
        self.assertTrue(smb_ui._is_valid_session_env("QT_QPA_PLATFORM", "xcb", uid))
        self.assertFalse(smb_ui._is_valid_session_env("QT_QPA_PLATFORM", "xcb:plugin=/tmp/x", uid))
        self.assertFalse(smb_ui._is_valid_session_env("DBUS_SESSION_BUS_ADDRESS", "tcp:host=evil", uid))
        self.assertTrue(smb_ui._is_valid_session_env("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus", uid))

    def test_xauthority_and_runtime_dir(self):
        uid = os.geteuid()
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp) / "run"
            runtime.mkdir(mode=0o700)
            auth = runtime / "Xauth"
            auth.write_text("cookie", encoding="ascii")
            auth.chmod(0o600)
            os.chmod(runtime, 0o700)
            self.assertTrue(smb_ui._is_valid_session_env("XDG_RUNTIME_DIR", str(runtime), uid))
            self.assertTrue(smb_ui._is_valid_session_env("XAUTHORITY", str(auth), uid))
            auth.chmod(0o644)
            self.assertFalse(smb_ui._is_valid_session_env("XAUTHORITY", str(auth), uid))
            os.chmod(runtime, 0o755)
            self.assertFalse(smb_ui._is_valid_session_env("XDG_RUNTIME_DIR", str(runtime), uid))

    def test_runtime_base_rejects_tmp(self):
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/tmp"}):
            self.assertNotEqual(smb_ui._safe_runtime_base(), "/tmp")


class BackupTests(unittest.TestCase):
    def test_backup_is_private_and_random(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / "smb.conf"
            conf.write_text("[global]\n", encoding="utf-8")
            backup_root = Path(tmp) / "backups"
            backup_root.mkdir(mode=0o700)
            cfg = smb_ui.SambaConfig(str(conf), backup_dir=str(backup_root))
            name = cfg._create_backup()
            backup = Path(name)
            self.assertTrue(backup.name.startswith("smb.conf."))
            self.assertTrue(backup.name.endswith(".bak"))
            self.assertEqual(backup.read_text(encoding="utf-8"), "[global]\n")
            self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(backup_root.stat().st_mode), 0o700)

    def test_backup_rejects_symlink_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / "smb.conf"
            conf.write_text("[global]\n", encoding="utf-8")
            real = Path(tmp) / "real"
            real.mkdir(mode=0o700)
            link = Path(tmp) / "link"
            link.symlink_to(real)
            cfg = smb_ui.SambaConfig(str(conf), backup_dir=str(link))
            with self.assertRaises(RuntimeError):
                cfg._create_backup()

    def test_save_rejects_symlinked_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real.conf"
            real.write_text("[global]\n", encoding="utf-8")
            link = Path(tmp) / "smb.conf"
            link.symlink_to(real)
            cfg = smb_ui.SambaConfig(str(link), backup_dir=str(Path(tmp) / "b"))
            with self.assertRaises(RuntimeError):
                cfg.save()
            self.assertEqual(real.read_text(encoding="utf-8"), "[global]\n")


if __name__ == "__main__":
    unittest.main()
