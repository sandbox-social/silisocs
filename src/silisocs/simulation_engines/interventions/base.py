"""The intervention mechanism: the handler contract, its fire-time context, the
kind registry, and the target helpers custom handlers share.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar, TypeVar

from silisocs.runtime.types import require_committed
from silisocs.simulation_engines.runtime_base import set_gm_episode_index


@dataclass(frozen=True)
class InterventionContext:
    """Live runtime handed to a handler at fire time (single-threaded boundary)."""

    engine: Any
    game_masters: Sequence[Any]
    agents: Sequence[Any]
    sim_roles: Mapping[str, str]
    step: int
    # Config path of the action being applied (``interventions[i].actions[j]``), so a
    # handler's build errors name the intervention that caused them.
    config_path: str = "interventions"

    def stamp_episode(self, game_master: Any) -> None:
        """Stamp this intervention's step on the GM's recorder.

        Interventions fire BEFORE ``run_step`` stamps the episode index, so a
        handler that records events (directly or via ``resolve_action``) must
        stamp first — otherwise its rows land under the previous step's index (or
        step 0 on resume). Same as the engine's per-step stamping.
        """
        set_gm_episode_index(game_master, self.step)

    def resolve_action(self, game_master: Any, agent_name: str, output: Any) -> str:
        """Resolve an injected action through the GM's resolve pipeline at this step.

        The resolve component is the generic action seam agents themselves speak
        (catalog validation + runtime actor injection), so injections reuse it
        rather than calling backend methods; the episode index is stamped first.
        An action the backend rejects (unknown action, bad argument, flow filter)
        raises: the intervention did not happen, and no agent saw the refusal.
        """
        self.stamp_episode(game_master)
        report = game_master.resolve_action(agent_name, output)
        require_committed(report, what=f"{self.config_path} ({agent_name!r} at step {self.step})")
        return report


class InterventionHandler(ABC):
    """One action kind. Stateless: the action config is passed to each method."""

    kind: ClassVar[str]
    persistent: ClassVar[bool]
    # Action keys this kind reads besides ``kind`` (and ``class_path``/``params`` for
    # ``kind: custom``, and the ``agent_keys``/``account_keys`` below). Any other key fails the parse,
    # so a misspelled key is never silently ignored.
    allowed_keys: ClassVar[frozenset[str]] = frozenset()
    # Action keys naming agents (a name or a list of names); checked against the
    # live roster before the run's first step, so a misspelled name fails loudly.
    agent_keys: ClassVar[tuple[str, ...]] = ()
    # Action keys naming an account that need not be an agent: a name no agent has
    # is legal, so it is warned about (a likely typo) instead of refused.
    account_keys: ClassVar[tuple[str, ...]] = ()
    # Keys this kind no longer takes, each mapped to its migration hint: the parser
    # refuses them with that hint instead of the generic unknown-key error.
    retired_keys: ClassVar[Mapping[str, str]] = {}
    # Whether applying this kind can change which components a game master has
    # (``swap_component``): that game master's later actions are then checked when
    # they fire, not before the run's first step (see ``check``).
    rebuilds_components: ClassVar[bool] = False

    def validate(
        self,
        action: Mapping[str, Any],
        *,
        gm_names: Collection[str],
        flow_names: Collection[str] = (),
    ) -> None:
        """Raise ``ValueError`` on a malformed action config. Default: no-op."""

    def check(self, action: Mapping[str, Any], ctx: InterventionContext) -> None:
        """Raise if ``action`` cannot apply to the live run. Default: no-op.

        Called once before the run's first step (and before a resume replays
        persistent actions), with ``ctx.step`` the action's ``at_step``, so a bad
        value fails at startup instead of when it fires; a live request (and its
        replay from the run's record) is checked when it is applied instead. It
        must change nothing.
        """

    @abstractmethod
    def apply(self, action: Mapping[str, Any], ctx: InterventionContext) -> None:
        """Apply the action to live runtime state."""

    def turn_policy_slot(self, action: Mapping[str, Any], gm_name: str) -> Any:
        """The turn-policy slot this action may install on ``gm_name``, or None.

        Construction asks every scheduled action so a policy that ends turns on the
        FINISHED control action keeps it in the catalog of each GM it can drive.
        """
        del action, gm_name
        return None


_HANDLERS: dict[str, InterventionHandler] = {}
_H = TypeVar("_H", bound=type[InterventionHandler])


def register_intervention(handler_cls: _H) -> _H:
    """Register a handler class under its ``kind`` (a class decorator).

    Built-in kinds register this way where they are defined; a project kind can
    too (imported before the run, e.g. via ``plugins:``), or stay unregistered and
    be selected per action with ``kind: custom`` + ``class_path``.
    """
    kind = str(getattr(handler_cls, "kind", "") or "").strip()
    if not kind or kind == "custom":
        raise ValueError(f"{handler_cls.__name__} needs a 'kind' other than 'custom'.")
    existing = _HANDLERS.get(kind)
    if existing is not None and type(existing) is not handler_cls:
        raise ValueError(
            f"Intervention kind {kind!r} is already registered by {type(existing).__name__}."
        )
    _HANDLERS[kind] = handler_cls()
    return handler_cls


def registered_intervention_kinds() -> list[str]:
    """The registered intervention kinds, sorted."""
    return sorted(_HANDLERS)


def registered_handler(kind: str) -> InterventionHandler | None:
    """The registered handler for ``kind``, or None."""
    return _HANDLERS.get(kind)


def resolve_gm(action: Mapping[str, Any], ctx: InterventionContext) -> Any:
    name = action.get("gm")
    gms = list(ctx.game_masters)
    if name is None:
        if len(gms) != 1:
            raise ValueError(
                f"intervention needs an explicit 'gm' name ({len(gms)} game masters present)."
            )
        return gms[0]
    for gm in gms:
        if str(getattr(gm, "name", "")) == str(name):
            return gm
    raise ValueError(f"intervention references unknown game master '{name}'.")


def validate_gm_target(action: Mapping[str, Any], gm_names: Collection[str]) -> None:
    if not gm_names:
        return  # GM names not declared in config; deferred to fire-time resolution.
    name = action.get("gm")
    if name is None:
        if len(gm_names) != 1:
            raise ValueError(
                f"this intervention needs an explicit 'gm' (declared: {sorted(gm_names)})."
            )
    elif str(name) not in gm_names:
        raise ValueError(
            f"intervention references unknown game master '{name}' (declared: {sorted(gm_names)})."
        )


def validate_flow_target(action: Mapping[str, Any], flow_names: Collection[str]) -> None:
    if not flow_names:
        return  # Flow names not declared in config; deferred to fire-time resolution.
    flow = action.get("flow")
    if flow is not None and str(flow).strip() not in flow_names:
        raise ValueError(
            f"intervention references unknown flow '{flow}' (declared: {sorted(flow_names)})."
        )


def require_name_list(action: Mapping[str, Any], key: str, kind: str) -> None:
    value = action.get(key)
    if not isinstance(value, (list, tuple)) or not value or not all(str(v).strip() for v in value):
        raise ValueError(f"{kind} requires a non-empty '{key}' list of agent names.")


def apply_component_params(
    gm: Any, params: Mapping[str, Any], *, kind: str, backend: Any = None, dry_run: bool = False
) -> set[str]:
    """Retune ``gm``'s components through its ``set_component_params`` seam.

    ``backend`` (a name) limits it to the components running on that backend;
    ``dry_run`` only checks the values and returns the names that would apply.
    """
    set_component_params = getattr(gm, "set_component_params", None)
    if not callable(set_component_params):
        raise ValueError(
            f"{kind}: game master '{getattr(gm, 'name', '')}' does not support runtime "
            "component retuning (no set_component_params method)."
        )
    options: dict[str, Any] = {"dry_run": True} if dry_run else {}
    if backend:
        options["backend"] = str(backend)
    return set(set_component_params(dict(params), **options))


def step_strategy_setter(ctx: InterventionContext, name: str, *, kind: str, needs: str) -> Any:
    """The active step strategy's ``name`` setter, or a clear error naming what is needed."""
    strategy = getattr(ctx.engine, "step_strategy", None)
    setter = getattr(strategy, name, None)
    if not callable(setter):
        raise ValueError(
            f"{kind}: the active step strategy '{getattr(strategy, 'name', '?')}' has no "
            f"{name}() ({needs}); a custom step strategy opts in by defining it."
        )
    return setter
