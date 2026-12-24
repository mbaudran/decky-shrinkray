"""The restore kit, mostly run the way a user runs it: as another program."""

import os
import pty
import re
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest
from test_pack import (
    KB,
    MB,
    OLD,
    Usage,
    content,
    full_disk,
    never,
    on_disk,
    quiet,
    rewrite,
    room_for_kit,
    run,
    stop_after,
)
from test_pack import resume as pack_again
from test_pack import small  # noqa: F401
from test_recover import (
    check_kills,
    in_child,
    pack_tiny,
    resume,
    snapshot,
    state,
    tiny,  # noqa: F401
    undo,
)
from test_unpack import (
    FOREIGN,
    SPLIT,
    assert_restored,
    attributes,
    flip,
    make_uncovered,
    packed,  # noqa: F401
    quick_tools,  # noqa: F401
    restore,
    roomy_drive,  # noqa: F401
)

import shrinkray_engine
from shrinkray_engine import kit as kit_module
from shrinkray_engine import restore_cli
from shrinkray_engine.kit import install_restore_kit
from shrinkray_engine.methods import METHODS
from shrinkray_engine.model import (
    ChangeReason,
    DriveError,
    EngineError,
    LibraryMissing,
    NewerStore,
    NoSpace,
    SourceChanged,
    UnsafePath,
)
from shrinkray_engine.pack import pack
from shrinkray_engine.recover import State
from shrinkray_engine.store import JOURNAL, RESTORE_KIT, Store, store_dir

BASH = shutil.which("bash")
ODD_PLACE = "it's a \"card\", é $HOME `x`"
PROGRAMS = ("nice", "lz4", "zstd", "xz")


def kit_of(game):
    return store_dir(game) / RESTORE_KIT


def link_programs(folder, *names):
    folder.mkdir()
    for name in names:
        # A script and not a symlink, because some builds look for their
        # libraries beside the name they were started with.
        script = folder / name
        script.write_text(f'#!/bin/sh\nexec "{shutil.which(name)}" "$@"\n')
        script.chmod(0o755)
    # Some builds of Python need this variable, which restore.sh takes away.
    libraries = os.environ.get("LD_LIBRARY_PATH", "")
    python = folder / "python3"
    python.write_text(
        f'#!/bin/sh\nLD_LIBRARY_PATH="{libraries}" exec "{sys.executable}" "$@"\n'
    )
    python.chmod(0o755)
    return folder


@pytest.fixture
def programs(tmp_path):
    """A PATH with nothing but what the kit may count on."""
    return link_programs(tmp_path / "programs", *PROGRAMS)


def start(script, programs, cwd="/", more_env=None, **options):
    options.setdefault("stdin", subprocess.DEVNULL)
    options.setdefault("stdout", subprocess.PIPE)
    options.setdefault("stderr", subprocess.STDOUT)
    env = {"PATH": str(programs), **(more_env or {})}
    return subprocess.Popen([BASH, str(script)], cwd=cwd, env=env, **options)


def run_kit(game, programs, script=None, **options):
    """Run a game's restore.sh. Returns its exit status and all it said."""
    child = start(script or kit_of(game) / "restore.sh", programs, **options)
    text = child.communicate(timeout=60)[0].decode()
    assert "Traceback" not in text and "Exception ignored" not in text, text
    return child.returncode, text


def moved(game, name=ODD_PLACE):
    """The same game, on a drive that is now mounted elsewhere."""
    library = game.library.with_name(name)
    game.library.rename(library)
    folder = library / "steamapps" / "common" / game.install_dir.name
    return type(game)(game.appid, game.name, library, folder, 0, 0)


def is_complete(kit):
    names = {str(p.relative_to(kit)) for p in kit.rglob("*") if p.is_file()}
    engine = Path(shrinkray_engine.__file__).parent
    modules = {
        f"shrinkray_engine/{path.name}"
        for path in engine.glob("*.py")
        if path.name not in kit_module.NOT_FOR_THE_KIT
    }
    return names >= {"restore.sh", "README.txt", *modules}


# Restoring


@pytest.mark.parametrize("chunks", [None, 0, 2])
@pytest.mark.parametrize("half", ["compressed", "restored"])
def test_restores_whatever_the_state(  # noqa: F811
    small, entries, programs, chunks, half
):
    game, data = small
    before = attributes(game)
    stopping = never if chunks is None else stop_after(chunks)
    if half == "compressed":
        run(game, entries(game), should_stop=stopping)
    else:
        run(game, entries(game))
        restore(game, stop_after(chunks or 3))
    game = moved(game)
    status, text = run_kit(game, programs)
    assert status == 0, text
    assert_restored(game, data, before)
    assert "Fake Game" in text and "100%" in text and "restored" in text
    assert "free space" in text
    # Also the last word after a conflict was settled by moving files away.
    assert "If Steam updated the game" in text and "Verify integrity" in text


@pytest.mark.parametrize("method", ["balanced", "strong", "maximum"])
def test_restores_every_method(small, entries, programs, method):  # noqa: F811
    game, data = small
    before = attributes(game)
    assert run(game, entries(game), METHODS[method]).completed
    assert run_kit(game, programs)[0] == 0
    assert_restored(game, data, before)


def system_has_all():
    test = "import sys; sys.exit(sys.version_info < (3, 10))"
    return Path("/usr/bin/lz4").exists() and not (
        subprocess.run(["/usr/bin/python3", "-c", test], capture_output=True).returncode
    )


@pytest.mark.skipif(not system_has_all(), reason="needs lz4 and python3 in /usr/bin")
@pytest.mark.parametrize("env", [{}, {"PATH": ""}])
def test_empty_environment(packed, env):  # noqa: F811
    game, data, before = packed
    command = [BASH, kit_of(game) / "restore.sh"]
    done = subprocess.run(command, env=env, capture_output=True)
    assert done.returncode == 0, done.stderr
    assert_restored(game, data, before)


def test_hostile_environment_and_folder(packed, programs, tmp_path):  # noqa: F811
    """Modules and settings from elsewhere must not get in."""
    game, data, before = packed
    trap = tmp_path / "trap"
    trap.mkdir()
    for name in ("json", "shutil", "sitecustomize", "usercustomize"):
        (trap / f"{name}.py").write_text("raise SystemExit('trapped')")
        (kit_of(game) / f"{name}.py").write_text("raise SystemExit('trapped')")
    (trap / "shrinkray_engine.py").write_text("raise SystemExit('trapped')")
    hostile = {
        "PYTHONPATH": str(trap),
        "PYTHONHOME": str(trap),
        "PYTHONSTARTUP": str(trap / "json.py"),
        "LD_LIBRARY_PATH": str(trap),
        "LC_ALL": "C",
        "XZ_OPT": "--nonsense",
    }
    status, text = run_kit(game, programs, cwd=trap, more_env=hostile)
    assert status == 0, text
    assert_restored(game, data, before)
    assert {path.suffix for path in trap.iterdir()} == {".py"}


def test_started_from_inside_the_kit(packed, programs):  # noqa: F811
    game, data, before = packed
    status, text = run_kit(game, programs, "restore.sh", cwd=kit_of(game))
    assert status == 0, text
    assert_restored(game, data, before)


def test_started_through_a_link(packed, programs, tmp_path):  # noqa: F811
    game, data, before = packed
    link = tmp_path / "restore my game"
    link.symlink_to(kit_of(game) / "restore.sh")
    status, text = run_kit(game, programs, link)
    assert status == 0, text
    assert_restored(game, data, before)


def test_steamapps_that_is_a_link(packed, programs):  # noqa: F811
    game, data, before = packed
    real = game.library.with_name("elsewhere")
    (game.library / "steamapps").rename(real)
    (game.library / "steamapps").symlink_to(real)
    status, text = run_kit(game, programs)
    assert status == 0, text
    assert_restored(game, data, before)


def test_writes_nothing_into_the_kit(packed, programs):  # noqa: F811
    game, *_ = packed
    rewrite(game.install_dir / SPLIT, FOREIGN, OLD + 5)
    there = snapshot(kit_of(game))
    assert run_kit(game, programs)[0] == 1
    assert snapshot(kit_of(game)) == there


def test_output_that_goes_nowhere(packed, programs):  # noqa: F811
    """A closed output must not end up in a game file, nor stop the job."""
    game, data, before = packed
    script = kit_of(game) / "restore.sh"
    command = f'exec "{BASH}" "$0" <&- >&- 2>&-'
    env = {"PATH": str(programs)}
    assert subprocess.run([BASH, "-c", command, script], env=env).returncode == 0
    assert_restored(game, data, before)


def test_closed_output_is_never_another_file(tmp_path):
    """The next file that is opened gets the lowest free number."""
    code = (
        "import os, sys; from shrinkray_engine import restore_cli as cli;"
        "os.close(1); cli.main('/not a kit');"
        "game_file = open(sys.argv[1], 'wb'); cli.say('hello')"
    )
    path = tmp_path / "game file"
    env = {"PYTHONPATH": str(Path(shrinkray_engine.__file__).parent.parent)}
    subprocess.run([sys.executable, "-c", code, path], env=env, check=True)
    assert path.read_bytes() == b""


def test_output_that_breaks_off(packed, programs):  # noqa: F811
    game, data, before = packed
    read_end, write_end = os.pipe()
    os.close(read_end)
    child = start(kit_of(game) / "restore.sh", programs, stdout=write_end)
    os.close(write_end)
    assert child.wait(60) == 0
    assert_restored(game, data, before)


# Bundled tools


@pytest.mark.parametrize("mode", [0o755, 0o644])
def test_bundled_tool_when_the_system_has_none(  # noqa: F811
    fake_game, entries, programs, tmp_path, mode
):
    """Without the executable bit, it stands for a drive mounted noexec."""
    data = {"a.pak": content(1, 20 * KB)}
    game = fake_game({"a.pak": (data["a.pak"], OLD)}, appid=71077345)
    before = attributes(game)
    bundled = link_programs(tmp_path / "bundled", "lz4", "zstd")
    listed = entries(game)
    assert pack(game, listed, METHODS["fast"], bundled, quiet, never, 64 * KB).completed
    tools = kit_of(game) / "bin"
    assert os.listdir(tools) == ["lz4"]  # the only one this game needs
    assert os.access(tools / "lz4", os.X_OK)
    (tools / "lz4").chmod(mode)
    (programs / "lz4").unlink()
    status, text = run_kit(game, programs)
    assert status == 0, text
    assert on_disk(game) == data and attributes(game) == before
    assert not list(Path("/tmp").glob("shrinkray-71077345-*"))


def test_tool_that_is_nowhere(packed, programs):  # noqa: F811
    game, *_ = packed
    (programs / "lz4").unlink()
    status, text = run_kit(game, programs)
    assert status == 1
    assert "lz4" in text and "reinstall ShrinkRay" in text
    assert state(game) is State.PACKED


# What goes wrong


def assert_refused(game, programs, *words):
    there = state(game)
    status, text = run_kit(game, programs)
    assert status == 1, text
    for word in words:
        assert word in text, text
    assert state(game) is there
    return text


def test_conflict(packed, programs):  # noqa: F811
    game, *_ = packed
    rewrite(game.install_dir / SPLIT, FOREIGN, OLD + 5)
    text = assert_refused(game, programs, SPLIT, "Move", str(game.install_dir))
    # The newer file is from an update that the other files don't have.
    assert text.index("start this again") < text.index("Verify integrity")
    assert on_disk(game) == {SPLIT: FOREIGN}


def test_damaged_chunk(packed, programs):  # noqa: F811
    game, data, _ = packed
    flip(store_dir(game) / "00003.lz4")
    status, text = run_kit(game, programs)
    assert status == 1
    assert SPLIT in text and "Verify integrity" in text
    assert on_disk(game) == {p: body for p, body in data.items() if p != SPLIT}
    # Steam downloads it, and then the script can finish.
    rewrite(game.install_dir / SPLIT, data[SPLIT], OLD + 9)
    assert run_kit(game, programs)[0] == 0
    assert on_disk(game) == data


def test_full_drive(packed, programs):  # noqa: F811
    game, *_ = packed
    store = Store(store_dir(game))
    manifest = store.read_manifest()
    file = next(f for f in manifest["files"] if len(f["pieces"]) == 1)
    chunk = file["pieces"][0]["chunk"]
    last = max(
        (f for f in manifest["files"] if f["pieces"][0]["chunk"] == chunk),
        key=lambda f: f["pieces"][0]["offset"],
    )
    last["size"] = last["pieces"][0]["length"] = 1 << 60
    store.write_manifest(manifest)
    assert_refused(game, programs, "Not enough free space", "GB", "start this again")
    assert on_disk(game) == {}


def test_busy_game(packed, programs):  # noqa: F811
    game, data, before = packed
    with Store(store_dir(game)).lock():
        assert_refused(game, programs, "working on this game")
    assert run_kit(game, programs)[0] == 0
    assert_restored(game, data, before)


def test_damaged_notes(packed, programs):  # noqa: F811
    game, *_ = packed
    (store_dir(game) / JOURNAL).write_bytes(b"nonsense\n")
    status, text = run_kit(game, programs)
    assert status == 1 and "Verify integrity" in text


def test_no_python(packed, programs):  # noqa: F811
    game, *_ = packed
    (programs / "python3").unlink()
    assert_refused(game, programs, "python3")


def test_old_python(packed, programs):  # noqa: F811
    game, *_ = packed
    script = kit_of(game) / "restore.sh"
    script.write_text(script.read_text().replace("(3, 10)", "(9, 9)"))
    assert_refused(game, programs, "Python 3.10")


@pytest.mark.parametrize("harm", ["module gone", "module damaged"])
def test_damaged_kit(packed, programs, harm):  # noqa: F811
    game, *_ = packed
    module = kit_of(game) / "shrinkray_engine" / "unpack.py"
    if harm == "module gone":
        module.unlink()
    else:
        module.write_bytes(b"\0" * 100)
    assert_refused(game, programs, "restore kit", "ShrinkRay")


def test_kit_that_was_copied_away(packed, programs, tmp_path):  # noqa: F811
    game, *_ = packed
    shutil.copytree(kit_of(game), tmp_path / "copy")
    (tmp_path / "alone").mkdir()
    shutil.copy(kit_of(game) / "restore.sh", tmp_path / "alone")
    for name in ("copy", "alone"):
        status, text = run_kit(game, programs, tmp_path / name / "restore.sh")
        assert status == 1 and "restore-kit" in text, text
    assert state(game) is State.PACKED


def test_nothing_to_restore(packed, programs, tmp_path):  # noqa: F811
    game, *_ = packed
    shutil.copytree(kit_of(game), tmp_path / "kit")
    assert restore(game)
    shutil.copytree(tmp_path / "kit", kit_of(game))
    status, text = run_kit(game, programs)
    assert status == 0 and "nothing to restore" in text


def test_kept_files_are_listed(packed, programs):  # noqa: F811
    game, *_ = packed
    make_uncovered(game)
    status, text = run_kit(game, programs)
    assert status == 0
    assert SPLIT in text and "kept" in text
    assert "Done. Fake Game is restored" not in text
    assert "Before you play" in text and "Verify integrity" in text
    assert on_disk(game)[SPLIT] == FOREIGN


def test_restore_that_only_has_its_store_left(  # noqa: F811
    packed, programs, monkeypatch
):
    """Steam changed the game since, which is no concern of the restore."""
    game, *_ = packed
    with monkeypatch.context() as patch:
        patch.setattr(Store, "remove", lambda store: None)
        assert restore(game)
    (game.install_dir / SPLIT).unlink()
    assert run_kit(game, programs)[0] == 0
    assert not store_dir(game).exists()


def test_name_that_would_play_tricks_on_a_terminal(  # noqa: F811
    small, entries, programs
):
    game, _ = small
    run(replace(game, name="Evil\x1b[2J\nGame"), entries(game))
    status, text = run_kit(game, programs)
    assert status == 0 and "\x1b" not in text and "Evil" in text


def test_started_with_sudo(packed, monkeypatch, capfd):  # noqa: F811
    game, *_ = packed
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    assert restore_cli.main(str(kit_of(game))) == 1
    assert "sudo" in capfd.readouterr().out
    assert state(game) is State.PACKED


def refused(cause):
    error = DriveError()
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    "error, words",
    [
        (LibraryMissing(), "Put it back"),
        (NoSpace(), "Move or delete something"),
        (NoSpace(2 * 10**9 + 1, 10**9 + 99_999_999), "needs 2.1 GB, and 1.0 GB"),
        (SourceChanged("A b.pak", ChangeReason.UPDATED), "A b.pak"),
        (refused(OSError(30, "Read-only file system", "/A")), "file system: '/A'"),
        (UnsafePath("A b passes"), "A b passes"),
        (EngineError("Something new"), "Something new"),
    ],
)
def test_other_errors_say_what_to_do(error, words):
    text = restore_cli.explain(error, "/the/game")
    assert words in text
    assert "start this again" in text.lower()
    assert ("Verify integrity" in text) == isinstance(error, SourceChanged)


def test_an_archive_of_a_newer_version_is_not_called_damaged():
    text = restore_cli.explain(NewerStore("x"), "/the/game")
    assert "Update ShrinkRay" in text and "damaged" not in text


# Stopping, and a terminal


@pytest.fixture
def slow_lz4(programs):
    """Leaves time to stop, and dies if a Ctrl+C reaches it."""
    script = programs / "lz4"
    script.write_text(script.read_text().replace("exec", "/bin/sleep 0.4\nexec"))
    return programs


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_stopped_and_started_again(packed, slow_lz4, number):  # noqa: F811
    game, data, before = packed
    child = start(kit_of(game) / "restore.sh", slow_lz4, start_new_session=True)
    end = time.monotonic() + 30
    while not any((game.install_dir / path).exists() for path in data):
        assert time.monotonic() < end and child.poll() is None
        time.sleep(0.02)
    os.killpg(child.pid, number)  # as a terminal does, to all of its programs
    text = child.communicate(timeout=60)[0].decode()
    assert child.returncode == 130, text
    assert "Stopped" in text and "again" in text and "damaged" not in text
    assert "may be missing" in text  # not that they are: it can stop early
    assert "Traceback" not in text
    assert state(game) is State.RESTORING
    assert set(on_disk(game)) < set(data)
    assert run_kit(game, slow_lz4)[0] == 0
    assert_restored(game, data, before)


def test_stop_spares_the_tool_of_the_last_chunk(  # noqa: F811
    fake_game, entries, slow_lz4, tmp_path
):
    """If it was ended too, its chunk would be reported as damaged."""
    data = {"a.pak": content(1, 4 * MB)}
    game = fake_game({"a.pak": (data["a.pak"], OLD)})
    assert run(game, entries(game), chunk_size=8 * MB).completed
    tool = slow_lz4 / "lz4"
    started = tmp_path / "started"
    tool.write_text(tool.read_text().replace("/bin/sleep", f'>"{started}"\n/bin/sleep'))
    child = start(kit_of(game) / "restore.sh", slow_lz4, start_new_session=True)
    end = time.monotonic() + 30
    while not started.exists():
        assert time.monotonic() < end and child.poll() is None
        time.sleep(0.02)
    os.killpg(child.pid, signal.SIGINT)
    text = child.communicate(timeout=60)[0].decode()
    assert child.returncode == 130 and "Stopped" in text, text
    assert run_kit(game, slow_lz4)[0] == 0
    assert on_disk(game) == data


def test_every_signal_gets_an_answer(packed, programs, tmp_path):  # noqa: F811
    """The tool waits, so the job can't be over before the last signal."""
    game, data, before = packed
    go_on = tmp_path / "go on"
    tool = programs / "lz4"
    wait = f'while [ ! -e "{go_on}" ]; do /bin/sleep 0.05; done\nexec'
    tool.write_text(tool.read_text().replace("exec", wait))
    child = start(kit_of(game) / "restore.sh", programs, start_new_session=True)
    text = b""

    def read_until(words):
        nonlocal text
        while words not in text:
            assert select.select([child.stdout], [], [], 10)[0], text
            more = os.read(child.stdout.fileno(), 1024)
            assert more, text
            text += more

    try:
        while not store_events(game, "unpack"):
            assert child.poll() is None
            time.sleep(0.02)
        os.killpg(child.pid, signal.SIGINT)
        read_until(b"Stopping safely")
        for number in (signal.SIGINT, signal.SIGHUP):
            os.killpg(child.pid, number)
            read_until(b"Still stopping")
            text = text.replace(b"Still stopping", b"")
        assert child.poll() is None
    finally:
        go_on.touch()
    text += child.communicate(timeout=60)[0]
    assert child.returncode == 130 and b"Stopped" in text, text
    assert run_kit(game, programs)[0] == 0
    assert_restored(game, data, before)


def store_events(game, job):
    return [e for e in Store(store_dir(game)).events() if e.get("job") == job]


@pytest.mark.parametrize("answer", ["Enter", "Ctrl+C", "Ctrl+D"])
def test_asks_first_in_a_terminal(packed, programs, answer):  # noqa: F811
    game, data, before = packed
    terminal, side = pty.openpty()
    script = kit_of(game) / "restore.sh"
    there = snapshot(store_dir(game))
    child = start(
        script, programs, stdin=side, stdout=side, stderr=side, start_new_session=True
    )
    os.close(side)
    text = b""
    while b"press Enter" not in text:
        more = os.read(terminal, 1024)
        assert more, text
        text += more
    assert b"Close the game" in text and b"free space" in text
    assert snapshot(store_dir(game)) == there
    if answer == "Ctrl+C":
        os.killpg(child.pid, signal.SIGINT)
    else:
        os.write(terminal, b"\n" if answer == "Enter" else b"\x04")
    try:
        while more := os.read(terminal, 1024):
            text += more
    except OSError:
        pass  # how Linux says that the other side is closed
    os.close(terminal)
    status = child.wait(60)
    assert b"Traceback" not in text
    if answer == "Enter":
        assert status == 0, text
        assert b"100%" in text
        assert_restored(game, data, before)
    else:
        assert status == 130
        assert b"Nothing was changed" in text
        assert snapshot(store_dir(game)) == there


def test_double_click_opens_a_terminal(packed, programs, tmp_path):  # noqa: F811
    game, data, before = packed
    konsole = programs / "konsole"
    said = tmp_path / "said"
    konsole.write_text(f'#!/bin/sh\necho "$@" > "{said}"\nshift 2\nexec "$@"\n')
    konsole.chmod(0o755)
    (programs / "bash").symlink_to(BASH)
    # The stand-in has no terminal either, so it must not come round again.
    child = start(
        kit_of(game) / "restore.sh",
        programs,
        more_env={"DISPLAY": ":0"},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    assert child.wait(60) == 0
    assert said.read_text().startswith("--hold -e bash /")
    assert_restored(game, data, before)


# The README


def test_readme_command_works_as_it_stands(  # noqa: F811
    fake_game, entries, programs, tmp_path
):
    data = {"a.pak": content(1, 20 * KB)}
    game = moved(fake_game({"a.pak": (data["a.pak"], OLD)}))
    assert run(game, entries(game)).completed
    text = (kit_of(game) / "README.txt").read_text(encoding="utf-8")
    assert "Fake Game" in text and "Ctrl+H" in text and "480" in text
    commands = re.findall(r"^    (bash .*)$", text, re.MULTILINE)
    assert len(commands) == 2 and commands[1] == "bash restore.sh"
    (programs / "bash").symlink_to(BASH)
    env = {"PATH": str(programs)}
    done = subprocess.run([BASH, "-c", commands[0]], env=env, capture_output=True)
    assert done.returncode == 0, done.stderr
    assert on_disk(game) == data


# Installing


def test_every_job_that_compresses_installs_it(small, entries):  # noqa: F811
    game, _ = small
    run(game, entries(game), should_stop=stop_after(0))
    assert is_complete(kit_of(game))
    shutil.rmtree(kit_of(game))
    assert pack_again(game).completed
    assert is_complete(kit_of(game))
    assert restore(game, stop_after(2)) is False
    shutil.rmtree(kit_of(game))
    assert undo(game)
    assert is_complete(kit_of(game))


def test_same_kit_is_left_alone_and_another_is_replaced(packed):  # noqa: F811
    game, *_ = packed
    kit = kit_of(game)
    store = Store(store_dir(game))
    there = snapshot(kit)
    install_restore_kit(store, None)
    assert snapshot(kit) == there

    harms = [
        lambda: (kit / "restore.sh").write_text("old"),
        lambda: (kit / "shrinkray_engine" / "store.py").unlink(),
        lambda: (shutil.rmtree(kit), kit.write_text("a file")),
        lambda: (shutil.rmtree(kit), kit.symlink_to("/")),
        lambda: ((kit / "restore.sh").unlink(), (kit / "restore.sh").mkdir()),
    ]
    for harm in harms:
        harm()
        install_restore_kit(store, None)
        assert is_complete(kit) and not kit.is_symlink()
        names = {"manifest.json", JOURNAL, RESTORE_KIT}
        assert {n for n in os.listdir(store.path) if ".lz4" not in n} == names


def test_moved_drive_does_not_make_the_kit_another(  # noqa: F811
    small, entries, monkeypatch
):
    """Or a full drive would stop a job that only has files left to delete."""
    game, _ = small
    run(game, entries(game), should_stop=stop_after(2))
    game = moved(game)
    there = snapshot(kit_of(game))
    with monkeypatch.context() as patch:
        patch.setattr(kit_module, "write_new", full_disk)
        assert pack_again(game).completed
    assert snapshot(kit_of(game)) == there

    readme = kit_of(game) / "README.txt"
    readme.write_text(readme.read_text().replace("DON'T DELETE", "DELETE"))
    install_restore_kit(Store(store_dir(game)), None)
    assert "DON'T DELETE" in readme.read_text()
    assert moved_script(game) in readme.read_text()


def moved_script(game):
    return shlex.quote(str(kit_of(game) / "restore.sh"))


def test_kit_is_on_the_drive_before_the_first_deletion(  # noqa: F811
    small, entries, monkeypatch
):
    game, _ = small
    flushed, order = set(), []
    fsync, rename, unlink = os.fsync, os.rename, os.unlink

    def note_fsync(fd):
        fsync(fd)
        flushed.add(os.fstat(fd).st_ino)
        order.append(os.fstat(fd).st_ino)

    def note_rename(source, target):
        if Path(target).name == RESTORE_KIT:
            inside = [Path(source), *Path(source).rglob("*")]
            assert {path.stat().st_ino for path in inside} <= flushed
            order.append("in place")
        rename(source, target)

    def note_unlink(path, **kwargs):
        if str(path).endswith(".pak"):
            order.append("deleted")
        unlink(path, **kwargs)

    monkeypatch.setattr(os, "fsync", note_fsync)
    monkeypatch.setattr(os, "rename", note_rename)
    monkeypatch.setattr(os, "unlink", note_unlink)
    assert run(game, entries(game)).completed
    placed = order.index("in place")
    assert order[placed + 1] == store_dir(game).stat().st_ino
    assert placed + 1 < order.index("deleted")


@pytest.mark.parametrize("fault, error", [("full", NoSpace), ("refuses", DriveError)])
def test_kit_that_cannot_be_written(  # noqa: F811
    small, entries, monkeypatch, fault, error
):
    game, data = small
    before = attributes(game)

    def fail(*args):
        if fault == "full":
            full_disk()
        raise PermissionError(1, "no")

    with monkeypatch.context() as patch:
        patch.setattr(kit_module, "write_new", fail)
        with pytest.raises(error):
            run(game, entries(game))
        assert on_disk(game) == data
        names = sorted(os.listdir(store_dir(game)))
        assert names == [JOURNAL, "manifest.json"]
        assert state(game) is State.PACKING
    assert undo(game)
    assert_restored(game, data, before)


@pytest.mark.parametrize("job", [resume, undo, pack_again])
def test_half_written_kit_is_cleaned_up(small, entries, job):  # noqa: F811
    game, data = small
    before = attributes(game)
    run(game, entries(game), should_stop=stop_after(2))
    half = Store(store_dir(game)).temporary()
    shutil.copytree(kit_of(game), half)
    assert state(game) is State.PACKING
    assert job(game)
    if job is undo:
        assert_restored(game, data, before)
    else:
        assert not half.exists() and state(game) is State.PACKED


def test_first_kit_is_whole_before_anything_is_gone(  # noqa: F811
    quick_tools, tiny, entries, tmp_path
):
    """And a kill at any moment of a first compression can be recovered."""
    game, data, _ = tiny
    job = pack_tiny(game, entries)
    steamapps = game.library / "steamapps"
    shutil.copytree(steamapps, tmp_path / "start")
    moment = 0
    while in_child(job, moment):
        assert on_disk(game) == data or is_complete(kit_of(game)), moment
        shutil.rmtree(steamapps)
        shutil.copytree(tmp_path / "start", steamapps)
        moment += 1
    assert moment > 80


def test_sigkill_while_an_old_kit_is_replaced(  # noqa: F811
    quick_tools, tiny, entries, tmp_path
):
    game, data, before = tiny
    run(game, entries(game), chunk_size=3 * KB, should_stop=stop_after(1))
    (kit_of(game) / "restore.sh").write_text("an older version")
    allowed = {State.PACKING, State.PACKED}
    job = lambda: pack_again(game)  # noqa: E731
    check_kills(game, data, before, job, tmp_path / "start", allowed, step=2)


def test_room_for_the_kit_is_asked_for(small, entries, monkeypatch):  # noqa: F811
    game, data = small
    free = max(map(len, data.values())) + room_for_kit(game) - 1
    monkeypatch.setattr(shutil, "disk_usage", lambda path: Usage(0, 0, free))
    with pytest.raises(NoSpace) as caught:
        run(game, entries(game))
    assert caught.value.needed == free + 1
    assert not store_dir(game).exists()
    free += 1
    assert run(game, entries(game)).completed
    files = [path for path in kit_of(game).rglob("*") if path.is_file()]
    assert sum(path.stat().st_size for path in files) <= room_for_kit(game)


@pytest.mark.parametrize(
    "text",
    ["", "/a/b-c_1.sh", "/a b", "/it's", "/$HOME`x`", "/a\nb", "/é", '/"', "/a;b", "~"],
)
def test_quoted_is_the_same_as_shlex(text):
    assert kit_module.quoted(text) == shlex.quote(text)
