"""Regression tests for runtime config/assembly/checkpoint hardening."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from omegaconf import OmegaConf

from silisocs.runtime.checkpointing import ShardedCheckpointSaveStrategy
from silisocs.runtime.configuration.external import merge_external_group_overrides
from silisocs.runtime.configuration.validation import validate_runtime_structure
from silisocs.runtime.construction.agent_configs import AgentConfig
from silisocs.runtime.construction.assembly import RuntimeObjects, add_agent
from silisocs.runtime.construction.specs import RuntimeRole, RuntimeSpec
from silisocs.runtime.io.redaction import REDACTED, redact_secrets
from silisocs.runtime.language_models import NoLanguageModel


def test_agent_name_may_not_reuse_a_game_master_name() -> None:
    runtime = RuntimeObjects()
    runtime.object_specs["environment_gm"] = RuntimeSpec(
        class_path="x.GM", role=RuntimeRole.GAME_MASTER, params={"name": "environment_gm"}
    )
    with pytest.raises(ValueError, match="Duplicate game master name: environment_gm"):
        add_agent(
            runtime=runtime,
            spec=AgentConfig(
                class_path="silisocs.agents.native.NativeAgent",
                params={"name": "environment_gm", "context": "clash"},
            ),
            models={"default": NoLanguageModel()},
            object_to_model={"environment_gm": "default"},
        )


def test_cli_deletion_survives_a_flat_scenario_group_file(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "sim.yaml").write_text("memory:\n  built_in: summary\n", encoding="utf-8")
    monkeypatch.setenv("SILISOCS_EXTERNAL_CONFIG_DIRS", str(tmp_path))

    merged = merge_external_group_overrides(
        OmegaConf.create({"sim": {"llm": {"name": "m"}}}), value_overrides=["~sim.memory"]
    )

    assert "memory" not in merged.sim
    assert merged.sim.llm.name == "m"


@pytest.mark.parametrize(
    ("checkpoint", "match"),
    [
        ({"every_n_step": 1}, "Unsupported config key"),
        ({"save": {"built_in": "sharded", "param": {}}}, "Unsupported config key"),
    ],
)
def test_malformed_checkpoint_config_fails_at_validation(checkpoint: dict, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        validate_runtime_structure(OmegaConf.create({"sim": {"checkpoint": checkpoint}}))


@pytest.mark.parametrize(
    "cfg",
    [
        {"eval": {"probes": {"enabled": True}}},  # the switch is deployment.enabled
        {"sim": {"tool_calling": {"mdoe": "single"}}},
        {"sim": {"initialization": {"agents": {"buit_in": "default"}}}},
        {"sim": {"prompt_additions": {"typo": "x"}}},
    ],
    ids=[
        "eval.probes.enabled",
        "sim.tool_calling.mdoe",
        "initialization.buit_in",
        "prompt_additions",
    ],
)
def test_misspelled_keys_in_framework_sections_fail_at_validation(cfg: dict) -> None:
    with pytest.raises(ValueError, match=r"Unsupported config key\(s\)"):
        validate_runtime_structure(OmegaConf.create(cfg))


def test_redaction_covers_overrides_headers_and_url_passwords() -> None:
    redacted = redact_secrets(
        {
            "overrides": ["sim.llm.api_key=sk-live", "num_steps=3"],
            "override_dirname": "num_steps=1,sim.llm.api_key=sk-live,seed=2",
            "extra_kwargs": {"default_headers": {"Authorization": "Bearer sk-live"}},
            "api_base": "https://user:sk-live@proxy.local/v1",
        }
    )
    assert "sk-live" not in json.dumps(redacted)
    assert redacted["overrides"] == [f"sim.llm.api_key={REDACTED}", "num_steps=3"]
    assert redacted["override_dirname"] == f"num_steps=1,sim.llm.api_key={REDACTED},seed=2"
    assert redacted["api_base"] == f"https://user:{REDACTED}@proxy.local/v1"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "+sim.llm.extra_kwargs.default_headers.Authorization=Bearer sk-HDR999",
            f"+sim.llm.extra_kwargs.default_headers.Authorization={REDACTED}",
        ),
        ('sim.llm.api_key="sk,11"', f"sim.llm.api_key={REDACTED}"),
        (
            'seed=1,sim.llm.api_key="sk,11",num_steps=2',
            f"seed=1,sim.llm.api_key={REDACTED},num_steps=2",
        ),
        ("https://TOKEN123@host/v1", f"https://{REDACTED}@host/v1"),
        (
            "https://h/v1?api_key=sk1&model=m&key=sk2",
            f"https://h/v1?api_key={REDACTED}&model=m&key={REDACTED}",
        ),
        ("sim.llm.name=gpt,seed=2", "sim.llm.name=gpt,seed=2"),
    ],
)
def test_override_and_url_values_are_masked_whole(text: str, expected: str) -> None:
    assert redact_secrets(text) == expected


@pytest.mark.parametrize(
    "key",
    [
        "token",
        "password",
        "secret",
        "access_token",
        "client_secret",
        "openai_api_key",
        "OPENAI_API_KEY",
        "apiKey",
        "api-key",
        "x-api-key",
        "Authorization",
        "key",
    ],
)
def test_credential_named_keys_are_masked(key: str) -> None:
    assert redact_secrets({"env": {key: "sk-live"}}) == {"env": {key: REDACTED}}


@pytest.mark.parametrize(
    "key", ["max_tokens", "token_budget", "keep_finished", "key_field", "tokens", "monkey"]
)
def test_ordinary_config_keys_are_not_masked(key: str) -> None:
    assert redact_secrets({key: "value"}) == {key: "value"}


def test_resaving_a_sharded_step_drops_the_old_manifest_first(tmp_path: Path) -> None:
    strategy = ShardedCheckpointSaveStrategy()
    payload = {"step": 1, "objects": {"a": {"state": {}}}}
    manifest = Path(strategy.save(payload, step=1, checkpoint_path=str(tmp_path)))

    shard = tmp_path / "step_1_objects_0000.jsonl"
    shard.chmod(0o400)  # the rewrite fails mid-save
    try:
        with pytest.raises(PermissionError):
            strategy.save(payload, step=1, checkpoint_path=str(tmp_path))
    finally:
        shard.chmod(0o600)

    # No manifest points at a half-rewritten shard; resume falls back a step.
    assert not manifest.exists()
