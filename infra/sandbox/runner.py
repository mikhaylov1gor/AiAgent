"""Entrypoint for a disposable container. Only the workspace persists."""
import json
import os
import posixpath
import selectors
import subprocess
import sys
import time

OUTPUT_LIMIT = 8192
WORKSPACE = "/workspace"
SHELLS = {
    "bash": ["/bin/bash", "--noprofile", "--norc", "-c"],
    "pwsh": ["pwsh", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command"],
}


def resolve_cwd(value):
    """Working directory of the command: the workspace or a folder inside it."""
    cwd = posixpath.normpath(value or WORKSPACE)
    if cwd != WORKSPACE and not cwd.startswith(WORKSPACE + "/"):
        raise ValueError("cwd must be inside /workspace")
    return cwd


def run(request):
    timeout = request["timeout"]
    if type(timeout) is not int or not 1 <= timeout <= 120:
        raise ValueError("timeout must be between 1 and 120 seconds")
    cwd = resolve_cwd(request.get("cwd"))
    if not os.path.isdir(cwd):
        raise ValueError(f"cwd does not exist: {cwd}")
    argv = [*SHELLS[request["shell"]], request["command"]]
    deadline = time.monotonic() + timeout
    child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, start_new_session=True, cwd=cwd)
    buffers = {"stdout": bytearray(), "stderr": bytearray()}
    truncated = False
    timed_out = False
    with selectors.DefaultSelector() as selector:
        selector.register(child.stdout, selectors.EVENT_READ, "stdout")
        selector.register(child.stderr, selectors.EVENT_READ, "stderr")
        try:
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv[0], timeout)
                for key, _ in selector.select(remaining):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    buf = buffers[key.data]
                    space = OUTPUT_LIMIT - len(buf)
                    buf.extend(chunk[:space])
                    truncated |= len(chunk) > space
            child.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            timed_out = True
            child.kill()
            child.wait()
    # Exiting the container's main process also terminates surviving descendants.
    return {
        **{name: data.decode("utf-8", "replace") for name, data in buffers.items()},
        "exit_code": 124 if timed_out else child.returncode,
        "timed_out": timed_out,
        "truncated": truncated,
        "cwd": cwd,
    }


if __name__ == "__main__":
    print(json.dumps(run(json.load(sys.stdin))))
