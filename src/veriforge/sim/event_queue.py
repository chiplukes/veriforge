"""Shared event queue and coroutine primitives used by all simulation engines."""

from __future__ import annotations

import heapq
from typing import TYPE_CHECKING, NamedTuple

from veriforge.model.expressions import Identifier, Literal

from .executor import DisableBlock, StopExecution
from .value import Value

if TYPE_CHECKING:
    from collections.abc import Generator

    from veriforge.model.behavioral import AlwaysBlock
    from veriforge.model.statements import Statement

__all__ = ["CoroutineMixin", "EventQueueMixin", "SignalDictBase", "TimedEvent"]


class TimedEvent(NamedTuple):  # cm:5a3c7e
    """An event scheduled for a specific simulation time.

    A tuple ordered by ``(time, seq)`` so ``heapq`` compares natively in C;
    ``seq`` is unique per queue, so ``payload`` is never compared and FIFO
    order holds within the same time step.  The ``payload`` field is untyped
    so all engines can reuse this.
    """

    time: int
    seq: int
    payload: object


class EventQueueMixin:  # cm:8b6f1d
    """Mixin providing heapq-based event scheduling.

    Subclasses must initialise ``_event_queue: list[TimedEvent]`` and
    ``_event_seq: int`` (typically in ``__init__``).
    """

    _event_queue: list[TimedEvent]
    _event_seq: int

    def _schedule_event(self, time: int, payload: object) -> None:
        """Schedule an event at the given time."""
        self._event_seq += 1
        heapq.heappush(self._event_queue, TimedEvent(time, self._event_seq, payload))

    def _pop_events_at(self, time: int) -> list[object]:
        """Pop all events at exactly the given time, return payloads."""
        result: list[object] = []
        while self._event_queue and self._event_queue[0].time == time:
            result.append(heapq.heappop(self._event_queue).payload)
        return result


class CoroutineMixin:  # cm:f1d5b8
    """Mixin for coroutine-based timing-control fallback in initial/always blocks.

    Both ``VMScheduler`` and ``CompiledScheduler`` use the reference
    ``StatementExecutor`` to handle ``#delay`` and ``@(event)`` controls.
    The lifecycle is identical: create generator, iterate with ``next()``,
    schedule resume events, and loop on ``StopIteration`` for always blocks.

    Subclass must provide the following attributes (set during ``__init__``):

    - ``_initial_coroutines: dict[int, Generator]``
    - ``_always_timing_coroutines: dict[int, tuple[Generator | None, object]]``
    - ``_coro_waits: dict[tuple[str, int], tuple[dict, dict]]`` (empty): coroutines
      suspended on ``@(...)``/``wait``, see ``_coro_poll_waits``
    - ``_coro_disabled: dict[tuple[str, int], str]`` (empty): coroutines to
      resume out of a block another one disabled, see ``_coro_apply_disables``
    - ``_ref_executor``: reference ``StatementExecutor``
    - ``_ref_ctx``: reference ``EvalContext``
    - ``_event_queue``: from ``EventQueueMixin``
    - ``_schedule_event(time, payload)``: from ``EventQueueMixin``
    - ``_finish_requested: bool``: set when a coroutine runs ``$finish``; the
      scheduler completes the time step (its other events, the delta loop,
      NBAs, ``$monitor``) and then clears the queue and stops, as reference
      and Icarus do (it used to clear the queue at once, dropping the step's
      other events)

    Subclass must implement the following hooks:

    - ``_coro_sync_in(names=None)``: sync engine state → reference context
    - ``_coro_sync_out(names=None)``: sync reference context → engine state
    - ``time`` (property or slot): current simulation time
    - ``read_signal(name) -> Value``: a signal's current value

    The scheduler calls ``_coro_poll_waits()`` after each time step (and after
    start-up): it schedules the coroutines whose ``@(...)``/``wait`` signals
    changed.
    """

    # -- Event waits ------------------------------------------------------
    # A coroutine suspended on `@(posedge clk)`/`@(n)` (or a false `wait`,
    # whose executor loop suspends on the signals the condition reads) used
    # to be stored and never resumed: only a `#delay` scheduled a resume.

    def _coro_read(self, name: str) -> tuple[int, int] | None:
        try:
            value = self.read_signal(name)  # type: ignore[attr-defined]
        except (KeyError, ValueError, AttributeError):
            return None
        return (value.val, value.mask)

    def _coro_suspended(self, kind: str, proc_id: int, suspend: object) -> None:
        """Schedule a suspended coroutine's resume: after its delay, or when
        one of its events fires (``_coro_poll_waits``)."""
        delay = getattr(suspend, "delay", None)
        if delay is not None and delay >= 0:
            self._schedule_event(self.time + delay, (f"{kind}_coro", proc_id))  # type: ignore[attr-defined]
            return
        edges: dict[str, str] = {}
        for edge in getattr(suspend, "events", None) or ():
            signal = getattr(edge, "signal", None)
            name = getattr(signal, "full_name", None) or getattr(signal, "name", None)
            if isinstance(name, str):
                kind_ = getattr(edge, "edge", "level")
                add_edge(edges, name, kind_ if kind_ in ("posedge", "negedge") else "level")
        prev = {name: self._coro_read(name) for name in edges}
        prev = {name: value for name, value in prev.items() if value is not None}
        nets = getattr(self, "_event_nets", None)
        for name in prev.keys() & nets.keys() if nets else ():
            prev[name] = self._coro_event_net_value(name, nets[name], prev[name])
        if prev:
            self._coro_waits[(kind, proc_id)] = ({n: edges[n] for n in prev}, prev)  # type: ignore[attr-defined]

    def _coro_event_net_value(self, name: str, expr: object, now: tuple[int, int]) -> tuple[int, int]:
        """The value of *expr*, event net *name*'s expression
        (`event_net_expressions`), at the net's width; *now*, the net's
        value, if it can't be evaluated."""
        from veriforge.model.expressions import Identifier  # noqa: PLC0415

        from .sv_functions import iter_nodes  # noqa: PLC0415

        names = {n.name for n in iter_nodes(expr, set()) if isinstance(n, Identifier)}
        try:
            width = self.read_signal(name).width  # type: ignore[attr-defined]
            self._coro_sync_in(names)  # type: ignore[attr-defined]
            value = self._ref_evaluator.eval(expr, self._ref_ctx, width=width)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001  (an operand it can't read: keep the net's value)
            return now
        keep = (1 << width) - 1
        return (value.val & keep, value.mask & keep)

    def _coro_poll_waits(self, *, first: bool = False) -> bool:
        """Schedule (at the current time, the next step) each waiting
        coroutine whose event fired since it suspended; True if any did.
        *first*: ahead of the events already queued then -- the start-up's
        wakes, which reference runs in time 0's active region, before an
        initial block's ``#0`` resumes (`start_order`'s guard is set by one)."""
        fired = self._coro_take_fired()
        for event in fired:
            if first:
                self._event_seq += 1  # type: ignore[attr-defined]
                heapq.heappush(self._event_queue, TimedEvent(self.time, self._event_seq - (1 << 62), event))  # type: ignore[attr-defined]
            else:
                self._schedule_event(self.time, event)  # type: ignore[attr-defined]
        return bool(fired)

    def _coro_take_fired(self) -> list[tuple[str, int]]:
        """The resume events of the waiting coroutines whose event fired since
        they suspended, no longer waiting. (The scheduler runs them before
        the step's NBA region, see `_run_deltas_from_events`, or in the next
        step, `_coro_poll_waits`.)"""
        waits = self._coro_waits  # type: ignore[attr-defined]
        if not waits:
            return []
        fired = [key for key, (edges, prev) in waits.items() if self._coro_wait_fired(edges, prev)]
        # (The rest compare against now from here on: `clk` 1 -> 0 -> 1 over
        # two steps is a posedge in the second.)
        for edges, prev in waits.values():
            for name in edges:
                cur = self._coro_read(name)
                if cur is not None:
                    prev[name] = cur
        for key in fired:
            del waits[key]
        return [(f"{key[0]}_coro", key[1]) for key in fired]

    def _coro_wait_fired(self, edges: dict[str, str], prev: dict[str, tuple[int, int]]) -> bool:
        for name, edge in edges.items():
            cur = self._coro_read(name)
            old = prev[name]
            if cur is None or cur == old:
                continue
            if edge == "level":
                return True
            # (IEEE 1364 9.7.2, on bit 0; as reference.)
            if edge_matches(edge, old[0] & 1, old[1] & 1, cur[0] & 1, cur[1] & 1):
                return True
        return False

    def _coro_postponed(self, *, final: bool = False) -> None:
        """The reference executor's postponed region ($monitor, $strobe: see
        `StatementExecutor.postponed`), after the last event of the current
        step: none is queued at this time any more, or *final* ($finish)."""
        ex = self._ref_executor  # type: ignore[attr-defined]
        if ex is None or not ex.has_postponed:
            return
        queue = self._event_queue  # type: ignore[attr-defined]
        if not final and queue and queue[0].time == self.time:  # type: ignore[attr-defined]
            return
        self._coro_sync_in(None)
        ex.postponed()
        self.display_output.extend(ex.display_output)  # type: ignore[attr-defined]
        ex.display_output.clear()

    def _coro_post_resume(self) -> None:
        """Hook called after successful coroutine resume (e.g. VCD wiring). Default no-op."""

    def _coro_flush_nba(self) -> None:
        """Commit pending fallback NBAs before syncing state back to the engine,
        or, while a time step's events run (`_coro_hold_nba`), hold them for
        `_coro_commit_held_nba`."""
        queue = self._ref_executor.nba_queue
        if not queue:
            return
        held = getattr(self, "_coro_held_nba", None)
        if held is not None:
            held.extend(queue)
            queue.clear()
            return
        self._ref_executor.apply_nba(self._ref_ctx)

    def _coro_run_step_events(self, events: list[object], *, keep_nba: bool = False) -> bool:
        """Run a time step's *events* with their NBAs held until all of them
        ran (`_coro_hold_nba`); True if one ran ``$finish``. *keep_nba*: hold
        them still, with any held already, for the step's NBA region (the
        caller's `_coro_commit_held_nba`): a coroutine's `dclk <= 1` used to
        be applied before the native processes its events woke ran, so an
        `@(dclk)` resumed before the logic they feed settled (ivtest
        udp_sched)."""
        finish = False
        if getattr(self, "_coro_held_nba", None) is None:
            self._coro_hold_nba()
        for event in events:
            if self._execute_event(event):  # type: ignore[attr-defined]
                finish = True
        if not keep_nba:
            self._coro_commit_held_nba()
        return finish

    def _coro_hold_nba(self) -> None:
        """Hold the NBAs of coroutines resumed from here on until
        `_coro_commit_held_nba`: the NBA region follows every process the
        step's events wake (IEEE 1364 5.4). Applied at each coroutine's
        suspension, `#2 b <= 9;` in one `initial` was seen by another's
        `#2 $display(b)` on vm and compiled (not on reference or Icarus)."""
        self._coro_held_nba: list | None = []

    def _coro_commit_held_nba(self) -> None:
        """Apply the NBAs held since `_coro_hold_nba`, in order, and stop holding."""
        held = getattr(self, "_coro_held_nba", None)
        self._coro_held_nba = None
        if not held:
            return
        self._coro_sync_in(None)
        self._ref_executor.nba_queue.extend(held)
        self._ref_executor.apply_nba(self._ref_ctx)
        self._coro_sync_out(None)

    def _coro_get_sync_names(self, proc_id: int) -> set[str] | None:
        """Return signal names for targeted sync, or None for full sync. Default: None."""
        return None

    def _coro_get_initial_sync_names(self, proc_id: int) -> set[str] | None:
        """Return signal names for targeted sync of initial blocks, or None for full sync. Default: None."""
        return None

    # -- disable -----------------------------------------------------------

    def _coro_step(self, key: tuple[str, int], coro: Generator) -> object:
        """Run coroutine *key* to its next suspension -- out of the block
        another process disabled, if one did (`_coro_apply_disables`) -- and
        then apply the disables it ran."""
        disabled = self._coro_disabled  # type: ignore[attr-defined]
        try:
            if key in disabled:
                target = disabled.pop(key)
                self._coro_cancel_wakes(key)  # (its wake from `_coro_apply_disables`, if this run came first)
                return coro.throw(DisableBlock(target))
            return next(coro)
        finally:
            if self._ref_executor._disables:  # type: ignore[attr-defined]
                self._coro_apply_disables()

    def _coro_apply_disables(self) -> None:
        """Resume each coroutine a ``disable`` left inside a block it names
        (`StatementExecutor.take_disables`), at this time, out of that block;
        its delay or event wait is cancelled. (As `Scheduler._apply_disables`.)"""
        disabled = self._coro_disabled  # type: ignore[attr-defined]
        for key, target in self._ref_executor.take_disables():  # type: ignore[attr-defined]
            if not isinstance(key, tuple) or key in disabled:
                continue
            self._coro_cancel_wakes(key)
            disabled[key] = target
            self._schedule_event(self.time, (f"{key[0]}_coro", key[1]))  # type: ignore[attr-defined]

    def _coro_cancel_wakes(self, key: tuple[str, int]) -> None:
        self._coro_waits.pop(key, None)  # type: ignore[attr-defined]
        payload = (f"{key[0]}_coro", key[1])
        queue = self._event_queue  # type: ignore[attr-defined]
        if any(event.payload == payload for event in queue):
            queue[:] = [event for event in queue if event.payload != payload]
            heapq.heapify(queue)

    def _run_initial_coro(self, body: object, proc_id: int) -> bool:
        """Start an initial block as a coroutine. Returns True if $finish."""
        names = self._coro_get_initial_sync_names(proc_id)
        self._coro_sync_in(names)
        coro = self._ref_executor.process_coroutine(body, self._ref_ctx, ("initial", proc_id))
        try:
            suspend = self._coro_step(("initial", proc_id), coro)
            self._coro_flush_nba()
            self._coro_sync_out(names)
            self._initial_coroutines[proc_id] = coro
            self._coro_suspended("initial", proc_id, suspend)
        except StopIteration:
            self._coro_flush_nba()
            self._coro_sync_out(names)
            self._coro_post_resume()
        except StopExecution:
            self._coro_flush_nba()
            self._coro_sync_out(names)
            self._coro_post_resume()
            self._finish_requested = True
            return True
        return False

    def _resume_initial_coro(self, proc_id: int) -> bool:
        """Resume a suspended initial block coroutine. Returns True if $finish."""
        coro = self._initial_coroutines.get(proc_id)
        if coro is None:
            return False

        names = self._coro_get_initial_sync_names(proc_id)
        self._coro_sync_in(names)
        try:
            suspend = self._coro_step(("initial", proc_id), coro)
            self._coro_flush_nba()
            self._coro_sync_out(names)
            self._coro_post_resume()
            self._coro_suspended("initial", proc_id, suspend)
        except StopIteration:
            self._coro_flush_nba()
            self._coro_sync_out(names)
            self._coro_post_resume()
            del self._initial_coroutines[proc_id]
        except StopExecution:
            self._coro_flush_nba()
            self._coro_sync_out(names)
            self._coro_post_resume()
            del self._initial_coroutines[proc_id]
            self._finish_requested = True
            return True
        return False

    def _start_always_coro(self, body: object, proc_id: int) -> None:
        """Start an always block with timing as a coroutine."""
        names = self._coro_get_sync_names(proc_id)
        self._coro_sync_in(names)
        coro = self._ref_executor.process_coroutine(body, self._ref_ctx, ("always", proc_id))
        try:
            suspend = self._coro_step(("always", proc_id), coro)
            self._coro_flush_nba()
            self._coro_sync_out(names)
            # (As a resumed initial block's: the vm took what it printed
            # before its first wait only when an iteration ended -- never,
            # for `always begin $display(..); @(posedge clk); end` with no
            # edge; ivtest br991a.)
            self._coro_post_resume()
            self._always_timing_coroutines[proc_id] = (coro, body)
            self._coro_suspended("always", proc_id, suspend)
        except StopIteration:
            self._coro_flush_nba()
            self._coro_sync_out(names)
            self._coro_post_resume()
            self._always_timing_coroutines[proc_id] = (None, body)
            self._schedule_event(self.time, ("always_coro", proc_id))
        except StopExecution:
            self._coro_flush_nba()
            self._coro_sync_out(names)
            self._coro_post_resume()
            self._finish_requested = True

    def _resume_always_coro(self, proc_id: int) -> bool:
        """Resume a suspended always block coroutine. Returns True if $finish.

        If the coroutine completes (StopIteration), a fresh one is created
        because always blocks loop forever.
        """
        entry = self._always_timing_coroutines.get(proc_id)
        if entry is None:
            return False

        coro, body = entry
        names = self._coro_get_sync_names(proc_id)

        if coro is None:
            self._coro_sync_in(names)
            coro = self._ref_executor.process_coroutine(body, self._ref_ctx, ("always", proc_id))
        else:
            self._coro_sync_in(names)

        try:
            suspend = self._coro_step(("always", proc_id), coro)
            self._coro_flush_nba()
            self._coro_sync_out(names)
            self._coro_post_resume()
            self._always_timing_coroutines[proc_id] = (coro, body)
            self._coro_suspended("always", proc_id, suspend)
        except StopIteration:
            self._coro_flush_nba()
            self._coro_sync_out(names)
            self._coro_post_resume()
            self._always_timing_coroutines[proc_id] = (None, body)
            self._schedule_event(self.time, ("always_coro", proc_id))
        except StopExecution:
            self._coro_flush_nba()
            self._coro_sync_out(names)
            self._coro_post_resume()
            del self._always_timing_coroutines[proc_id]
            self._finish_requested = True
            return True
        return False


class SignalDictBase:  # cm:6c4a9f
    """Base class for dict-like wrappers over engine signal storage.

    Subclasses implement three hooks:

    - ``_sig_map() -> dict[str, int]``: return name → signal-id mapping
    - ``_read_sid(sid) -> tuple[int, int, int]``: return ``(val, mask, width)``
    - ``_write_sid(sid, val, mask)``: write a signal by id
    """

    def _sig_map(self) -> dict[str, int]:
        raise NotImplementedError

    def _read_sid(self, sid: int) -> tuple[int, int, int]:
        raise NotImplementedError

    def _write_sid(self, sid: int, val: int, mask: int) -> None:
        raise NotImplementedError

    def get(self, name: str, default=None) -> Value | None:
        sid = self._sig_map().get(name)
        if sid is None:
            return default
        v, m, w = self._read_sid(sid)
        return Value.raw(v, w, m)

    def __getitem__(self, name: str) -> Value:
        v = self.get(name)
        if v is None:
            raise KeyError(name)
        return v

    def __setitem__(self, name: str, value: Value) -> None:
        sid = self._sig_map().get(name)
        if sid is not None:
            self._write_sid(sid, value.val, value.mask)

    def __contains__(self, name: str) -> bool:
        return name in self._sig_map()

    def __iter__(self):
        return iter(self._sig_map())

    def items(self):
        """Yield (name, Value) pairs for all signals."""
        for name, sid in self._sig_map().items():
            v, m, w = self._read_sid(sid)
            yield name, Value.raw(v, w, m)

    def keys(self):
        return self._sig_map().keys()


# cm:9e4b27
def add_edge(edges: dict, key: object, kind: str) -> None:
    """Record that *key* wakes on *kind* (``posedge``/``negedge``/``level``).

    ``@(posedge a or negedge a)`` wakes on either edge of ``a``: the two make
    ``"edge"``. (A map entry per signal kept only the last, so every engine
    woke on the negedges alone.) A level item on the signal wins: any change.
    """
    old = edges.get(key)
    if old is None or old == kind:
        edges[key] = kind
    elif "level" in (old, kind):
        edges[key] = "level"
    else:
        edges[key] = "edge"


def edge_matches(kind: str, old_bit: int, old_x: int, new_bit: int, new_x: int) -> bool:
    """Whether bit 0 going from (*old_bit*, *old_x*) to (*new_bit*, *new_x*)
    is a *kind* edge (IEEE 1364-2005 9.7.2: 0->1, 0->x and x->1 are
    posedges; 1->0, 1->x and x->0 negedges; ``"edge"`` is either)."""
    if kind in ("posedge", "edge") and (
        (not new_x and new_bit and (old_x or not old_bit)) or (new_x and not old_x and not old_bit)
    ):
        return True
    return kind in ("negedge", "edge") and bool(
        (not new_x and not new_bit and (old_x or old_bit)) or (new_x and not old_x and old_bit)
    )


# cm:c58e21
def reference_always_body(block: AlwaysBlock) -> Statement:
    """The body of an untimed always block run by the reference executor as a
    coroutine (vm and compiled, for a system task they have no code for),
    waiting on its sensitivity.

    A coroutine runs the body alone (a timed always block's waits are in it),
    so an untimed block falling back for a system task gets its event control
    back: `@(list) body`, `@*` as a list of every signal it reads, and an
    `always_comb` running once at time 0 first (IEEE 1800-2017 9.2.2.2.2).
    """
    from veriforge.model.behavioral import SensitivityType  # noqa: PLC0415
    from veriforge.model.statements import EventControl, SensitivityEdge, SeqBlock, WaitStatement  # noqa: PLC0415

    from .scheduler import _always_sensitivity  # noqa: PLC0415

    if block.sensitivity_type != SensitivityType.COMBINATIONAL and block.sensitivity_list:
        return EventControl(list(block.sensitivity_list), block.body)
    reads, _ = _always_sensitivity(block)
    events = [SensitivityEdge("level", Identifier(name)) for name in sorted(reads)]
    wait = EventControl(events, None) if events else WaitStatement(Literal(0, width=1), None)  # (never wakes)
    if block.keyword == "always_comb":
        return SeqBlock([block.body, wait])
    return EventControl(events, block.body) if events else wait


# cm:7b3e0d
def timed_always_body(block: AlwaysBlock) -> Statement:
    """What a coroutine runs for an always block whose body has a delay or an
    event control: the body, after the block's own event control when it has
    an explicit one (``always @(posedge clk) begin #1; ... end`` runs
    ``@(posedge clk) begin #1; ... end`` forever).

    Every engine used to run such a body alone -- on vm and compiled from
    time 0, on reference after the first edge -- so it repeated after its
    delay without waiting for the next edge (ivtest mem1: one line per time
    unit, not per clock). ``@*`` can't be told from a plain ``always`` in the
    model (both have an empty sensitivity list), so a timed ``@*`` body still
    runs alone.
    """
    from veriforge.model.statements import EventControl  # noqa: PLC0415

    if block.sensitivity_list:
        return EventControl(list(block.sensitivity_list), block.body)
    return block.body
