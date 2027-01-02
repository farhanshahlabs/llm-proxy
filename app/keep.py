"""Settings files that survive a power cut, a full disk and a damaged copy. Standard library only.

write() puts the new content beside the old one, waits until the disk has it, and only then changes the name. The version before stays as
<file>.1, and one of at least a day before as <file>.2. read() takes a copy when the file is damaged, and keeps the damaged one aside.
All of them are readable by the proxy's own user only.
"""
import json
import os
import shutil
import time

DAY = 86400


def private(path):
    """Only the user the proxy runs as may read it. Windows and some network drives don't know this: then nothing changes."""
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _put(path, text):
    tmp = path + ".tmp"
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    private(tmp)
    os.replace(tmp, path)
    try:                                       # the new name has to reach the disk too
        d = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
    except OSError:                            # Windows can't open a folder
        return
    try:
        os.fsync(d)
    except OSError:
        pass
    finally:
        os.close(d)


def write(path, obj, only_this=False):
    """only_this: no earlier version stays, because something in it must not (a key that was not encrypted yet)."""
    text = json.dumps(obj, indent=2)
    one, two = path + ".1", path + ".2"
    if only_this:
        _put(one, text)
        if os.path.exists(two):
            os.remove(two)
    elif _load(path) is not None:              # a damaged one never becomes a copy
        try:
            if os.path.exists(one) and (not os.path.exists(two) or os.path.getmtime(one) - os.path.getmtime(two) >= DAY):
                os.replace(one, two)
            shutil.copy2(path, one + ".tmp")
            private(one + ".tmp")
            os.replace(one + ".tmp", one)
        except OSError:                        # the new settings are more important than the copies
            pass
    _put(path, text)
    if not os.path.exists(one):                # the first time
        _put(one, text)


def _load(path):
    """The dict in the file, or None when it is not there or damaged."""
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except (FileNotFoundError, ValueError, RecursionError):
        return None


def usable(path):
    """Is there anything that read() would find?"""
    return any(_load(p) is not None for p in (path, path + ".1", path + ".2"))


def read(path, start_new=False):
    """(content or None if there is no such file, what went wrong or None). When neither the file nor a copy can be read: ValueError, and
    everything stays where it is; with start_new the damaged file is put aside and the answer is (None, what went wrong)."""
    if not os.path.exists(path):
        return None, None
    d = _load(path)                            # another OSError, like no permission, is for the caller: never start without the settings then
    if d is not None:
        private(path)
        return d, None
    name = os.path.basename(path)
    copy = next((c for c in (path + ".1", path + ".2") if _load(c) is not None), None)
    if copy is None and not start_new:
        raise ValueError(f"{name} is damaged, and there is no earlier version of it")
    aside = path + time.strftime(".damaged-%Y%m%d-%H%M%S")
    if copy is None:
        os.replace(path, aside)
        private(aside)
        return None, f"{name} was damaged and there was no earlier version, so the proxy started with new settings. The damaged file is kept as {os.path.basename(aside)}."
    # A copy, and the damaged one stays in its place until the good one replaces it: with no file there, a start after a power cut right now
    # would begin as new, without a word.
    with open(path, "rb") as f, os.fdopen(os.open(aside, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as out:
        shutil.copyfileobj(f, out)
    private(aside)
    d, when = _load(copy), time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(copy)))
    _put(path, json.dumps(d, indent=2))
    return d, f"{name} was damaged. The version from {when} is in use; what was changed after it is lost. The damaged file is kept as {os.path.basename(aside)}."
