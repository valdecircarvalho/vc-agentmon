from agent_top import config
from agent_top.pricing import context_window, estimate_cost, model_name, rates_for


def test_longest_match():
    assert rates_for("claude-opus-5-6").input == 4
    assert rates_for("claude-opus-5").cache_read == 0.5
    assert rates_for("claude-opus-4-1-20250805").output == 75
    assert rates_for("gpt-6.2-sol").cache_read == 0.10
    assert rates_for("glm-5.3") is None


def test_estimate_cost():
    m = 1_000_000
    row = {"model": "claude-opus-5-6", "tokens_in": m, "tokens_out": m, "tokens_cache_read": m, "tokens_cache_write": m}
    assert estimate_cost(row) == (32.2, 3.8)
    assert estimate_cost({"model": "opus", "tokens_cache": m})[0] == 0.2  # recorded before the split
    assert estimate_cost({"model": "glm-5.3", "tokens_in": m, "cost_usd": 1.5}) == (1.5, 0.0)
    assert estimate_cost({"model": "glm-5.3", "tokens_in": m}) == (0.0, 0.0)


def test_context_window():
    assert context_window("claude-sonnet-5-6") == 1_000_000
    assert context_window("claude-haiku-4-5") == 200_000
    assert context_window("claude-sonnet-4-5[1m]") == 1_000_000
    assert context_window("unknown") == 200_000


def test_config_overrides():
    path = config.config_path()
    path.parent.mkdir(parents=True)
    path.write_text('[pricing]\n"glm-5.3" = { input = 1, output = 2 }\n[context_window]\n"glm" = 128000\n')
    config.get_config.cache_clear()
    assert estimate_cost({"model": "glm-5.3", "tokens_in": 1_000_000})[0] == 1.0
    assert context_window("glm-5.3") == 128_000


def test_model_name():
    assert model_name('{"id":"glm-5.3","providerID":"x"}') == "glm-5.3"
    assert model_name("opus") == "opus"
