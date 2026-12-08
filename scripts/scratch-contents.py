"""List what a home scratch directory holds, for cleanup.sh.

Usage: scratch-contents.py [--mktemp] DIR

Walks DIR without following symlinks and without leaving its device. A
directory holding a .git entry (a directory or a file) is a git tree: it is
reported and not entered; cleanup.sh judges it with its git helpers.

Without --mktemp, anything else that is not a plain directory is loose content
that keeps DIR: a file, a symlink, a mount point, a symlinked .git, a special
file or a bare repository.

With --mktemp (for directories whose basename carries a genuine mktemp suffix),
regular files, on-device symlinks and bare repositories are disposable scratch
contents and do not set loose; mount points, symlinked .git entries and special
files (sockets, FIFOs, devices) still keep DIR.

Output, NUL-separated:

    T <relative path of a git tree, "." for DIR itself>   (every tree)
    L <reason>: <relative path>                          (the first keeping item)

Directories are visited in sorted order, so "first" is stable. Any error
(an unreadable directory, an entry that vanished) exits 1 so the caller keeps
DIR.
"""
import os
import stat
import sys


def bare_repository(path, names):
    return ("HEAD" in names and os.path.isdir(os.path.join(path, "objects"))
            and os.path.isdir(os.path.join(path, "refs")))


def walk(top, *, mktemp=False):
    device = os.lstat(top).st_dev
    trees, loose = [], None
    stack = [""]
    while stack:
        rel = stack.pop()
        path = os.path.join(top, rel) if rel else top
        shown = rel or "."
        try:
            git = os.lstat(os.path.join(path, ".git"))
        except FileNotFoundError:
            git = None
        if git is not None:
            if stat.S_ISLNK(git.st_mode):
                loose = loose or f"symlinked .git: {shown}"
            else:
                trees.append(shown)
            continue
        names = sorted(os.listdir(path))
        if bare_repository(path, names):
            if not mktemp:
                loose = loose or f"bare repository: {shown}"
            continue
        subdirs = []
        for name in names:
            child = os.path.join(rel, name) if rel else name
            st = os.lstat(os.path.join(path, name))
            if stat.S_ISDIR(st.st_mode):
                if st.st_dev != device:
                    loose = loose or f"mount point: {child}"
                else:
                    subdirs.append(child)
            elif stat.S_ISLNK(st.st_mode):
                if not mktemp:
                    loose = loose or f"symlink: {child}"
            elif stat.S_ISREG(st.st_mode):
                if not mktemp:
                    loose = loose or f"loose file: {child}"
            else:
                loose = loose or f"special file: {child}" if mktemp else (loose or f"loose file: {child}")
        stack.extend(reversed(subdirs))
    return trees, loose


def main(argv):
    mktemp = False
    if argv and argv[0] == "--mktemp":
        mktemp = True
        argv = argv[1:]
    if len(argv) != 1 or argv[0].startswith("-"):
        print("usage: scratch-contents.py [--mktemp] DIR", file=sys.stderr)
        return 2
    try:
        trees, loose = walk(argv[0], mktemp=mktemp)
    except OSError as err:
        print(f"scratch-contents.py: {err}", file=sys.stderr)
        return 1
    out = sys.stdout.buffer
    for tree in trees:
        out.write(b"T\0" + os.fsencode(tree) + b"\0")
    if loose:
        out.write(b"L\0" + os.fsencode(loose) + b"\0")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
