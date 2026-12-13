"""launch.py --is-running and --stop on Windows: which processes count as this folder's OpenAmika. A venv's python.exe
is a launcher that runs the real interpreter as its child, so the process that asks has a parent with the same command
line, launch.py's path included: that is the question, not a running stack. Offline: the process list is a stand-in
and nothing is stopped, except one test that asks Windows for its real process list (read only) from an empty folder.
The Linux side is in tests/test_launch_linux.py."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("openamika_launch_running", ROOT / "launch.py")
launch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(launch)

pytestmark = pytest.mark.skipif(os.name != "nt", reason="the Windows process list (the Linux side: test_launch_linux.py)")

BASE = r"C:\Py311\python.exe"                     # the real interpreter a venv's python.exe starts


def python(pid, command, ppid=1, exe=BASE):
    return {"pid": pid, "ppid": ppid, "name": "python.exe", "exe": exe, "cmd": command}


@pytest.fixture()
def stopped():
    """The pids launch.py asked to have stopped (nothing is: see folder)."""
    return []


@pytest.fixture()
def folder(tmp_path, monkeypatch, stopped):
    """launch.py looking at an empty folder of its own, with a stand-in process list and nothing it can stop."""
    monkeypatch.setattr(launch, "ROOT", tmp_path)
    monkeypatch.setattr(launch, "LOGS", tmp_path / "logs")
    monkeypatch.setattr(launch, "INSTANCE", tmp_path / "logs" / "instance.json")
    monkeypatch.setattr(launch, "kill_tree", lambda pid, **kw: stopped.append(pid))
    monkeypatch.setattr(launch.time, "sleep", lambda seconds: None)
    return tmp_path


def asked_through_a_venv(folder, flag):
    """This process and its parent as Windows lists them when envs\\brain\\Scripts\\python.exe runs launch.py by its
    full path: the venv's launcher (the parent) and the interpreter it started carry the same command line."""
    venv = folder / "envs" / "brain" / "Scripts" / "python.exe"
    command = f'"{venv}" "{folder / "launch.py"}" {flag}'
    return [python(os.getppid(), command, exe=str(venv)), python(os.getpid(), command, ppid=os.getppid())]


def answer(function, procs, monkeypatch):
    said, errors = [], []
    monkeypatch.setattr(launch, "list_processes", lambda: procs)
    return function(out=said.append, err=errors.append), said, errors


def test_is_running_does_not_count_the_venv_launcher_that_runs_it(folder, monkeypatch):
    procs = asked_through_a_venv(folder, "--is-running")
    # what else holds the path on its command line and is no stack: a shell that was told to run the check, an editor
    procs.append({"pid": 4001, "ppid": 1, "name": "cmd.exe", "exe": r"C:\Windows\System32\cmd.exe",
                  "cmd": f'cmd /c "{folder / "envs" / "brain" / "Scripts" / "python.exe"} {folder / "launch.py"} --is-running"'})
    procs.append({"pid": 4002, "ppid": 1, "name": "notepad.exe", "exe": r"C:\Windows\notepad.exe",
                  "cmd": f'notepad.exe "{folder / "launch.py"}"'})
    code, said, errors = answer(launch.is_running, procs, monkeypatch)
    assert (code, said, errors) == (0, [], [])


def test_is_running_names_this_folders_stack_and_no_other(folder, stopped, monkeypatch):
    other = folder.parent / "another OpenAmika"
    procs = asked_through_a_venv(folder, "--is-running") + [
        python(5001, f'"{BASE}" -u "{folder / "brain" / "webui.py"}"'),                    # this folder's brain
        python(5002, f'"{BASE}" -u "{other / "speech" / "api.py"}"'),                      # another checkout's gateway
        python(5003, f'"{BASE}" -X utf8 "{folder / "launch.py"}"'),                        # this folder's launcher
        {"pid": 5004, "ppid": 5003, "name": "node.exe", "exe": r"C:\node\node.exe", "cmd": r"node C:\z2m\index.js"},
        {"pid": 5005, "ppid": 1, "name": "node.exe", "exe": r"C:\node\node.exe", "cmd": r"node C:\other\server.js"},
    ]
    (folder / "logs").mkdir()
    (folder / "logs" / "instance.json").write_text(json.dumps({"app": "OpenAmika", "launcher_pid": 5003, "processes": [
        {"name": "zigbee2mqtt", "pid": 5004, "exe": r"C:\node\node.exe", "cmd": r"node C:\z2m\index.js", "kind": "service"},
        {"name": "tts", "pid": 5005, "exe": r"C:\OpenAmika\vendor\tts-engine\.venv\Scripts\python.exe"}]}), "utf-8")
    code, said, errors = answer(launch.is_running, procs, monkeypatch)
    assert code == 1 and errors == []
    assert said == ["OpenAmika is running from this folder (PIDs: 5001 (core), 5003 (launcher), 5004 (zigbee2mqtt))."]
    assert stopped == [] and (folder / "logs" / "instance.json").is_file()                # a question changes nothing


def test_stop_stops_what_is_running_reports_and_spares_the_one_that_asks(folder, stopped, monkeypatch):
    procs = asked_through_a_venv(folder, "--stop") + [python(5001, f'"{BASE}" -u "{folder / "speech" / "api.py"}"')]
    code, said, errors = answer(launch.stop_stack, procs, monkeypatch)
    assert (code, said, errors) == (0, ["OpenAmika stopped (core 5001)."], [])
    assert stopped == [5001]
    stopped.clear()
    code, said, errors = answer(launch.stop_stack, asked_through_a_venv(folder, "--stop"), monkeypatch)
    assert (code, said, errors) == (0, ["OpenAmika is not running."], []) and stopped == []


@pytest.mark.parametrize("function", ["is_running", "stop_stack"])
def test_a_process_list_that_cannot_be_read_is_an_error_not_stopped(folder, stopped, monkeypatch, function):
    """PowerShell did not answer: list_processes() gives an empty list. That is exit code 2, never "not running"."""
    code, said, errors = answer(getattr(launch, function), [], monkeypatch)
    assert code == 2 and said == [] and len(errors) == 1 and "Could not list the processes" in errors[0]
    assert stopped == []


def test_a_new_start_stops_the_same_processes_as_before(folder, stopped, monkeypatch):
    """grace_cleanup() takes its list from windows_instance(): the same processes are stopped, in the same order, and
    the record of the earlier instance is removed."""
    procs = asked_through_a_venv(folder, "--no-browser") + [
        python(5001, f'"{BASE}" -u "{folder / "brain" / "webui.py"}"'),
        python(5003, f'"{BASE}" -X utf8 "{folder / "launch.py"}"'),
        {"pid": 5004, "ppid": 5003, "name": "mosquitto.exe", "exe": r"C:\IoT\mosquitto.exe", "cmd": "mosquitto -c x.conf"},
        python(5006, f'"{sys.executable}" launch.py', exe=str(Path(sys.executable).resolve())),   # a relative launcher
    ]
    (folder / "logs").mkdir()
    (folder / "logs" / "instance.json").write_text(json.dumps({"launcher_pid": 5003, "processes": [
        {"name": "mqtt", "pid": 5004, "exe": r"C:\IoT\mosquitto.exe"}]}), "utf-8")
    victims = launch.grace_cleanup(procs)
    assert victims == {5003: "launcher", 5004: "mqtt", 5001: "core", 5006: "launcher"}
    assert stopped == [5003, 5004, 5001, 5006]
    assert not (folder / "logs" / "instance.json").exists()


def test_is_running_asked_through_this_python_says_stopped_in_an_empty_folder(tmp_path):
    """The whole flag, with Windows' real process list (read only): launch.py by its full path, run by this Python (a
    venv's python.exe when the suite runs in one, as the launcher does), in a folder where nothing ever ran."""
    shutil.copyfile(ROOT / "launch.py", tmp_path / "launch.py")
    done = subprocess.run([sys.executable, "-B", str(tmp_path / "launch.py"), "--is-running"], cwd=tmp_path,
                          capture_output=True, text=True, timeout=120)
    if done.returncode == 2 and "Could not list the processes" in done.stderr:
        # list_processes() gives nothing when PowerShell's answer is not JSON: seen while another program ran with an
        # arrow in its command line, which PowerShell writes as the control character 0x1A. Not what this test is about.
        pytest.skip("Windows' process list cannot be read on this PC right now: " + done.stderr.strip())
    assert (done.returncode, done.stdout) == (0, ""), done.stdout + done.stderr
