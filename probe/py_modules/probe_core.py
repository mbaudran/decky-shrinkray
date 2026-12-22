"""File logic for the ShrinkRay probe. Standard library only, no Decky imports.

Nothing here compresses or deletes a file. Files are only renamed, between a
game's folder and <library>/steamapps/.shrinkray-probe/<appid>/files/, and only
empty folders are ever removed.
"""

import json
import os
import re
import shutil
import stat

MIN_SIZE = 1024 * 1024
FULLY_INSTALLED = 4
PROBE_DIR = ".shrinkray-probe"
MAX_LISTED = 200
TOOL_NAME = re.compile(
    r"Proton (\d|Experimental|Hotfix|Next|EasyAntiCheat|BattlEye|Voice)|Steam ?Linux ?Runtime|Steamworks ")
TOOL_FOLDER = re.compile(r"Proton (\d|- )|SteamLinuxRuntime|Steamworks Shared")
LIKELY_SAVE = re.compile(r"save|profile|slot|user|\.sav|\.dat$", re.IGNORECASE)
VDF_TOKEN = re.compile(r'"((?:\\.|[^"\\])*)"|([{}])')


class ProbeError(Exception):
    """A refusal, with a reason that can be shown to the tester."""


class AlreadyMoved(ProbeError):
    """Refused because files of this game are aside already."""


# --- reading Steam's files ---

def _parse_vdf(text):
    """Valve's text format as nested dicts, with keys in lower case."""
    root = {}
    stack = [root]
    key = None
    for match in VDF_TOKEN.finditer(text):
        string, brace = match.groups()
        if brace == "{":
            child = {}
            stack[-1][key] = child
            stack.append(child)
            key = None
        elif brace == "}":
            if len(stack) > 1:
                stack.pop()
        else:
            value = re.sub(r"\\(.)", r"\1", string)
            if key is None:
                key = value.lower()
            else:
                stack[-1][key] = value
                key = None
    return root


def _read_vdf(path):
    try:
        with open(path, encoding="utf-8", errors="surrogateescape") as f:
            return _parse_vdf(f.read())
    except OSError:
        return {}


def _steam_root(user_home):
    return os.path.join(user_home, ".local", "share", "Steam")


def _libraries(user_home):
    root = _steam_root(user_home)
    paths = [root]
    folders = _read_vdf(os.path.join(root, "steamapps", "libraryfolders.vdf")).get("libraryfolders", {})
    for entry in folders.values():
        if isinstance(entry, dict) and entry.get("path"):
            paths.append(entry["path"])
    unique = {}
    for path in paths:
        if os.path.isdir(os.path.join(path, "steamapps")):
            unique.setdefault(os.path.realpath(path), path)
    return list(unique.values())


def _number(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _manifests(user_home):
    """Every installed game in every library, without Proton and the runtimes."""
    games = []
    for library in _libraries(user_home):
        steamapps = os.path.join(library, "steamapps")
        try:
            names = os.listdir(steamapps)
        except OSError:
            continue
        for filename in names:
            if not re.fullmatch(r"appmanifest_\d+\.acf", filename):
                continue
            state = _read_vdf(os.path.join(steamapps, filename)).get("appstate")
            if not isinstance(state, dict) or not _number(state.get("appid")):
                continue
            name = state.get("name", "")
            installdir = state.get("installdir", "")
            if TOOL_NAME.match(name) or TOOL_FOLDER.match(installdir):
                continue
            games.append({
                "appid": _number(state["appid"]), "name": name, "installdir": installdir,
                "library": library, "size": _number(state.get("sizeondisk")),
                "state_flags": _number(state.get("stateflags")),
                "last_updated": _number(state.get("lastupdated")),
                "depots": state.get("installeddepots"),
            })
    return games


def _game_dir(library, installdir):
    """The game's folder, refusing anything that is not directly in steamapps/common."""
    if not isinstance(installdir, str) or installdir in ("", ".", "..") or "/" in installdir or "\0" in installdir:
        raise ProbeError("Unsafe install folder in the Steam manifest: %r" % installdir)
    path = os.path.join(library, "steamapps", "common", installdir)
    if os.path.islink(path):
        raise ProbeError("The install folder is a link, so it is left alone: %r" % installdir)
    return path


# --- the probe folder ---

def _probe_dir(library, appid):
    return os.path.join(library, "steamapps", PROBE_DIR, str(appid))


def _entries(top, errors=None):
    """Paths, relative to top, of everything that is not a real folder. Links are not followed."""
    def failed(error):
        if errors is not None and not isinstance(error, FileNotFoundError):
            errors.append(_text("Could not read %s: %s" % (error.filename, error.strerror)))

    found = []
    for folder, dirs, files in os.walk(top, onerror=failed):
        links = [d for d in dirs if os.path.islink(os.path.join(folder, d))]
        for name in files + links:
            found.append(os.path.relpath(os.path.join(folder, name), top))
    return sorted(found)


def _moved_files(library, appid):
    return _entries(os.path.join(_probe_dir(library, appid), "files"))


def _probed_appids(library):
    try:
        names = os.listdir(os.path.join(library, "steamapps", PROBE_DIR))
    except OSError:
        return []
    return [int(n) for n in names if n.isdigit()]


def _read_record(library, appid):
    try:
        with open(os.path.join(_probe_dir(library, appid), "record.json"),
                  encoding="utf-8", errors="surrogateescape") as f:
            record = json.load(f)
        return record if isinstance(record, dict) else None
    except (OSError, ValueError):
        return None


def _write_record(library, appid, record):
    folder = _probe_dir(library, appid)
    os.makedirs(folder, exist_ok=True)
    temporary = os.path.join(folder, "record.json.new")
    # surrogateescape writes a name that is not UTF-8 back as the bytes Steam had.
    with open(temporary, "w", encoding="utf-8", errors="surrogateescape") as f:
        json.dump(record, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temporary, os.path.join(folder, "record.json"))
    os.sync()


def _remove_empty_folders(top):
    for folder, _, _ in os.walk(top, topdown=False):
        try:
            os.rmdir(folder)  # fails, harmlessly, unless the folder is empty
        except OSError:
            pass


def _text(value):
    """A string that can always be sent to the frontend, even for odd filenames."""
    return value.encode("utf-8", "backslashreplace").decode("utf-8")


def _eligible(source, last_updated, errors=None):
    """(relative path, lstat) of the files move_aside would move."""
    found = []
    newest_allowed = last_updated * 1_000_000_000
    for relative in _entries(source, errors):
        try:
            info = os.lstat(os.path.join(source, relative))
        except OSError as error:
            if errors is not None:
                errors.append(_text("%s: %s" % (relative, error.strerror)))
            continue
        if (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size >= MIN_SIZE
                and info.st_mtime_ns <= newest_allowed):
            found.append((relative, info))
    return found


# --- operations ---

def list_games(user_home):
    games = {}
    for game in _manifests(user_home):
        games[game["appid"]] = {
            "appid": game["appid"], "name": _text(game["name"]), "size": game["size"],
            "last_updated": game["last_updated"], "moved_files": 0, "library": _text(game["library"]),
        }
    for library in _libraries(user_home):
        for appid in _probed_appids(library):
            count = len(_moved_files(library, appid))
            if not count:
                continue
            if appid not in games:
                record = _read_record(library, appid) or {}
                games[appid] = {
                    "appid": appid, "name": _text(str(record.get("name", "App %d" % appid))), "size": 0,
                    "last_updated": 0, "moved_files": 0, "library": _text(library),
                }
            games[appid]["moved_files"] += count
    return [games[appid] for appid in sorted(games)]


def move_aside(user_home, appid):
    appid = int(appid)
    matches = [g for g in _manifests(user_home) if g["appid"] == appid]
    if not matches:
        raise ProbeError("Steam has no installed game with id %d." % appid)
    if len(matches) > 1:
        raise ProbeError("Steam lists this game in more than one library, so it is left alone.")
    game = matches[0]
    if any(_moved_files(library, appid) for library in _libraries(user_home)):
        raise AlreadyMoved("Files of this game are already moved aside. Use Put back first.")
    if game["state_flags"] != FULLY_INSTALLED:
        raise ProbeError("The game is not fully installed and idle (StateFlags is %d, not 4). "
                         "Let Steam finish, then try again." % game["state_flags"])
    if game["last_updated"] <= 0:
        raise ProbeError("Steam's manifest has no LastUpdated time, so saves cannot be told apart "
                         "from game files.")
    source = _game_dir(game["library"], game["installdir"])
    if not os.path.isdir(source):
        raise ProbeError("The install folder is missing.")

    errors = []
    eligible = [(relative, info.st_size)
                for relative, info in _eligible(source, game["last_updated"], errors)]

    moved = moved_bytes = 0
    if eligible:
        # Written first, so put_back works even if Steam's manifest changes or disappears.
        _write_record(game["library"], appid, {
            "appid": appid, "name": game["name"], "installdir": game["installdir"],
            "last_updated": game["last_updated"],
        })
        target = os.path.join(_probe_dir(game["library"], appid), "files")
        for relative, size in eligible:
            destination = os.path.join(target, relative)
            try:
                os.makedirs(os.path.dirname(destination), exist_ok=True)
                if os.path.lexists(destination):
                    raise OSError(0, "already exists in the probe folder")
                os.rename(os.path.join(source, relative), destination)
            except OSError as error:
                errors.append(_text("%s: %s" % (relative, error.strerror)))
                continue
            moved += 1
            moved_bytes += size
        os.sync()
    return {"moved": moved, "moved_bytes": moved_bytes, "errors": errors}


def put_back(user_home, appid):
    appid = int(appid)
    restored = 0
    conflicts = []
    errors = []
    remaining = 0
    for library in _libraries(user_home):
        top = os.path.join(_probe_dir(library, appid), "files")
        waiting = _entries(top, errors)
        if waiting:
            try:
                record = _read_record(library, appid)
                if record is None:
                    raise ProbeError("The record of where these files came from is missing or damaged. "
                                     "Restore them by hand from %s" % top)
                game = _game_dir(library, record.get("installdir"))
            except ProbeError as error:
                errors.append(_text(str(error)))
                remaining += len(waiting)
                continue
            real_game = os.path.realpath(game)
            for relative in waiting:
                destination = os.path.join(game, relative)
                parent = os.path.dirname(destination)
                expected = os.path.normpath(os.path.join(real_game, os.path.dirname(relative)))
                # A link where a folder used to be would send the file somewhere else.
                if os.path.lexists(destination) or os.path.realpath(parent) != expected:
                    conflicts.append(_text(relative))
                    continue
                try:
                    os.makedirs(parent, exist_ok=True)
                    os.rename(os.path.join(top, relative), destination)
                    restored += 1
                except (FileExistsError, NotADirectoryError):
                    conflicts.append(_text(relative))
                except OSError as error:
                    errors.append(_text("%s: %s" % (relative, error.strerror)))
            remaining += len(_entries(top))
        _remove_empty_folders(top)
    os.sync()
    return {"restored": restored, "conflicts": conflicts, "errors": errors,
            "complete": remaining == 0 and not errors}


def _steamos():
    wanted = ("PRETTY_NAME", "VERSION_ID", "BUILD_ID", "VARIANT_ID")
    found = {}
    try:
        with open("/etc/os-release", encoding="utf-8") as f:
            for line in f:
                key, _, value = line.strip().partition("=")
                if key in wanted:
                    found[key] = value.strip('"')
    except OSError:
        pass
    return found


def _newer_files(top, limit_seconds, where):
    found = []
    for relative in _entries(top):
        try:
            info = os.lstat(os.path.join(top, relative))
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and info.st_mtime_ns > limit_seconds * 1_000_000_000:
            found.append({"path": _text(relative), "size": info.st_size,
                          "mtime": int(info.st_mtime), "where": where})
    return found


def _listed(files):
    """At most MAX_LISTED files: likely saves first, then the newest."""
    ranked = sorted(files, key=lambda item: (not LIKELY_SAVE.search(item[0]), -item[1].st_mtime_ns, item[0]))
    return [{"path": _text(relative), "size": info.st_size, "mtime": int(info.st_mtime)}
            for relative, info in ranked[:MAX_LISTED]]


def _stats(top, relatives):
    found = []
    for relative in relatives:
        try:
            found.append((relative, os.lstat(os.path.join(top, relative))))
        except OSError:
            pass
    return found


def _file_size(path):
    try:
        info = os.stat(path)
    except OSError:
        return {"exists": False, "size": None}
    if not stat.S_ISREG(info.st_mode):
        return {"exists": False, "size": None}
    return {"exists": True, "size": info.st_size}


def _depots(user_home, game):
    """Whether Steam's own file lists for this game are on disk. They are not opened."""
    depots = game["depots"] if isinstance(game["depots"], dict) else {}
    found = []
    for depot, details in depots.items():
        if not depot.isdigit():
            continue
        manifest = details.get("manifest") if isinstance(details, dict) else None
        if not (isinstance(manifest, str) and manifest.isdigit()):
            manifest = None
        entry = {"depot": depot, "manifest": manifest}
        for key, base in (("steam_root", _steam_root(user_home)), ("library", game["library"])):
            path = os.path.join(base, "depotcache", "%s_%s.manifest" % (depot, manifest))
            entry[key] = _file_size(path) if manifest else {"exists": False, "size": None}
        found.append(entry)
    return found


def environment(user_home, appid=0):
    """Facts for the test report. Covers games the probe has touched, plus `appid`."""
    appid = int(appid)
    manifests = {g["appid"]: g for g in _manifests(user_home)}
    libraries = _libraries(user_home)
    records = {}
    for library in libraries:
        for probed in _probed_appids(library):
            record = _read_record(library, probed)
            # A library with files still aside wins over an old, finished record elsewhere.
            if record and (probed not in records or _moved_files(library, probed)):
                records[probed] = (library, record)

    games = []
    for current in sorted(set(records) | ({appid} if appid in manifests else set())):
        now = manifests.get(current)
        library, record = records.get(current, (now and now["library"], None))
        moved = _moved_files(library, current)
        if now and not moved:
            library = now["library"]
        # While files are aside, compare with the time used to choose them.
        limit = _number(record.get("last_updated")) if record and moved else (now or record or {}).get("last_updated", 0)
        files_top = os.path.join(_probe_dir(library, current), "files")
        newer = []
        eligible = []
        try:
            installdir = record.get("installdir") if record and moved else (now or record)["installdir"]
            if limit:
                newer = _newer_files(_game_dir(library, installdir), limit, "kept")
                newer += _newer_files(files_top, limit, "moved")
        except (ProbeError, KeyError):
            pass
        if now and not moved and now["last_updated"] > 0:
            try:
                source = _game_dir(now["library"], now["installdir"])
                eligible = _eligible(source, now["last_updated"])
            except ProbeError:
                pass
        games.append({
            "appid": current,
            "name": _text(str((now or record).get("name", ""))),
            "library": _text(library),
            "last_updated_at_move": record.get("last_updated") if record else None,
            "last_updated_now": now["last_updated"] if now else None,
            "state_flags_now": now["state_flags"] if now else None,
            "moved_files": len(moved),
            "moved_list": _listed(_stats(files_top, moved)),
            "eligible_count": len(eligible),
            "eligible_list": _listed(eligible),
            "depots": _depots(user_home, now) if now and current == appid else [],
            "newer_than_last_updated_count": len(newer),
            "newer_than_last_updated": newer[:MAX_LISTED],
        })

    return {
        "steamos": _steamos(),
        "tools": {tool: shutil.which(tool) for tool in ("zstd", "lz4", "xz", "python3")},
        "path": os.environ.get("PATH", ""),
        "libraries": [_text(p) for p in libraries],
        "games": games,
    }
