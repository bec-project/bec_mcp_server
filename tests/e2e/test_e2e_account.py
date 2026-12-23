"""The mcp_ro Redis account of the deployment kit against real BEC 4 services.

A command Redis refuses does not fail a tool: bec_lib logs an error and goes on. Redis's own list
of denials tells whether the account may do everything the server's BECClient does. The test
creates the account, so it runs only with --start-servers, on the Redis started for it.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path

import pytest
import redis

from bec_mcp_server.app import build_app
from bec_mcp_server.bec.connection import BecConnection, BecConnectionConfig
from bec_mcp_server.settings import Settings

TEMPLATE = Path(__file__).parents[2] / "deploy" / "acl" / "mcp_ro.acl.template"
PASSWORD = "mcp-ro-of-this-test"

#: a config change reaches the server's client within seconds
CONFIRM_WAIT_S = 60


@pytest.fixture
def admin(request, bec_servers, bec_redis_host_port):
    """A connection of Redis's default user, with mcp_ro created as the deployment guide says."""
    if not request.config.getoption("--start-servers", default=False):
        pytest.skip("creates a Redis account; only on a Redis started for this test")
    template = TEMPLATE.read_text(encoding="utf-8")
    grants = re.search(r"^user mcp_ro on #<SHA256-OF-PASSWORD> (.+)$", template, flags=re.M)[1]
    host, port = bec_redis_host_port
    with redis.Redis(host=host, port=port) as client:
        rules = re.findall(r"\([^)]*\)|\S+", grants)
        client.execute_command("ACL", "SETUSER", "mcp_ro", "reset", "on", f">{PASSWORD}", *rules)
        yield client
        client.acl_deluser("mcp_ro")


@pytest.fixture
def server(admin, bec_services_config_file_path, tmp_path):
    connection = BecConnection(
        BecConnectionConfig(
            service_config_path=str(bec_services_config_file_path),
            username="mcp_ro",
            password=PASSWORD,
            log_dir=str(tmp_path / "logs"),
        )
    )
    app = build_app(Settings(), connection=connection)
    yield app.server
    app.close()


def _config_change_confirmed(admin):
    """Whether the server's client has confirmed a config change to the client that made it."""
    return any(
        b"BECMCPClient" in message
        for key in admin.scan_iter("user/services/response/*")
        for message in admin.lrange(key, 0, -1)
    )


def test_the_account_may_do_all_that_the_server_does(admin, server, load_test_config, call_tool):
    # BEC's first client writes the default settings, which mcp_ro may not do
    load_test_config()
    assert json.loads(call_tool(server, "bec_ping").content[0].text)["ok"] is True
    # every client confirms a config loaded while it runs
    load_test_config()
    deadline = time.monotonic() + CONFIRM_WAIT_S
    while not _config_change_confirmed(admin) and time.monotonic() < deadline:
        time.sleep(0.5)
    read = call_tool(server, "bec_device_read", {"device": "samx"})
    assert json.loads(read.content[0].text)["ok"] is True
    for tool in asyncio.run(server.list_tools()):
        if not tool.name.startswith("bec_docs"):  # those read an index from the web
            call_tool(server, tool.name)

    assert not [entry for entry in admin.acl_log() if entry["username"] == "mcp_ro"]
    assert _config_change_confirmed(admin)


@pytest.mark.parametrize(
    "command",
    [
        "PUBLISH personal/mcp_ro/queue/queue_request x",
        "PUBLISH user/queue/queue_modification_request x",
        "SET user/actor/builtin/scan_interlock/config/enabled x",
        "LPUSH info/devices/config_history x",
    ],
)
def test_the_account_cannot_change_what_bec_does(admin, command):
    answer = admin.execute_command("ACL", "DRYRUN", "mcp_ro", *command.split())

    assert b"no permissions" in answer
