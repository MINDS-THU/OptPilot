"""Candidate policies for the Asteria dispatch action contract."""


def _value(item):
    return item.tolist() if hasattr(item, "tolist") else item


def _observation(raw):
    return {key: _value(value) for key, value in raw.items()}


def _legal_assignments(observation):
    mask = observation["action_mask"]
    vehicles = observation["vehicles"]
    tasks = observation["tasks"]
    choices = []
    for action in range(1, 1 + 13 * 16):
        if mask[action]:
            vehicle_index, task_index = divmod(action - 1, 16)
            choices.append((action, vehicles[vehicle_index], tasks[task_index]))
    return choices


def _action(observation, objective):
    observation = _observation(observation)
    mask = observation["action_mask"]
    vehicles = observation["vehicles"]

    for index, vehicle in enumerate(vehicles):
        charge_action = 1 + 13 * 16 + index
        if vehicle[3] < 28 and mask[charge_action]:
            return charge_action

    best_action = 0
    best_score = None
    for action, vehicle, task in _legal_assignments(observation):
        distance = (abs(vehicle[1] - task[2]) + abs(vehicle[2] - task[3])
                    + 35 * abs(vehicle[0] - task[1]))
        urgency = task[7] * 900 + 1000 / max(1, task[8]) + task[9] * 0.08
        urgency_order = (-task[7], task[8], -task[9])
        if objective == "urgency":
            score = (*urgency_order, distance, action)
        elif objective == "travel":
            score = (distance, *urgency_order, action)
        else:
            score = (distance / (1 + urgency / 900), *urgency_order, action)
        if best_score is None or score < best_score:
            best_action, best_score = action, score
    return int(best_action)


def urgency_first(observation):
    return _action(observation, "urgency")


def travel_first(observation):
    return _action(observation, "travel")


def balanced_service(observation):
    return _action(observation, "balanced")
