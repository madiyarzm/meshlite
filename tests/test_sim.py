"""A short version of the step 2 check; the full one is `python -m meshlite.sim --runs 500`."""

from meshlite.sim import run_one


def test_randomized_runs_with_loss_partitions_and_reboots():
    for seed in range(1000, 1012):
        result = run_one(seed, device_count=4, steps=300)
        assert result.ok, (seed, result)
        assert result.messages_lost > 0 and result.deletes > 0


def test_five_devices_and_heavy_loss():
    for seed in range(2000, 2004):
        result = run_one(seed, device_count=5, loss=0.5, late=0.15, steps=300)
        assert result.ok, (seed, result)
