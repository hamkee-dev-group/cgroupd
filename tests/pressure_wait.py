import os
import select
import signal
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path


def until(predicate, description):
    deadline = time.monotonic() + 5
    while not predicate():
        assert time.monotonic() < deadline, description
        time.sleep(0.01)


def ctl(*args, status=0):
    result = subprocess.run([cgctl, "--socket", sock, *args], capture_output=True,
                            text=True, timeout=5)
    assert result.returncode == status, (args, result)
    return result.stdout


def pending_wait(job):
    client = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
    client.settimeout(5)
    client.connect(str(sock))
    client.sendall(f"WAIT\nid: {job}\n\n".encode())
    ctl("ping")  # Let the single-threaded loop dispatch the preceding WAIT.
    assert not select.select([client], [], [], 0)[0], f"premature WAIT for {job}"
    return stack.enter_context(client.makefile("r"))


cgroupd, cgctl = sys.argv[1:]
high = "full avg10=99.00 avg60=99.00 avg300=0.00 total=0\n"
with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
    root = Path(tmp) / "root"
    root.mkdir()
    sock = Path(tmp) / "cgroupd.sock"
    log = Path(tmp) / "daemon.log"
    for resource in ("memory", "cpu", "io"):
        (root / f"{resource}.pressure").touch()
    pressure = root / "memory.pressure"
    output = stack.enter_context(log.open("w"))
    daemon = stack.enter_context(subprocess.Popen([cgroupd, "-r", root, "-s", sock],
                                 stdin=subprocess.PIPE, stdout=output, stderr=output))
    stack.callback(daemon.kill)
    stack.callback(daemon.stdin.close)
    until(lambda: "cgroupd ready" in log.read_text(), "daemon did not start")

    # Both leaders wait on the inherited stdin pipe. The larger job wins the
    # memory tie-break even though the smaller one occupies the first slot.
    for job, memory in (("other", 1), ("victim", 2)):
        group = root / job
        group.mkdir()
        (group / "cgroup.procs").touch()
        (group / "cgroup.freeze").touch()
        (group / "memory.current").write_text(str(memory))
        ctl("run", "--id", job, "--", "/bin/sh", "-c", "read line; exit 23")

    other_kill = root / "other/cgroup.kill"
    other_kill.touch()
    victim_kill = root / "victim/cgroup.kill"
    procs = root / "victim/cgroup.procs"
    leader = int(procs.read_text())
    member = stack.enter_context(subprocess.Popen(["sleep", "30"]))
    stack.callback(member.kill)
    procs.write_text(f"{member.pid}\n")

    # The real fallback kills the listed member. The test wrapper then
    # reports an error, leaving the unlisted leader alive.
    pressure.write_text(high)
    until(lambda: "action=kill target=victim" in log.read_text(), "no pressure kill")
    pressure.write_text("")
    failed_request = pending_wait("victim")
    assert other_kill.read_text() == "", "partial kill spilled over to another job"
    victim_kill.touch()
    assert member.wait(timeout=5) == -signal.SIGKILL

    # A later pass retries the same victim. A regular cgroup.kill records a
    # successful write without signalling the leader.
    pressure.write_text(high)
    until(lambda: victim_kill.read_text() == "1", "victim was not retried")
    pressure.write_text("")
    successful_request = pending_wait("victim")
    assert other_kill.read_text() == "", "kill targeted a second job"
    os.kill(leader, signal.SIGKILL)
    killed = "STATUS: ok\nid: victim\nstate: killed\nexit: 0\nsignal: 9\noom_killed: 0\n\n"
    assert failed_request.read() == killed
    assert successful_request.read() == killed
    assert ctl("wait", "victim", status=137) == killed

    shutdown_wait = pending_wait("other")
    ctl("quit")
    until(lambda: other_kill.read_text() == "1", "shutdown did not request a kill")
    daemon.stdin.close()
    assert "state: failed\nexit: 23\nsignal: 0\n" in shutdown_wait.read()
    assert daemon.wait(timeout=5) == 0
    exits = [line for line in log.read_text().splitlines() if "type=job.exit id=other " in line]
    assert len(exits) == 1 and "state=failed exit=23 signal=0 " in exits[0], exits

print("OK pressure_wait")
