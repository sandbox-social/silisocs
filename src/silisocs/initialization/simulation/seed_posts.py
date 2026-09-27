"""Seed-post providers, and the backend post call seed posts and ``inject_post`` share."""

from __future__ import annotations

import abc
import csv
import functools
import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from silisocs.agents.base_agent import Agent
from silisocs.exceptions import ConfigurationError
from silisocs.initialization.context import InitializationContext
from silisocs.runtime import concurrency
from silisocs.runtime.class_loading import instantiate_with_supported_kwargs, load_class, slot_parts
from silisocs.runtime.types import ActionSpec, OutputType


class SeedPostProvider(abc.ABC):
    """Base class for seed-post content providers."""

    @abc.abstractmethod
    def get_seed_posts(
        self,
        *,
        agents: Sequence[Agent],
        context: InitializationContext,
    ) -> dict[str, str]:
        """Return seed text by agent name."""
        ...


class AgentSeedPostProvider(SeedPostProvider):
    """Ask agents to generate their own seed posts through ``act``.

    The spec is tagged ``seed_post`` so an agent can treat it as a one-shot question
    rather than a turn (``FixedAgent`` answers with its configured ``seed_post`` and
    consumes no plan item; harness agents answer on their probe path).
    """

    def __init__(self, prompt: str = "Write one realistic first-person seed post.") -> None:
        self.prompt = str(prompt or "Write one realistic first-person seed post.")

    def get_seed_posts(
        self,
        *,
        agents: Sequence[Agent],
        context: InitializationContext,
    ) -> dict[str, str]:
        del context
        result: dict[str, str] = {}
        spec = ActionSpec(prompt=self.prompt, output_type=OutputType.TEXT, tag="seed_post")
        pending: dict[str, Callable[[], Any]] = {}
        for agent in agents:
            existing = str(getattr(agent, "seed_post", "") or "").strip()
            if existing:
                result[agent.name] = existing
                continue
            pending[agent.name] = functools.partial(agent.act, spec)
        # One LLM round-trip per agent — run them on the shared bounded pool
        # instead of serially (a serial loop pays O(N) sequential latency at init).
        for name, output in concurrency.run_tasks(pending).items():
            result[name] = str(output).strip()
        return result


class FileSeedPostProvider(SeedPostProvider):
    """Load seed posts from a configured CSV or JSON file."""

    def __init__(self, file_path: str, file_type: str | None = None) -> None:
        self.file_path = str(file_path or "").strip()
        if not self.file_path:
            raise ValueError("Seed-post file provider requires params.file_path.")
        self.file_type = str(file_type or Path(self.file_path).suffix.lstrip(".") or "csv").lower()

    def get_seed_posts(
        self,
        *,
        agents: Sequence[Agent],
        context: InitializationContext,
    ) -> dict[str, str]:
        del context
        posts = self.load(agents)
        if agents and not any(posts.values()):
            raise ValueError(
                f"Seed-post file {self.file_path} has no seed post for any of the run's "
                f"agents (e.g. {agents[0].name!r}); check its name/username column or keys."
            )
        return posts

    def load(self, agents: Sequence[Agent]) -> dict[str, str]:
        """Seed text by agent name as the file gives it ('' for an agent it omits)."""
        path = Path(self.file_path)
        if not path.is_file():
            raise FileNotFoundError(f"Seed-post file not found: {path}")
        if self.file_type == "json":
            return self._load_json(path, agents)
        if self.file_type == "csv":
            return self._load_csv(path, agents)
        raise ValueError(f"Unsupported seed-post file_type: {self.file_type}")

    def _load_json(self, path: Path, agents: Sequence[Agent]) -> dict[str, str]:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(
                f"Seed-post JSON must be an object mapping agent names to text: {path}"
            )
        names = {agent.name for agent in agents}
        return {name: str(data.get(name, "") or "").strip() for name in names}

    def _load_csv(self, path: Path, agents: Sequence[Agent]) -> dict[str, str]:
        names = {agent.name for agent in agents}
        result: dict[str, str] = dict.fromkeys(names, "")
        with path.open(encoding="utf-8") as f:
            reader = csv.DictReader(f)
            if reader.fieldnames is None:
                raise ValueError(f"Seed-post CSV has no header row: {path}")
            if "previous_tweets" not in reader.fieldnames and "seed_post" not in reader.fieldnames:
                raise ValueError(
                    f"Seed-post CSV must include previous_tweets or seed_post column: {path}"
                )
            for row in reader:
                name = str(row.get("name") or row.get("username") or "").strip()
                if name not in names:
                    continue
                try:
                    result[name] = _seed_text_from_row(row)
                except (ValueError, SyntaxError) as exc:
                    raise ValueError(
                        f"Seed-post CSV {path} line {reader.line_num} ({name!r}): "
                        f"previous_tweets is not a valid list literal: {exc}"
                    ) from exc
        return result


class FallbackSeedPostProvider(SeedPostProvider):
    """Use file seed posts first, then ask agents for missing seed posts."""

    def __init__(self, file_path: str, file_type: str | None = None, prompt: str = "") -> None:
        self.file_provider = FileSeedPostProvider(file_path, file_type=file_type)
        self.agent_provider = (
            AgentSeedPostProvider(prompt=prompt) if prompt else AgentSeedPostProvider()
        )

    def get_seed_posts(
        self,
        *,
        agents: Sequence[Agent],
        context: InitializationContext,
    ) -> dict[str, str]:
        # The file may cover none of the agents: generating the rest is the point.
        result = self.file_provider.load(agents)
        missing = [agent for agent in agents if not result.get(agent.name, "").strip()]
        if missing:
            result.update(self.agent_provider.get_seed_posts(agents=missing, context=context))
        return result


class DisabledSeedPostProvider(SeedPostProvider):
    """Seed-post provider that intentionally returns no posts."""

    def get_seed_posts(
        self,
        *,
        agents: Sequence[Agent],
        context: InitializationContext,
    ) -> dict[str, str]:
        del context
        return {agent.name: "" for agent in agents}


class CsvSeedPostProvider(FileSeedPostProvider):
    """Seed posts from a CSV file (``name``/``username`` + ``seed_post``/``previous_tweets``)."""

    def __init__(self, file_path: str) -> None:
        super().__init__(file_path, file_type="csv")


class JsonSeedPostProvider(FileSeedPostProvider):
    """Seed posts from a JSON object mapping agent names to text."""

    def __init__(self, file_path: str) -> None:
        super().__init__(file_path, file_type="json")


_PROVIDER_BUILT_INS: dict[str, type[SeedPostProvider]] = {
    "agent": AgentSeedPostProvider,
    "csv": CsvSeedPostProvider,
    "json": JsonSeedPostProvider,
    "fallback": FallbackSeedPostProvider,
    "none": DisabledSeedPostProvider,
}

_PROVIDER_PATH = "sim.initialization.simulation.params.provider"


def build_seed_post_provider(slot_cfg: Mapping[str, Any] | None = None) -> SeedPostProvider:
    """Build a seed-post provider from its ``{built_in | class_path, params}`` slot.

    ``built_in`` defaults to ``agent``; a ``class_path`` must subclass
    :class:`SeedPostProvider`. ``params`` are strict constructor arguments.
    """
    cfg = dict(slot_cfg or {})
    if "type" in cfg:
        raise ConfigurationError(
            f"{_PROVIDER_PATH}.type was removed: the seed-post provider is a standard "
            f"slot, write {{built_in: {cfg['type']}, params: {{...}}}}."
        )
    built_in, class_path, params = slot_parts(cfg)
    if class_path:
        target = load_class(class_path, what="seed-post provider")
        if not issubclass(target, SeedPostProvider):
            raise TypeError(
                f"Seed-post provider class_path '{class_path}' must subclass "
                "silisocs.initialization.simulation.seed_posts.SeedPostProvider."
            )
    else:
        built_in = built_in or "agent"
        if built_in not in _PROVIDER_BUILT_INS:
            raise ConfigurationError(
                f"Unknown {_PROVIDER_PATH}.built_in '{built_in}'. "
                f"Available: {', '.join(sorted(_PROVIDER_BUILT_INS))}"
            )
        target = _PROVIDER_BUILT_INS[built_in]
    return cast(
        SeedPostProvider,
        instantiate_with_supported_kwargs(target, params, config_path=f"{_PROVIDER_PATH}.params"),
    )


def _seed_text_from_row(row: Mapping[str, str]) -> str:
    direct = str(row.get("seed_post") or "").strip()
    if direct:
        return direct
    previous = str(row.get("previous_tweets") or "").strip()
    if not previous:
        return ""
    if previous.startswith("["):
        import ast

        parsed = ast.literal_eval(previous)
        if isinstance(parsed, list):
            return str(parsed[0]).strip() if parsed else ""
    return previous
