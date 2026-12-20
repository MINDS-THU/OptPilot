# Wafer Fab dispatch · OptPilot Desktop and Codex

## 1 · Operator

Four of our overhead vehicles will be down for maintenance next shift. I’m worried the tools will sit idle waiting for wafers. What dispatch options can we compare in this fab project?

### Codex

I’ll use the project’s SimCraft and OptPilot guides to check which dispatch choices the fab exposes and how it measures tools waiting for wafers.

The project already has a maintenance scenario with **20 of 24 overhead vehicles available**, matching your situation.

Two dispatch policies are ready to compare:

| Policy | How it works |
|---|---|
| Earliest predicted arrival | Sends the vehicle expected to reach pickup first, accounting for rail congestion. |
| Longest idle first | Sends the vehicle that has been idle longest. |

Both use the nearest available stocker, so we can isolate the effect of vehicle dispatch.

Given your concern, I’d compare **scanner starvation time, time waiting for vehicle assignment, and lots completed during the 12-hour shift**.

The existing evaluation focuses on shift output and final completion time. The model also measures scanner starvation, which we could include in the comparison.

Would you like to prioritize reducing scanner starvation or maximizing shift output?

## 2 · Operator

Shift output comes first. If the two rules tie, I’d like to know when the last lot leaves the fab. Can you run both with the same release schedule and those 20 vehicles, and save the trial results in comparison.json?

### Codex

I’ll verify that both saved rules use the same release schedule and 20 vehicles, then run them and save `comparison.json`. I’ll rank by lots finished in 12 hours, with the last lot’s departure time as the tiebreaker.

**Earliest predicted arrival wins the tiebreaker.** Both rules completed 95 lots during the 12-hour shift, but earliest arrival finished the last lot almost 55 minutes sooner.

| Dispatch rule | Shift output | Last lot leaves* |
|---|---:|---:|
| Earliest predicted arrival | 95 lots | 31h 04m 22s |
| Longest idle first | 95 lots | 31h 59m 14s |

*Elapsed time from shift start.*

Both local simulation trials used the same release schedule and 20 vehicles. All 360 lots, including 23 hot lots, finished within the 48-hour horizon. All constraints passed.

Saved the full trial results in [comparison.json](comparison.json).

## 3 · Operator

So we’d finish the shift tied but clear the last lot almost an hour sooner. Does that mean the scanners spent an hour less waiting for wafers? Could you check what the simulation measures and give me a short recommendation for the shift handoff?

### Codex

I’ll check how the model counts scanner idle time and vehicle waits, then compare those measurements with the last lot’s departure.

No. The **55-minute gain** is how much sooner the last lot left the fab.

I checked the [simulation results](comparison.json). Across all 24 scanners over the full run, earliest-arrival dispatch reduced:

- **Time between processing lots** by 15.7 cumulative scanner-hours (5.0%).
- **Time waiting for vehicle assignment** within those gaps by 28.2 cumulative minutes (0.9%).

These are combined equipment times across the full run, not savings during the 12-hour shift alone.

**Shift handoff recommendation:** Use earliest predicted arrival with the 20 available vehicles. Both rules delivered 95 lots during the shift, but earliest arrival cleared the backlog nearly 55 minutes sooner. Monitor scanner starvation during maintenance without promising an hour of reduced waiting.

## Follow-up session

This session uses a project copy with both original rules and the saved comparison.

## 4 · Operator

Both dispatch rules finished 95 lots by handover. What if we give the longest-idle vehicle the job whenever it can reach pickup within five seconds of the fastest one? Add that as a third candidate called “Five-second window” under the same task. Keep the storage rule and the two original candidates.

### Codex

I’ll use the OptPilot evaluation guide to check the existing task and both candidates, then add “Five-second window” and verify that it keeps the storage rule.

Both candidates use the first available stocker in distance order. I’ll keep that rule and choose the longest-idle vehicle among those within five seconds of the fastest pickup, including exactly five seconds. Ties will go to the earlier pickup, then vehicle ID.

“Five-second window” is saved. It passed 30 controller checks, including pickups exactly five seconds behind and one microsecond beyond the cutoff. I’ll verify that the project graph shows all three candidates under the same task.

Added **Five-second window** as the third candidate under the same task. It picks the longest-idle vehicle within five seconds of the fastest pickup.

The storage rule and both original candidates remain unchanged. All 30 controller checks passed, and the project graph confirms all three candidates.

The new candidate hasn’t been evaluated yet.

## 5 · Operator

Let’s give this candidate its own evaluation. Reuse the same 20 vehicles, release schedule and scoring rules. Run a local trial and save it as five-second.json. Compared with earliest pickup, how many lots do we finish by handover, and when does the last one leave?

### Codex

I’ll use the OptPilot evaluation guide to give Five-second window its own evaluation, check that it matches the earliest-pickup setup, and run the local trial.

The new evaluation is registered, and the local trial is running. I verified that only the candidate changed. The 20 vehicles, release schedule, scoring rules, and 12-hour handover are the same.

**Five-second window finished 95 lots by handover**, matching earliest pickup. The last lot left **2 minutes 25 seconds later**.

| Dispatch rule | Lots by handover | Last lot departure |
|---|---:|---:|
| Earliest pickup | 95 | 31:04:22 |
| Five-second window | 95 | 31:06:47 |

Times are measured from shift start. Both completed all 360 lots and met every scoring constraint.

I registered the new evaluation with the same 20 vehicles, release schedule and scoring rules. The local trial completed successfully and is saved in [five-second.json](five-second.json).
