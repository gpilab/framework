import importlib
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch


class TestDependencyReload(unittest.TestCase):
    def setUp(self):
        package = ModuleType('_gpi_loader_test')
        package.__path__ = []
        defines = ModuleType('_gpi_loader_test.defines')
        defines.GPI_PYMOD_EXTS = ['.py', '.pyc']
        logger = ModuleType('_gpi_loader_test.logger')
        self.log = Mock()
        logger.manager = SimpleNamespace(getLogger=Mock(return_value=self.log))
        self.modules = patch.dict(sys.modules, {
            package.__name__: package,
            defines.__name__: defines,
            logger.__name__: logger,
        })
        self.modules.start()
        self.addCleanup(self.modules.stop)
        path = Path(__file__).resolve().parent.parent / 'gpi' / 'loader.py'
        spec = importlib.util.spec_from_file_location('_gpi_loader_test.loader', path)
        self.loader = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.loader)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        node_dir = self.root / 'GPI'
        node_dir.mkdir()
        self.node = str(node_dir / 'Node_GPI.py')

    def test_path_registered_dependency_reloads_in_place(self):
        helper = self.root / 'DownloadFile_GPI.py'
        helper.write_text('VALUE = 1\n', encoding='utf-8')
        module = self.loader.loadMod(str(helper))
        self.assertIsNotNone(module)
        helper.write_text('VALUE = 12345\n', encoding='utf-8')
        self.assertTrue(self.loader._reload_node_dependencies(self.node, 'node'))
        self.assertEqual(module.VALUE, 12345)
        self.assertIs(sys.modules[str(helper.with_suffix(''))], module)
        self.log.warn.assert_not_called()

    def test_normally_imported_helper_still_reloads(self):
        helper = self.root / '_gpi_reload_helper.py'
        helper.write_text('VALUE = 1\n', encoding='utf-8')
        with patch.object(sys, 'path', [str(self.root)] + sys.path):
            module = importlib.import_module('_gpi_reload_helper')
            helper.write_text('VALUE = 12345\n', encoding='utf-8')
            self.assertTrue(self.loader._reload_node_dependencies(self.node, 'node'))
        self.assertEqual(module.VALUE, 12345)
        self.log.warn.assert_not_called()

    def test_node_refresh_only_reexecutes_edited_helpers(self):
        helper = self.root / '_gpi_reload_helper.py'
        helper.write_text('COUNT = globals().get("COUNT", 0) + 1\n', encoding='utf-8')
        Path(self.node).write_text('from _gpi_reload_helper import COUNT\n', encoding='utf-8')
        with patch.object(sys, 'path', [str(self.root)] + sys.path):
            self.assertEqual(self.loader.loadMod(self.node).COUNT, 1)
            self.assertEqual(self.loader.loadMod(self.node).COUNT, 1)
            helper.write_text('COUNT = globals().get("COUNT", 0) + 10\n', encoding='utf-8')
            self.assertEqual(self.loader.loadMod(self.node).COUNT, 11)
            self.assertEqual(self.loader.loadMod(self.node).COUNT, 11)

    def test_node_refresh_picks_up_same_size_edit_within_one_second(self):
        helper = self.root / '_gpi_reload_helper.py'
        helper.write_text('VALUE = 1\n', encoding='utf-8')
        second = helper.stat().st_mtime_ns // 1_000_000_000 * 1_000_000_000
        os.utime(helper, ns=(second, second))
        Path(self.node).write_text('from _gpi_reload_helper import VALUE\n', encoding='utf-8')
        with patch.object(sys, 'path', [str(self.root)] + sys.path):
            self.assertEqual(self.loader.loadMod(self.node).VALUE, 1)
            helper.write_text('VALUE = 2\n', encoding='utf-8')
            os.utime(helper, ns=(second, second + 500_000_000))
            self.assertEqual(self.loader.loadMod(self.node).VALUE, 2)

    def test_rebuilt_native_dependency_is_reported_but_not_reloaded(self):
        name = '_gpi_native_test'
        path = self.root / (name + importlib.machinery.EXTENSION_SUFFIXES[0])
        path.touch()
        module = ModuleType(name)
        module.__file__ = str(path)
        module.__spec__ = importlib.util.spec_from_file_location(name, path)
        Path(self.node).write_text(f'import {name}\n', encoding='utf-8')
        sys.modules[name] = module
        self.assertIsNotNone(self.loader.loadMod(self.node))
        self.log.reset_mock()
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))

        with patch('importlib.reload') as reload:
            self.assertIsNotNone(self.loader.loadMod(self.node))
            self.assertIsNotNone(self.loader.loadMod(self.node))
            reload.assert_not_called()
        changed_messages = [call.args[0] for call in self.log.info.call_args_list
                            if 'Compiled extension changed' in call.args[0]]
        self.assertEqual(len(changed_messages), 1)
        self.assertIs(sys.modules[name], module)

    def test_path_registered_dependency_failure_is_reported(self):
        helper = self.root / 'Broken_GPI.py'
        helper.write_text('VALUE = 1\n', encoding='utf-8')
        self.assertIsNotNone(self.loader.loadMod(str(helper)))
        helper.write_text("raise RuntimeError('reload failed')\n", encoding='utf-8')
        self.assertFalse(self.loader._reload_node_dependencies(self.node, 'node'))
        self.log.warn.assert_called_once()
        self.assertIn('RuntimeError: reload failed', self.log.warn.call_args.args[0])


if __name__ == '__main__':
    unittest.main()
