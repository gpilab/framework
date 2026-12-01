#    Copyright (C) 2014  Dignity Health
#
#    This program is free software: you can redistribute it and/or modify
#    it under the terms of the GNU Lesser General Public License as published by
#    the Free Software Foundation, either version 3 of the License, or
#    (at your option) any later version.
#
#    This program is distributed in the hope that it will be useful,
#    but WITHOUT ANY WARRANTY; without even the implied warranty of
#    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#    GNU Lesser General Public License for more details.
#
#    You should have received a copy of the GNU Lesser General Public License
#    along with this program.  If not, see <http://www.gnu.org/licenses/>.
#
#    NO CLINICAL USE.  THE SOFTWARE IS NOT INTENDED FOR COMMERCIAL PURPOSES
#    AND SHOULD BE USED ONLY FOR NON-COMMERCIAL RESEARCH PURPOSES.  THE
#    SOFTWARE MAY NOT IN ANY EVENT BE USED FOR ANY CLINICAL OR DIAGNOSTIC
#    PURPOSES.  YOU ACKNOWLEDGE AND AGREE THAT THE SOFTWARE IS NOT INTENDED FOR
#    USE IN ANY HIGH RISK OR STRICT LIABILITY ACTIVITY, INCLUDING BUT NOT
#    LIMITED TO LIFE SUPPORT OR EMERGENCY MEDICAL OPERATIONS OR USES.  LICENSOR
#    MAKES NO WARRANTY AND HAS NO LIABILITY ARISING FROM ANY USE OF THE
#    SOFTWARE IN ANY HIGH RISK OR STRICT LIABILITY ACTIVITIES.

''' A pymod loader for managing loaded nodes, types, and widgets. '''


import os
import sys
import importlib
import importlib.util
import importlib.machinery
import traceback
import py_compile

# gpi
from .defines import GPI_PYMOD_EXTS
from .logger import manager

# start logger for this module
log = manager.getLogger(__name__)

def consolidatePaths(plist):
    '''Take the set() of all abspaths().  Doesn't guarantee original order.
    '''
    nlist = []
    for l in plist:
        nlist.append(os.path.abspath(l))
    nlist = list(set(nlist))
    return nlist

def appendSysPath(path):
    '''Put a new path at the end of sys.path if it doesn't already exist.
    '''
    if path not in sys.path:
        #print 'adding path to sys: '+path
        sys.path.append(path)

def consolidateSysPath():
    '''Run consolitatePaths() on sys.path.
    '''
    sys.path = consolidatePaths(sys.path)

def PKGroot(fullpath):
    '''See if the file or directory pointed to by fullpath is a package dir
    or subpackage dir.  Return the highest package dir.
    '''
    # strip off filename if included
    path = fullpath
    if not os.path.isdir(fullpath):
        path = os.path.dirname(fullpath)

    # skip ./GPI dir
    if os.path.basename(path) == 'GPI':
        path = os.path.dirname(path)

    # find root package dir
    root_found = False
    while not root_found:

        # check if cur dir is part of a package
        if os.path.isfile(path + '/__init__.py'):
            path = os.path.dirname(path)
        else:
            root_found = True

    return path


# Last error from loadMod() — callers can inspect this after a None return.
_last_load_error: str = ''

# Compiled-extension (.pyd/.so/.dylib) dependencies can't be hot-reloaded at
# all: CPython caches single-phase-init extension modules (what pybind11
# produces by default) by NAME ALONE at the C-API level (create_dynamic /
# the internal _PyRuntime.imports.extensions table) -- re-importing the same
# name, even via spec_from_file_location() pointed at a freshly-copied file
# under a different path, returns the EXACT SAME cached module object with
# its ORIGINAL __file__ (verified empirically 2026-09-23: `m1 is m2` was
# True, `m2.__file__` was still the first path). Loading under a genuinely
# different name fails outright ("dynamic module does not define module
# export function PyInit_<newname>") since the compiled export symbol is
# fixed at build time by PYBIND11_MODULE(name, ...). There is no supported
# way to force a re-init from pure Python -- track each extension's mtime so
# GPI_PROCESS can replace its worker interpreter before its next compute.
# In-process nodes still require a full application restart.
_extension_mtimes: dict[str, int] = {}
_python_dependency_stamps: dict[tuple[str, str], tuple[int, int]] = {}


def _scoped_dependency_modules(fullpath, store_name):
    """Find sys.modules entries that are 'sibling' dependencies of a node file.

    A dependency lives in the node's package dir (or below), but not inside
    the node's own '<pkg>/GPI/' dir -- see the module-layout convention in
    _reload_node_dependencies()'s docstring.
    """
    node_dir = os.path.dirname(os.path.abspath(fullpath))
    package_dir = os.path.dirname(node_dir) if os.path.basename(node_dir) == 'GPI' else node_dir
    package_prefix = package_dir + os.sep
    node_prefix = node_dir + os.sep

    modules = []
    for name, module in list(sys.modules.items()):
        if name == store_name or module is None:
            continue
        module_file = getattr(module, '__file__', None)
        if not module_file or os.path.basename(module_file).startswith('__init__.'):
            continue
        module_path = os.path.abspath(module_file)
        if not module_path.startswith(package_prefix) or module_path.startswith(node_prefix):
            continue
        module_spec = getattr(module, '__spec__', None)
        if module_spec is None or module_spec.loader is None or module_spec.name != name:
            continue
        modules.append((name, module, module_path))
    return modules


def _is_extension(module, path):
    return (isinstance(module.__spec__.loader, importlib.machinery.ExtensionFileLoader)
            or path.lower().endswith(tuple(importlib.machinery.EXTENSION_SUFFIXES)))


def _file_stamp(path):
    try:
        stat = os.stat(path)
    except OSError as error:
        log.debug(f'Could not stat node module {path}: {error}')
        return None
    return stat.st_mtime_ns, stat.st_size


def _seed_dependency_baselines(fullpath, store_name):
    """Track dependencies first imported during the node's execution."""
    for name, module, module_path in _scoped_dependency_modules(fullpath, store_name):
        if _is_extension(module, module_path):
            if module_path not in _extension_mtimes:
                stamp = _file_stamp(module_path)
                if stamp is not None:
                    _extension_mtimes[module_path] = stamp[0]
            continue
        key = name, module_path
        if key not in _python_dependency_stamps:
            stamp = _file_stamp(module_path)
            if stamp is not None:
                _python_dependency_stamps[key] = stamp


def _reload_node_dependencies(fullpath, store_name):
    """Reload changed Python helpers beside a node before executing the node file.

    Returns True if any dependency module was actually reloaded, so callers
    can force a re-exec of the node file itself even when its own mtime is
    unchanged (needed because ``from helper import name`` bindings inside an
    already-executed node module won't pick up a reloaded helper otherwise).
    """
    importlib.invalidate_caches()
    modules = _scoped_dependency_modules(fullpath, store_name)

    reloaded_any = False
    for name, module, module_path in modules:
        stamp = _file_stamp(module_path)
        # Compiled extensions can't be hot-reloaded at all (see the
        # _extension_mtimes comment above) -- warn once per real change
        # instead of silently pretending the reload worked.
        if _is_extension(module, module_path):
            if stamp is None:
                continue
            mtime = stamp[0]
            prev = _extension_mtimes.get(module_path)
            _extension_mtimes[module_path] = mtime
            if prev is not None and mtime != prev:
                log.info(
                    'Compiled extension changed on disk: ' + str(module_path) +
                    ' -- GPI_PROCESS will use a fresh worker on its next compute; '
                    'in-process nodes still require a GPI restart.')
            continue

        key = name, module_path
        previous = _python_dependency_stamps.get(key)
        if stamp is not None and stamp == previous:
            continue

        try:
            loader = module.__spec__.loader
            if (isinstance(loader, importlib.machinery.SourceFileLoader)
                    and stamp is not None and previous is not None
                    and stamp[0] // 1_000_000_000 == previous[0] // 1_000_000_000
                    and stamp[1] == previous[1]):
                # Timestamp-based bytecode can't see a same-size edit within one second.
                code = compile(loader.get_data(module_path), module_path, 'exec', dont_inherit=True)
                exec(code, vars(module))
            elif name == os.path.splitext(module_path)[0]:
                # loadMod() registers filesystem paths, which importlib.reload()
                # cannot rediscover through Python's module-name finders.
                loader.exec_module(module)
            else:
                importlib.reload(module)
            if stamp is not None:
                _python_dependency_stamps[key] = stamp
            reloaded_any = True
        except Exception:
            log.warn('Could not reload node dependency \'' + str(name) + '\':\n'
                      + traceback.format_exc())

    return reloaded_any


def loadMod(fullpath):
    '''Load modules .py or .pyc from the given path and store in sys.modules
    using the fullpath as the key.  This will allow all plugins and node
    descriptions to be unique, even if they have the same name.
    '''
    global _last_load_error
    _last_load_error = ''

    if not os.path.isfile(fullpath):
        log.error('The supplied path is not a file: '+str(fullpath))
        return None

    # exclude the file extension to allow reloads
    store_name, ext = os.path.splitext(fullpath)
    if ext not in GPI_PYMOD_EXTS:
        log.error('The filename is not a valid pymod: '+str(fullpath))
        return None

    # optionally pre-compile .py files
    if ext == '.py':
        if os.access(os.path.dirname(fullpath), os.W_OK):
            # Force compile every time b/c some virtual machines somehow get
            # incorrect timestamps which causes node updates not to be taken.
            try:
                py_compile.compile(fullpath, doraise=True)
                log.info('SUCCESS: '+fullpath)
            except Exception:
                log.error(str(traceback.format_exc()) + '\nFAILED:'+fullpath)
        else:
            log.info('Cannot compile, permission denied: '+str(fullpath))

    # Load the module from its full filesystem path.
    # store_name (path without extension) is used as the sys.modules key so
    # every node file has a unique identity even when filenames collide.
    try:
        spec = importlib.util.spec_from_file_location(store_name, fullpath)
        if spec is None:
            log.error(str(fullpath)+' failed to create a module spec in loadMod')
            return None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[store_name] = mod   # register before exec so circular imports work
        _reload_node_dependencies(fullpath, store_name)
        spec.loader.exec_module(mod)
        stamp = _file_stamp(fullpath)
        if stamp is not None:
            _python_dependency_stamps[store_name, os.path.abspath(fullpath)] = stamp
        _seed_dependency_baselines(fullpath, store_name)
    except Exception:
        _last_load_error = traceback.format_exc()
        log.error(str(fullpath)+' module failed to load in loadMod with:\n' + _last_load_error)
        sys.modules.pop(store_name, None)
        return None

    return mod


def findAndLoadMod(name, path=None, store_name=None):
    '''Load modules .py or .pyc from sys.path or path, if given.
    'path' must be a list.

    DEPRECATED — prefer loadMod() with a full path.
    '''

    if store_name is None:
        store_name = name

    if path is not None:
        cnt = 0
        for p in path:
            if not os.path.isdir(p):
                log.error('The supplied path is not a directory: '+str(p))
                cnt += 1
        if path and len(path) == cnt:
            log.error('None of the supplied paths are valid dirs, skipping load().')
            return None

    try:
        spec = importlib.util.find_spec(name) if path is None else None
        if spec is None:
            # Search explicitly supplied paths
            for search_path in (path or []):
                for candidate in importlib.machinery.FileFinder(
                        search_path,
                        (importlib.machinery.SourceFileLoader, ['.py']),
                        (importlib.machinery.SourcelessFileLoader, ['.pyc']),
                ).find_spec(name, None), []:
                    if candidate:
                        spec = candidate
                        break
        if spec is None:
            log.error('Failed to locate module: '+str(name))
            return None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[store_name] = mod
        spec.loader.exec_module(mod)
        return mod
    except Exception:
        log.error(str(name)+' module failed to load in findAndLoadMod with:\n' + str(traceback.format_exc()))
        sys.modules.pop(store_name, None)
        return None
