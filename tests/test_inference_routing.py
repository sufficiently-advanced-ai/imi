"""Tests for the configurable inference-endpoint layer (app/services/inference).

Covers registry resolution/precedence, fail-closed config validation, the
tool-use guard, and the non-Anthropic dispatch path (LiteLLM mocked).
"""

import asyncio

import pytest

from app.services.inference import (
    InferenceConfigError,
    InferenceRegistry,
    InferenceRetryableError,
    to_anthropic_response,
    to_openai_messages,
)

# --- registry resolution ----------------------------------------------------

def test_no_config_routes_everything_to_anthropic():
    reg = InferenceRegistry(config={})
    ep = reg.resolve("claude-haiku-4-5-20251001", "metadata_extraction")
    assert ep.is_anthropic is True
    assert ep.name == "anthropic-default"
    assert ep.model == "claude-haiku-4-5-20251001"  # tier string used verbatim
    assert ep.allow_tools is True


def test_alias_routes_to_named_endpoint():
    cfg = {
        "endpoints": {
            "tailnet": {
                "type": "openai",
                "litellm_model": "hosted_vllm/qwen",
                "base_url": "http://llm.tailnet:8000/v1",
            }
        },
        "aliases": {"claude-haiku-4-5-20251001": "tailnet"},
    }
    reg = InferenceRegistry(config=cfg)
    ep = reg.resolve("claude-haiku-4-5-20251001", "chat")
    assert ep.is_anthropic is False
    assert ep.model == "hosted_vllm/qwen"
    assert ep.api_base == "http://llm.tailnet:8000/v1"
    assert ep.allow_tools is False  # openai endpoints default to no tools


def test_operation_override_wins_over_alias():
    cfg = {
        "endpoints": {
            "tailnet": {"type": "openai", "litellm_model": "hosted_vllm/qwen"},
            "anthropic-default": {"type": "anthropic"},
        },
        "aliases": {"claude-haiku-4-5-20251001": "anthropic-default"},
        "operations": {"metadata_extraction": "tailnet"},
    }
    reg = InferenceRegistry(config=cfg)
    # operation override -> tailnet
    assert reg.resolve("claude-haiku-4-5-20251001", "metadata_extraction").name == "tailnet"
    # different operation falls back to the alias -> anthropic-default
    assert reg.resolve("claude-haiku-4-5-20251001", "chat").name == "anthropic-default"


def test_extra_body_flows_into_endpoint_extra():
    cfg = {
        "endpoints": {
            "local-mlx": {
                "type": "openai",
                "litellm_model": "hosted_vllm/mlx-community/Qwen3.6-27B-4bit",
                "base_url": "http://host.docker.internal:8000/v1",
                "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
            }
        },
        "operations": {"metadata_extraction": "local-mlx"},
    }
    reg = InferenceRegistry(config=cfg)
    ep = reg.resolve("claude-haiku-4-5-20251001", "metadata_extraction")
    assert ep.extra == {
        "extra_body": {"chat_template_kwargs": {"enable_thinking": False}}
    }


def test_non_dict_extra_body_is_config_error():
    cfg = {
        "endpoints": {
            "local-mlx": {
                "type": "openai",
                "litellm_model": "hosted_vllm/qwen",
                "extra_body": "enable_thinking=false",
            }
        },
        "operations": {"metadata_extraction": "local-mlx"},
    }
    reg = InferenceRegistry(config=cfg)
    with pytest.raises(InferenceConfigError, match="extra_body"):
        reg.resolve("claude-haiku-4-5-20251001", "metadata_extraction")


def test_digitalocean_forwards_extra_body(monkeypatch):
    monkeypatch.setenv("DO_KEY", "sk-do-test")
    cfg = {
        "endpoints": {
            "do-model": {
                "type": "digitalocean",
                "model": "some-model",
                "api_key_env": "DO_KEY",
                "extra_body": {"foo": "bar"},
            }
        },
        "operations": {"metadata_extraction": "do-model"},
    }
    reg = InferenceRegistry(config=cfg)
    ep = reg.resolve("claude-haiku-4-5-20251001", "metadata_extraction")
    assert ep.extra == {"extra_body": {"foo": "bar"}}


def test_no_extra_body_leaves_extra_empty():
    cfg = {
        "endpoints": {
            "tailnet": {"type": "openai", "litellm_model": "hosted_vllm/qwen"}
        },
        "operations": {"metadata_extraction": "tailnet"},
    }
    reg = InferenceRegistry(config=cfg)
    ep = reg.resolve("claude-haiku-4-5-20251001", "metadata_extraction")
    assert ep.extra == {}


def test_timeout_flows_into_endpoint_extra():
    cfg = {
        "endpoints": {
            "local-mlx": {
                "type": "openai",
                "litellm_model": "hosted_vllm/qwen",
                "timeout": 90,
            }
        },
        "operations": {"metadata_extraction": "local-mlx"},
    }
    reg = InferenceRegistry(config=cfg)
    ep = reg.resolve("claude-haiku-4-5-20251001", "metadata_extraction")
    # Normalized to float: litellm.completion() expects a number, and YAML hands
    # an unquoted scalar through as an int.
    assert ep.extra == {"timeout": 90.0}
    assert isinstance(ep.extra["timeout"], float)


def test_timeout_coexists_with_extra_body():
    cfg = {
        "endpoints": {
            "local-mlx": {
                "type": "openai",
                "litellm_model": "hosted_vllm/qwen",
                "timeout": 90,
                "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
            }
        },
        "operations": {"metadata_extraction": "local-mlx"},
    }
    reg = InferenceRegistry(config=cfg)
    ep = reg.resolve("claude-haiku-4-5-20251001", "metadata_extraction")
    assert ep.extra == {
        "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
        "timeout": 90.0,
    }


@pytest.mark.parametrize(
    "bad",
    [
        "ninety",           # non-numeric string
        True,               # bool is an int subclass -> would become a 1s cap
        float("nan"),       # parses as a float, disables the cap
        float("inf"),       # ditto
        0,                  # no useful meaning as a wall-clock cap
        -5,                 # negative
        {"seconds": 90},    # wrong shape entirely
    ],
)
def test_invalid_timeout_is_config_error(bad):
    cfg = {
        "endpoints": {
            "local-mlx": {
                "type": "openai",
                "litellm_model": "hosted_vllm/qwen",
                "timeout": bad,
            }
        },
        "operations": {"metadata_extraction": "local-mlx"},
    }
    reg = InferenceRegistry(config=cfg)
    with pytest.raises(InferenceConfigError, match="timeout"):
        reg.resolve("claude-haiku-4-5-20251001", "metadata_extraction")


def test_digitalocean_forwards_timeout(monkeypatch):
    # The digitalocean branch returns before the generic LiteLLM branch, but is
    # still a non-Anthropic endpoint dispatched through litellm -- so it has to
    # honor timeout too, exactly as it does extra_body.
    monkeypatch.setenv("DO_KEY", "sk-do-test")
    cfg = {
        "endpoints": {
            "do-model": {
                "type": "digitalocean",
                "model": "some-model",
                "api_key_env": "DO_KEY",
                "timeout": 45,
                "extra_body": {"foo": "bar"},
            }
        },
        "operations": {"metadata_extraction": "do-model"},
    }
    reg = InferenceRegistry(config=cfg)
    ep = reg.resolve("claude-haiku-4-5-20251001", "metadata_extraction")
    assert ep.extra == {"extra_body": {"foo": "bar"}, "timeout": 45.0}


def test_digitalocean_invalid_timeout_is_config_error(monkeypatch):
    monkeypatch.setenv("DO_KEY", "sk-do-test")
    cfg = {
        "endpoints": {
            "do-model": {
                "type": "digitalocean",
                "model": "some-model",
                "api_key_env": "DO_KEY",
                "timeout": -1,
            }
        },
        "operations": {"metadata_extraction": "do-model"},
    }
    reg = InferenceRegistry(config=cfg)
    with pytest.raises(InferenceConfigError, match="timeout"):
        reg.resolve("claude-haiku-4-5-20251001", "metadata_extraction")


def test_anthropic_endpoint_ignores_timeout():
    # The native Anthropic client sets its own timeout in _build_anthropic_client;
    # ResolvedEndpoint carries no extra for it, so a stray key must not leak.
    cfg = {
        "endpoints": {"anth": {"type": "anthropic", "timeout": 90}},
        "operations": {"metadata_extraction": "anth"},
    }
    reg = InferenceRegistry(config=cfg)
    ep = reg.resolve("claude-haiku-4-5-20251001", "metadata_extraction")
    assert ep.is_anthropic
    assert "timeout" not in (ep.extra or {})


def test_no_timeout_leaves_it_out_of_extra():
    # Absent -> LiteLLM's own default applies; we must not inject None, which
    # litellm would treat as an explicit "no timeout" override.
    cfg = {
        "endpoints": {
            "tailnet": {"type": "openai", "litellm_model": "hosted_vllm/qwen"}
        },
        "operations": {"metadata_extraction": "tailnet"},
    }
    reg = InferenceRegistry(config=cfg)
    ep = reg.resolve("claude-haiku-4-5-20251001", "metadata_extraction")
    assert "timeout" not in ep.extra


def test_unknown_endpoint_reference_is_config_error():
    cfg = {"endpoints": {}, "aliases": {"some-model": "does-not-exist"}}
    with pytest.raises(InferenceConfigError):
        InferenceRegistry(config=cfg)


def test_openai_endpoint_requires_litellm_model():
    cfg = {"endpoints": {"bad": {"type": "openai"}}, "aliases": {"m": "bad"}}
    reg = InferenceRegistry(config=cfg)
    with pytest.raises(InferenceConfigError):
        reg.resolve("m", "chat")


# --- digitalocean endpoint type --------------------------------------------
# DigitalOcean serverless inference is OpenAI-compatible behind a single base
# URL. The convenience `type: digitalocean` defaults that base URL and wraps the
# bare model id in LiteLLM's generic `openai/` route, so an endpoint is just a
# model id + key + pricing. Tools stay rejected (plain-generation only).

def test_digitalocean_type_wraps_model_and_defaults_base_url(monkeypatch):
    monkeypatch.setenv("DO_KEY", "doo_v1_test")
    cfg = {
        "endpoints": {
            "do-deepseek": {
                "type": "digitalocean",
                "model": "deepseek-4-flash",
                "api_key_env": "DO_KEY",
                "pricing": {"input": 0.5, "output": 1.5},
            }
        },
        "operations": {"metadata_extraction": "do-deepseek"},
    }
    reg = InferenceRegistry(config=cfg)
    ep = reg.resolve("claude-haiku-4-5-20251001", "metadata_extraction")
    assert ep.is_anthropic is False
    assert ep.model == "openai/deepseek-4-flash"  # LiteLLM generic OpenAI route
    assert ep.api_base == "https://inference.do-ai.run/v1"  # DO default
    assert ep.api_key == "doo_v1_test"
    assert ep.allow_tools is False  # fail-closed: DO is plain-generation only
    assert ep.pricing == {"input": 0.5, "output": 1.5}


def test_digitalocean_custom_base_url_override(monkeypatch):
    monkeypatch.setenv("DO_KEY", "doo_v1_test")
    cfg = {
        "endpoints": {
            "do": {
                "type": "digitalocean",
                "model": "llama3.3-70b-instruct",
                "base_url": "https://inference.do-ai.run/v2",
                "api_key_env": "DO_KEY",
            }
        },
        "aliases": {"m": "do"},
    }
    ep = InferenceRegistry(config=cfg).resolve("m", "chat")
    assert ep.api_base == "https://inference.do-ai.run/v2"
    assert ep.model == "openai/llama3.3-70b-instruct"


def test_digitalocean_requires_model(monkeypatch):
    monkeypatch.setenv("DO_KEY", "doo_v1_test")
    cfg = {
        "endpoints": {"do": {"type": "digitalocean", "api_key_env": "DO_KEY"}},
        "aliases": {"m": "do"},
    }
    reg = InferenceRegistry(config=cfg)
    with pytest.raises(InferenceConfigError):
        reg.resolve("m", "chat")


def test_digitalocean_requires_api_key(monkeypatch):
    # A DO endpoint whose key env var is unset must fail closed at resolve time,
    # not surface as a 401 buried in the call-time retry loop.
    monkeypatch.delenv("DO_KEY_MISSING", raising=False)
    cfg = {
        "endpoints": {
            "do": {
                "type": "digitalocean",
                "model": "deepseek-4-flash",
                "api_key_env": "DO_KEY_MISSING",
            }
        },
        "aliases": {"m": "do"},
    }
    reg = InferenceRegistry(config=cfg)
    with pytest.raises(InferenceConfigError):
        reg.resolve("m", "chat")


def test_digitalocean_rejects_whitespace_api_key(monkeypatch):
    # A whitespace-only key is truthy but useless — must fail closed, not pass
    # through to surface as a 401 at call time.
    monkeypatch.setenv("DO_KEY_BLANK", "   ")
    cfg = {
        "endpoints": {
            "do": {"type": "digitalocean", "model": "gemma-4-31B-it", "api_key_env": "DO_KEY_BLANK"}
        },
        "aliases": {"m": "do"},
    }
    reg = InferenceRegistry(config=cfg)
    with pytest.raises(InferenceConfigError):
        reg.resolve("m", "chat")


@pytest.mark.parametrize(
    "bad_model",
    [
        123,        # non-string scalar: must not coerce into "openai/123"
        "   ",      # whitespace-only string: truthy but useless
        "",         # empty string
    ],
)
def test_digitalocean_rejects_invalid_model(monkeypatch, bad_model):
    # `model` must be a non-empty string after stripping; anything else fails
    # closed at resolve time rather than producing a bogus "openai/<x>" route.
    monkeypatch.setenv("DO_KEY", "doo_v1_test")
    cfg = {
        "endpoints": {
            "do": {"type": "digitalocean", "model": bad_model, "api_key_env": "DO_KEY"}
        },
        "aliases": {"m": "do"},
    }
    reg = InferenceRegistry(config=cfg)
    with pytest.raises(InferenceConfigError):
        reg.resolve("m", "chat")


def test_digitalocean_allow_tools_is_hard_off(monkeypatch):
    # The convenience type is plain-generation only by contract: config must not
    # be able to re-enable tools (use type: openai for a configurable endpoint).
    monkeypatch.setenv("DO_KEY", "doo_v1_test")
    cfg = {
        "endpoints": {
            "do": {
                "type": "digitalocean",
                "model": "gemma-4-31B-it",
                "api_key_env": "DO_KEY",
                "allow_tools": True,  # should be ignored
            }
        },
        "aliases": {"m": "do"},
    }
    ep = InferenceRegistry(config=cfg).resolve("m", "chat")
    assert ep.allow_tools is False
    assert ep.api_key == "doo_v1_test"  # stripped/validated key flows through


# --- translation ------------------------------------------------------------

def test_to_openai_messages_flattens_blocks_and_prepends_system():
    msgs = to_openai_messages(
        [{"role": "user", "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]}],
        system="SYS",
    )
    assert msgs == [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "ab"},
    ]


def test_to_openai_messages_rejects_non_list():
    with pytest.raises(TypeError):
        to_openai_messages("not a list", system=None)


def test_to_anthropic_response_maps_shape_and_stop_reason():
    class _Resp:
        class _Choice:
            class message:  # noqa: N801
                content = "hi there"
            finish_reason = "length"

        choices = [_Choice]

        class usage:  # noqa: N801
            prompt_tokens = 7
            completion_tokens = 2

        model = "ollama/llama3"

    r = to_anthropic_response(_Resp())
    assert r.content[0].text == "hi there"
    assert r.content[0].type == "text"
    assert r.usage.input_tokens == 7
    assert r.usage.output_tokens == 2
    assert r.stop_reason == "max_tokens"  # "length" -> "max_tokens"
    assert r.model == "ollama/llama3"


# --- ClaudeClient integration (fail-closed guard + non-anthropic dispatch) ---

@pytest.mark.asyncio
async def test_tools_on_non_anthropic_endpoint_fail_closed():
    from app.services.claude_client import ClaudeClient

    client = ClaudeClient()
    client.registry = InferenceRegistry(
        config={
            "endpoints": {"tailnet": {"type": "openai", "litellm_model": "hosted_vllm/qwen"}},
            "default": "tailnet",
        }
    )
    with pytest.raises(ValueError, match="Tool use is not permitted"):
        await client.generate_message(
            messages=[{"role": "user", "content": "hi"}],
            tools=[{"name": "t", "description": "d", "input_schema": {"type": "object"}}],
            operation="chat",
        )


@pytest.mark.asyncio
async def test_default_anthropic_path_uses_native_sdk_unchanged():
    """Regression guard: with no inference config, generate_message routes
    through the native Anthropic client and returns its response untouched."""
    from unittest.mock import MagicMock

    from app.services.claude_client import ClaudeClient

    native = MagicMock()
    native.usage.input_tokens = 12
    native.usage.output_tokens = 4
    native.content = [MagicMock(text="native answer")]

    client = ClaudeClient()  # no-config registry -> anthropic-default
    client.registry = InferenceRegistry(config={})
    # Replace the resolved endpoint's client so no real network call happens.
    client.client.messages.create = MagicMock(return_value=native)
    client._anthropic_clients = {
        (k[0], k[1]): client.client for k in list(client._anthropic_clients)
    }

    resp = await client.generate_message(
        messages=[{"role": "user", "content": "hi"}], operation="chat"
    )
    assert resp is native  # native Message returned verbatim
    client.client.messages.create.assert_called_once()


@pytest.mark.asyncio
async def test_non_anthropic_route_calls_litellm_and_translates(monkeypatch):
    import litellm

    from app.services.claude_client import ClaudeClient

    captured = {}

    class _Resp:
        class _Choice:
            class message:  # noqa: N801
                content = "routed answer"
            finish_reason = "stop"

        choices = [_Choice]

        class usage:  # noqa: N801
            prompt_tokens = 5
            completion_tokens = 4

        model = "hosted_vllm/qwen"

    def fake_completion(**kwargs):
        captured.update(kwargs)
        return _Resp()

    monkeypatch.setattr(litellm, "completion", fake_completion)

    client = ClaudeClient()
    client.registry = InferenceRegistry(
        config={
            "endpoints": {
                "tailnet": {
                    "type": "openai",
                    "litellm_model": "hosted_vllm/qwen",
                    "base_url": "http://llm.tailnet:8000/v1",
                    "pricing": {"input": 0.0, "output": 0.0},
                }
            },
            "default": "tailnet",
        }
    )

    resp = await client.generate_message(
        messages=[{"role": "user", "content": "hi"}],
        system="be brief",
        operation="chat",
    )

    # routed to litellm with the right model/base_url and translated messages
    assert captured["model"] == "hosted_vllm/qwen"
    assert captured["api_base"] == "http://llm.tailnet:8000/v1"
    assert captured["messages"][0] == {"role": "system", "content": "be brief"}
    # response is Anthropic-shaped for callers
    assert resp.content[0].text == "routed answer"
    assert resp.usage.input_tokens == 5
    assert resp.stop_reason == "end_turn"


# --- agent_sdk endpoint type -----------------------------------------------


def _agent_sdk_registry(spec_extra=None):
    spec = {"type": "agent_sdk"}
    spec.update(spec_extra or {})
    return InferenceRegistry(
        config={
            "endpoints": {"subscription": spec},
            "operations": {"metadata_extraction": "subscription"},
        }
    )


def test_agent_sdk_endpoint_resolves():
    ep = _agent_sdk_registry().resolve("claude-haiku-4-5-20251001", "metadata_extraction")
    assert ep.is_agent_sdk is True
    assert ep.is_anthropic is False
    # No api_base/api_key: auth comes from ~/.claude, not config.
    assert ep.api_base is None
    assert ep.api_key is None


def test_agent_sdk_defaults_to_zero_pricing():
    # Subscription auth is not metered per token, so an unpriced endpoint must
    # not fall back to a paid model's rates.
    ep = _agent_sdk_registry().resolve("claude-haiku-4-5-20251001", "metadata_extraction")
    assert ep.pricing == {"input": 0.0, "output": 0.0}


def test_agent_sdk_rejects_tools_even_when_config_asks_for_them():
    """Plain-generation-only is a contract, not a default.

    The dispatch flattens messages+system into a single prompt and has nowhere
    to put a tool result, so allow_tools must be forced off regardless of what
    the config says.
    """
    ep = _agent_sdk_registry({"allow_tools": True}).resolve(
        "claude-haiku-4-5-20251001", "metadata_extraction"
    )
    assert ep.allow_tools is False


def test_agent_sdk_uses_requested_model_when_unset():
    ep = _agent_sdk_registry().resolve("claude-sonnet-4-5-20250929", "metadata_extraction")
    assert ep.model == "claude-sonnet-4-5-20250929"
    ep = _agent_sdk_registry({"model": "pinned-model"}).resolve(
        "claude-sonnet-4-5-20250929", "metadata_extraction"
    )
    assert ep.model == "pinned-model"


def test_non_agent_sdk_endpoints_are_not_flagged():
    reg = InferenceRegistry(
        config={
            "endpoints": {"tailnet": {"type": "openai", "litellm_model": "hosted_vllm/qwen"}},
            "operations": {"metadata_extraction": "tailnet"},
        }
    )
    assert reg.resolve("claude-haiku-4-5-20251001", "metadata_extraction").is_agent_sdk is False


# --- agent_sdk security boundary -------------------------------------------


# Stated independently of the implementation ON PURPOSE. Deriving this from
# _AGENT_SDK_BLANKED_ENV would make the test pass whenever the scrubber and its
# constant omit the same variable — i.e. it would be blind to exactly the
# mistake it exists to catch. Adding a variable here should require a
# deliberate edit in both places.
_REQUIRED_BLANKED_ENV = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_CUSTOM_HEADERS",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
        "AWS_BEARER_TOKEN_BEDROCK",
    }
)


def test_agent_sdk_env_blanks_every_auth_redirect_var():
    """ClaudeAgentOptions.env MERGES with the parent environment, so each of
    these must be present-and-empty; omitting one lets the parent value through
    and can route the call off subscription auth."""
    from app.services.claude_client import ClaudeClient

    env = ClaudeClient._dispatch_agent_sdk_env()
    missing = _REQUIRED_BLANKED_ENV - set(env)
    assert not missing, f"would be inherited from the parent process: {sorted(missing)}"
    assert env == dict.fromkeys(_REQUIRED_BLANKED_ENV, "")


def test_agent_sdk_options_are_tool_free(monkeypatch):
    """The tool-free contract must be enforced on every axis the SDK exposes.

    allowed_tools=[] alone only empties the auto-approve allowlist — it leaves
    built-ins, inherited MCP servers, and on-disk settings able to reintroduce
    tools into a route that has nowhere to put a tool result.
    """
    import claude_agent_sdk

    captured = {}

    class _CapturingOptions:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    async def _empty_query(prompt, options):  # noqa: ARG001
        return
        yield  # pragma: no cover — makes this an async generator

    monkeypatch.setattr(claude_agent_sdk, "ClaudeAgentOptions", _CapturingOptions)
    monkeypatch.setattr(claude_agent_sdk, "query", _empty_query)

    from app.services.claude_client import ClaudeClient
    from app.services.inference.registry import ResolvedEndpoint

    ep = ResolvedEndpoint(
        name="subscription", is_anthropic=False, is_agent_sdk=True, model="m"
    )
    asyncio.run(
        ClaudeClient()._dispatch_agent_sdk(ep, {"messages": [{"role": "user", "content": "hi"}]})
    )

    assert captured["tools"] == []
    assert captured["allowed_tools"] == []
    assert captured["mcp_servers"] == {}
    assert captured["strict_mcp_config"] is True
    assert captured["setting_sources"] == []
    assert captured["permission_mode"] == "dontAsk"
    assert captured["max_turns"] == 1
    assert captured["env"]["ANTHROPIC_API_KEY"] == ""


# --- agent_sdk runs on the caller's event loop (Dec 2026 memory leak) --------


def _agent_sdk_ep():
    from app.services.inference.registry import ResolvedEndpoint

    return ResolvedEndpoint(name="subscription", is_anthropic=False, is_agent_sdk=True, model="m")


def _fake_query(monkeypatch, results, seen):
    """Patch claude_agent_sdk.query with a generator that records where it ran
    and whether it was closed."""
    import threading

    import claude_agent_sdk

    async def _query(prompt, options):  # noqa: ARG001
        seen["loop"] = asyncio.get_running_loop()
        seen["thread"] = threading.current_thread()
        seen["calls"] = seen.get("calls", 0) + 1
        try:
            for message in results:
                yield message
        finally:
            seen["closed"] = True

    monkeypatch.setattr(claude_agent_sdk, "query", _query)


def _result(is_error, result):
    from claude_agent_sdk import ResultMessage

    return ResultMessage(
        subtype="error" if is_error else "success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=is_error,
        num_turns=1,
        session_id="s",
        result=result,
        usage={"input_tokens": 3, "output_tokens": 2},
    )


@pytest.mark.asyncio
async def test_agent_sdk_runs_on_the_callers_loop(monkeypatch):
    """A private loop per call (asyncio.run on a worker thread) strands the CLI
    child and pins the loop in the SDK's _ACTIVE_CHILDREN set: the leak."""
    import threading

    from app.services.claude_client import ClaudeClient

    seen: dict = {}
    _fake_query(monkeypatch, [_result(False, "hello")], seen)
    response = await ClaudeClient()._call_endpoint(
        _agent_sdk_ep(), {"messages": [{"role": "user", "content": "hi"}]}
    )
    assert response.content[0].text == "hello"
    assert seen["loop"] is asyncio.get_running_loop()
    assert seen["thread"] is threading.current_thread()
    assert seen["closed"] is True


def test_agent_sdk_is_refused_on_the_thread_dispatch_path():
    from app.services.claude_client import ClaudeClient

    with pytest.raises(RuntimeError, match="_call_endpoint"):
        ClaudeClient()._dispatch(_agent_sdk_ep(), {"messages": []})


@pytest.mark.asyncio
async def test_agent_sdk_error_result_closes_the_stream_and_is_retryable(monkeypatch):
    from app.services.claude_client import ClaudeClient

    seen: dict = {}
    _fake_query(monkeypatch, [_result(True, "API Error: 529 overloaded")], seen)
    with pytest.raises(InferenceRetryableError):
        await ClaudeClient()._dispatch_agent_sdk(_agent_sdk_ep(), {"messages": []})
    assert seen["closed"] is True


@pytest.mark.parametrize(
    "result",
    [
        "Failed to authenticate: OAuth session expired and could not be refreshed",
        'API Error: 401 {"type":"error","error":{"type":"authentication_error"}}',
        "Invalid API key · Please run /login",
    ],
)
@pytest.mark.asyncio
async def test_agent_sdk_auth_failure_fails_closed_without_retry(monkeypatch, result):
    """Expired subscription auth is not transient: one CLI spawn, no retries.
    (Retrying turned ~450 calls/day into ~2,700 CLI spawns in Dec 2026.)"""
    from app.services.claude_client import ClaudeClient
    from app.services.inference import InferenceAuthError

    seen: dict = {}
    _fake_query(monkeypatch, [_result(True, result)], seen)
    client = ClaudeClient()
    client.registry = InferenceRegistry(
        config={"endpoints": {"sub": {"type": "agent_sdk", "model": "m"}}, "default": "sub"}
    )
    with pytest.raises(InferenceAuthError):
        await client.generate_message(
            messages=[{"role": "user", "content": "hi"}], operation="capture_enrichment"
        )
    assert seen["calls"] == 1
    assert seen["closed"] is True
