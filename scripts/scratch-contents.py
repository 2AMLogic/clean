"""List what a home scratch directory holds, for cleanup.sh.

Usage: scratch-contents.py DIR

Walks DIR without following symlinks and without leaving its device. A
directory holding a .git entry (a directory or a file) is a git tree: it is
reported and not entered; cleanup.sh judges it with its git helpers. Anything
else that is not a plain directory is loose content: a file, a symlink, a
mount point, a symlinked .git or a bare repository. Output, NUL-separated:

    T <relative path of a git tree, "." for DIR itself>   (every tree)
    L <reason>: <relative path>                          (the first loose item)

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


def walk(top):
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
                loose = loose or f"symlink: {child}"
            else:
                loose = loose or f"loose file: {child}"
        stack.extend(reversed(subdirs))
    return trees, loose


def main(argv):
    if len(argv) != 1:
        print("usage: scratch-contents.py DIR", file=sys.stderr)
        return 2
    try:
        trees, loose = walk(argv[0])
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
