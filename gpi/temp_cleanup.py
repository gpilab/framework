"""Delete GPI's leftover temporary files after the GUI process exits."""

import logging
import os
import stat
import sys

import psutil


def cleanup_after_exit(pid: int, started: float, folder: str) -> None:
    try:
        original = os.lstat(folder)
        if (not stat.S_ISDIR(original.st_mode)
                or getattr(original, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            logging.warning('Skipping cleanup: %s is not a regular directory', folder)
            return
        files = {}
        with os.scandir(folder) as entries:
            for entry in entries:
                try:
                    info = os.lstat(entry.path)
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    files[entry.path] = info
    except FileNotFoundError:
        return
    except OSError:
        logging.exception('Could not inspect GPI temporary files in %s', folder)
        return

    if not files:
        return

    try:
        parent = psutil.Process(pid)
        if parent.create_time() == started:
            parent.wait(timeout=120)
    except psutil.NoSuchProcess:
        pass
    except psutil.Error:
        logging.exception('Skipping cleanup: could not confirm that GPI process %d exited', pid)
        return

    try:
        if not os.path.samestat(original, os.lstat(folder)):
            logging.warning('Skipping cleanup: the temporary directory changed: %s', folder)
            return
    except FileNotFoundError:
        return
    except OSError:
        logging.exception('Could not verify the GPI temporary directory %s', folder)
        return

    for path, original_file in files.items():
        try:
            # A new GPI session may have created or replaced files while we waited.
            current = os.lstat(path)
            if (stat.S_ISREG(current.st_mode) and os.path.samestat(original_file, current)
                    and original_file.st_mtime_ns == current.st_mtime_ns):
                os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError:
            logging.exception('Could not delete GPI temporary file %s', path)


if __name__ == '__main__':
    parent_pid, parent_started, temp_folder, log_path = sys.argv[1:]
    logging.basicConfig(
        handlers=[logging.FileHandler(log_path, encoding='utf-8', delay=True)],
        level=logging.WARNING, format='%(asctime)s %(levelname)s %(message)s')
    cleanup_after_exit(int(parent_pid), float(parent_started), temp_folder)
