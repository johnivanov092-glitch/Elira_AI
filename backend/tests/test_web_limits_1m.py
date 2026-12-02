"""Owner 2026-12-02: with Inkling's 1M window the web gets a real budget (a cinema listing of 34
films reached the model as 4: one page share of a 12000-character result, cut again by the loop)."""
import inspect


def test_web_results_get_their_own_budget_in_the_skill_and_the_loop():
    from app.application.code_agent.loop_helpers import (
        TOOL_RESULT_LLM_LIMIT, WEB_RESULT_TOOLS, WEB_TOOL_RESULT_LLM_LIMIT, _truncate_for_llm)
    from webskill import context
    from webskill.application.code_agent.tools._web import tool_web_fetch

    assert WEB_TOOL_RESULT_LLM_LIMIT == context.WEB_TOOL_RESULT_LLM_LIMIT == 80000
    assert WEB_RESULT_TOOLS == {"web_search", "web_fetch"}
    assert TOOL_RESULT_LLM_LIMIT == 20000  # run_bash, read_file and the rest: 12000 → 20000 (owner 2026-12-02)
    assert inspect.signature(tool_web_fetch).parameters["max_chars"].default == 40000
    assert context.WEB_FETCH_PAGE_CHARS == 40000
    assert context.WEB_FETCH_PAGE_MAX == 80000
    page = "Фильм. " * 4000  # ~28000 characters: a whole listing page
    assert _truncate_for_llm(page, WEB_TOOL_RESULT_LLM_LIMIT) == page
    assert _truncate_for_llm(page, TOOL_RESULT_LLM_LIMIT) != page


def test_the_loop_uses_the_web_budget_only_for_web_tools():
    from app.application.code_agent import agent_loop

    source = inspect.getsource(agent_loop)
    assert "WEB_TOOL_RESULT_LLM_LIMIT if name in WEB_RESULT_TOOLS else TOOL_RESULT_LLM_LIMIT" in source


def test_the_web_cli_reads_a_whole_page_when_the_backend_passes_no_max_chars():
    # The backend calls web.py fetch without --max-chars; its own default used to stay at 8000.
    import importlib.util
    from app.core.skill_modules import skill_root

    spec = importlib.util.spec_from_file_location("web_cli_probe", skill_root("web-research") / "web.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    assert cli.parser().parse_args(["fetch", "--url", "https://example.org"]).max_chars == 40000


def test_no_hidden_cap_below_the_limits_the_model_is_given():
    # 2026-12-02: the tool registry kept web results at 16000 while the skill and the loop allowed
    # 40000, so the raise never reached the model. Every cap on the way must match the limit.
    from app.application.code_agent import run_evidence
    from app.application.code_agent.loop_helpers import TOOL_RESULT_LLM_LIMIT, WEB_TOOL_RESULT_LLM_LIMIT
    from app.application.code_agent.tools import _shell
    from app.application.tool_registry.builtins import _build_native_code_agent_tools

    from app.core import tool_limits

    # One place for the numbers; the skill (a separate process) keeps an equal copy.
    assert (TOOL_RESULT_LLM_LIMIT, WEB_TOOL_RESULT_LLM_LIMIT) == (tool_limits.TOOL_RESULT_CHARS, tool_limits.WEB_RESULT_CHARS)
    from webskill import context
    assert context.WEB_TOOL_RESULT_LLM_LIMIT == tool_limits.WEB_RESULT_CHARS
    caps = {tool["name"]: tool["max_output_chars"] for tool in _build_native_code_agent_tools()}
    assert caps["web_search"] == caps["web_fetch"] == WEB_TOOL_RESULT_LLM_LIMIT
    # A command's stdout (cut in the middle) and stderr fit the model's share whole: errors are never cut.
    assert _shell._SHELL_STDOUT_LIMIT + _shell._SHELL_STDERR_LIMIT == TOOL_RESULT_LLM_LIMIT
    assert run_evidence._GROUNDING_FRAGMENT_CHARS == TOOL_RESULT_LLM_LIMIT


def test_answer_points_are_checked_against_the_whole_page_the_model_saw():
    from app.application.code_agent.tools import _web

    source = inspect.getsource(_web.tool_web_fetch)
    assert "page_texts[url] = block[:WEB_RESULT_CHARS]" in source
