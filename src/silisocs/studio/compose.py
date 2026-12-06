"""Projecting composer fields out of, and writing them back into, YAML documents.

Reading a field value and writing one both have to agree on which document in a
scenario's Hydra group layout owns a dotted key, which is what
:func:`_group_file` decides for both directions.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import yaml

from silisocs.studio.form_schema import FormSchema, form_schema
from silisocs.studio.scenario_repository import ensure_package_directive, leading_comment_block

_GROUP_FILES = {
    "world": "world/default.yaml",
    "agents": "agents/default.yaml",
    "sim": "sim.yaml",
    "env": "env.yaml",
    "eval": "eval.yaml",
}


def _group_file(group: str, available: Sequence[str]) -> str | None:
    """The document a composer field's group reads from and writes to.

    A scenario may name its group files after itself (``world/resource_market.yaml``,
    selected with ``world=resource_market``) instead of shipping the default
    variant. Writing to the fixed default name would add a SECOND option to the
    same Hydra group and silently change which one a run composes, so a lone
    variant is the target when the default is absent.
    """
    default = _GROUP_FILES.get(group)
    if default is None or "/" not in default or default in set(available):
        return default
    variants = sorted(
        name
        for name in available
        if name.startswith(f"{group}/") and name.endswith(".yaml") and name.count("/") == 1
    )
    return variants[0] if len(variants) == 1 else default


def _mapping_documents(files: dict[str, str]) -> dict[str, Any]:
    """Parse every document, refusing one that is not a YAML mapping.

    A scenario document is always a mapping of config keys. A scalar or list
    document (``sim.yaml`` holding a bare ``gpt-4o-mini``) is a typo the author
    has to see: writing into it is impossible, so it is named here rather than
    surfacing as an ``AttributeError`` from the middle of the write.
    """
    documents: dict[str, Any] = {}
    for name, text in files.items():
        document = yaml.safe_load(text) or {}
        if not isinstance(document, dict):
            raise ValueError(
                f"{name} must contain a YAML mapping of config keys, "
                f"not a bare {type(document).__name__}"
            )
        documents[name] = document
    return documents


def field_values(files: dict[str, str], schema: FormSchema | None = None) -> dict[str, Any]:
    """Project known schema fields from YAML documents without altering unknown keys."""
    documents = {name: yaml.safe_load(text) or {} for name, text in files.items()}
    values: dict[str, Any] = {}
    names = list(files)
    for item in (schema or form_schema()).fields:
        group, *parts = item.key.split(".")
        value: Any = documents.get(_group_file(group, names) or "", {})
        for part in parts:
            if not isinstance(value, dict) or part not in value:
                value = None
                break
            value = value[part]
        values[item.key] = value
    return values


# The generic component pipeline a non-social backend needs is the runtime's
# (``generic_component_defaults``), written into a scenario's env.yaml whenever the
# composer points it at one. ``params: null`` rather than ``{}`` is load-bearing: a
# scenario env.yaml is MERGED over the default (social) env group, and
# OmegaConf.merge cannot clear sibling keys — an empty mapping leaves the social
# params (graph, recsys, timeline) in place, and the generic component then rejects
# them as unsupported. Null replaces the node.
def _generic_components_block(tool_calling_mode: Any) -> dict[str, Any]:
    from silisocs.environments.gm.components.factory import (  # noqa: PLC0415
        generic_component_defaults,
    )

    slots = generic_component_defaults(tool_calling_mode=str(tool_calling_mode or ""))
    return {
        role: {"built_in": built_in, "class_path": None, "params": None}
        for role, built_in in slots.items()
    }


def _is_generated_component_slot(slot: Any) -> bool:
    """True only for a slot this composer wrote itself (the bare generic block).

    ``_generic_components_block`` emits exactly ``{built_in, class_path: None,
    params: None}``. Matching that precise shape distinguishes the composer's own
    output from a user-authored slot carrying params or a class_path, so
    re-deriving components on a backend-type change never clobbers hand config.
    """
    return (
        isinstance(slot, dict)
        and set(slot) == {"built_in", "class_path", "params"}
        and slot.get("class_path") is None
        and slot.get("params") is None
    )


def _gm_components(env: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return ``env.gm`` and ``env.gm.components``, creating either as a mapping.

    A draft may carry ``gm``/``components`` as null or a non-mapping (e.g.
    ``gm: {components: null}``); coercing before mutating means a hand-written
    scalar never surfaces as an unhandled AttributeError.
    """
    gm = env.get("gm")
    if not isinstance(gm, dict):
        gm = {}
        env["gm"] = gm
    components = gm.get("components")
    if not isinstance(components, dict):
        components = {}
        gm["components"] = components
    return gm, components


# The lifecycle roles that must reach every one of several backends: a social
# backend's part is the default env group's own slot, any other's names only it.
_LIFECYCLE_ROLES = ("initialize", "observe", "update")


def _backend_parts(slot: Any) -> list[dict[str, Any]] | None:
    """The parts of a compose shaped like this composer's, else ``None``.

    That shape is the exact slot keys the composer writes and one part per
    distinct backend name; a part naming no backend (it runs on all of them) or a
    backend twice means the slot was written by hand.
    """
    if not (
        isinstance(slot, dict)
        and set(slot) == {"built_in", "class_path", "params"}
        and slot.get("built_in") == "compose"
        and slot.get("class_path") is None
        and isinstance(slot.get("params"), dict)
        and set(slot["params"]) == {"parts"}
        and isinstance(slot["params"]["parts"], list)
    ):
        return None
    parts = slot["params"]["parts"]
    names = [part.get("backend") if isinstance(part, dict) else None for part in parts]
    if not all(isinstance(name, str) and name for name in names) or len(set(names)) < len(names):
        return None
    return parts


def _is_default_part(role: str, part: dict[str, Any]) -> bool:
    """True for a part exactly as this composer writes it, for any backend class."""
    name = part["backend"]
    social = _social_part(role, name, recsys=False)
    return part in ({"backend": name}, social, _social_part(role, name, recsys=True))


def _is_generated_compose(slot: Any, role: str) -> bool:
    """True only for a per-backend compose whose every part is the composer's own."""
    parts = _backend_parts(slot)
    return parts is not None and all(_is_default_part(role, part) for part in parts)


def _is_generated(slot: Any, role: str) -> bool:
    return _is_generated_component_slot(slot) or _is_generated_compose(slot, role)


def _social_part(role: str, name: str, *, recsys: bool) -> dict[str, Any]:
    """A social backend's compose part for ``role``: the default env group's slot.

    ``recsys`` says whether the backend supports the default env group's
    recommender, which the update part then names.
    """
    base = _packaged_env_component(role)
    part: dict[str, Any] = {"backend": name, "built_in": base.get("built_in")}
    params = dict(base.get("params") or {})
    if role == "initialize" and params.get("graph"):
        part["params"] = {"graph": params["graph"]}
    default_recsys = params.get("default_recsys_type") if role == "update" else None
    if default_recsys and recsys:
        part["params"] = {"default_recsys_type": default_recsys}
    return part


def _member_part(role: str, name: str, cls: Any) -> dict[str, Any]:
    """The part this composer writes for backend ``name`` (class ``cls``) in ``role``."""
    from silisocs.environments.backends.social.app import SocialBackendApp  # noqa: PLC0415

    if cls is None or not issubclass(cls, SocialBackendApp):
        return {"backend": name}
    recsys = (_packaged_env_component("update").get("params") or {}).get("default_recsys_type")
    return _social_part(role, name, recsys=bool(recsys) and recsys in cls.supported_recsys_types())


def _lifecycle_slot(
    role: str, existing: Any, members: list[tuple[str, str, Any]], neutral: dict[str, Any]
) -> dict[str, Any]:
    """The ``role`` slot reaching every member, merged by backend name with ``existing``.

    A part the user changed (anything but exactly what this composer writes) is
    kept as it is, in its place; a removed backend's part goes, a new backend's is
    appended, and a composer default is rewritten for the member's current class.
    Without hand-set parts and without a social member, the neutral default fits.
    """
    fresh = {name: _member_part(role, name, cls) for name, _, cls in members}
    current = [part for part in _backend_parts(existing) or [] if part["backend"] in fresh]
    kept = {part["backend"]: part for part in current if not _is_default_part(role, part)}
    order = [part["backend"] for part in current]
    order += [name for name in fresh if name not in order]
    parts = [kept.get(name, fresh[name]) for name in order]
    if all(part == {"backend": part["backend"]} for part in parts):
        return neutral
    return {"built_in": "compose", "class_path": None, "params": {"parts": parts}}


def _packaged_env_component(role: str) -> dict[str, Any]:
    """The default env group's slot for ``role`` (what a scenario's env.yaml merges onto)."""
    from importlib.resources import files  # noqa: PLC0415

    conf = files("silisocs") / "conf"
    defaults = (yaml.safe_load((conf / "experiment.yaml").read_text()) or {}).get("defaults")
    group = next(item["env"] for item in defaults or [] if isinstance(item, dict) and "env" in item)
    env = yaml.safe_load((conf / "env" / f"{group}.yaml").read_text())
    slot = (((env or {}).get("gm") or {}).get("components") or {}).get(role)
    return slot if isinstance(slot, dict) else {}


def _reclaim_generated_components(gm: dict[str, Any], components: dict[str, Any]) -> None:
    """Drop the generic block this composer wrote once a social backend is back.

    The social env group already supplies these; reclaim only the generic block
    this composer previously wrote, never a user-authored slot.
    """
    for role in _generic_components_block(None):
        if _is_generated(components.get(role), role):
            components.pop(role, None)
    if not components:
        gm.pop("components", None)


def _fill_generic_components(
    documents: dict[str, Any],
    components: dict[str, Any],
    touched: set[str],
) -> None:
    """Give a non-social backend the generic components and ``generic`` action mode."""
    _, sim, tool_calling = _sim_tool_calling(documents)
    # Fill only slots that are absent or hold our own prior generic block;
    # never overwrite a slot the user customized with params or a class_path.
    for role, slot in _generic_components_block(tool_calling).items():
        if role not in components or _is_generated(components.get(role), role):
            components[role] = slot
    # The social group's prompt text is written for a timeline; a generic
    # backend describes itself through its own action catalog instead (and the
    # resolve chosen above is the generic-mode one).
    # Here the composer replaced the social prompt component itself, so the
    # social group's mode goes with it.
    if isinstance(sim, dict) and sim.get("action_mode") != "generic":
        sim["action_mode"] = "generic"
        touched.add(_group_file("sim", list(documents)) or "sim.yaml")


def _default_action_mode(documents: dict[str, Any], touched: set[str]) -> None:
    """Write ``action_mode: generic`` unless the draft sets an action mode itself.

    For a list of backends: an explicit value is the author's, and one a game
    master cannot run with is for preflight / the runtime to report.
    """
    sim_file = _group_file("sim", list(documents)) or "sim.yaml"
    sim = documents.get(sim_file)
    if not isinstance(sim, dict):
        sim = documents[sim_file] = {}
    if sim.get("action_mode") in (None, ""):
        sim["action_mode"] = "generic"
        touched.add(sim_file)


def _sim_tool_calling(documents: dict[str, Any]) -> tuple[str, Any, str]:
    """The sim document, and the tool-calling mode a run of the draft gets.

    A draft that sets no mode runs with the packaged default (``sim/base.yaml``),
    so the resolve written for it must consume tool calls too.
    """
    sim_file = _group_file("sim", list(documents)) or "sim.yaml"
    sim = documents.get(sim_file)
    tool_calling = ((sim or {}).get("tool_calling") or {}).get("mode") if sim else None
    return sim_file, sim, str(tool_calling or _packaged_tool_calling_mode())


def _packaged_tool_calling_mode() -> str:
    from importlib.resources import files  # noqa: PLC0415

    base = yaml.safe_load((files("silisocs") / "conf" / "sim" / "base.yaml").read_text())
    return str(((base or {}).get("tool_calling") or {}).get("mode") or "none")


def _apply_backends_component_defaults(documents: dict[str, Any], touched: set[str]) -> None:
    """Keep a draft's GM components valid for the several backends it lists.

    The default (social) env group's components run on one backend, and an
    ``initialize`` / ``observe`` / ``update`` slot must reach every backend. With a
    social backend among them, each of those slots becomes a ``compose`` with one
    part per backend — a social backend its social built-in, any other its own
    hooks; without one, each gets its backend-neutral default. ``env.gm.backend`` is
    cleared, and emptying ``env.gm.backends`` restores the single backend. Like a
    backend-type edit, only slots this composer wrote (or inherited ones) change;
    in a per-backend compose that is merged by backend name, so a part the user
    changed survives an edit of the list (see :func:`_lifecycle_slot`).
    """
    from silisocs.studio.form_providers import configured_backends  # noqa: PLC0415

    env_file = _group_file("env", list(documents)) or "env.yaml"
    env = documents.get(env_file)
    if not isinstance(env, dict):
        return
    gm, components = _gm_components(env)
    touched.add(env_file)
    if not gm.get("backends"):
        gm.pop("backends", None)
        if "backend" in gm and gm["backend"] is None:
            gm.pop("backend")
        _reclaim_generated_components(gm, components)
        _apply_backend_component_defaults(documents, touched)
        return
    gm["backend"] = None
    files = {
        name: yaml.safe_dump(document, sort_keys=False) for name, document in documents.items()
    }
    members = configured_backends(files)
    _, _, tool_calling = _sim_tool_calling(documents)
    for role, neutral in _generic_components_block(tool_calling).items():
        existing, lifecycle = components.get(role), role in _LIFECYCLE_ROLES
        if lifecycle and _backend_parts(existing) is not None:
            components[role] = _lifecycle_slot(role, existing, members, neutral)
        elif role not in components or _is_generated_component_slot(existing):
            components[role] = (
                _lifecycle_slot(role, None, members, neutral) if lifecycle else neutral
            )
    # No social prompt fits several backends: they describe themselves (the
    # generic catalog in text; the tool schemas with tool calling).
    _default_action_mode(documents, touched)


def _apply_backend_component_defaults(documents: dict[str, Any], touched: set[str]) -> None:
    """Keep a draft's GM components compatible with the backend it selects.

    The composer's scenario runs against the default (social) env group, whose
    components call SocialBackendApp-only methods. Selecting a non-social backend
    without replacing them produces a scenario that composes cleanly and then
    fails at run time, so the components a backend needs follow the backend.

    Only ever run when the backend *type/class* changes (the caller gates this),
    and even then only touch slots this composer itself wrote — a user's authored
    observe/action_prompt/init config must survive a backend edit untouched.
    """
    # Both imports are per call, not module scope: reading the draft's backend
    # class is the one thing here that needs the backend layer, and only a
    # backend-type edit reaches it.
    from silisocs.environments.backends.social.app import SocialBackendApp  # noqa: PLC0415
    from silisocs.studio.form_providers import configured_backend  # noqa: PLC0415

    names = list(documents)
    env_file = _group_file("env", names) or "env.yaml"
    env = documents.get(env_file)
    if not isinstance(env, dict):
        return
    files = {name: yaml.safe_dump(document) for name, document in documents.items()}
    _, cls = configured_backend(files)
    if cls is None:  # Unimportable: say nothing rather than guess (preflight reports it).
        return
    gm, components = _gm_components(env)
    if issubclass(cls, SocialBackendApp):
        _reclaim_generated_components(gm, components)
    else:
        _fill_generic_components(documents, components, touched)
    touched.add(env_file)


def _select_keys() -> frozenset[str]:
    return frozenset(field.key for field in form_schema().fields if field.widget == "select")


def compose_files(files: dict[str, str], updates: dict[str, Any]) -> dict[str, str]:
    """Apply dotted schema updates to YAML documents while preserving every other key.

    Documents an update does not touch pass through byte-for-byte; touched
    documents are re-serialized but keep their leading comment block (which is
    where the ``# @package`` directives live).
    """
    documents = _mapping_documents(files)
    touched: set[str] = set()
    names = list(files)
    for key, value in updates.items():
        group, *parts = str(key).split(".")
        relative = _group_file(group, names)
        if relative is None or not parts:
            raise ValueError(f"Unknown composer field path {key!r}")
        document = documents.setdefault(relative, {})
        touched.add(relative)
        cursor = document
        for part in parts[:-1]:
            child = cursor.setdefault(part, {})
            if not isinstance(child, dict):
                raise ValueError(f"Cannot write {key!r}; {part!r} is not a mapping")
            cursor = child
        if value == "" and str(key) in _select_keys():
            cursor.pop(parts[-1], None)  # A select's "Default": inherit the key.
        else:
            cursor[parts[-1]] = value
    # Re-derive GM components only when the backend TYPE/class actually changes,
    # never on other backend.* edits (enabled_actions, params) — those must not
    # disturb authored component config.
    if "env.gm.backends" in updates:
        _apply_backends_component_defaults(documents, touched)
    elif any(str(key) in ("env.gm.backend.type", "env.gm.backend.class_path") for key in updates):
        _apply_backend_component_defaults(documents, touched)
    composed = {}
    for relative, document in documents.items():
        if relative in touched:
            text = leading_comment_block(files.get(relative, "")) + yaml.safe_dump(
                document, sort_keys=False, allow_unicode=True
            )
        else:
            text = files[relative]
        composed[relative] = ensure_package_directive(relative, text)
    return composed
