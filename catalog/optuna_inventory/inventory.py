"""Small synthetic (s, Q) inventory simulator; not a calibrated business model."""

import math
import random


def evaluate(candidate, context):
    """Measure ordering, holding and lost-sales costs over 90 synthetic days."""
    config = context["private"]
    rng = random.Random(config["demand_seed"])
    threshold, quantity = candidate["reorder_point"], candidate["order_quantity"]
    stock, pipeline = threshold + quantity, []
    cost, total_demand, served = 0.0, 0, 0
    for day in range(90):
        stock += sum(units for arrival, units in pipeline if arrival == day)
        pipeline = [(arrival, units) for arrival, units in pipeline if arrival > day]
        # Knuth's Poisson sampler is adequate for these small means (3, 5, 7).
        demand, product = -1, 1.0
        while product > math.exp(-config["demand_mean"]):
            demand += 1
            product *= rng.random()
        sales = min(stock, demand)
        stock -= sales
        served += sales
        total_demand += demand
        cost += 0.5 * stock + 5.0 * (demand - sales)
        if stock + sum(units for _, units in pipeline) <= threshold:
            pipeline.append((day + 2, quantity))
            cost += 8.0
    return {
        "metrics": {"daily_cost": cost / 90, "fill_rate": served / total_demand},
        "evidence": {"days": 90, "total_demand": total_demand, "served": served},
    }
