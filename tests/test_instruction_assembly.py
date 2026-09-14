"""Status-context's public ``context.instructions.v1`` producer contract."""

from __future__ import annotations

import asyncio
import datetime as dt
import importlib
import os
import sys
from typing import Any
from unittest.mock import patch

import pytest

from amplifier_module_hooks_status_context import StatusContextHook


def _load_context_simple():
    """Load the real context seam only when the DTU explicitly provides it."""
    source = os.environ.get("AMPLIFIER_CONTEXT_SIMPLE_TEST_SOURCE")
    if not source:
        pytest.skip("AMPLIFIER_CONTEXT_SIMPLE_TEST_SOURCE is not configured")
    sys.path.insert(0, source)
    try:
        context_module = importlib.import_module("amplifier_module_context_simple")
        instructions = importlib.import_module(
            "amplifier_module_context_simple.instructions"
        )
    finally:
        sys.path.remove(source)
    return context_module.SimpleContextManager, instructions.InstructionAssembly


def _run_async(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class FakeLease:
    def __init__(self) -> None:
        self.route = "pending"
        self.closed = False

    def close(self) -> None:
        self.closed = True


class FakeAssembly:
    """The public producer surface: register(source_id, callback) -> lease."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.lease = FakeLease()

    def register(self, source_id: str, callback: Any) -> FakeLease:
        self.calls.append((source_id, callback))
        return self.lease


class FakeHooks:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any, int, str]] = []

    def register(self, event: str, callback: Any, *, priority: int, name: str) -> None:
        self.calls.append((event, callback, priority, name))


class FakeContext:
    def __init__(self, base_prompt: str = "BASE SYSTEM PROMPT") -> None:
        async def base() -> str:
            return base_prompt

        self._system_prompt_factory = base

    async def set_system_prompt_factory(self, factory: Any) -> None:
        self._system_prompt_factory = factory


class FakeCoordinator:
    def __init__(self, assembly: FakeAssembly | None, context: Any = None) -> None:
        self._assembly = assembly
        self._context = context
        self.session_id = "test-session"
        self.parent_id = None

    def get_capability(self, name: str) -> Any:
        return self._assembly if name == "context.instructions.v1" else None

    def get(self, name: str) -> Any:
        return self._context if name == "context" else None

    async def process_hook_result(self, result: Any, **_kwargs: Any) -> Any:
        """Identity admission matching the minimal real-context contract."""
        return result


def _snapshot(assembly: FakeAssembly) -> list[dict[str, str]]:
    _, callback = assembly.calls[0]
    return callback({"request_id": "request"})


def test_v1_registers_before_requests_and_refreshes_three_request_snapshots():
    assembly = FakeAssembly()
    coordinator = FakeCoordinator(assembly)
    hook = StatusContextHook(
        coordinator, {"working_dir": ".", "include_datetime": True}
    )
    hooks = FakeHooks()
    hook.register(hooks)

    assert [source for source, _ in assembly.calls] == ["hooks-status-context"]
    assert len(hooks.calls) == 1

    assembly.lease.route = "v1"
    dates = [
        dt.datetime(2026, 9, 13, 10, 0, 0),
        dt.datetime(2026, 9, 13, 10, 0, 1),
        dt.datetime(2026, 9, 13, 10, 0, 2),
    ]
    with (
        patch.object(hook, "_run_git") as run_git,
        patch("amplifier_module_hooks_status_context.datetime") as mocked_datetime,
    ):
        # Initial repo detection, then current branch/main/status/log for
        # every provider request. There is deliberately no initial git
        # snapshot cached into the head record.
        run_git.side_effect = [
            ".git",
            "main",
            "main-tip",
            "M  first.py",
            "first commit",
            "feature/next",
            "main-tip",
            "M  second.py",
            "second commit",
            "feature/final",
            "main-tip",
            "M  third.py",
            "third commit",
        ]
        mocked_datetime.now.side_effect = dates

        results = []
        snapshots = []
        for _ in range(3):
            results.append(_run_async(hook.on_provider_request("provider:request", {})))
            snapshots.append(_snapshot(assembly))

    assert [result.action for result in results] == ["continue", "continue", "continue"]
    assert all(result.context_injection is None for result in results)
    assert [item["placement"] for item in snapshots[0]] == ["head", "before_human"]
    assert snapshots[0][0]["authority"] == "authoritative"
    assert snapshots[0][1]["authority"] == "advisory"

    stable_heads = [snapshot[0]["content"] for snapshot in snapshots]
    assert stable_heads[0] == stable_heads[1] == stable_heads[2]
    assert "first.py" not in stable_heads[0]
    assert "gitStatus:" not in stable_heads[0]
    assert "Current branch:" not in stable_heads[0]
    assert "Today's date:" not in stable_heads[0]

    current = [snapshot[1]["content"] for snapshot in snapshots]
    assert "first.py" in current[0]
    assert "second.py" in current[1]
    assert "third.py" in current[2]
    assert "Current branch: main" in current[0]
    assert "Current branch: feature/next" in current[1]
    assert "Current branch: feature/final" in current[2]
    assert "10:00:00" in current[0]
    assert "10:00:01" in current[1]
    assert "10:00:02" in current[2]
    assert "snapshot in time" not in current[0]
    assert run_git.call_count == 13
    assert len(assembly.calls) == 1

    snapshots[0][0]["content"] = "caller mutation"
    assert _snapshot(assembly)[0]["content"] == stable_heads[0]


def test_pending_factory_stops_only_its_own_legacy_block_when_v1_activates():
    assembly = FakeAssembly()
    context = FakeContext("BASE SYSTEM PROMPT\nPEER SYSTEM BLOCK")
    hook = StatusContextHook(
        FakeCoordinator(assembly, context), {"working_dir": ".", "include_git": False}
    )
    hook.register(FakeHooks())

    # Pending retains legacy prefix behavior and installs its wrapper.
    pending = _run_async(hook.on_provider_request("provider:request", {}))
    assert pending.action == "inject_context"
    assert "hooks-status-context" in _run_async(context._system_prompt_factory())

    assembly.lease.route = "v1"
    active = _run_async(hook.on_provider_request("provider:request", {}))
    assert active.action == "continue"
    assert _run_async(context._system_prompt_factory()) == "BASE SYSTEM PROMPT\nPEER SYSTEM BLOCK"
    records = _snapshot(assembly)
    assert len(records) == 2
    assert all("hooks-status-context" in record["content"] for record in records)


def test_missing_v1_capability_keeps_legacy_injection_behavior():
    context = FakeContext()
    hook = StatusContextHook(
        FakeCoordinator(None, context), {"working_dir": ".", "include_git": False}
    )
    hook.register(FakeHooks())

    result = _run_async(hook.on_provider_request("provider:request", {}))

    assert result.action == "inject_context"
    assert result.context_injection is not None
    assert "Today's date:" in result.context_injection
    assert "hooks-status-context" in _run_async(context._system_prompt_factory())


def test_v1_refresh_failure_clears_old_dynamic_state_and_fails_snapshot():
    assembly = FakeAssembly()
    hook = StatusContextHook(FakeCoordinator(assembly), {"working_dir": "."})
    hook.register(FakeHooks())
    assembly.lease.route = "v1"

    with patch.object(
        hook, "_run_git", side_effect=[".git", "main", "main-tip", "", "commit"]
    ):
        _run_async(hook.on_provider_request("provider:request", {}))
    first_dynamic = _snapshot(assembly)[1]["content"]

    with patch.object(hook, "_run_git", side_effect=["main", "main-tip", None]):
        with pytest.raises(RuntimeError, match="could not refresh git status"):
            _run_async(hook.on_provider_request("provider:request", {}))
    with pytest.raises(RuntimeError, match="refresh failed"):
        _snapshot(assembly)
    assert hook._v1_dynamic_rendered is None
    assert first_dynamic != ""


def test_v1_cleanup_closes_only_its_registration_and_instances_do_not_share_state():
    first = FakeAssembly()
    second = FakeAssembly()
    hook_a = StatusContextHook(FakeCoordinator(first), {"working_dir": "."})
    hook_b = StatusContextHook(FakeCoordinator(second), {"working_dir": "."})
    hook_a.register(FakeHooks())
    hook_b.register(FakeHooks())

    hook_a.cleanup()

    assert first.lease.closed is True
    assert second.lease.closed is False
    assert hook_a._instruction_lease is None
    assert hook_b._instruction_lease is second.lease


@pytest.mark.asyncio
async def test_real_context_emits_authoritative_head_and_advisory_dynamic_record() -> None:
    """The real assembly retains status authority through a v1-capable provider."""
    SimpleContextManager, InstructionAssembly = _load_context_simple()

    class V1Provider:
        instruction_layout_version = 1
        instruction_layout_authority_v1 = True

    coordinator = FakeCoordinator(None)
    context = SimpleContextManager(compaction_notice_enabled=False)
    assembly = InstructionAssembly(context, coordinator, session_id="status-real")
    context._instruction_assembly = assembly
    coordinator._assembly = assembly
    hook = StatusContextHook(
        coordinator, {"working_dir": ".", "include_git": False}
    )
    hook.register(FakeHooks())

    with assembly.input_scope("human", "human-1"):
        await context.add_message({"role": "user", "content": "current task"})
    anchor = context.messages[-1]["metadata"]["amplifier:input"]
    async with assembly.turn("turn-1", anchor):
        async with assembly.request(
            {
                "turn_id": "turn-1",
                "request_id": "request-1",
                "llm_step_id": "step-1",
                "input_anchor": anchor,
                "tail_anchor": None,
                "completed_batches": [],
            },
            V1Provider(),
        ):
            assert (
                await hook.on_provider_request("provider:request", {})
            ).action == "continue"
            rendered = await context.get_messages_for_request()

    status_records = [
        message["metadata"]["amplifier:instruction"]
        for message in rendered
        if "hooks-status-context" in message.get("content", "")
    ]
    assert [(record["placement"], record["authority"]) for record in status_records] == [
        ("head", "authoritative"),
        ("before_human", "advisory"),
    ]