"""How much of a tool's output the model sees — the only place for these numbers.

Owner 2026-12-02: «очень много бесполезных цифр и лимитов». The same caps used to live in five
places, and the web raise did not reach the model because one of them (the tool registry, 16000)
was forgotten. Every cap on the way to the model takes its value from here: the agent loop, the
tool registry, the answer checks and the shell. The web skill is a separate process without Elira
imports; its copy in skills/web-research/webskill/context.py is kept equal by
backend/tests/test_web_limits_1m.py.

Sized for Inkling's 1M-token window.
"""

TOOL_RESULT_CHARS = 20_000  # file reads, commands, SSH and every other tool
WEB_RESULT_CHARS = 80_000   # web_search and web_fetch; one page is read up to half of it
