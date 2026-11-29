from policies import balanced_service, travel_first, urgency_first


def observation():
    vehicles = [[0, 0.0, 0.0, 100.0, 1, 0, 0, 0, 0] for _ in range(13)]
    tasks = [[0] * 10 for _ in range(16)]
    tasks[0] = [1, 0, 10, 0, 0, 10, 0, 1, 1800, 20]
    tasks[1] = [1, 0, 2, 0, 0, 2, 0, 3, 400, 10]
    tasks[2] = [1, 0, 1, 0, 0, 1, 0, 2, 1200, 10]
    mask = [0] * 222
    mask[0] = 1
    mask[1] = 1
    mask[2] = 1
    mask[3] = 1
    return {"vehicles": vehicles, "tasks": tasks, "action_mask": mask,
            "clock": [0.0]}


def test_policies_return_legal_python_integer_actions():
    sample = observation()
    for policy in (urgency_first, travel_first, balanced_service):
        action = policy(sample)
        assert type(action) is int
        assert sample["action_mask"][action] == 1


def test_policy_objectives_choose_different_assignments():
    sample = observation()
    assert urgency_first(sample) == 2
    assert travel_first(sample) == 3


def test_policy_requests_charging_at_low_battery():
    sample = observation()
    sample["vehicles"][0][3] = 20
    sample["action_mask"][209] = 1
    assert urgency_first(sample) == 209


def test_urgency_policy_prioritizes_priority_before_distance():
    sample = observation()
    sample["tasks"][0][7] = 3
    sample["tasks"][0][8] = 1800
    sample["tasks"][0][9] = 20
    sample["tasks"][1][7] = 2
    sample["tasks"][1][8] = 400
    sample["tasks"][1][9] = 10
    assert urgency_first(sample) == 1
