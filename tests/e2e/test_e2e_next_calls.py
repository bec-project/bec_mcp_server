"""Follow every call the tools suggest next, on a real BEC with problems.

A finding ends with the call that tells more about it. An agent that follows these suggestions has
to arrive somewhere: each call must work, and none may lead back to one it came from. With
--start-servers a separate process brings BEC into the situations below; against services that are
already running (BEC_MCP_E2E=1) the test only reads.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
import time
from graphlib import TopologicalSorter

import anyio
import pytest
from mcp.client import Client

from bec_mcp_server.app import build_app
from bec_mcp_server.bec.connection import BecConnection, BecConnectionConfig
from bec_mcp_server.settings import Settings

#: starting a client, loading the simulated devices and getting BEC where the test wants it
SITUATION_WAIT_S = 180

#: what the services publish reaches the server's client within seconds
SEEN_WAIT_S = 30

_BRING_BEC_INTO = textwrap.dedent("""
    import sys
    import time
    from pathlib import Path

    from bec_lib import messages
    from bec_lib.alarm_handler import Alarms
    from bec_lib.bl_states import DeviceWithinLimitsStateConfig
    from bec_lib.client import BECClient
    from bec_lib.devicemanager import DeviceConfigError
    from bec_lib.redis_connector import RedisConnector
    from bec_lib.service_config import ServiceConfig
    from bec_lib.tests.utils import wait_for_empty_queue

    situation, services_config, device_config = sys.argv[1:]
    client = BECClient(ServiceConfig(services_config), RedisConnector, forced=True, wait_for_server=True)
    client.start()
    interlock = client.builtin_actors.scan_interlock

    def trouble():
        client.config.update_session_with_file(device_config, force=True)
        samx = client.device_manager.devices.samx
        lost = messages.ErrorInfo(
            error_message="samx lost a step",
            compact_error_message=None,
            exception_type="RuntimeError",
            device="samx",
        )
        client.connector.raise_alarm(Alarms.MAJOR, lost)
        samx.velocity.set(0.1).wait()
        client.scans.mv(samx, 1e6, relative=False)  # outside the limits
        client.scans.line_scan(samx, 5, 10, steps=2, exp_time=0.1, relative=False)
        while not samx.read(cached=True)["samx_motor_is_moving"]["value"]:
            time.sleep(0.1)
        client.beamline_states.add(
            DeviceWithinLimitsStateConfig(
                name="samx_parked", device="samx", low_limit=-2, high_limit=-1
            )
        )
        interlock.add_state_to_interlock("samx_parked", "valid")
        interlock.enabled = True

    def no_devices():
        interlock.enabled = False
        client.queue.request_scan_abortion()
        wait_for_empty_queue(client)
        broken = Path(device_config).with_name("broken_config.yaml")
        broken.write_text(
            "camera:\\n  deviceClass: ophyd_devices.ThereIsNoSuchCamera\\n  deviceConfig: {}\\n"
            "  enabled: true\\n  readoutPriority: baseline\\n"
        )
        try:
            client.config.update_session_with_file(str(broken), force=True)
        except DeviceConfigError:
            return
        raise RuntimeError("BEC loaded a config with an unknown device class")

    def cleaned_up():
        interlock.enabled = False
        interlock.clear_all()
        client.beamline_states.delete("samx_parked")

    try:
        {"trouble": trouble, "no_devices": no_devices, "cleaned_up": cleaned_up}[situation]()
    finally:
        client.shutdown()
    """)

#: what bec_diagnose and the diagnosis of samx report once the server sees the situation
_SIGNS = {
    "as_it_is": set(),
    "trouble": {
        "alarm.major",
        "device.moving",
        "interlock_tripped",
        "last_move_failed",
        "queue_locked_by_interlock",
        "state_invalid",
    },
    "no_devices": {"alarm.major", "devices.none_loaded", "state_unknown"},
}


@pytest.fixture(scope="module")
def bring_bec_into(request, bec_servers, bec_services_config_file_path, bec_test_config_file_path):
    started = request.config.getoption("--start-servers", default=False)

    def drive(situation):
        if not started:
            pytest.skip("changing BEC writes to it; only on services started for this test")
        paths = [str(bec_services_config_file_path), str(bec_test_config_file_path)]
        subprocess.run(
            [sys.executable, "-c", _BRING_BEC_INTO, situation, *paths],
            check=True,
            timeout=SITUATION_WAIT_S,
        )

    yield drive
    if started:
        drive("cleaned_up")


@pytest.fixture
def app(bec_servers, bec_services_config_file_path, tmp_path):
    config = BecConnectionConfig(
        service_config_path=str(bec_services_config_file_path), log_dir=str(tmp_path / "logs")
    )
    app = build_app(Settings(audit_log=None), connection=BecConnection(config))
    yield app
    app.close()


def _answer(call_tool, app, name, arguments="{}"):
    result = call_tool(app.server, name, json.loads(arguments))
    assert not result.is_error, (name, arguments, result.content[0].text)
    return json.loads(result.content[0].text)["data"].get("findings", [])


def _bare_calls(app):
    async def list_tools():
        async with Client(app.server) as client:
            return (await client.list_tools()).tools

    # the documentation comes from the network, not from BEC
    names = [tool.name for tool in anyio.run(list_tools)]
    return [(name, "{}") for name in names if not name.startswith("bec_docs")]


@pytest.mark.parametrize("situation", _SIGNS)
def test_suggested_calls_work_and_never_lead_back(app, call_tool, bring_bec_into, situation):
    if situation != "as_it_is":
        bring_bec_into(situation)
    deadline = time.monotonic() + SEEN_WAIT_S
    while True:
        findings = _answer(call_tool, app, "bec_diagnose")
        findings += _answer(call_tool, app, "bec_device_diagnose", '{"device": "samx"}')
        seen = {finding["code"] for finding in findings}
        if _SIGNS[situation] <= seen:
            break
        assert time.monotonic() < deadline, _SIGNS[situation] - seen
        time.sleep(1)

    leads_to = {}
    to_call = _bare_calls(app)
    while to_call:
        call = to_call.pop()
        if call not in leads_to:
            leads_to[call] = [
                (finding["next"]["tool"], json.dumps(finding["next"]["args"], sort_keys=True))
                for finding in _answer(call_tool, app, *call)
                if finding["next"]
            ]
            to_call += leads_to[call]

    TopologicalSorter(leads_to).prepare()  # raises a CycleError that names the calls
