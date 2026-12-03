"""The vacation hot-water switch (ADR-0010 amendment 2026-12-03): off at Leave, on at ready_at.

The pure decision (``service/dhw_switch.py``), then the climate actuator that performs it: edge
triggers, a restart in the middle of a trip, the owner's manual toggle, a cancel, ``dry_run``, the
owner's select, a failed write and the metrics."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from service_fakes import entity_state
from test_climate_actuator import ENTS, OWNER, FakeHA, ctx, make_plan, world

from battery_optimizer.climate.vacation import DhwSwitchSettings, VacationSettings, VacationWindow
from battery_optimizer.service.climate_actuator import (
    DHW_RETRY_S,
    ClimateActuator,
)
from battery_optimizer.service.climate_actuator import (
    DHW_SWITCH_ROLE as DHW_ROLE,
)
from battery_optimizer.service.clock import FakeClock
from battery_optimizer.service.config import ClimateActuationSettings
from battery_optimizer.service.dhw_switch import INTENDED, REASONS, DhwSwitchState, decide
from battery_optimizer.service.entity_store import EntityStore
from battery_optimizer.service.metrics import ServiceMetrics, _climate_actuator_families
from battery_optimizer.service.sink import ShadowSink

TZ = ZoneInfo("Europe/Madrid")
DHW = "input_boolean.appdaemon_dhw_enable"
VS = VacationSettings(dhw_switch=DhwSwitchSettings(enabled=True, entity=DHW))
T = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)  # Leave
END = T + timedelta(days=7)
WINDOW = VacationWindow(T, END, END - timedelta(hours=2))
READY = WINDOW.ready_at


def local(at: datetime) -> str:
    return at.astimezone(TZ).strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# The pure decision
# ---------------------------------------------------------------------------


def test_before_leave_nothing_happens():
    d = decide(DhwSwitchState(), WINDOW, T - timedelta(hours=1), "on")
    assert d.action is None and d.state == DhwSwitchState() and d.intended == "none"


def test_at_leave_an_on_switch_is_written_off_and_the_intent_is_saved_first():
    d = decide(DhwSwitchState(), WINDOW, T, "on")
    assert (d.action, d.reason, d.intended) == ("off", "leave", "off")
    assert d.state.pending_start == T.isoformat()  # saved before the write
    assert d.after == DhwSwitchState(True, T.isoformat(), None)


def test_a_switch_the_owner_had_off_is_left_alone_and_never_switched_on():
    d = decide(DhwSwitchState(), WINDOW, T, "off")
    assert (d.action, d.reason, d.intended) == (None, "already_off", "none")
    state = d.state
    assert state.handled_start == T.isoformat() and not state.off_by_optimizer
    assert decide(state, WINDOW, READY, "off").action is None
    assert decide(state, None, READY, "off").action is None


def test_the_leave_edge_is_handled_once_per_window_start():
    handled = DhwSwitchState(False, T.isoformat(), None)  # the owner switched it on again
    for at in (T, T + timedelta(days=3)):
        assert decide(handled, WINDOW, at, "on").action is None
    moved_end = replace(WINDOW, end=END + timedelta(days=1))  # a new Return, same Leave
    assert decide(handled, moved_end, T + timedelta(days=3), "on").action is None


def test_a_new_window_start_is_a_new_leave_edge():
    handled = DhwSwitchState(False, (T - timedelta(days=30)).isoformat(), None)
    assert decide(handled, WINDOW, T, "on").action == "off"


def test_an_unreadable_switch_waits():
    assert decide(DhwSwitchState(), WINDOW, T, None).action is None
    held = DhwSwitchState(True, T.isoformat(), None)
    d = decide(held, WINDOW, READY, None)
    assert d.action is None and d.intended == "on"  # owed, not yet writable


def test_while_away_with_the_switch_held_off_nothing_is_written():
    held = DhwSwitchState(True, T.isoformat(), None)
    d = decide(held, WINDOW, T + timedelta(days=2), "off")
    assert d.action is None and d.intended == "off" and d.state == held


def test_the_owner_switching_it_on_during_the_trip_makes_the_optimizer_let_go():
    held = DhwSwitchState(True, T.isoformat(), None)
    d = decide(held, WINDOW, T + timedelta(days=2), "on")
    assert d.action is None and d.reason == "owner_override"
    assert d.state == DhwSwitchState(False, T.isoformat(), None)
    assert decide(d.state, WINDOW, READY, "on").action is None  # nothing at ready_at


@pytest.mark.parametrize(
    ("window", "at", "reason"),
    [
        (WINDOW, READY, "ready_at"),
        (WINDOW, END, "ready_at"),
        (None, T + timedelta(days=2), "window_cleared"),
        (None, END + timedelta(hours=1), "window_cleared"),
        (replace(WINDOW, start=T + timedelta(days=3)), T + timedelta(days=2), "window_changed"),
    ],
)
def test_the_switch_is_written_on_when_the_absence_ends_or_is_cancelled(window, at, reason):
    held = DhwSwitchState(True, T.isoformat(), None)
    d = decide(held, window, at, "off")
    assert (d.action, d.reason, d.intended) == ("on", reason, "on")
    assert d.after == DhwSwitchState(False, T.isoformat(), None)


HELD = DhwSwitchState(True, T.isoformat(), None)
DEBOUNCE = timedelta(minutes=30)


def test_a_window_that_no_longer_holds_the_absence_is_waited_out_for_the_debounce():
    at = T + timedelta(days=2)
    d = decide(HELD, None, at, "off", DEBOUNCE)
    assert d.action is None and d.intended == "off" and d.state.lost_since == at.isoformat()
    later = decide(d.state, None, at + timedelta(minutes=29), "off", DEBOUNCE)
    assert later.action is None and later.state == d.state
    done = decide(d.state, None, at + DEBOUNCE, "off", DEBOUNCE)
    assert (done.action, done.reason, done.intended) == ("on", "window_cleared", "on")
    assert done.after == DhwSwitchState(False, T.isoformat(), None)  # lost_since cleared


def test_a_valid_window_with_the_same_leave_ends_the_wait_and_keeps_ownership():
    at = T + timedelta(days=2)
    waiting = decide(HELD, None, at, "off", DEBOUNCE).state
    back = decide(waiting, WINDOW, at + timedelta(minutes=10), "off", DEBOUNCE)
    assert back.action is None and back.intended == "off" and back.state == HELD
    # and then no leftover clock: a gap long after the first one starts a new debounce
    again = decide(back.state, None, at + timedelta(hours=5), "off", DEBOUNCE)
    assert again.action is None and again.state.lost_since == (at + timedelta(hours=5)).isoformat()


def test_a_later_return_with_the_same_leave_is_not_a_cancel():
    later = replace(WINDOW, end=END + timedelta(days=3), ready_at=READY + timedelta(days=3))
    for at in (READY, END, END + timedelta(days=1)):
        d = decide(HELD, later, at, "off", DEBOUNCE)
        assert d.action is None and d.intended == "off" and d.state == HELD
    d = decide(HELD, later, later.ready_at, "off", DEBOUNCE)
    assert (d.action, d.reason) == ("on", "ready_at")


def test_ready_at_is_never_debounced_and_a_failed_write_stays_due_after_the_window_ended():
    d = decide(HELD, WINDOW, READY, "off", DEBOUNCE)
    assert (d.action, d.reason) == ("on", "ready_at") and d.state.due
    # the write failed; at the retry the window is over (None): no debounce for a due switch-on
    retry = decide(d.state, None, END + timedelta(hours=1), "off", DEBOUNCE)
    assert (retry.action, retry.reason) == ("on", "window_cleared")
    # a Return moved later before the write lands takes the due flag back
    later = replace(WINDOW, end=END + timedelta(days=3), ready_at=READY + timedelta(days=3))
    held = decide(d.state, later, READY + timedelta(minutes=5), "off", DEBOUNCE)
    assert held.action is None and held.state == HELD


def test_a_start_moved_into_the_future_is_waited_out_too():
    moved = replace(WINDOW, start=T + timedelta(days=3))
    at = T + timedelta(days=2)
    assert decide(HELD, moved, at, "off", DEBOUNCE).action is None
    d = decide(HELD, moved, at + DEBOUNCE, "off", DEBOUNCE)
    assert d.action is None  # first sight starts the clock; a later tick finds it run out
    state = decide(HELD, moved, at, "off", DEBOUNCE).state
    d = decide(state, moved, at + DEBOUNCE, "off", DEBOUNCE)
    assert (d.action, d.reason) == ("on", "window_changed")


def test_after_the_debounce_an_unreadable_switch_waits_and_a_new_leave_is_a_new_edge():
    at = T + timedelta(days=2)
    waiting = replace(HELD, lost_since=(at - DEBOUNCE).isoformat())
    d = decide(waiting, None, at, None, DEBOUNCE)
    assert d.action is None and d.intended == "on"
    written = decide(waiting, None, at, "off", DEBOUNCE).after
    assert written == DhwSwitchState(False, T.isoformat(), None)
    new = replace(WINDOW, start=at + timedelta(hours=1), end=END, ready_at=READY)
    edge = decide(written, new, at + timedelta(hours=1), "on", DEBOUNCE)
    assert (edge.action, edge.reason) == ("off", "leave")
    same = decide(written, WINDOW, at + timedelta(hours=1), "on", DEBOUNCE)
    assert same.action is None  # the same Leave is not a new edge


def test_the_owner_switching_on_ends_the_wait():
    at = T + timedelta(days=2)
    waiting = decide(HELD, None, at, "off", DEBOUNCE).state
    d = decide(waiting, None, at + timedelta(minutes=5), "on", DEBOUNCE)
    assert d.reason == "owner_override" and d.state == DhwSwitchState(False, T.isoformat(), None)


def test_the_switch_is_never_written_on_when_the_optimizer_did_not_switch_it_off():
    for window, at in ((WINDOW, READY), (None, T), (WINDOW, END + timedelta(days=1))):
        assert decide(DhwSwitchState(), window, at, "off").action is None
        assert decide(DhwSwitchState(False, T.isoformat()), window, at, "off").action is None


def test_an_off_write_of_unknown_outcome_is_resolved_from_the_switch():
    pending = DhwSwitchState(False, None, T.isoformat())
    landed = decide(pending, WINDOW, T + timedelta(minutes=5), "off")
    assert landed.action is None and landed.state == DhwSwitchState(True, T.isoformat(), None)
    # ... and a restart after the end of the trip still owes the switch-on
    assert decide(landed.state, WINDOW, READY, "off").action == "on"
    lost = decide(pending, WINDOW, T + timedelta(minutes=5), "on")
    assert lost.action == "off" and lost.reason == "leave"  # not landed: written again
    assert decide(pending, WINDOW, T, None).action is None  # unreadable: wait


def test_state_round_trip_and_validation():
    state = DhwSwitchState(True, T.isoformat(), None)
    assert DhwSwitchState.from_json(json.loads(json.dumps(state.to_json()))) == state
    waiting = DhwSwitchState(True, T.isoformat(), None, T.isoformat())
    assert DhwSwitchState.from_json(waiting.to_json()) == waiting
    for bad in (
        {"off_by_optimizer": "yes"},
        {"handled_start": 3},
        {"pending_start": []},
        {"lost_since": "yesterday"},
    ):
        with pytest.raises(ValueError):
            DhwSwitchState.from_json(bad)
    assert DhwSwitchState.from_json({}) == DhwSwitchState()
    assert set(INTENDED) == {"none", "off", "on"} and "leave" in REASONS


# ---------------------------------------------------------------------------
# The actuator
# ---------------------------------------------------------------------------


class Home(FakeHA):
    """FakeHA that also echoes the hot-water helper like Home Assistant."""

    async def send(self, domain, service, entity, data):
        await super().send(domain, service, entity, data)
        if domain == "input_boolean" and entity not in self.silent:
            set_switch(self.store, self.clock, "off" if service == "turn_off" else "on")

    def dhw_calls(self):
        return [(d, s, e) for d, s, e, _ in self.calls if d == "input_boolean"]


def set_window(store, clock, start, end, at=None):
    at = at or clock.now() - timedelta(days=1)
    store.apply(entity_state(VS.start_entity, local(start), at))
    store.apply(entity_state(VS.end_entity, local(end), at))


def set_switch(store, clock, value):
    """The helper's new state, newer than whatever the store holds (it ignores older ones)."""
    prev = store.get(DHW)
    at = clock.now() - timedelta(minutes=1)
    if prev is not None:
        at = max(at, prev.last_updated + timedelta(seconds=1))
    store.apply(entity_state(DHW, value, at))


def build(clock, *, switch="on", start=T, end=END, owner="live", **kw):
    store = world(clock, **kw)
    full = EntityStore.for_entities((OWNER, *ENTS.all(), VS.start_entity, VS.end_entity, DHW))
    for entity in (OWNER, *ENTS.all()):
        state = store.get(entity)
        if state is not None:
            full.apply(state)
    if owner != "live":
        full.apply(entity_state(OWNER, owner, clock.now() - timedelta(hours=2)))
    if start is not None:
        set_window(full, clock, start, end)
    if switch is not None:
        set_switch(full, clock, switch)
    return full


class Rig:
    def __init__(self, clock, store, *, mode="live", state=None, debounce_minutes=30, **ha_kw):
        self.clock, self.store = clock, store
        self.ha = Home(store, clock, **ha_kw)
        self.metrics = ServiceMetrics(climate_actuation=True)
        self.saved: list[dict] = []
        self.records: list[dict] = []
        self.fail_save = False

        async def persist(raw):
            if self.fail_save:
                return False
            self.saved.append(raw)
            return True

        async def record(at, rec):
            self.records.append(rec)

        vacation = replace(VS, dhw_switch=replace(VS.dhw_switch, debounce_minutes=debounce_minutes))
        self.actuator = ClimateActuator(
            settings=ClimateActuationSettings(mode=mode),
            owner_entity=OWNER,
            store=store,
            clock=clock,
            send=self.ha.send,
            record=record,
            metrics=self.metrics,
            vacation=vacation,
            tz=TZ,
            dhw_state=state,
            persist_dhw=persist,
        )

    def tick(self, at=None, **kw):
        if at is not None:
            self.clock.set(at)
        plan = make_plan(0, t0=self.clock.now() - timedelta(minutes=20), valid_minutes=600)
        return asyncio.run(self.actuator.tick(ctx(self.clock, plan, **kw)))

    def count(self, action, result):
        return self.metrics.climate_vacation_dhw_switch_writes.labels(
            action=action, result=result
        )._value.get()


def away_clock():
    return FakeClock(T + timedelta(hours=1))


def test_at_leave_the_switch_is_written_off_once_and_the_intent_is_saved_before_the_write():
    clock = away_clock()
    rig = Rig(clock, build(clock))
    record = rig.tick()
    assert rig.ha.dhw_calls() == [("input_boolean", "turn_off", DHW)]
    assert rig.ha.calls[[c[0] for c in rig.ha.calls].index("input_boolean")][3] == {}
    # saved twice: the pending off, then the confirmed state
    assert [s["pending_start"] for s in rig.saved] == [T.isoformat(), None]
    assert rig.saved[-1]["off_by_optimizer"] is True
    write = next(w for w in record["writes"] if w["role"] == "dhw_switch")
    assert write["entity_id"] == DHW and write["service"] == "input_boolean.turn_off"
    assert write["new"] == "off" and write["old"] == "on" and write["result"] == "ok"
    assert write["reason"] == "leave"
    assert any(
        r["kind"] == "climate_actuation_write" and r["role"] == "dhw_switch" for r in rig.records
    )
    assert record["dhw_switch"]["intended"] == "off" and record["dhw_switch"]["off_by_optimizer"]
    assert rig.count("off", "ok") == 1
    for minutes in (1, 2, 30, 600):  # edge-triggered: nothing on later ticks
        rig.tick(T + timedelta(hours=1, minutes=minutes))
    assert len(rig.ha.dhw_calls()) == 1


def test_at_ready_at_the_switch_is_written_on_once():
    clock = away_clock()
    rig = Rig(clock, build(clock))
    rig.tick()
    rig.tick(READY - timedelta(minutes=1))
    assert len(rig.ha.dhw_calls()) == 1
    record = rig.tick(READY)
    assert rig.ha.dhw_calls()[-1] == ("input_boolean", "turn_on", DHW)
    assert next(w for w in record["writes"] if w["role"] == "dhw_switch")["reason"] == "ready_at"
    assert rig.saved[-1] == DhwSwitchState(False, T.isoformat(), None).to_json()
    for hours in (1, 2, 30):
        rig.tick(READY + timedelta(hours=hours))
    assert len(rig.ha.dhw_calls()) == 2
    assert rig.count("on", "ok") == 1
    assert record["dhw_switch"]["intended"] == "on"
    assert rig.actuator.snapshot()["dhw_switch_intended"] == "none"


def test_before_leave_and_without_a_window_nothing_is_written():
    clock = FakeClock(T - timedelta(hours=1))
    rig = Rig(clock, build(clock))
    rig.tick()
    assert rig.ha.dhw_calls() == [] and rig.saved == []
    clock = away_clock()
    rig = Rig(clock, build(clock, start=None))
    rig.tick()
    assert rig.ha.dhw_calls() == []


def test_a_restart_in_the_middle_of_the_trip_neither_rewrites_off_nor_forgets_the_on():
    clock = away_clock()
    first = Rig(clock, build(clock))
    first.tick()
    state = DhwSwitchState.from_json(first.saved[-1])
    # the service restarts: a new actuator, the state from the file, the switch as it was left
    store = build(clock, switch="off")
    second = Rig(clock, store, state=state)
    second.tick(T + timedelta(days=2))
    assert second.ha.dhw_calls() == []
    second.tick(READY)
    assert second.ha.dhw_calls() == [("input_boolean", "turn_on", DHW)]


def test_a_restart_with_a_lost_state_file_while_the_switch_is_off_leaves_it_to_the_owner():
    clock = away_clock()
    rig = Rig(clock, build(clock, switch="off"))  # no state: the owner had it off
    record = rig.tick(T + timedelta(days=1))
    assert rig.ha.dhw_calls() == [] and record["dhw_switch"]["reason"] == "already_off"
    rig.tick(READY + timedelta(hours=1))
    assert rig.ha.dhw_calls() == []


def test_a_crash_between_the_off_write_and_the_state_file_still_switches_on_later():
    clock = away_clock()
    pending = DhwSwitchState(False, None, T.isoformat())  # the pending marker was saved
    rig = Rig(clock, build(clock, switch="off"), state=pending)  # the write had landed
    rig.tick()
    assert rig.ha.dhw_calls() == []
    rig.tick(READY)
    assert rig.ha.dhw_calls() == [("input_boolean", "turn_on", DHW)]


def test_an_owner_who_had_it_off_before_leave_never_gets_it_switched_on():
    clock = away_clock()
    rig = Rig(clock, build(clock, switch="off"))
    rig.tick()
    rig.tick(READY)
    rig.tick(END + timedelta(hours=1))
    assert rig.ha.dhw_calls() == []


def test_an_owner_toggle_during_the_trip_sticks():
    clock = away_clock()
    rig = Rig(clock, build(clock))
    rig.tick()
    set_switch(rig.store, clock, "on")  # the owner switches it back on
    record = rig.tick(T + timedelta(days=2))
    assert len(rig.ha.dhw_calls()) == 1  # no second off
    assert record["dhw_switch"]["reason"] == "owner_override"
    assert not record["dhw_switch"]["off_by_optimizer"]
    set_switch(rig.store, clock, "off")  # and off again by hand: still the owner's
    rig.tick(T + timedelta(days=3))
    rig.tick(READY)
    assert len(rig.ha.dhw_calls()) == 1


def _dhw_record(record):
    return next((w for w in record["writes"] if w["role"] == "dhw_switch"), None)


def test_a_cancel_switches_it_on_only_after_the_debounce():
    clock = away_clock()
    rig = Rig(clock, build(clock))
    rig.tick()
    set_window(rig.store, clock, T, T)  # Leave == Return: the owner's cancel
    cancelled = T + timedelta(days=1)
    record = rig.tick(cancelled)
    assert len(rig.ha.dhw_calls()) == 1 and record["dhw_switch"]["intended"] == "off"
    assert record["dhw_switch"]["lost_since"] == cancelled.isoformat()
    assert rig.saved[-1]["lost_since"] == cancelled.isoformat()  # the debounce survives a restart
    rig.tick(cancelled + timedelta(minutes=29))
    assert len(rig.ha.dhw_calls()) == 1
    record = rig.tick(cancelled + timedelta(minutes=30))
    assert rig.ha.dhw_calls()[-1] == ("input_boolean", "turn_on", DHW)
    assert _dhw_record(record)["reason"] == "window_cleared"
    assert rig.saved[-1] == DhwSwitchState(False, T.isoformat(), None).to_json()


def test_a_brief_invalid_window_with_the_same_leave_writes_nothing_and_keeps_ownership():
    clock = away_clock()
    rig = Rig(clock, build(clock))
    rig.tick()
    gap = T + timedelta(days=1)
    set_window(rig.store, clock, END, T, at=gap - timedelta(minutes=1))  # Return before Leave
    rig.tick(gap)
    rig.tick(gap + timedelta(minutes=10))
    assert rig.actuator.dhw_state.lost_since is not None
    set_window(rig.store, clock, T, END + timedelta(days=2), at=gap + timedelta(minutes=11))
    record = rig.tick(gap + timedelta(minutes=12))  # valid again, same Leave
    assert len(rig.ha.dhw_calls()) == 1
    assert rig.actuator.dhw_state == DhwSwitchState(True, T.isoformat(), None)
    assert record["dhw_switch"]["intended"] == "off" and rig.saved[-1]["lost_since"] is None
    # a long time after the debounce would have run out: still held, switched on at the new ready_at
    rig.tick(END + timedelta(hours=1))
    assert len(rig.ha.dhw_calls()) == 1
    rig.tick(END + timedelta(days=2) - timedelta(hours=2))
    assert rig.ha.dhw_calls()[-1] == ("input_boolean", "turn_on", DHW)


def test_one_helper_unknown_while_editing_is_a_brief_gap_too():
    clock = away_clock()
    rig = Rig(clock, build(clock))
    rig.tick()
    gap = T + timedelta(days=1)
    rig.store.apply(entity_state(VS.end_entity, "unknown", gap))  # unparseable: rejected
    rig.tick(gap)
    rig.tick(gap + timedelta(minutes=20))
    assert len(rig.ha.dhw_calls()) == 1
    rig.store.apply(entity_state(VS.end_entity, local(END), gap + timedelta(minutes=21)))
    rig.tick(gap + timedelta(minutes=22))
    assert len(rig.ha.dhw_calls()) == 1 and rig.actuator.dhw_state.lost_since is None


def test_moving_return_later_mid_trip_keeps_the_switch_off_until_the_new_ready_at():
    clock = away_clock()
    rig = Rig(clock, build(clock))
    rig.tick()
    new_end = END + timedelta(days=5)
    set_window(rig.store, clock, T, new_end, at=clock.now() + timedelta(minutes=1))
    for at in (T + timedelta(days=3), READY, END, END + timedelta(days=4)):
        rig.tick(at)  # the old ready_at and Return pass: the optimizer still owns the switch
    assert len(rig.ha.dhw_calls()) == 1 and rig.actuator.dhw_state.lost_since is None
    rig.tick(new_end - timedelta(hours=2))
    assert rig.ha.dhw_calls()[-1] == ("input_boolean", "turn_on", DHW)


def test_moving_return_earlier_switches_on_at_the_new_ready_at_without_debounce():
    clock = away_clock()
    rig = Rig(clock, build(clock))
    rig.tick()
    new_end = T + timedelta(days=2)
    set_window(rig.store, clock, T, new_end, at=clock.now() + timedelta(minutes=1))
    rig.tick(new_end - timedelta(hours=2))
    assert rig.ha.dhw_calls()[-1] == ("input_boolean", "turn_on", DHW)


def test_a_new_leave_after_the_debounce_wrote_on_is_a_new_leave_edge():
    clock = away_clock()
    rig = Rig(clock, build(clock))
    rig.tick()
    gap = T + timedelta(days=1)
    set_window(rig.store, clock, T, T, at=gap - timedelta(minutes=1))  # cancelled
    rig.tick(gap)
    rig.tick(gap + timedelta(minutes=30))
    assert rig.ha.dhw_calls()[-1] == ("input_boolean", "turn_on", DHW)
    new_start = gap + timedelta(hours=2)
    set_window(
        rig.store, clock, new_start, new_start + timedelta(days=3), at=gap + timedelta(minutes=45)
    )
    record = rig.tick(new_start + timedelta(minutes=1))
    assert [c[1] for c in rig.ha.dhw_calls()] == ["turn_off", "turn_on", "turn_off"]
    assert _dhw_record(record)["reason"] == "leave"
    assert rig.actuator.dhw_state == DhwSwitchState(True, new_start.isoformat(), None)


def test_the_same_leave_after_the_debounce_wrote_on_stays_on():
    clock = away_clock()
    rig = Rig(clock, build(clock))
    rig.tick()
    gap = T + timedelta(days=1)
    set_window(rig.store, clock, T, T, at=gap - timedelta(minutes=1))
    rig.tick(gap)
    rig.tick(gap + timedelta(minutes=30))
    set_window(rig.store, clock, T, END, at=gap + timedelta(minutes=31))  # back, same Leave
    rig.tick(gap + timedelta(minutes=32))
    assert [c[1] for c in rig.ha.dhw_calls()] == ["turn_off", "turn_on"]


def test_a_restart_inside_the_debounce_resumes_it():
    clock = away_clock()
    first = Rig(clock, build(clock))
    first.tick()
    gap = T + timedelta(days=1)
    set_window(first.store, clock, T, T, at=gap - timedelta(minutes=1))
    first.tick(gap)
    state = DhwSwitchState.from_json(first.saved[-1])
    store = build(clock, switch="off", start=T, end=T)
    second = Rig(clock, store, state=state)
    second.tick(gap + timedelta(minutes=29))
    assert second.ha.dhw_calls() == []
    second.tick(gap + timedelta(minutes=30))  # the clock started before the restart
    assert second.ha.dhw_calls() == [("input_boolean", "turn_on", DHW)]


def test_the_owner_switching_on_during_the_debounce_ends_it():
    clock = away_clock()
    rig = Rig(clock, build(clock))
    rig.tick()
    set_window(rig.store, clock, T, T, at=clock.now() + timedelta(minutes=1))
    rig.tick(T + timedelta(days=1))
    set_switch(rig.store, clock, "on")
    rig.tick(T + timedelta(days=1, minutes=5))
    assert rig.actuator.dhw_state == DhwSwitchState(False, T.isoformat(), None)
    rig.tick(T + timedelta(days=1, hours=2))
    assert len(rig.ha.dhw_calls()) == 1


def test_a_zero_debounce_switches_on_at_once():
    clock = away_clock()
    rig = Rig(clock, build(clock), debounce_minutes=0)
    rig.tick()
    set_window(rig.store, clock, T, T, at=clock.now() + timedelta(minutes=1))
    rig.tick(T + timedelta(days=1))
    assert rig.ha.dhw_calls()[-1] == ("input_boolean", "turn_on", DHW)


def test_unavailable_helpers_keep_the_window_and_the_switch_off():
    clock = away_clock()
    rig = Rig(clock, build(clock))
    rig.tick()
    for entity in (VS.start_entity, VS.end_entity):  # HA restarting
        rig.store.apply(entity_state(entity, "unavailable", clock.now() + timedelta(seconds=1)))
    rig.tick(T + timedelta(days=1))
    rig.tick(T + timedelta(days=1, hours=2))
    assert len(rig.ha.dhw_calls()) == 1 and rig.actuator.dhw_state.lost_since is None


def test_dry_run_records_the_intended_write_and_sends_and_saves_nothing():
    clock = away_clock()
    rig = Rig(clock, build(clock), mode="dry_run")
    record = rig.tick()
    assert rig.ha.calls == [] and rig.saved == []
    write = next(w for w in record["writes"] if w["role"] == "dhw_switch")
    assert write["result"] == "dry_run" and write["service"] == "input_boolean.turn_off"
    assert record["sent"] is False and rig.count("off", "dry_run") == 1
    rig.tick(T + timedelta(hours=3))
    assert rig.count("off", "dry_run") == 1  # the simulated switch is off: no repeat
    rig.tick(READY)
    assert rig.count("on", "dry_run") == 1 and rig.ha.calls == []


@pytest.mark.parametrize("owner", ["shadow", "off"])
def test_when_the_owner_select_is_not_live_nothing_is_written_but_the_intent_is_exposed(owner):
    clock = away_clock()
    rig = Rig(clock, build(clock, owner=owner))
    record = rig.tick()
    assert rig.ha.calls == [] and rig.saved == []
    assert record["dhw_switch"]["intended"] == "off"
    assert not record["dhw_switch"]["off_by_optimizer"]
    assert rig.actuator.snapshot()["dhw_switch_intended"] == "off"
    rig.store.apply(entity_state(OWNER, "live", clock.now()))  # live again mid-trip
    rig.tick(T + timedelta(hours=2))
    assert rig.ha.dhw_calls() == [("input_boolean", "turn_off", DHW)]


def test_while_the_legacy_controller_is_active_or_ha_is_not_synced_nothing_is_written():
    clock = away_clock()
    rig = Rig(clock, build(clock, legacy="on"))
    rig.tick()
    assert rig.ha.calls == []
    clock = away_clock()
    rig = Rig(clock, build(clock))
    rig.tick(ha_synced=False)
    assert rig.ha.calls == []
    assert rig.actuator.snapshot()["dhw_switch_intended"] == "off"
    rig.tick()
    assert rig.ha.dhw_calls() == [("input_boolean", "turn_off", DHW)]


def test_a_failed_write_is_counted_and_retried_on_a_later_tick_until_it_lands():
    clock = away_clock()
    rig = Rig(clock, build(clock), refuse={DHW})
    record = rig.tick()
    assert rig.count("off", "failed") == 1
    assert next(w for w in record["writes"] if w["role"] == "dhw_switch")["result"] == "failed"
    assert rig.saved[-1]["pending_start"] == T.isoformat()  # the intent is on file
    assert not rig.actuator.dhw_state.off_by_optimizer
    rig.tick(clock.now() + timedelta(seconds=60))
    assert rig.count("off", "failed") == 1  # not hammered
    rig.ha.refuse.clear()
    rig.tick(clock.now() + timedelta(seconds=DHW_RETRY_S))
    assert rig.count("off", "ok") == 1 and rig.actuator.dhw_state.off_by_optimizer
    assert rig.actuator.view()["dhw_switch"]["retry_at"] is None
    # the heating logic ran at every tick all the same
    assert len(rig.ha.heartbeats()) == 3


def test_an_unconfirmed_off_write_is_not_forgotten_when_it_did_land():
    clock = away_clock()
    rig = Rig(clock, build(clock), silent={DHW})  # sent, but the helper never reads back
    rig.tick()
    assert rig.count("off", "failed") == 1
    set_switch(rig.store, clock, "off")  # it had landed after all
    rig.tick(clock.now() + timedelta(seconds=DHW_RETRY_S))
    assert rig.actuator.dhw_state == DhwSwitchState(True, T.isoformat(), None)
    assert len(rig.ha.dhw_calls()) == 1
    rig.tick(READY)
    assert rig.ha.dhw_calls()[-1] == ("input_boolean", "turn_on", DHW)


def test_a_failing_on_write_is_retried_after_the_phase_changed_too():
    clock = away_clock()
    rig = Rig(clock, build(clock))
    rig.tick()
    rig.ha.refuse.add(DHW)
    rig.tick(READY)
    assert rig.count("on", "failed") == 1
    rig.ha.refuse.clear()
    rig.tick(END + timedelta(hours=1))  # window over: still owed
    assert rig.ha.dhw_calls()[-1] == ("input_boolean", "turn_on", DHW)
    assert rig.count("on", "ok") == 1 and not rig.actuator.dhw_state.off_by_optimizer


def test_a_failed_state_save_does_not_stop_the_write_and_is_retried():
    clock = away_clock()
    rig = Rig(clock, build(clock))
    rig.fail_save = True
    rig.tick()
    assert len(rig.ha.dhw_calls()) == 1
    assert rig.actuator.view()["dhw_switch"]["state_saved"] is False
    rig.fail_save = False
    rig.tick(clock.now() + timedelta(minutes=1))
    assert rig.saved and rig.actuator.view()["dhw_switch"]["state_saved"] is True


def test_the_switch_does_not_depend_on_the_plan():
    clock = away_clock()
    rig = Rig(clock, build(clock))
    asyncio.run(rig.actuator.tick(ctx(clock, plan=None)))  # no plan: a vacation hold
    assert rig.ha.dhw_calls() == [("input_boolean", "turn_off", DHW)]


def test_a_missing_helper_waits_and_a_disabled_feature_does_nothing():
    clock = away_clock()
    rig = Rig(clock, build(clock, switch=None))
    rig.tick()
    assert rig.ha.dhw_calls() == []
    off = ClimateActuator(
        settings=ClimateActuationSettings(mode="live"),
        owner_entity=OWNER,
        store=build(clock),
        clock=clock,
        send=Home(build(clock), clock).send,
        vacation=VacationSettings(),
        tz=TZ,
    )
    record = asyncio.run(off.tick(ctx(clock, make_plan(0, t0=clock.now(), valid_minutes=600))))
    assert record["dhw_switch"] is None and off.view()["dhw_switch"] is None
    assert off.snapshot()["dhw_switch_intended"] is None


def test_the_write_payload_is_validated():
    from battery_optimizer.service.climate_actuator import Write
    from battery_optimizer.service.ha_guard import ForbiddenHACallError

    Write("dhw_switch", DHW, "input_boolean", "turn_off", option="off").validate()
    Write("dhw_switch", DHW, "input_boolean", "turn_on", option="on").validate()
    for service, option in (("turn_off", "on"), ("toggle", "off"), ("turn_on", None)):
        with pytest.raises(ForbiddenHACallError):
            Write("dhw_switch", DHW, "input_boolean", service, option=option).validate()


def test_the_metrics_are_prelabelled_and_the_gauges_follow_the_state():
    from prometheus_client import generate_latest

    clock = away_clock()
    rig = Rig(clock, build(clock))
    text = generate_latest(rig.metrics.registry).decode()
    for action in ("off", "on"):
        for result in ("ok", "failed", "dry_run"):
            sample = (
                "battery_optimizer_climate_vacation_dhw_switch_writes_total"
                f'{{action="{action}",result="{result}"}} 0.0'
            )
            assert sample in text
    rig.tick()

    def families():
        return {f.name: f.samples for f in _climate_actuator_families(rig.actuator.snapshot())}

    fam = families()
    intended = {
        s.labels["state"]: s.value
        for s in fam["battery_optimizer_climate_vacation_dhw_switch_intended"]
    }
    assert intended == {"none": 0.0, "off": 1.0, "on": 0.0}
    assert fam["battery_optimizer_climate_vacation_dhw_switch_off_by_optimizer"][0].value == 1.0
    rig.tick(READY)
    fam = families()
    assert fam["battery_optimizer_climate_vacation_dhw_switch_off_by_optimizer"][0].value == 0.0
    # the gauges are absent when the feature is off
    plain = ClimateActuator(
        settings=ClimateActuationSettings(mode="live"),
        owner_entity=OWNER,
        store=build(clock),
        clock=clock,
        send=rig.ha.send,
    )
    assert not any("dhw_switch" in f.name for f in _climate_actuator_families(plain.snapshot()))


def test_the_window_in_the_actuator_is_the_vacation_window_of_the_helpers():
    clock = away_clock()
    rig = Rig(clock, build(clock))
    record = rig.tick()
    assert record["observed"]["vacation"]["ready_at"] == READY.isoformat()


# ---------------------------------------------------------------------------
# Config and persistence
# ---------------------------------------------------------------------------


def test_the_state_file_round_trips_through_the_sink(tmp_path):
    sink = ShadowSink(tmp_path)
    assert sink.load_state("climate_dhw_switch") == (None, None)
    state = DhwSwitchState(True, T.isoformat(), None)
    sink.save_climate_dhw_switch(state.to_json())
    raw, problem = sink.load_state("climate_dhw_switch")
    assert problem is None and DhwSwitchState.from_json(raw) == state
    path = tmp_path / "service" / "v1" / "state" / "climate_dhw_switch.json"
    assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_the_config_parses_validates_and_tracks_the_entity():
    from battery_optimizer.service.config import ClimateShadowSettings, _parse_vacation

    assert _parse_vacation({}).dhw_switch == DhwSwitchSettings(False, DHW, 30)
    assert _parse_vacation({"dhw_switch": {"debounce_minutes": 0}}).dhw_switch.debounce_minutes == 0
    parsed = _parse_vacation({"dhw_switch": {"enabled": True, "entity": "input_boolean.other"}})
    assert parsed.dhw_switch == DhwSwitchSettings(True, "input_boolean.other")
    assert "input_boolean.other" in replace(ClimateShadowSettings(), vacation=parsed).entities()
    assert DHW not in ClimateShadowSettings().entities()  # off by default: not even read
    for raw in (
        {"dhw_switch": {"entity": "switch.appdaemon_dhw_enable"}},
        {"dhw_switch": {"entity": "nonsense"}},
        {"dhw_switch": {"enabled": "yes"}},
        {"dhw_switch": {"unknown": 1}},
        {"dhw_switch": {"debounce_minutes": -1}},
        {"dhw_switch": {"debounce_minutes": 361}},
        {"dhw_switch": {"debounce_minutes": 1.5}},
    ):
        with pytest.raises(ValueError):
            _parse_vacation(raw)


def test_the_committed_config_enables_the_switch_and_the_live_actuator_may_use_it(tmp_path):
    from service_fakes import REPO, write_service_config

    from battery_optimizer.service.config import load_service_config

    committed = load_service_config(REPO / "config" / "service.yaml")
    assert committed.climate_shadow.vacation.dhw_switch == DhwSwitchSettings(True, DHW, 30)
    live = {
        "climate_actuation.mode": "live",
        "climate_shadow.enabled": True,
        "climate_shadow.prior": "abcdef",
    }
    config = load_service_config(write_service_config(tmp_path, **live))
    assert DHW in config.climate_shadow.entities()


@pytest.mark.parametrize(
    "entity",
    [
        "input_boolean.battery_optimizer_live",  # the kill switch
        "input_boolean.appdaemon_climate_enable",  # the legacy toggle
    ],
)
def test_the_switch_cannot_be_an_entity_the_service_reads_as_a_guard(tmp_path, entity):
    from service_fakes import write_service_config

    from battery_optimizer.service.config import load_service_config

    live = {
        "climate_actuation.mode": "live",
        "climate_shadow.enabled": True,
        "climate_shadow.prior": "abcdef",
        "climate_shadow.vacation.dhw_switch.entity": entity,
    }
    with pytest.raises(ValueError, match="already used"):
        load_service_config(write_service_config(tmp_path, **live))


# ---------------------------------------------------------------------------
# The resident service: the real guard, the state file, the records
# ---------------------------------------------------------------------------


def test_the_service_switches_the_helper_through_the_guard_and_keeps_the_state(tmp_path):
    import json

    from service_fakes import ha_state
    from test_climate_actuation_service import LIVE, actuate_tick, build, calls, climate_states
    from test_climate_shadow_service import RUN_AT, run_synced, shutdown

    from battery_optimizer.service.ha_guard import actuation_allowlist

    start, end = RUN_AT - timedelta(hours=5), RUN_AT + timedelta(days=5)
    states = [
        *climate_states(mode="DHW", water=24),
        ha_state(VS.start_entity, local(start), RUN_AT - timedelta(days=1)),
        ha_state(VS.end_entity, local(end), RUN_AT - timedelta(days=1)),
        ha_state(DHW, "on", RUN_AT - timedelta(days=1)),
    ]
    service, server = build(tmp_path, states, **LIVE)
    assert DHW in actuation_allowlist(service.config).input_booleans
    try:
        asyncio.run(run_synced(service, service.run_climate_shadow, actuate_tick(service)))
    finally:
        shutdown(service)
    assert ("input_boolean", "turn_off", DHW) in calls(server)
    assert server.states[DHW]["state"] == "off"
    state_file = tmp_path / "data" / "service" / "v1" / "state" / "climate_dhw_switch.json"
    saved = json.loads(state_file.read_text())
    assert saved["off_by_optimizer"] is True and saved["pending_start"] is None
    rows = list((tmp_path / "data" / "service" / "v1" / "climate_actuation").rglob("*.jsonl"))
    lines = [json.loads(line) for row in rows for line in row.read_text().splitlines()]
    writes = [r for r in lines if r["kind"] == "climate_actuation_write" and r["role"] == DHW_ROLE]
    assert [(w["entity_id"], w["new"], w["result"]) for w in writes] == [(DHW, "off", "ok")]
    assert (
        service.metrics.registry.get_sample_value(
            "battery_optimizer_climate_vacation_dhw_switch_writes_total",
            {"action": "off", "result": "ok"},
        )
        == 1.0
    )
    # the next process picks the state up
    service2, _ = build(tmp_path, states, **LIVE)  # the same data dir
    try:
        assert service2.climate_actuator.dhw_state.off_by_optimizer is True
    finally:
        shutdown(service2)
