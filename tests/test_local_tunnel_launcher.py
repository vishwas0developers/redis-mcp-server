"""LOCAL ADDITION: tests for local/redis_tunnel_launcher.py. Fake ssh, no network."""

import json
import os
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "local"))

import redis_tunnel_launcher as launcher  # noqa: E402

PASSWORD = "zz-test-secret-pw"

# Listens where `ssh -L` would, answers +OK to every Redis command, records traffic
FAKE_SSH = textwrap.dedent(
    """
    import json, os, socket, sys, threading
    out = os.environ["FAKE_SSH_OUT"]
    port = int(sys.argv[sys.argv.index("-L") + 1].split(":")[1])
    with open(out, "w") as f:
        json.dump({"argv": sys.argv[1:], "port": port,
                   "has_pwd": "REDIS_PWD" in os.environ}, f)

    def serve(conn):
        while data := conn.recv(4096):
            with open(out + ".traffic", "ab") as f:
                f.write(data)
            conn.sendall(b"+OK\\r\\n" * sum(l.startswith(b"*") for l in data.split(b"\\r\\n")))

    server = socket.create_server(("127.0.0.1", port))
    while True:
        threading.Thread(target=serve, args=(server.accept()[0],), daemon=True).start()
    """
)


@pytest.fixture
def setup(tmp_path):
    (tmp_path / "fake_ssh.py").write_text(FAKE_SSH)
    (tmp_path / "key").write_text("not a key")
    driver = tmp_path / "driver.py"
    driver.write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(launcher.REPO / 'local')!r})\n"
        "import redis_tunnel_launcher as l\n"
        f"sys.exit(l.main((sys.executable, {str(tmp_path / 'fake_ssh.py')!r})))\n"
    )
    env = os.environ.copy()
    env.update(
        REDIS_MCP_SSH_HOST="host.invalid",
        REDIS_MCP_SSH_USER="zz-user",
        REDIS_MCP_SSH_KEY=str(tmp_path / "key"),
        REDIS_MCP_REMOTE_PORT="6380",
        REDIS_USERNAME="mcp",
        REDIS_PWD=PASSWORD,
        FAKE_SSH_OUT=str(tmp_path / "ssh.json"),
        # Must be overridden by the launcher
        MCP_REDIS_ALLOWED_TOOLS="delete",
    )
    env.pop("REDIS_MCP_WRITE", None)
    env.pop("REDIS_MCP_DELETE", None)
    return tmp_path, driver, env


def start(driver, env):
    return subprocess.Popen(
        [sys.executable, str(driver)],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
    )


def request(process, message_id, method, params):
    send(process, {"id": message_id, "method": method, "params": params})
    reply = json.loads(process.stdout.readline())  # fails on any non-MCP output
    assert reply["id"] == message_id
    return reply["result"]


def send(process, message):
    process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
    process.stdin.flush()


def initialize(process):
    request(
        process,
        1,
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "0"},
        },
    )
    send(process, {"method": "notifications/initialized"})


def assert_port_closed(port):
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
        except OSError:
            return
        time.sleep(0.1)
    pytest.fail("tunnel process is still listening")


def test_stdio_session_allow_list_and_cleanup(setup):
    tmp_path, driver, env = setup
    process = start(driver, env)
    try:
        initialize(process)
        listed = request(process, 2, "tools/list", {})["tools"]
        assert sorted(t["name"] for t in listed) == sorted(launcher.ALLOWED_TOOLS)

        # Hidden tools are also refused when called directly
        for number, name in enumerate(
            (
                "delete",
                "set",
                "info",
                "client_list",
                "get_vector_from_hash",
                "search_redis_documents",
            ),
            3,
        ):
            result = request(
                process, number, "tools/call", {"name": name, "arguments": {}}
            )
            assert result["isError"] is True
            assert f"Unknown tool: {name}" in result["content"][0]["text"]

        # An allowed tool goes through the tunnel, authenticated from the environment
        result = request(
            process, 20, "tools/call", {"name": "get", "arguments": {"key": "zz"}}
        )
        assert result["isError"] is False
        out, err = process.communicate(timeout=30)  # closes stdin
    finally:
        process.kill()

    assert process.returncode == 0, err
    assert out == ""
    assert PASSWORD not in err
    ssh = json.loads((tmp_path / "ssh.json").read_text())
    assert PASSWORD not in " ".join(ssh["argv"])
    assert ssh["has_pwd"] is False
    traffic = (tmp_path / "ssh.json.traffic").read_bytes()
    assert PASSWORD.encode() in traffic and b"AUTH" in traffic
    assert b"DEL" not in traffic
    assert_port_closed(ssh["port"])


@pytest.mark.skipif(os.name != "nt", reason="Windows job object")
def test_force_killed_launcher_takes_the_tunnel_with_it(setup):
    tmp_path, driver, env = setup
    process = start(driver, env)
    try:
        initialize(process)
        port = json.loads((tmp_path / "ssh.json").read_text())["port"]
    finally:
        process.kill()
        process.communicate(timeout=30)
    assert_port_closed(port)


def test_ssh_failure_exits_nonzero_with_clean_stdout(setup):
    tmp_path, driver, env = setup
    (tmp_path / "fake_ssh.py").write_text("import sys; sys.exit(255)")
    process = start(driver, env)
    out, err = process.communicate(timeout=30)
    assert process.returncode == 1
    assert out == ""
    assert "ssh exited with code 255" in err
    assert PASSWORD not in err


def test_ssh_arguments(setup):
    _, _, env = setup
    args = launcher.ssh_args(env, 50000)
    assert args[:3] == ["-N", "-L", "127.0.0.1:50000:127.0.0.1:6380"]
    for option in (
        "BatchMode=yes",
        "StrictHostKeyChecking=yes",
        "IdentitiesOnly=yes",
        "ExitOnForwardFailure=yes",
    ):
        assert option in args
    assert args[-2:] == ["--", "host.invalid"]
    assert PASSWORD not in args
    assert launcher.SSH == r"C:\Windows\System32\OpenSSH\ssh.exe"


@pytest.mark.parametrize(
    "name,value",
    [
        ("REDIS_PWD", ""),
        ("REDIS_USERNAME", ""),
        ("REDIS_MCP_SSH_HOST", "-oProxyCommand=calc"),
        ("REDIS_MCP_REMOTE_PORT", "70000"),
        ("REDIS_MCP_SSH_KEY", "no-such-file"),
    ],
)
def test_bad_configuration_is_rejected(setup, name, value):
    _, _, env = setup
    env[name] = value
    with pytest.raises(ValueError, match=name):
        launcher.read_config(env)


def test_server_env_overrides_inherited_settings(setup):
    _, _, env = setup
    env.update(
        REDIS_SSL="true", REDIS_ENTRAID_AUTH_FLOW="default_credential", REDIS_DB=""
    )
    child = launcher.server_env(env, 50000)
    assert child["REDIS_HOST"] == "127.0.0.1"
    assert child["REDIS_PORT"] == "50000"
    assert "REDIS_SSL" not in child
    assert "REDIS_DB" not in child
    assert "REDIS_ENTRAID_AUTH_FLOW" not in child
    assert child["MCP_DOCS_SEARCH_URL"] == ""
    assert child["PYTHON_DOTENV_DISABLED"] == "1"


@pytest.mark.parametrize(
    "write,delete,expected",
    [
        (None, None, "read"),
        ("1", "true", "read"),
        ("yes", None, "read"),
        ("true ", None, "read"),
        (None, "true", "read"),
        ("TRUE", None, "write"),
        ("true", "1", "write"),
        ("true", "True", "delete"),
    ],
)
def test_write_and_delete_modes(write, delete, expected):
    env = {}
    if write is not None:
        env["REDIS_MCP_WRITE"] = write
    if delete is not None:
        env["REDIS_MCP_DELETE"] = delete
    read = set(launcher.ALLOWED_TOOLS)
    writes = read | set(launcher.WRITE_TOOLS)
    tools = {
        "read": read,
        "write": writes,
        "delete": writes | set(launcher.DELETE_TOOLS),
    }[expected]
    assert set(launcher.allowed_tools(env)) == tools


@pytest.mark.parametrize("delete", ["", "true"])
def test_write_mode_session_exposes_exactly_the_mode_tools(setup, delete):
    _, driver, env = setup
    env.update(REDIS_MCP_WRITE="true", REDIS_MCP_DELETE=delete)
    process = start(driver, env)
    try:
        initialize(process)
        listed = request(process, 2, "tools/list", {})["tools"]
        # Also proves every name exists upstream: the server exits on an unknown one
        assert sorted(t["name"] for t in listed) == sorted(launcher.allowed_tools(env))
        assert ("delete" in {t["name"] for t in listed}) is bool(delete)
    finally:
        process.kill()
        process.communicate(timeout=30)
