from agent_bench.telemetry import extract_identity, extract_reported_models, parse_usage


# Captured from a real `claude --print --output-format json` preflight against
# Claude Code 2.1.138. The nested `iterations` and `modelUsage` entries repeat the
# same counts, so parsing must read the top-level `usage` mapping exactly once.
CLAUDE_CODE_RESULT = (
    '{"type":"result","subtype":"success","is_error":false,"duration_ms":3700,'
    '"num_turns":1,"result":"BENCH_PREFLIGHT_OK","stop_reason":"end_turn",'
    '"total_cost_usd":0.076052,"usage":{"input_tokens":10,'
    '"cache_creation_input_tokens":19988,"cache_read_input_tokens":0,'
    '"output_tokens":43,"service_tier":"standard",'
    '"iterations":[{"input_tokens":10,"output_tokens":43,'
    '"cache_read_input_tokens":0,"cache_creation_input_tokens":19988,'
    '"type":"message"}]},'
    '"modelUsage":{"claude-haiku-4-5-20251001":{"inputTokens":357,'
    '"outputTokens":13,"cacheReadInputTokens":0,"cacheCreationInputTokens":0,'
    '"costUSD":0.000422},"claude-sonnet-4-6":{"inputTokens":10,'
    '"outputTokens":43,"cacheReadInputTokens":0,'
    '"cacheCreationInputTokens":19988,"costUSD":0.07563}},'
    '"permission_denials":[],"terminal_reason":"completed"}'
)


def test_copilot_otel_fixture_parses_tokens_and_native_cost():
    raw = """{"name":"chat model","attributes":{"gen_ai.operation.name":"chat","gen_ai.usage.input_tokens":120,"gen_ai.usage.output_tokens":8,"gen_ai.usage.reasoning.output_tokens":2,"gen_ai.usage.cache_read.input_tokens":40,"gen_ai.usage.cache_creation.input_tokens":6,"github.copilot.cost":1}}
{"name":"invoke_agent","attributes":{"gen_ai.operation.name":"invoke_agent","gen_ai.usage.input_tokens":120,"gen_ai.usage.output_tokens":8,"github.copilot.cost":1}}
"""
    usage = parse_usage(raw)
    assert usage.input_tokens == 74
    assert usage.output_tokens == 6
    assert usage.reasoning_tokens == 2
    assert usage.cache_read_tokens == 40
    assert usage.cache_write_tokens == 6
    assert usage.native_cost_usd is None


def test_copilot_shutdown_event_parses_all_token_buckets():
    raw = """{"type":"session.shutdown","data":{"modelMetrics":{"gpt-fixed":{"requests":{"count":2,"cost":1},"usage":{"inputTokens":120,"outputTokens":8,"reasoningTokens":2,"cacheReadTokens":40,"cacheWriteTokens":6}}}}}
"""
    usage = parse_usage(raw)
    assert usage.input_tokens == 120
    assert usage.output_tokens == 8
    assert usage.reasoning_tokens == 2
    assert usage.cache_read_tokens == 40
    assert usage.cache_write_tokens == 6
    assert usage.native_cost_usd is None


def test_opencode_fixture_parses_tokens_but_zero_cost_is_unknown():
    raw = '{"type":"step_finish","part":{"tokens":{"input":100,"output":20,"reasoning":5,"cache":{"read":12,"write":3}},"cost":0}}'
    usage = parse_usage(raw)
    assert usage.input_tokens == 100
    assert usage.output_tokens == 20
    assert usage.reasoning_tokens == 5
    assert usage.cache_read_tokens == 12
    assert usage.cache_write_tokens == 3
    assert usage.native_cost_usd is None
def test_opencode_info_log_exposes_resolved_identity():
    raw = (
        "message=stream providerID=openai modelID=gpt-5.4-mini "
        "session.id=fixture small=false agent=build\n"
    )
    assert extract_identity(raw) == ("openai", "gpt-5.4-mini")


def test_claude_code_result_parses_anthropic_cache_keys_and_total_cost():
    usage = parse_usage(CLAUDE_CODE_RESULT)
    assert usage.input_tokens == 10
    assert usage.output_tokens == 43
    assert usage.cache_read_tokens == 0
    # Anthropic names this cache_creation_input_tokens rather than cache_write.
    assert usage.cache_write_tokens == 19988
    assert usage.reasoning_tokens is None
    assert usage.native_cost_usd == 0.076052


def test_claude_code_reports_every_billed_model():
    # The envelope carries no `model` field, so the generic reader finds nothing.
    assert extract_identity(CLAUDE_CODE_RESULT) == (None, None)
    assert extract_reported_models(CLAUDE_CODE_RESULT) == [
        "claude-haiku-4-5-20251001",
        "claude-sonnet-4-6",
    ]
