#!/usr/bin/env python3
# SPDX-License-Identifier: MIT

import sys
import os
import re
import stat
import atexit
import shutil
import tempfile
import subprocess
from pathlib import Path
import configparser
import ctypes
import ctypes.util


SESSION_ENV_KEYS = (
    "DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS", "XDG_SESSION_TYPE", "QT_QPA_PLATFORM",
    "LANG", "LANGUAGE", "LC_ALL",
)

_DISPLAY_RE = re.compile(
    r"^(?::\d+(?:\.\d+)?|localhost:\d+(?:\.\d+)?|unix/[^:\s]+:\d+(?:\.\d+)?)$"
)
_QT_PLATFORMS = frozenset({"xcb", "wayland", "wayland-egl", "xcb_egl"})


def _is_safe_path(path, uid=None):
    """Check that no component of path is a symlink or writable by others."""
    if uid is None:
        uid = os.geteuid()
    path = os.path.abspath(path)
    current = "/"
    for part in path.strip("/").split("/"):
        if not part:
            continue
        current = os.path.join(current, part)
        try:
            st = os.lstat(current)
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode):
            return False
        if st.st_uid not in (0, uid) or (
            (st.st_mode & 0o022) and not (st.st_mode & stat.S_ISVTX)
        ):
            return False
    return True


def _is_private_dir(path, uid=None):
    """True for a non-symlink directory owned by uid with mode 0700."""
    if uid is None:
        uid = os.geteuid()
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return (
        stat.S_ISDIR(st.st_mode)
        and st.st_uid == uid
        and not (st.st_mode & 0o077)
        and _is_safe_path(path, uid)
    )


def _is_root_owned_file(path):
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return (
        stat.S_ISREG(st.st_mode)
        and st.st_uid == 0
        and not (st.st_mode & 0o022)
    )


def _trusted_bin(name):
    """Resolve a system binary from fixed, root-owned directories only."""
    for directory in ("/usr/bin", "/bin"):
        candidate = os.path.join(directory, name)
        if _is_root_owned_file(candidate):
            return candidate
    raise RuntimeError(
        f"Vertrauenswürdiges Systemprogramm '{name}' nicht gefunden."
    )


def _is_valid_session_env(key, value, uid):
    """Validate a desktop session variable before passing it to root."""
    if not isinstance(value, str) or any(c in value for c in "\0\r\n"):
        return False
    if key == "DISPLAY":
        return bool(_DISPLAY_RE.fullmatch(value))
    if key == "XAUTHORITY":
        return (
            os.path.isabs(value)
            and _is_safe_path(value, uid)
            and stat.S_ISREG(os.lstat(value).st_mode)
            and os.lstat(value).st_uid == uid
            and not (os.lstat(value).st_mode & 0o077)
        )
    if key == "XDG_RUNTIME_DIR":
        return os.path.isabs(value) and _is_private_dir(value, uid)
    if key == "DBUS_SESSION_BUS_ADDRESS":
        return value.startswith("unix:") and "tcp:" not in value
    if key == "WAYLAND_DISPLAY":
        return bool(re.fullmatch(r"[A-Za-z0-9._-]+", value))
    if key == "QT_QPA_PLATFORM":
        return value in _QT_PLATFORMS
    if key == "XDG_SESSION_TYPE":
        return value in ("x11", "wayland", "tty")
    if key in ("LANG", "LANGUAGE", "LC_ALL"):
        return bool(re.fullmatch(r"[A-Za-z0-9_.@:-]+", value))
    return False


def _safe_runtime_base():
    """Pick a base directory that no other local user can control."""
    uid = os.geteuid()
    candidates = []
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg and os.path.isabs(xdg):
        candidates.append(xdg)
    candidates.append("/run" if uid == 0 else f"/run/user/{uid}")
    for base in candidates:
        if _is_private_dir(base, uid):
            return base
    return None


def _cleanup_compat_dir(path, dir_fd):
    """Remove the private compat directory if it is still the exact one."""
    try:
        st = os.lstat(path)
        fd_st = os.fstat(dir_fd)
        if (
            stat.S_ISDIR(st.st_mode)
            and (st.st_dev, st.st_ino) == (fd_st.st_dev, fd_st.st_ino)
            and st.st_uid == os.geteuid()
            and not (st.st_mode & 0o077)
        ):
            try:
                os.unlink("libgthread-2.0.so.0", dir_fd=dir_fd)
            except OSError:
                pass
            os.rmdir(path)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def _register_compat_cleanup(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return
    st = os.fstat(fd)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or (st.st_mode & 0o077):
        os.close(fd)
        return
    atexit.register(_cleanup_compat_dir, path, fd)


def _ensure_libgthread_alias():
    """Make PySide6 importable on systems without libgthread-2.0.so.0.

    Recent glib releases folded libgthread into libglib and no longer ship
    the old soname, but PySide6 still links against it. Create an alias in
    a freshly created, private 0700 directory and re-exec once with
    LD_LIBRARY_PATH pointing at it: the dynamic linker caches that variable
    when the process starts, so setting it in-process would be too late.

    The directory is created with mkdtemp (O_EXCL) inside a verified,
    non-writable runtime base, never in /tmp or a reused/predictable path.
    """
    compat_dir = os.environ.pop("_SMB_UI_GTHREAD_DIR", None)
    if compat_dir:
        _register_compat_cleanup(compat_dir)

    if os.environ.get("_SMB_UI_GTHREAD_COMPAT") == "1":
        return

    try:
        ctypes.CDLL("libgthread-2.0.so.0")
        return
    except OSError:
        pass

    base = _safe_runtime_base()
    if not base:
        return

    glib = ctypes.util.find_library("glib-2.0") or "libglib-2.0.so.0"
    glib_path = None
    for directory in (
        "/usr/lib64", "/usr/lib", "/lib64", "/lib",
        "/usr/local/lib64", "/usr/local/lib",
    ):
        candidate = Path(directory) / glib
        if candidate.exists():
            glib_path = str(candidate.resolve())
            break
    if glib_path is None:
        # Fallback: let the loader locate it, then read the real path back.
        try:
            ctypes.CDLL(glib)
            with open("/proc/self/maps", encoding="utf-8") as maps:
                for line in maps:
                    if glib in line:
                        candidate = line.split()[-1]
                        if (
                            os.path.isabs(candidate)
                            and _is_safe_path(candidate)
                            and _is_root_owned_file(candidate)
                        ):
                            glib_path = candidate
                            break
        except OSError:
            pass
    if not glib_path:
        return

    try:
        compat_dir = tempfile.mkdtemp(prefix="smb-ui-gthread-", dir=base)
        dir_fd = os.open(
            compat_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        )
        try:
            fd_st = os.fstat(dir_fd)
            if fd_st.st_uid != os.geteuid() or (fd_st.st_mode & 0o077):
                raise OSError("Unsicheres Kompatibilitätsverzeichnis.")
            # The loader will not chase a relative symlink for a library
            # soname, so the alias must point at an absolute path.
            os.symlink(glib_path, "libgthread-2.0.so.0", dir_fd=dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        if "compat_dir" in locals():
            try:
                shutil.rmtree(compat_dir)
            except OSError:
                pass
        return

    env = os.environ.copy()
    env["LD_LIBRARY_PATH"] = os.pathsep.join(
        p for p in (compat_dir, env.get("LD_LIBRARY_PATH", "")) if p
    )
    env["_SMB_UI_GTHREAD_COMPAT"] = "1"
    env["_SMB_UI_GTHREAD_DIR"] = compat_dir
    os.execve(sys.executable, [sys.executable, *sys.argv], env)


def _restore_sudo_session_env():
    """Recover the desktop session variables that sudo/pkexec strip.

    Running `sudo python3 smb-ui.py` leaves the process as root but without
    DISPLAY/XAUTHORITY, so Qt aborts before showing any window. The original
    user's environment is still available in the parent process' /proc
    entry; copy validated session variables from there.
    """
    if os.geteuid() != 0:
        return

    original_uid = (
        os.environ.get("SUDO_UID") or os.environ.get("PKEXEC_UID")
    )
    try:
        original_uid = int(original_uid) if original_uid else None
    except ValueError:
        return
    if original_uid is None:
        return

    pid = os.getppid()
    for _ in range(10):
        try:
            with open(f"/proc/{pid}/status", encoding="utf-8") as status:
                lines = status.readlines()

            uid = None
            parent = None
            for line in lines:
                if line.startswith("Uid:"):
                    uid = int(line.split()[1])
                elif line.startswith("PPid:"):
                    parent = int(line.split()[1])

            if uid is not None and uid == original_uid:
                with open(f"/proc/{pid}/environ", "rb") as environ:
                    data = environ.read()

                for item in data.split(b"\0"):
                    if b"=" not in item:
                        continue
                    key, value = item.split(b"=", 1)
                    key = key.decode(errors="replace")
                    value = value.decode(errors="replace")
                    if (
                        key in SESSION_ENV_KEYS
                        and not os.environ.get(key)
                        and _is_valid_session_env(key, value, original_uid)
                    ):
                        os.environ[key] = value
                return

            if not parent or parent <= 1:
                return
            pid = parent

        except (OSError, ValueError):
            return


_restore_sudo_session_env()
_ensure_libgthread_alias()


from PySide6.QtWidgets import (  # noqa: E402
    QApplication, QMainWindow, QWidget, QVBoxLayout,
    QHBoxLayout, QListWidget, QTableWidget,
    QTableWidgetItem, QPushButton, QLabel, QLineEdit,
    QMessageBox, QInputDialog, QHeaderView, QSplitter,
    QAbstractItemView, QStatusBar,
    QDialog, QDialogButtonBox, QFormLayout, QComboBox,
    QCheckBox, QFileDialog
)
from PySide6.QtCore import Qt  # noqa: E402


def _require_root():
    """Ask for the sudo password and relaunch the app with root rights."""
    if os.geteuid() == 0:
        return

    password, ok = QInputDialog.getText(
        None,
        "Administratorrechte erforderlich",
        "Zum Ändern der Samba-Konfiguration werden Root-Rechte "
        "benötigt.\nBitte Ihr Passwort für sudo eingeben:",
        QLineEdit.EchoMode.Password,
    )
    if not ok:
        sys.exit(1)
    if not password:
        QMessageBox.critical(
            None, "Fehler", "Es wurde kein Passwort eingegeben."
        )
        sys.exit(1)

    # Pass only validated session variables through sudo's env_reset so
    # the elevated process can still connect to the display and Qt platform.
    env_args = [
        f"{key}={os.environ[key]}"
        for key in SESSION_ENV_KEYS
        if os.environ.get(key)
        and _is_valid_session_env(key, os.environ[key], os.getuid())
    ]
    command = [
        _trusted_bin("sudo"), "-S", "-p", "", _trusted_bin("env"),
        *env_args, sys.executable, *sys.argv,
    ]

    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        _stdout, stderr_bytes = process.communicate(
            input=(password + "\n").encode("utf-8")
        )
    except (OSError, RuntimeError) as exc:
        QMessageBox.critical(
            None, "Fehler",
            f"sudo konnte nicht gestartet werden:\n{exc}"
        )
        sys.exit(1)
    finally:
        password = ""

    if process.returncode != 0:
        details = stderr_bytes.decode("utf-8", errors="replace").strip()
        details = details or f"Exit-Code {process.returncode}"
        QMessageBox.critical(
            None,
            "Root-Rechte fehlgeschlagen",
            "Das Programm konnte nicht mit Root-Rechten gestartet "
            "werden.\n\n" + details,
        )
        sys.exit(1)
    sys.exit(0)


CONFIG_FILE = "/etc/samba/smb.conf"

# Parameters owned by the guided share dialog. Everything else in a share
# is kept untouched when the dialog is used to edit an existing share.
GUIDED_SHARE_OPTIONS = (
    "comment",
    "path",
    "read only",
    "valid users",
    "force user",
    "force group",
    "guest ok",
    "browseable",
    "create mask",
    "directory mask",
)


def _is_yes(value):
    return str(value or "").strip().lower() in ("yes", "true", "1")


def _has_control_chars(value):
    return any(ord(char) < 0x20 or ord(char) == 0x7F for char in value)


class ShareDialog(QDialog):
    """Guided dialog for the most common Samba share parameters."""

    def __init__(self, parent=None, section=None, options=None):
        super().__init__(parent)
        self.setWindowTitle(
            "Freigabe bearbeiten" if section else "Neue Freigabe"
        )
        self.resize(540, 520)
        options = options or {}

        form = QFormLayout(self)

        self.name_edit = QLineEdit(section or "")
        self.name_edit.setPlaceholderText("z. B. freigabe")
        form.addRow("Name:", self.name_edit)

        self.comment_edit = QLineEdit(options.get("comment", ""))
        form.addRow("Kommentar:", self.comment_edit)

        path_layout = QHBoxLayout()
        self.path_edit = QLineEdit(options.get("path", ""))
        self.path_edit.setPlaceholderText("/srv/freigabe")
        browse = QPushButton("Durchsuchen…")
        browse.clicked.connect(self.choose_path)
        path_layout.addWidget(self.path_edit)
        path_layout.addWidget(browse)
        form.addRow("Pfad:", path_layout)

        self.access_combo = QComboBox()
        self.access_combo.addItem("Lesen und Schreiben", "no")
        self.access_combo.addItem("Nur Lesen", "yes")
        read_only = _is_yes(options.get("read only", "no"))
        index = self.access_combo.findData("yes" if read_only else "no")
        self.access_combo.setCurrentIndex(max(index, 0))
        form.addRow("Zugriff:", self.access_combo)

        self.users_edit = QLineEdit(options.get("valid users", ""))
        self.users_edit.setPlaceholderText("z. B. alice,bob")
        form.addRow("Berechtigte Benutzer:", self.users_edit)

        self.force_user_edit = QLineEdit(options.get("force user", ""))
        form.addRow("force user:", self.force_user_edit)

        self.force_group_edit = QLineEdit(options.get("force group", ""))
        form.addRow("force group:", self.force_group_edit)

        self.guest_check = QCheckBox("Gastzugriff erlauben")
        self.guest_check.setChecked(_is_yes(options.get("guest ok", "no")))
        form.addRow("Gäste:", self.guest_check)

        self.browse_check = QCheckBox("Im Netzwerk sichtbar")
        self.browse_check.setChecked(
            _is_yes(options.get("browseable", "yes"))
        )
        form.addRow("Sichtbarkeit:", self.browse_check)

        mask_layout = QHBoxLayout()
        self.create_mask_edit = QLineEdit(
            str(options.get("create mask") or "0775")
        )
        self.dir_mask_edit = QLineEdit(
            str(options.get("directory mask") or "0775")
        )
        mask_layout.addWidget(QLabel("Dateien"))
        mask_layout.addWidget(self.create_mask_edit)
        mask_layout.addWidget(QLabel("Ordner"))
        mask_layout.addWidget(self.dir_mask_edit)
        form.addRow("Rechte-Masken:", mask_layout)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    @property
    def name(self):
        return self.name_edit.text().strip()

    def choose_path(self):
        directory = QFileDialog.getExistingDirectory(
            self, "Verzeichnis wählen", self.path_edit.text() or "/"
        )
        if directory:
            self.path_edit.setText(directory)

    def options(self):
        result = {
            "path": self.path_edit.text().strip(),
            "read only": self.access_combo.currentData(),
            "guest ok": "yes" if self.guest_check.isChecked() else "no",
            "browseable": "yes" if self.browse_check.isChecked() else "no",
            "create mask": self.create_mask_edit.text().strip() or "0775",
            "directory mask": self.dir_mask_edit.text().strip() or "0775",
        }
        for widget, key in (
            (self.comment_edit, "comment"),
            (self.users_edit, "valid users"),
            (self.force_user_edit, "force user"),
            (self.force_group_edit, "force group"),
        ):
            value = widget.text().strip()
            if value:
                result[key] = value
        return result

    def _validate_fields(self):
        name = self.name
        if not name:
            QMessageBox.warning(
                self, "Eingabe fehlt",
                "Bitte einen Namen für die Freigabe angeben."
            )
            return False
        if (
            name.lower() == "global"
            or any(char in name for char in "[]=#;:\\/\r\n")
            or _has_control_chars(name)
        ):
            QMessageBox.warning(
                self, "Ungültiger Name",
                "Der Freigabename enthält ungültige Zeichen oder ist "
                "'global'."
            )
            return False

        path = self.path_edit.text().strip()
        if not path:
            QMessageBox.warning(
                self, "Eingabe fehlt",
                "Bitte einen Pfad für die Freigabe angeben."
            )
            return False
        if not path.startswith("/") or _has_control_chars(path):
            QMessageBox.warning(
                self, "Ungültiger Pfad",
                "Bitte einen absoluten Pfad ohne Steuerzeichen angeben."
            )
            return False

        for widget, label in (
            (self.comment_edit, "Kommentar"),
            (self.users_edit, "Berechtigte Benutzer"),
            (self.force_user_edit, "force user"),
            (self.force_group_edit, "force group"),
        ):
            if _has_control_chars(widget.text().strip()):
                QMessageBox.warning(
                    self, "Ungültige Eingabe",
                    f"{label} enthält ungültige Steuerzeichen."
                )
                return False

        mask_re = re.compile(r"^[0-7]{3,4}$")
        for widget, label in (
            (self.create_mask_edit, "Datei-Rechtemaske"),
            (self.dir_mask_edit, "Ordner-Rechtemaske"),
        ):
            if not mask_re.fullmatch(widget.text().strip() or "0775"):
                QMessageBox.warning(
                    self, "Ungültige Maske",
                    f"{label} muss eine oktale Maske sein (z. B. 0775)."
                )
                return False
        return True

    def accept(self):
        if not self._validate_fields():
            return
        super().accept()


DEFAULT_BACKUP_DIR = "/var/backups/smb-ui"

_INVALID_KEY_CHARS = frozenset("\r\n\0=:[]")
_INVALID_VALUE_CHARS = frozenset("\r\n\0")


def _validate_option_pair(key, value):
    if (
        not key.strip()
        or key != key.strip()
        or any(char in key for char in _INVALID_KEY_CHARS)
    ):
        raise ValueError("Ungültiger Parametername.")
    if value is not None and any(char in value for char in _INVALID_VALUE_CHARS):
        raise ValueError(
            "Ungültiger Parameterwert (Steuerzeichen nicht erlaubt)."
        )


def _no_follow_opener(path, flags):
    return os.open(path, flags | os.O_NOFOLLOW)


class SambaConfig:
    def __init__(self, filename, backup_dir=None):
        self.filename = filename
        self.backup_dir = backup_dir or DEFAULT_BACKUP_DIR
        self.config = configparser.ConfigParser(
            interpolation=None,
            strict=False,
            allow_no_value=True
        )
        self.config.optionxform = str
        self.load()

    def load(self):
        self.config.clear()
        self.config.optionxform = str

        if os.path.exists(self.filename):
            try:
                with open(self.filename, encoding="utf-8") as handle:
                    self.config.read_file(handle)
            except (OSError, configparser.Error) as exc:
                raise RuntimeError(
                    f"Konfiguration konnte nicht gelesen werden: {exc}"
                ) from exc

    def sections(self):
        return ["global"] + [
            s for s in self.config.sections()
            if s.lower() != "global"
        ]

    def get_options(self, section):
        if not self.config.has_section(section):
            return {}

        return dict(self.config.items(section))

    def add_section(self, name):
        if not name.strip():
            raise ValueError("Der Name darf nicht leer sein.")

        if name.lower() == "global":
            raise ValueError("Global existiert bereits.")

        if self.config.has_section(name):
            raise ValueError("Diese Freigabe existiert bereits.")

        self.config.add_section(name)

    def rename_section(self, old_name, new_name):
        if old_name.lower() == "global" or new_name.lower() == "global":
            raise ValueError("Global kann nicht umbenannt werden.")
        if not self.config.has_section(old_name):
            raise ValueError("Abschnitt nicht gefunden.")
        if old_name == new_name:
            return
        if self.config.has_section(new_name):
            raise ValueError("Eine Freigabe mit diesem Namen existiert bereits.")

        options = dict(self.get_options(old_name))
        self.config.remove_section(old_name)
        self.config.add_section(new_name)
        for key, value in options.items():
            _validate_option_pair(key, value)
            self.config.set(new_name, key, value if value else None)

    def delete_section(self, name):
        if name.lower() == "global":
            raise ValueError("Global kann nicht gelöscht werden.")

        self.config.remove_section(name)

    def set_option(self, section, key, value):
        _validate_option_pair(key, value)

        if not self.config.has_section(section):
            raise ValueError("Abschnitt nicht gefunden.")

        self.config.set(section, key, value if value else None)

    def delete_option(self, section, key):
        self.config.remove_option(section, key)

    def _create_backup(self):
        backup_dir = Path(self.backup_dir)
        backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = os.lstat(backup_dir)
        if (
            not stat.S_ISDIR(st.st_mode)
            or st.st_uid != os.geteuid()
            or (st.st_mode & 0o077)
            or not _is_safe_path(str(backup_dir))
        ):
            raise RuntimeError(
                "Sicherungsverzeichnis hat unsichere Rechte."
            )

        fd, backup_name = tempfile.mkstemp(
            prefix="smb.conf.", suffix=".bak", dir=str(backup_dir)
        )
        try:
            with os.fdopen(fd, "wb") as dst:
                with open(
                    self.filename, "rb", opener=_no_follow_opener
                ) as src:
                    shutil.copyfileobj(src, dst)
                dst.flush()
                os.fsync(dst.fileno())
        except BaseException:
            os.unlink(backup_name)
            raise
        return backup_name

    def save(self):
        filename = Path(self.filename)
        if filename.is_symlink():
            raise RuntimeError(
                "Die Konfigurationsdatei darf kein Symlink sein."
            )
        filename.parent.mkdir(parents=True, exist_ok=True)

        # Temporäre Datei im gleichen Verzeichnis (mkstemp: O_EXCL, 0600)
        fd, temp_name = tempfile.mkstemp(
            prefix=".smb.conf.",
            dir=str(filename.parent)
        )

        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                self.config.write(f)
                f.flush()
                os.fsync(f.fileno())

            # Vorhandene Dateirechte übernehmen, sonst sicheren Default setzen
            if filename.exists():
                shutil.copystat(
                    filename, temp_name, follow_symlinks=False
                )
            else:
                os.chmod(temp_name, 0o644)

            # Samba-Konfiguration validieren
            try:
                result = subprocess.run(
                    ["testparm", "-s", temp_name],
                    capture_output=True,
                    text=True
                )
            except FileNotFoundError as exc:
                raise RuntimeError(
                    "'testparm' wurde nicht gefunden. Bitte die Samba-Tools "
                    "installieren, damit die Konfiguration vor dem Speichern "
                    "geprüft werden kann."
                ) from exc

            if result.returncode != 0:
                raise RuntimeError(
                    (result.stderr or result.stdout).strip()
                    or "testparm hat die Konfiguration abgelehnt."
                )

            # Backup mit zufälligem Namen in geschütztem Verzeichnis
            if filename.exists():
                self._create_backup()

            # Atomar speichern
            os.replace(temp_name, filename)
            try:
                dir_fd = os.open(
                    str(filename.parent), os.O_RDONLY | os.O_DIRECTORY
                )
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass

        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)


_RISKY_OPTIONS = frozenset({
    "guest ok", "map to guest", "force user", "force group",
    "read only", "wide links", "allow insecure wide links",
    "create mask", "directory mask", "valid users", "path",
})


def _config_diff(old_config, new_config):
    """Return diff lines and security warnings between two ConfigParsers."""
    def as_dict(config):
        return {s: dict(config.items(s)) for s in config.sections()}

    old = as_dict(old_config)
    new = as_dict(new_config)
    lines = []
    warnings = []

    for section in sorted(old.keys() | new.keys(), key=str.lower):
        if section not in old:
            lines.append(f"+ [{section}] (neuer Bereich)")
            continue
        if section not in new:
            lines.append(f"- [{section}] (Bereich entfernt)")
            continue
        for key in sorted(
            old[section].keys() | new[section].keys(), key=str.lower
        ):
            old_value = old[section].get(key)
            new_value = new[section].get(key)
            if old_value == new_value:
                continue
            label = f"[{section}] {key}"
            if old_value is None:
                lines.append(f"+ {label} = {new_value}")
            elif new_value is None:
                lines.append(f"- {label} (war: {old_value})")
            else:
                lines.append(f"~ {label}: {old_value!r} -> {new_value!r}")
            if key.lower() in _RISKY_OPTIONS:
                warnings.append(f"{label} = {new_value}")

    return lines, warnings


class SambaManager(QMainWindow):

    def __init__(self):
        super().__init__()

        self.setWindowTitle("Samba Configuration Manager")
        self.resize(1100, 700)

        self.samba = SambaConfig(CONFIG_FILE)
        self.current_section = None

        self.init_ui()
        self.load_sections()

    def init_ui(self):
        central = QWidget()
        self.setCentralWidget(central)

        main_layout = QVBoxLayout(central)

        # Kopfbereich
        header = QLabel("Samba Configuration Manager")
        main_layout.addWidget(header)

        splitter = QSplitter(Qt.Orientation.Horizontal)

        # Linke Navigation
        left = QWidget()
        left_layout = QVBoxLayout(left)

        left_layout.addWidget(QLabel("Konfigurationsbereiche"))

        self.section_list = QListWidget()
        self.section_list.currentTextChanged.connect(
            self.select_section
        )
        left_layout.addWidget(self.section_list)

        self.btn_add_share = QPushButton("+ Neue Freigabe")
        self.btn_add_share.clicked.connect(self.add_share)
        left_layout.addWidget(self.btn_add_share)

        self.btn_edit_share = QPushButton("Freigabe bearbeiten")
        self.btn_edit_share.clicked.connect(self.edit_share)
        left_layout.addWidget(self.btn_edit_share)

        self.btn_delete_share = QPushButton(
            "Freigabe löschen"
        )
        self.btn_delete_share.clicked.connect(
            self.delete_share
        )
        left_layout.addWidget(self.btn_delete_share)

        # Rechte Seite
        right = QWidget()
        right_layout = QVBoxLayout(right)

        self.section_title = QLabel("Bitte Bereich auswählen")
        right_layout.addWidget(self.section_title)

        self.table = QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(
            ["Parameter", "Wert"]
        )
        self.table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.ResizeToContents
        )
        self.table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.ResizeMode.Stretch
        )
        self.table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers
        )
        right_layout.addWidget(self.table)

        # Parameteraktionen
        buttons = QHBoxLayout()

        self.btn_add = QPushButton("+ Parameter")
        self.btn_add.clicked.connect(self.add_option)

        self.btn_edit = QPushButton("Bearbeiten")
        self.btn_edit.clicked.connect(self.edit_option)

        self.btn_remove = QPushButton("Entfernen")
        self.btn_remove.clicked.connect(self.remove_option)

        buttons.addWidget(self.btn_add)
        buttons.addWidget(self.btn_edit)
        buttons.addWidget(self.btn_remove)

        right_layout.addLayout(buttons)

        splitter.addWidget(left)
        splitter.addWidget(right)
        splitter.setSizes([280, 820])

        main_layout.addWidget(splitter)

        # Unterer Bereich
        footer = QHBoxLayout()

        self.btn_reload = QPushButton("Neu laden")
        self.btn_reload.clicked.connect(self.reload)

        self.btn_save = QPushButton("Konfiguration speichern")
        self.btn_save.clicked.connect(self.save)

        footer.addWidget(self.btn_reload)
        footer.addStretch()
        footer.addWidget(self.btn_save)

        main_layout.addLayout(footer)

        self.setStatusBar(QStatusBar())
        self.statusBar().showMessage(
            f"Konfigurationsdatei: {CONFIG_FILE}"
        )

    def load_sections(self):
        self.section_list.blockSignals(True)
        self.section_list.clear()

        for section in self.samba.sections():
            self.section_list.addItem(section)

        self.section_list.blockSignals(False)

        self.section_list.setCurrentRow(0)

    def select_section(self, section):
        if not section:
            return

        self.current_section = section
        self.section_title.setText(
            f"Bereich: [{section}]"
        )

        self.table.setRowCount(0)

        options = self.samba.get_options(section)

        for key, value in options.items():
            row = self.table.rowCount()
            self.table.insertRow(row)

            self.table.setItem(
                row, 0, QTableWidgetItem(key)
            )

            self.table.setItem(
                row, 1,
                QTableWidgetItem(
                    "" if value is None else str(value)
                )
            )

        is_global = section.lower() == "global"
        self.btn_delete_share.setEnabled(not is_global)
        self.btn_edit_share.setEnabled(not is_global)

    def add_share(self):
        dialog = ShareDialog(self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        name = dialog.name
        try:
            self.samba.add_section(name)
            for key, value in dialog.options().items():
                self.samba.set_option(name, key, value)

            self.load_sections()
            self.select_share(name)
            self.statusBar().showMessage(
                f"Freigabe [{name}] hinzugefügt."
            )

        except Exception as e:
            self.error(str(e))

    def edit_share(self):
        section = self.current_section
        if not section or section.lower() == "global":
            return

        dialog = ShareDialog(
            self,
            section=section,
            options=self.samba.get_options(section)
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        new_name = dialog.name
        new_options = dialog.options()

        try:
            if new_name != section:
                # Keep parameters that are not managed by the dialog.
                options = dict(self.samba.get_options(section))
                options.update(new_options)
                for key in GUIDED_SHARE_OPTIONS:
                    if key not in new_options:
                        options.pop(key, None)

                self.samba.rename_section(section, new_name)
                for key in list(self.samba.get_options(new_name).keys()):
                    if key not in options:
                        self.samba.delete_option(new_name, key)
                for key, value in options.items():
                    self.samba.set_option(new_name, key, value)
                section = new_name
            else:
                for key in GUIDED_SHARE_OPTIONS:
                    if key not in new_options:
                        self.samba.delete_option(section, key)
                for key, value in new_options.items():
                    self.samba.set_option(section, key, value)

            self.load_sections()
            self.select_share(new_name)
            self.statusBar().showMessage(
                f"Freigabe [{new_name}] aktualisiert."
            )

        except Exception as e:
            self.error(str(e))

    def select_share(self, name):
        items = self.section_list.findItems(
            name, Qt.MatchFlag.MatchExactly
        )
        if items:
            self.section_list.setCurrentItem(items[0])

    def delete_share(self):
        section = self.current_section

        if not section or section.lower() == "global":
            return

        answer = QMessageBox.question(
            self,
            "Freigabe löschen",
            f"Freigabe [{section}] wirklich löschen?"
        )

        if answer != QMessageBox.StandardButton.Yes:
            return

        try:
            self.samba.delete_section(section)
            self.load_sections()
        except Exception as e:
            self.error(str(e))

    def add_option(self):
        if not self.current_section:
            return

        key, ok = QInputDialog.getText(
            self, "Parameter hinzufügen",
            "Parametername:"
        )

        if not ok or not key.strip():
            return

        value, ok = QInputDialog.getText(
            self, "Parameter hinzufügen",
            "Wert:"
        )

        if not ok:
            return

        try:
            self.samba.set_option(
                self.current_section,
                key.strip(),
                value
            )
            self.select_section(self.current_section)

        except Exception as e:
            self.error(str(e))

    def edit_option(self):
        row = self.table.currentRow()

        if row < 0:
            return

        key = self.table.item(row, 0).text()
        old_value = self.table.item(row, 1).text()

        value, ok = QInputDialog.getText(
            self,
            "Parameter bearbeiten",
            f"Wert für {key}:",
            QLineEdit.EchoMode.Normal,
            old_value
        )

        if not ok:
            return

        try:
            self.samba.set_option(
                self.current_section, key, value
            )
            self.select_section(self.current_section)

        except Exception as e:
            self.error(str(e))

    def remove_option(self):
        row = self.table.currentRow()

        if row < 0:
            return

        key = self.table.item(row, 0).text()

        answer = QMessageBox.question(
            self,
            "Parameter entfernen",
            f"Parameter '{key}' entfernen?"
        )

        if answer != QMessageBox.StandardButton.Yes:
            return

        try:
            self.samba.delete_option(
                self.current_section, key
            )
            self.select_section(self.current_section)
        except Exception as e:
            self.error(str(e))

    def reload(self):
        answer = QMessageBox.question(
            self,
            "Neu laden",
            "Alle ungespeicherten Änderungen verwerfen?"
        )

        if answer != QMessageBox.StandardButton.Yes:
            return

        try:
            self.samba.load()
            self.load_sections()
            self.statusBar().showMessage(
                "Konfiguration neu geladen."
            )
        except Exception as e:
            self.error(str(e))

    def save(self):
        try:
            on_disk = SambaConfig(CONFIG_FILE)
            lines, warnings = _config_diff(
                on_disk.config, self.samba.config
            )
            if not lines:
                QMessageBox.information(
                    self, "Keine Änderungen",
                    "Es wurden keine Änderungen vorgenommen."
                )
                return

            preview = "\n".join(lines)
            if len(preview) > 1500:
                preview = preview[:1500] + "\n… (gekürzt)"
            message = (
                "Folgende Änderungen werden in "
                f"{CONFIG_FILE} gespeichert:\n\n{preview}"
            )
            if warnings:
                message += (
                    "\n\nSicherheitsrelevante Änderungen:\n"
                    + "\n".join(warnings[:20])
                )

            answer = QMessageBox.question(
                self, "Änderungen bestätigen", message,
                QMessageBox.StandardButton.Yes
                | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return

            self.samba.save()

            QMessageBox.information(
                self,
                "Erfolgreich",
                "Die Samba-Konfiguration wurde "
                "validiert und gespeichert."
            )

            self.statusBar().showMessage(
                "Konfiguration erfolgreich gespeichert."
            )

        except Exception as e:
            self.error(
                "Speichern fehlgeschlagen:\n\n" + str(e)
            )

    def error(self, message):
        QMessageBox.critical(
            self, "Fehler", message
        )


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("Samba Config Manager")

    _require_root()

    window = SambaManager()
    window.show()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
