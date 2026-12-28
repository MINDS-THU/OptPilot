import pytest

from simulator.model import Factory, dispatch_command


def test_repeat_charge_starts_at_charger_without_moving():
    world = Factory(faults=False)
    vehicle = world.agents[0]
    world.assign(dispatch_command(world, 209))
    world.advance(300)
    assert vehicle.state == "idle"
    assert (vehicle.x, vehicle.z) == (27, 19)
    assert world.dispatch_observation()["action_mask"][209]
    distance = vehicle.distance

    world.assign(dispatch_command(world, 209))
    world.advance(301)
    assert vehicle.state == "charging"
    assert (vehicle.x, vehicle.z) == (27, 19)
    assert vehicle.distance == distance
    assert world.stats["charging_sessions"] == 2


def test_pickup_at_current_position_starts_loading_on_next_tick():
    world = Factory(faults=False)
    forklift = next(a for a in world.agents if a.kind == "forklift")
    task = world.task_candidates()[0]
    forklift.floor, forklift.x, forklift.z = task.src
    world.assign({"kind": "assign", "agent": forklift.id, "task": task.id})
    assert forklift.state == "to_pickup"

    world.advance(1)
    assert forklift.state == "loading"
    assert (forklift.floor, forklift.x, forklift.z) == task.src
    assert forklift.distance == 0


@pytest.mark.parametrize("target", [(0, 9), (0.04, 9), (0, 9.04), (0.05, 9)])
def test_target_within_tolerance_on_lane_keeps_an_arrival_waypoint(target):
    world = Factory()
    vehicle = world.agents[0]
    vehicle.x, vehicle.z = 0, 9
    assert world.route(vehicle, target) == [target]


def test_distinct_target_still_uses_the_lane():
    world = Factory()
    vehicle = world.agents[0]
    vehicle.x, vehicle.z = 0, 2
    assert world.route(vehicle, (0.06, 2)) == [(0, 9), (0.06, 9), (0.06, 2)]
