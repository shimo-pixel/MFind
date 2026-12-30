"""Exercise installer filesystem operations without changing Windows shell settings."""
import ctypes
import json
import os
import sys
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from find_app import installation as setup
from find_app import everything_component
from installer import wizard


class WizardTest(unittest.TestCase):
    def test_navigation_component_and_finish(self):
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(str(error))
        self.addCleanup(root.destroy)
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "MFind"
            source = Path(temp) / "payload"
            with patch.multiple(wizard, default_dir=lambda: target, known_folder=lambda _: Path(temp) / "appdata",
                                install=Mock(), install_component=Mock(return_value="Everything 已安装。")):
                view = wizard.Wizard(root, source)
                self.assertEqual(view.page, "location")
                self.assertEqual(view.go.cget("text"), "下一步(N)")
                view.go.invoke()
                self.assertEqual(view.page, "options")
                view.everything.set(True)
                view.previous.invoke()
                self.assertEqual(view.page, "location")
                view.go.invoke()
                self.assertTrue(view.everything.get())
                view.go.invoke()
                self.assertEqual(view.page, "install")
                self.assertTrue(view.cancel_button.instate(("disabled",)))
                deadline = time.monotonic() + 5
                while view.page != "finish" and time.monotonic() < deadline:
                    root.update()
                    time.sleep(.01)
                self.assertEqual(view.page, "finish")
                wizard.install.assert_called_once_with(source, target.resolve(), False, view.queue.put, True)
                wizard.install_component.assert_called_once_with()
                self.assertIn("Everything 已安装", view.finish_message.cget("text"))
                with patch.object(wizard.subprocess, "Popen") as launch, patch.object(root, "destroy"):
                    view.run.set(False)
                    view.go.invoke()
                    launch.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows Shell installer flags")
    def test_everything_component_uses_silent_default_setup(self):
        with tempfile.TemporaryDirectory() as temp:
            package = Path(temp) / "Everything-Setup.exe"
            package.touch()

            def launch(info):
                args = info._obj
                self.assertEqual(args.file, str(package))
                self.assertEqual(args.parameters, "/S")
                self.assertEqual(args.verb, "runas")
                self.assertEqual(args.show, 0)
                args.process = 1
                return True

            shell = SimpleNamespace(ShellExecuteExW=Mock(side_effect=launch))
            kernel = SimpleNamespace(WaitForSingleObject=Mock(return_value=0),
                                     GetExitCodeProcess=Mock(return_value=True), CloseHandle=Mock())
            with patch.multiple(everything_component, VENDOR=package.parent, ES=package.with_suffix(".missing"),
                                installed_executable=Mock(side_effect=(None, package))), \
                 patch.object(ctypes, "WinDLL", side_effect=(shell, kernel)), \
                 patch.object(everything_component.subprocess, "Popen") as popen:
                self.assertIn("已安装", everything_component.install_component())
                shell.ShellExecuteExW.assert_called_once()
                kernel.CloseHandle.assert_called_once_with(1)
                popen.assert_not_called()


class InstallTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.source = self.root / "payload"
        self.target = self.root / "程序 文件" / "MFind"
        self.source.mkdir()
        (self.source / "MFind.exe").write_bytes(b"original")
        (self.source / "lib").mkdir()
        (self.source / "lib" / "old.dll").write_bytes(b"library")
        self.data = self.root / "28" / "Find"
        self.data.mkdir(parents=True)
        self.index = self.data / "library-v2.sqlite"
        self.index.write_bytes(b"keep")
        self.desktop = self.root / "16" / "MFind.lnk"
        self.menu = self.root / "2" / "MFind.lnk"

        def make_link(exe, link):
            link.parent.mkdir(parents=True, exist_ok=True)
            link.write_bytes(str(exe).encode())

        self.register = Mock()
        mocks = patch.multiple(setup, register=self.register, shortcut=make_link,
                               known_folder=lambda k: self.root / str(k),
                               default_dir=lambda: self.target)
        mocks.start()
        self.addCleanup(mocks.stop)

    def test_install_and_upgrade(self):
        progress = []
        setup.install(self.source, self.target, True, progress.append)
        self.assertEqual(progress, sorted(progress))
        self.assertEqual(progress[-1], 100)
        self.register.assert_called_once_with(self.target)
        self.assertTrue(self.menu.exists() and self.desktop.exists())
        extra = self.target / "lib" / "自定义.txt"
        extra.write_bytes(b"user")
        (self.source / "MFind.exe").write_bytes(b"updated")
        (self.source / "lib" / "old.dll").unlink()
        setup.install(self.source, self.target, False, Mock())
        self.assertFalse(self.desktop.exists())
        self.assertTrue(self.menu.exists())
        self.assertEqual((self.target / "MFind.exe").read_bytes(), b"updated")
        self.assertFalse((self.target / "lib" / "old.dll").exists())
        self.assertEqual(setup.marker(self.target)["files"], ["MFind.exe"])
        self.assertEqual(extra.read_bytes(), b"user")
        self.assertEqual(self.index.read_bytes(), b"keep")

    @unittest.skipUnless(os.name == "nt", "Windows case-insensitive paths")
    def test_case_only_upgrade_keeps_data_and_recases_shortcuts(self):
        old_name = setup.APP_NAME.capitalize()
        self.target.mkdir(parents=True)
        (self.target / f"{old_name}.exe").write_bytes(b"old")
        old_links = [path.with_name(f"{old_name}.lnk") for path in (self.menu, self.desktop)]
        for link in old_links:
            link.parent.mkdir(parents=True, exist_ok=True)
            link.write_bytes(b"old shortcut")
        (self.target / setup.MARKER).write_text(json.dumps({
            "product": setup.PRODUCT, "files": [f"{old_name}.exe"],
            "shortcuts": [str(link) for link in old_links],
        }), encoding="utf-8")
        old_data = self.data.parent / old_name
        old_data.mkdir()
        (old_data / "library-v2.sqlite").write_bytes(b"existing index")
        setup.install(self.source, self.target, True, Mock())
        self.assertIn("MFind.exe", os.listdir(self.target))
        for link in (self.menu, self.desktop):
            self.assertIn("MFind.lnk", os.listdir(link.parent))
        current = setup.preferred_data_path(self.data.parent)
        self.assertEqual((current / "library-v2.sqlite").read_bytes(), b"existing index")

    def test_rollback_after_registration_failure(self):
        setup.install(self.source, self.target, False, Mock())
        (self.source / "MFind.exe").write_bytes(b"updated")
        self.register.side_effect = OSError("registration failed")
        with self.assertRaisesRegex(OSError, "registration failed"):
            setup.install(self.source, self.target, True, Mock())
        self.assertEqual((self.target / "MFind.exe").read_bytes(), b"original")
        self.assertTrue(self.menu.exists())
        self.assertFalse(self.desktop.exists())
        self.assertEqual(self.index.read_bytes(), b"keep")

    def test_rebrand_upgrade_reuses_legacy_data_and_replaces_owned_links(self):
        self.target.mkdir(parents=True)
        old_app = self.target / "Find.exe"
        old_app.write_bytes(b"legacy")
        old_menu = self.menu.with_name("Find.lnk")
        old_desktop = self.desktop.with_name("Find.lnk")
        for link in (old_menu, old_desktop):
            link.parent.mkdir(parents=True, exist_ok=True)
            link.write_bytes(b"legacy shortcut")
        (self.target / setup.MARKER).write_text(json.dumps({
            "product": "FindDesktopSearch", "files": ["Find.exe"],
            "shortcuts": [str(old_menu), str(old_desktop)],
        }), encoding="utf-8")
        self.assertEqual(setup.preferred_data_path(self.data.parent), self.data)
        self.assertEqual(setup.preferred_data_path(self.root / "clean"), self.root / "clean" / "MFind")
        with patch.object(setup, "integration") as integrate, patch.object(
                setup, "registry_enabled", side_effect=[True, True]):
            setup.install(self.source, self.target, True, Mock(), explorer=True)
            integrate.assert_called_once_with(self.target / "MFind.exe", True, True)
        self.assertEqual(self.index.read_bytes(), b"keep")
        self.assertTrue((self.target / "MFind.exe").is_file())
        self.assertFalse(old_app.exists())
        self.assertTrue(self.menu.exists() and self.desktop.exists())
        self.assertFalse(old_menu.exists() or old_desktop.exists())

    def test_portable_zip_uses_local_data_and_system_setup_leaves_it_alone(self):
        target = self.root / "MFind-Portable"
        target.mkdir()
        (target / "portable.flag").touch()
        (target / "MFind.exe").write_bytes(b"portable")
        with self.assertRaises(ValueError):
            setup.install(self.source, target, False, Mock())
        self.register.assert_not_called()
        self.assertFalse(self.menu.exists() or self.desktop.exists())
        from find_app.embedding import data_directory
        with patch.object(sys, "executable", str(target / "MFind.exe")):
            self.assertEqual(data_directory(), target / "MFindData")

    def test_protect_existing_data_and_unrelated_shortcuts(self):
        for target in (Path("relative"), self.data, self.data / "new", self.data.parent, self.source):
            with self.subTest(target=target), self.assertRaises(ValueError):
                setup.install(self.source, target, False, Mock())
        self.desktop.parent.mkdir()
        self.desktop.write_bytes(b"other")
        with self.assertRaises(OSError):
            setup.install(self.source, self.target, True, Mock())
        self.assertEqual(self.desktop.read_bytes(), b"other")
        self.assertEqual(self.index.read_bytes(), b"keep")
        self.assertFalse(self.target.exists())
        self.register.assert_not_called()

    def test_uninstall_checks_ownership_confirmation_and_paths(self):
        setup.install(self.source, self.target, True, Mock())
        tk = Mock()
        with patch.dict(sys.modules, {"tkinter": tk}), patch.object(setup, "powershell") as helper:
            with patch.object(sys, "executable", str(self.source / "MFind.exe")):
                self.assertEqual(setup.uninstall(), 1)
            helper.assert_not_called()
            with patch.object(sys, "executable", str(self.target / "MFind.exe")):
                tk.messagebox.askokcancel.return_value = False
                self.assertEqual(setup.uninstall(), 0)
                helper.assert_not_called()
                tk.messagebox.askokcancel.return_value = True
                self.assertEqual(setup.uninstall(), 0)
            helper.assert_called_once()
            args = helper.call_args.kwargs
            self.assertEqual(args["FIND_DIR"], self.target)
            self.assertEqual(args["FIND_MENU"], self.menu)
            self.assertEqual(args["FIND_DESKTOP"], self.desktop)
            self.assertNotIn(str(self.data), str(args))

    def test_current_user_menu_and_startup_entries(self):
        from unittest.mock import MagicMock
        reg = MagicMock()
        with patch.dict(sys.modules, {"winreg": reg}), patch.object(setup, "ctypes") as native:
            setup.integration(self.target/"MFind.exe", True, True)
            paths = [call.args[1] for call in reg.CreateKey.call_args_list]
            for key in setup.EXPLORER:
                self.assertIn(key + r"\command", paths)
            self.assertIn(setup.RUN, paths)
            for call in reg.CreateKey.call_args_list:
                self.assertIs(call.args[0], reg.HKEY_CURRENT_USER)
            values = [call.args[-1] for call in reg.SetValueEx.call_args_list]
            for placeholder in ("%1", "%V"):
                self.assertIn(f'"{self.target / "MFind.exe"}" --search-folder "{placeholder}\\."', values)
            self.assertIn(f'"{self.target / "MFind.exe"}" --background', values)
            setup.integration(self.target/"MFind.exe", False, False)
            self.assertEqual(reg.DeleteKey.call_count, 4)
            reg.DeleteValue.assert_called_once()
            self.assertEqual(native.windll.shell32.SHChangeNotify.call_count, 2)

    def test_explorer_option_and_rollback(self):
        with patch.object(setup, "integration") as integration, patch.object(
                setup, "registry_enabled", return_value=False):
            self.register.side_effect = OSError("cannot register")
            with self.assertRaises(OSError):
                setup.install(self.source, self.target, True, Mock(), explorer=True)
            self.assertEqual([entry.args[1] for entry in integration.call_args_list], [True, False])
            self.assertFalse(self.target.exists())
            self.assertFalse(self.desktop.exists())
