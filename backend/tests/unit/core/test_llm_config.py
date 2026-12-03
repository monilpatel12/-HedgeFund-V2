from typing import get_args

import pytest

from app.core import llm_config
from app.core.config import ProviderType, get_settings
from app.core.llm_config import MODEL_CATALOG, ModelPrice, ModelSpec, get_model_price


def _default_chain() -> list[tuple[str, str]]:
    s = get_settings()
    return [(s.agent_provider, s.agent_model), *s.fallback_models]


DEFAULT_CHAIN_IDS = [model for _, model in _default_chain()]


def test_catalog_ids_are_unique() -> None:
    assert len(MODEL_CATALOG) == len(llm_config._MODELS)


def test_catalog_keys_match_model_ids() -> None:
    assert all(key == spec.id for key, spec in MODEL_CATALOG.items())


@pytest.mark.parametrize(("provider", "model"), _default_chain())
def test_default_chain_models_are_in_the_catalog(provider: str, model: str) -> None:
    assert model in MODEL_CATALOG
    assert MODEL_CATALOG[model].provider == provider


@pytest.mark.parametrize("model", DEFAULT_CHAIN_IDS)
def test_default_chain_models_are_priced_and_live(model: str) -> None:
    spec = MODEL_CATALOG[model]

    assert spec.price is not None
    assert not spec.retired


def test_default_chain_is_all_free() -> None:
    assert {MODEL_CATALOG[m].tier for m in DEFAULT_CHAIN_IDS} == {"free"}


def test_every_catalog_model_is_priced() -> None:
    assert [m for m, spec in MODEL_CATALOG.items() if spec.price is None] == []


def test_catalog_providers_are_routable() -> None:
    providers = {spec.provider for spec in MODEL_CATALOG.values()} - {None}

    assert providers <= set(get_args(ProviderType))


@pytest.mark.parametrize("model", [m for m, spec in MODEL_CATALOG.items() if spec.tier == "free"])
def test_free_models_cost_zero(model: str) -> None:
    price = MODEL_CATALOG[model].price

    assert price is not None
    assert price.input_cache_miss == 0.0
    assert price.output == 0.0
    assert price.input_cache_hit in (None, 0.0)


@pytest.mark.parametrize("model", [m for m, spec in MODEL_CATALOG.items() if spec.tier != "free"])
def test_non_free_models_have_a_positive_price(model: str) -> None:
    price = MODEL_CATALOG[model].price

    assert price is not None
    assert price.input_cache_miss > 0
    assert price.output > 0


def test_retired_models_are_flagged() -> None:
    retired = {m for m, spec in MODEL_CATALOG.items() if spec.retired}

    assert retired == {"nvidia/nemotron-3-super-120b-a12b:free", "deepseek-ai/deepseek-v4.1-flash"}


def test_retired_models_say_why() -> None:
    assert all(spec.note for spec in MODEL_CATALOG.values() if spec.retired)


def test_default_params_are_set_for_the_models_that_have_them() -> None:
    with_params = {m: spec.default_params for m, spec in MODEL_CATALOG.items() if spec.default_params}

    assert with_params == {
        "moonshotai/kimi-k3.1-pro": {"reasoning_effort": "low"},
        "nvidia/nemotron-3.5-super-vl-120b-a12b": {
            "extra_body": {"chat_template_kwargs": {"enable_thinking": True}},
        },
    }


def test_models_without_default_params_use_none() -> None:
    assert MODEL_CATALOG["minimaxai/minimax-m3.1-flash"].default_params is None


def test_get_model_price() -> None:
    assert get_model_price("deepseek-flash") == ModelPrice(input_cache_miss=0.30, output=1.20)
    assert get_model_price("not-a-model") is None


def test_model_ids_are_case_sensitive() -> None:
    assert get_model_price("DEEPSEEK-FLASH") is None


def test_specs_are_frozen() -> None:
    spec = MODEL_CATALOG["deepseek-flash"]

    with pytest.raises(AttributeError):
        spec.retired = True  # type: ignore[misc]


def test_spec_fields_are_keyword_only() -> None:
    with pytest.raises(TypeError):
        ModelSpec("x", None, None, None)  # type: ignore[misc]
