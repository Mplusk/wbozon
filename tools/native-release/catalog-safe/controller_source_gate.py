"""Verify controller source bytes before any privileged imports.

This read-only building block neither executes sources nor authorizes install.
The caller must also validate the entire parent path and all runtime gates.
"""
import hashlib
import os
from pathlib import Path
import re
import stat
import sys
import types


PINS = {
    'build_release.py': '9a87c6cea589e8813aaabbb04febec8a3b7780e86470c092a3131902f418010f',
    'github_artifact.py': 'f12a45f3725aa5b5f4ec2f685cbca1331b3d4454ce96a791cb4ad8a322384b16',
    'finance_guard.py': 'c2934ae2aca4497f5901589da48d5d5a60c4633cd7decd87e2e350e2ef4d3db9',
    'native_release.py': '44a5797dd10e3ed62e5cb4a64bf3c85ef32892f31ff808f33a997cdfcbb9e232',
    'release_host.py': '7c4efc42183376c3b4a8ef908a2cfe52a9ef1d7833fb44b6489d9a2c7db1954a',
    'restore_files.py': '924cba8d7811072c70e5f648065707ffce7c83f587c524f852f32c6b8c5bbc5e',
    'restore_prepare.py': '733b9cd79206254e1bd7b698937cb88b401218732362abc6c6421d177d0b1ffd',
    'restore_archive.py': '8bd1b757d210b959b6c725ec538b99c63e3aff2a47d27cc3fe529c5e4ebf76f1',
    'restore_transform.py': '214fb4c2ff7328597a1243cabeab7ab135721dc1a0796f4279de6c07ea107d78',
    'restore_controller.py': '2e09457de753d740eef2ae1fa74c6e6e3b2123cbfc63333121b00e93a07e648c',
    'cd.py': 'eb64ea300f030dad4f1daefb4fe88c4ef51bb14eef19914926ee2153d728c18b',
}


def read_sources(directory, pins, *, owner):
    """Return verified normalized source bytes; never import or log them."""
    if (not isinstance(pins, dict) or not pins or type(owner) is not int or owner < 0 or
            any(not isinstance(name, str) or re.fullmatch(r'[a-z][a-z0-9_]*\.py', name) is None or
                not isinstance(digest, str) or re.fullmatch(r'[0-9a-f]{64}', digest) is None
                for name, digest in pins.items())):
        raise ValueError('Invalid controller source pins')
    directory = Path(directory)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        initial = os.fstat(fd)
        if not stat.S_ISDIR(initial.st_mode) or initial.st_uid != owner or initial.st_mode & 0o022:
            raise ValueError('Untrusted controller directory')
        sources = {}
        for name, digest in pins.items():
            file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            try:
                before = os.fstat(file_fd)
                if (not stat.S_ISREG(before.st_mode) or before.st_uid != owner or before.st_nlink != 1 or
                        before.st_mode & 0o022 or before.st_size > 1024 * 1024):
                    raise ValueError('Untrusted controller source')
                parts = []
                while True:
                    chunk = os.read(file_fd, 65536)
                    if not chunk: break
                    parts.append(chunk)
                    if sum(map(len, parts)) > 1024 * 1024: raise ValueError('Controller source too large')
                after = os.fstat(file_fd)
                named = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if ((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) !=
                        (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) or
                        (after.st_dev, after.st_ino) != (named.st_dev, named.st_ino)):
                    raise ValueError('Controller source changed while reading')
                raw = b''.join(parts).replace(b'\r\n', b'\n')
                if hashlib.sha256(raw).hexdigest() != digest: raise ValueError('Controller source digest differs')
                compile(raw, name, 'exec')
                sources[name] = raw
            finally: os.close(file_fd)
        final = os.fstat(fd)
        named_directory = os.stat(directory, follow_symlinks=False)
        if ((initial.st_dev, initial.st_ino) != (final.st_dev, final.st_ino) or
                (final.st_dev, final.st_ino) != (named_directory.st_dev, named_directory.st_ino)):
            raise ValueError('Controller directory changed while reading')
        return sources
    finally: os.close(fd)


def load_verified(sources, order, directory):
    """Compile only previously verified source bytes, without loading pyc files.

    Caller is responsible for authenticating sources and the parent path.
    Refuse preloaded names so an unrelated import cannot substitute a module.
    """
    if (not isinstance(sources, dict) or not isinstance(order, tuple) or not order or
            len(order) != len(set(order)) or
            any(not isinstance(name, str) or re.fullmatch(r'[a-z][a-z0-9_]*', name) is None or
                name + '.py' not in sources or not isinstance(sources[name + '.py'], bytes) or name in sys.modules
                for name in order)):
        raise ValueError('Untrusted or preloaded controller module')
    added = []
    try:
        for name in order:
            path = str(Path(directory) / (name + '.py'))
            module = types.ModuleType(name)
            module.__file__ = path
            module.__package__ = ''
            sys.modules[name] = module
            added.append(name)
            exec(compile(sources[name + '.py'], path, 'exec'), module.__dict__)
        return {name: sys.modules[name] for name in order}
    except BaseException:
        for name in reversed(added): sys.modules.pop(name, None)
        raise
