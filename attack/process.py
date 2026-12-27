"""A command and everything it starts, killed all at once.

`uv run agent.py` is two processes, and so is a shell script. If only the outer one died, the agent would
live on and the attack would prove nothing.
"""

import ctypes
import os
import shutil
import signal
import subprocess
from pathlib import Path

WINDOWS = os.name == "nt"
CREATE_SUSPENDED = 0x4


class Tree:
    def __init__(self, command: list[str], folder: Path, env: dict, output: Path):
        # Windows finds npm.cmd only by its full name.
        command = [shutil.which(command[0]) or command[0], *command[1:]]
        with open(output, "ab") as out:
            self._process = subprocess.Popen(
                command, cwd=folder, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                **({"creationflags": CREATE_SUSPENDED} if WINDOWS else {"start_new_session": True}),
            )
        if WINDOWS:
            self._job = _box_in(self._process)
        self.pid = self._process.pid

    def alive(self) -> bool:
        return self._process.poll() is None

    def kill(self) -> bool:
        """Kill all of it without a warning. Returns False if the command was already done."""
        was_alive = self.alive()
        if WINDOWS:
            ctypes.windll.kernel32.TerminateJobObject(self._job, 1)
        else:
            try:
                os.killpg(self.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass  # nothing left of it
        self._process.wait()
        return was_alive


def _box_in(process: subprocess.Popen) -> ctypes.c_void_p:
    """Put a process that hasn't started yet into a job object. All of its children end up in there too."""
    kernel32, ntdll = ctypes.windll.kernel32, ctypes.windll.ntdll
    kernel32.CreateJobObjectW.restype = ctypes.c_void_p
    job = ctypes.c_void_p(kernel32.CreateJobObjectW(None, None))
    handle = ctypes.c_void_p(int(process._handle))
    if not job.value or not kernel32.AssignProcessToJobObject(job, handle) or ntdll.NtResumeProcess(handle):
        process.kill()
        raise OSError("Windows refused to put the agent into a job object")
    return job
