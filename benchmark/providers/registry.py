"""Provider registry so new reviewers can be added without modifying the benchmark core."""

from __future__ import annotations

from typing import Callable

from benchmark.providers.base import ReviewerProvider
from benchmark.providers.coderabbit_cli import CodeRabbitCLIProvider
from benchmark.providers.github_pr import GITHUB_APP_SPECS, GitHubPRReviewerProvider
from benchmark.providers.llm_reviewer import LLM_BACKEND_SPECS, LLMAPIReviewerProvider
from benchmark.providers.proofline_cli import ProoflineCLIProvider

ProviderFactory = Callable[[], ReviewerProvider]

_REGISTRY: dict[str, ProviderFactory] = {}


def register_provider(name: str, factory: ProviderFactory) -> None:
    _REGISTRY[name] = factory


def _register_defaults() -> None:
    for name, spec in GITHUB_APP_SPECS.items():
        register_provider(name, lambda s=spec: GitHubPRReviewerProvider(s))
    register_provider("proofline_cli", ProoflineCLIProvider)
    register_provider("coderabbit_cli", CodeRabbitCLIProvider)
    for name, spec in LLM_BACKEND_SPECS.items():
        register_provider(name, lambda s=spec: LLMAPIReviewerProvider(s))


_register_defaults()


def list_provider_names() -> list[str]:
    return sorted(_REGISTRY.keys())


def get_provider(name: str) -> ReviewerProvider:
    if name not in _REGISTRY:
        available = ", ".join(list_provider_names())
        raise KeyError(f"Unknown provider '{name}'. Available: {available}")
    return _REGISTRY[name]()
