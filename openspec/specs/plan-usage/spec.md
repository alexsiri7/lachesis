# Plan Usage

## Purpose

Claude accounts have allowances that several sessions share, and a session cannot see by itself how much is left. The plan-usage plugin for Claude Code shows it, saves it for the factory's fuel reporting, and holds a session back once its account reaches the cap set for it.

## Requirements

### Requirement: Plan usage is shown in the session

While Claude Code reports allowance windows, the plugin SHALL show each one in the status line and, on request, through its usage tool: the percentage used and, for the five-hour and seven-day windows where the reset time is known, the share of the window elapsed and the time left to its reset.

#### Scenario: Reading usage in a session
- GIVEN a seven-day window 38 percent used that resets in 2 days and 7 hours
- WHEN the session measures its usage
- THEN the status line shows 38 percent used, 67 percent elapsed and 2 days 7 hours to the reset
- AND the usage tool gives the same figures

### Requirement: The latest usage is saved for fuel reporting

After every measurement that has allowance windows, the plugin SHALL save them, with the time of the measurement, to plan-usage.json in the Claude configuration directory. A failure to save SHALL NOT disturb the session.

#### Scenario: Measurement saved
- GIVEN a session on an account with allowance windows
- WHEN it measures its usage
- THEN plan-usage.json holds those windows and the time of the measurement
- AND if saving fails, the status line is still shown and tools still run

### Requirement: A budget guard holds a session at its cap

While the guard is on at or above a cap, the plugin SHALL add a reminder to finish the work in hand and start nothing new to every successful, un-denied result of tools other than `usage`, `add_note`, `report_usage`, `report_fuel` and `read_fuel`. In stop mode it SHALL instead refuse every other tool. With the guard off or below the cap, it SHALL change no tool call.

#### Scenario: Cap reached
- GIVEN a budget guard with a five-hour cap of 60 percent and a five-hour window 60 percent used
- WHEN the session calls a tool
- THEN the tool runs and its result says to finish the work in hand and start nothing new

#### Scenario: Cap reached in stop mode
- GIVEN the same guard in stop mode
- WHEN the session calls an ordinary tool, another Lachesis tool, checks usage, and calls Lachesis's `add_note`, `report_usage`, `report_fuel` and `read_fuel` tools
- THEN the ordinary tool and other Lachesis tool are refused
- AND the five exempt calls run

#### Scenario: Guard off
- GIVEN no budget guard is configured and a window fully used
- WHEN the session calls a tool
- THEN the tool runs with nothing added to its result
