"""The demo scenario doubles as an end-to-end test: three real processes, every check passes."""

from meshlite.demo import Devices, Scenario


def test_every_demo_step_passes():
    devices = Devices(first_port=18481)
    try:
        scenario = Scenario(devices.devices)
        for index, (title, _, _) in enumerate(scenario.steps):
            result = scenario.run(index)
            for check in result["checks"]:
                assert check["ok"], f"step {index + 1} ({title}): {check}"
    finally:
        devices.stop()
