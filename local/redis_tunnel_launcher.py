"""LOCAL ADDITION (not part of upstream redis/mcp-redis).

Opens an SSH tunnel with Windows OpenSSH, runs the Redis MCP server over stdio
against the loopback end of it, and closes the tunnel when either side ends.
stdout belongs to MCP: everything this file says goes to stderr.
"""

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SSH = r"C:\Windows\System32\OpenSSH\ssh.exe"
TUNNEL_TIMEOUT_SECONDS = 20

# Read stage (the default). Left out: Search/JSON module tools, INFO and CLIENT LIST (@dangerous), and
# get_vector_from_hash (it can leave the shared client returning bytes for every tool).
ALLOWED_TOOLS = (
    "dbsize",
    "get",
    "hexists",
    "hget",
    "hgetall",
    "llen",
    "lrange",
    "scan_all_keys",
    "scan_keys",
    "smembers",
    "type",
    "xrange",
    "zrange",
)

# Added by REDIS_MCP_WRITE=true. set/hset/push/add tools can also issue EXPIRE (a zero or
# negative time deletes the key): only the Redis ACL stops that without REDIS_MCP_DELETE.
WRITE_TOOLS = (
    "set",
    "hset",
    "lpush",
    "rpush",
    "sadd",
    "zadd",
    "xadd",
    "json_set",
    "json_get",
    "publish",
    "xgroup_create",
    "xack",
    "xreadgroup",
    "info",
    "get_indexes",
    "get_index_info",
    "get_indexed_keys_number",
)

# Added by REDIS_MCP_DELETE=true, only together with REDIS_MCP_WRITE=true
DELETE_TOOLS = (
    "delete",
    "hdel",
    "json_del",
    "lpop",
    "rpop",
    "lrem",
    "srem",
    "zrem",
    "xdel",
    "xgroup_destroy",
    "expire",
    "rename",
)

REQUIRED = (
    "REDIS_MCP_SSH_HOST",
    "REDIS_MCP_SSH_USER",
    "REDIS_MCP_SSH_KEY",
    "REDIS_MCP_REMOTE_PORT",
    "REDIS_USERNAME",
    "REDIS_PWD",
)


def read_config(env):
    missing = [name for name in REQUIRED if not env.get(name)]
    if missing:
        raise ValueError(f"missing environment variables: {', '.join(missing)}")
    for name in ("REDIS_MCP_SSH_HOST", "REDIS_MCP_SSH_USER"):
        if env[name].startswith("-"):
            raise ValueError(f"{name} must not start with '-'")
    port = env["REDIS_MCP_REMOTE_PORT"]
    if not (port.isdigit() and 0 < int(port) < 65536):
        raise ValueError("REDIS_MCP_REMOTE_PORT must be a port number")
    if not Path(env["REDIS_MCP_SSH_KEY"]).is_file():
        raise ValueError("REDIS_MCP_SSH_KEY does not point to a file")


def allowed_tools(env):
    def on(name):
        return env.get(name, "").lower() == "true"

    if not on("REDIS_MCP_WRITE"):
        return ALLOWED_TOOLS
    delete = DELETE_TOOLS if on("REDIS_MCP_DELETE") else ()
    return ALLOWED_TOOLS + WRITE_TOOLS + delete


def ssh_args(env, local_port):
    forward = f"127.0.0.1:{local_port}:127.0.0.1:{env['REDIS_MCP_REMOTE_PORT']}"
    options = (
        "BatchMode=yes",
        "StrictHostKeyChecking=yes",
        "IdentitiesOnly=yes",
        "ExitOnForwardFailure=yes",
        "ForwardAgent=no",
        "ForwardX11=no",
        "ConnectTimeout=10",
        "ServerAliveInterval=30",
        "ServerAliveCountMax=3",
    )
    args = ["-N", "-L", forward]
    for option in options:
        args += ["-o", option]
    args += ["-i", env["REDIS_MCP_SSH_KEY"], "-l", env["REDIS_MCP_SSH_USER"]]
    return args + ["--", env["REDIS_MCP_SSH_HOST"]]


def server_env(env, local_port):
    child = dict(env)
    if not child.get("REDIS_DB"):
        child.pop("REDIS_DB", None)  # upstream crashes on int("")
    for name in list(child):
        if name.startswith(("REDIS_ENTRAID_", "REDIS_SSL")):
            del child[name]
    child.update(
        REDIS_HOST="127.0.0.1",
        REDIS_PORT=str(local_port),
        REDIS_CLUSTER_MODE="false",
        MCP_REDIS_ALLOWED_TOOLS=",".join(allowed_tools(env)),
        # Blank disables the only tool that calls the internet
        MCP_DOCS_SEARCH_URL="",
        # Stops upstream reading any .env found in this or a parent folder
        PYTHON_DOTENV_DISABLED="1",
    )
    return child


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for_tunnel(tunnel, port):
    deadline = time.monotonic() + TUNNEL_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if tunnel.poll() is not None:
            raise RuntimeError(f"ssh exited with code {tunnel.returncode}")
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError("timed out waiting for the SSH tunnel")


def kill_children_with_me():
    """Put this process in a Windows job that kills all its members when it dies.

    `finally` does not run if the MCP client force-kills the launcher; this does.
    """
    if os.name != "nt":
        return
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class Extended(ctypes.Structure):
        _fields_ = [
            ("Basic", Basic),
            ("IoInfo", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]

    limits = Extended()
    limits.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    job = kernel32.CreateJobObjectW(None, None)
    # The handle is deliberately never closed: Windows closes it when we die.
    if not (
        job
        and kernel32.SetInformationJobObject(
            job, 9, ctypes.byref(limits), ctypes.sizeof(limits)
        )
        and kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess())
    ):
        raise ctypes.WinError(ctypes.get_last_error())


def stop(process):
    if process and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def main(ssh_command=(SSH,)):
    tunnel = server = None
    try:
        env = os.environ.copy()
        read_config(env)
        kill_children_with_me()
        port = free_port()
        ssh_env = {k: v for k, v in env.items() if k not in ("REDIS_PWD", "REDIS_URL")}
        # ssh must not touch our stdin or stdout: both carry MCP
        tunnel = subprocess.Popen(
            [*ssh_command, *ssh_args(env, port)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            env=ssh_env,
        )
        wait_for_tunnel(tunnel, port)
        server = subprocess.Popen(
            [sys.executable, "-I", "-m", "src.main"],
            cwd=REPO,
            env=server_env(env, port),
        )
        while True:
            try:
                return server.wait(timeout=1)
            except subprocess.TimeoutExpired:
                if tunnel.poll() is not None:
                    raise RuntimeError(f"ssh tunnel closed ({tunnel.returncode})")
    except KeyboardInterrupt:
        return 130
    except (ValueError, RuntimeError, OSError) as error:
        print(f"redis_tunnel_launcher: {error}", file=sys.stderr)
        return 1
    finally:
        stop(server)
        stop(tunnel)


if __name__ == "__main__":
    sys.exit(main())
