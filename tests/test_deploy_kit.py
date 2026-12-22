"""Keep the deployment kit in deploy/ in step with the server it deploys.

The kit is mostly configuration and prose, so nothing else notices when a flag is renamed or an
environment variable is dropped. These tests read the kit's files and compare them with the code.
"""

import asyncio
import contextlib
import importlib.util
import json
import re
import shlex
import socket
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from live_server import TOKEN, LiveServer

from bec_mcp_server.app import build_app
from bec_mcp_server.settings import Settings
from bec_mcp_server.tools.status import CORE_SERVICES

REPO = Path(__file__).resolve().parents[1]
DEPLOY = REPO / "deploy"
PACKAGE = REPO / "bec_mcp_server"

UNIT = DEPLOY / "host" / "bec-mcp.service"
ENV_FILE = DEPLOY / "host" / "bec-mcp.env"
JSON_FILES = [
    DEPLOY / "clients" / "claude-mcp.json",
    DEPLOY / "clients" / "qwen-settings.json",
    DEPLOY / "clients" / "claude-settings.json",
]
DOCS = [DEPLOY / "README.md", DEPLOY / "clients" / "README.md"]


def _server_help() -> str:
    result = subprocess.run(
        [sys.executable, "-m", "bec_mcp_server", "--help"],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    return result.stdout


def _package_source() -> str:
    return "\n".join(path.read_text(encoding="utf-8") for path in PACKAGE.rglob("*.py"))


def _server_command_flags() -> set[str]:
    """Flags given to bec-mcp-server in the unit and in the guides' command examples."""
    texts = [line for line in UNIT.read_text(encoding="utf-8").splitlines() if "ExecStart=" in line]
    for doc in DOCS:
        # join continuation lines so a multi-line command is one string
        joined = doc.read_text(encoding="utf-8").replace("\\\n", " ")
        texts += [line for line in joined.splitlines() if "bec-mcp-server " in line]
    flags = set()
    for text in texts:
        command = text.split("bec-mcp-server", 1)[1]
        flags.update(re.findall(r"(?<![\w-])(--[a-z][a-z-]+)", command))
    return flags


def test_guides_and_unit_use_only_flags_the_server_accepts():
    flags = _server_command_flags()
    assert "--token-file" in flags and "--allowed-hosts" in flags  # the parser found the commands
    help_text = _server_help()
    unknown = sorted(flag for flag in flags if flag not in help_text)
    assert not unknown, f"flags not in bec-mcp-server --help: {unknown}"


def test_environment_variables_in_the_kit_are_read_by_the_server():
    names = set()
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            names.add(line.split("=", 1)[0])
    names.update(re.findall(r"^Environment=(BEC_[A-Z_]+)=", UNIT.read_text(), flags=re.M))
    source = _package_source()
    unread = sorted(name for name in names if f'"{name}"' not in source)
    assert names and not unread, f"set by the kit but never read: {unread}"


def test_unit_paths_agree_with_the_guide():
    unit = UNIT.read_text(encoding="utf-8")
    guide = (DEPLOY / "README.md").read_text(encoding="utf-8")
    secrets = re.findall(r"^Environment=BEC_MCP_\w+_FILE=(\S+)$", unit, flags=re.M)
    assert len(secrets) == 2
    for secret in secrets:
        assert f"> {secret}" in guide, f"the guide never creates {secret}"
    assert "/opt/bec-mcp/venv/bin/bec-mcp-server" in unit
    assert "/opt/bec-mcp/venv" in guide


def test_the_guide_and_the_aclfile_line_grant_the_same():
    guide = (DEPLOY / "README.md").read_text(encoding="utf-8").replace("\\\n", " ")
    template = (DEPLOY / "acl" / "mcp_ro.acl.template").read_text(encoding="utf-8")

    command = re.search(r'ACL SETUSER mcp_ro on "#\$MCP_RO_SHA256" (.+)', guide)[1]
    line = re.search(r"^user mcp_ro on #<SHA256-OF-PASSWORD> (.+)$", template, flags=re.M)[1]

    assert " ".join(shlex.split(command)) == line


@pytest.mark.parametrize("path", JSON_FILES, ids=lambda path: path.name)
def test_client_files_are_valid_json_without_a_token(path):
    text = path.read_text(encoding="utf-8")
    json.loads(text)
    for header in re.findall(r'"Authorization":\s*"([^"]*)"', text):
        assert header in ("Bearer ${BEC_MCP_TOKEN}", "Bearer $BEC_MCP_TOKEN")


def test_the_guide_shows_the_tools_the_server_lists(make_connection):
    server = build_app(connection=make_connection()).server
    tools = sorted(tool.name for tool in asyncio.run(server.list_tools()))
    guide = (DEPLOY / "README.md").read_text(encoding="utf-8")

    count, names = re.search(r"^(\d+) tools: (.+), \.\.\.$", guide, flags=re.M).groups()

    assert int(count) == len(tools)
    assert names.split(", ") == tools[: names.count(",") + 1]


# ---------------------------------------------------------------------- deploy/mcp_check.py


@pytest.fixture
def mcp_check(monkeypatch, capsys):
    """Run the connection check with a URL and a token; gives its exit status and its output."""
    spec = importlib.util.spec_from_file_location("mcp_check", DEPLOY / "mcp_check.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def run(url, token=TOKEN):
        monkeypatch.setenv("BEC_MCP_URL", url)
        monkeypatch.setenv("BEC_MCP_TOKEN", token)
        return module.main(), capsys.readouterr().out

    return run


def _http_settings(**kwargs):
    return Settings(transport="streamable-http", **{"token": TOKEN, **kwargs})


@contextlib.contextmanager
def _raw_server(*answers):
    """Answer one connection after the other with the given bytes and close it."""

    def serve():
        for answer in answers:
            peer, _ = listener.accept()
            with peer:
                request = b""
                while not request.endswith(b"}}}") and (chunk := peer.recv(65536)):
                    request += chunk
                peer.sendall(answer)

    with socket.create_server(("127.0.0.1", 0)) as listener:
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        yield f"http://127.0.0.1:{listener.getsockname()[1]}/mcp"
        thread.join(5)


def test_the_check_passes_for_a_working_server(make_connection, mcp_check):
    running = {name: SimpleNamespace(status="RUNNING", info={}) for name in CORE_SERVICES}
    connection = make_connection(service_status=running)

    with LiveServer(_http_settings(), connection=connection) as server:
        status, output = mcp_check(f"http://127.0.0.1:{server.port}/mcp")

    assert status == 0, output
    assert "without a token: 401, as expected" in output
    assert "connected to bec" in output
    assert "bec_ping (ok): Redis at localhost:6379 answered" in output
    assert "bec_status (ok): BEC is healthy" in output


def test_the_check_shows_a_problem_an_agent_would_be_told_about(make_connection, mcp_check):
    with LiveServer(_http_settings(), connection=make_connection()) as server:
        status, output = mcp_check(f"http://127.0.0.1:{server.port}/mcp")

    # the agent can work: telling it that BEC's services are missing is what the server is for
    assert status == 0, output
    assert "bec_ping (ok)" in output
    assert "bec_status (problem)" in output


def test_the_check_fails_when_the_server_cannot_reach_bec(make_connection, mcp_check):
    connection = make_connection(swallow_failure=True)

    with LiveServer(_http_settings(), connection=connection) as server:
        status, output = mcp_check(f"http://127.0.0.1:{server.port}/mcp")

    assert status == 1, output
    assert "bec_ping (problem): BEC is unreachable" in output
    assert "cannot reach BEC" in output.splitlines()[-1]


@pytest.mark.parametrize(
    "path, token, hint",
    [
        ("/mcp", "another-token", "the token was rejected"),
        ("/", TOKEN, "the server's path is /mcp unless it was started with --path"),
        ("/mcp", "a token\nin two lines", "BEC_MCP_TOKEN holds more than one token"),
    ],
)
def test_the_check_explains_what_is_wrong(make_connection, mcp_check, path, token, hint):
    with LiveServer(_http_settings(), connection=make_connection()) as server:
        status, output = mcp_check(f"http://127.0.0.1:{server.port}{path}", token)

    assert status != 0
    assert hint in output
    assert token == TOKEN or token not in output


def test_the_check_refuses_a_server_without_a_token(make_connection, mcp_check):
    settings = _http_settings(token=None, allow_unauthenticated=True)

    with LiveServer(settings, connection=make_connection()) as server:
        status, output = mcp_check(f"http://127.0.0.1:{server.port}/mcp")

    assert status == 1
    assert "without a token the server answered 200, expected 401" in output


@pytest.mark.parametrize(
    "url", ["127.0.0.1:8000/mcp", "http://127.0.0.1:port/mcp", "http://127.0.0.1:1/mcp"]
)
def test_the_check_names_a_url_it_cannot_reach(mcp_check, url):
    status, output = mcp_check(url)

    assert status == 1
    assert output.startswith(f"cannot reach {url}: ")


@pytest.mark.parametrize(
    "answers",
    [
        (b"-ERR unknown command 'POST'\r\n",),
        (b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n", b""),
    ],
    ids=["not an HTTP server", "gone after the first request"],
)
def test_the_check_names_a_server_that_does_not_answer(mcp_check, answers):
    with _raw_server(*answers) as url:
        status, output = mcp_check(url)

    assert status == 1
    assert f"cannot reach {url}: " in output
