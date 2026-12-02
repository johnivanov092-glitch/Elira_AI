"""2026-12-02: Playwright saved screenshots as "./name.png" in its own folder (data/mcp/playwright);
Elira took the path for the chat folder, resource_publish failed twice and she searched the disk."""
from app.application.tool_providers import mcp_provider
from app.application.tool_providers.mcp_provider import _server_saved_files

PLAYWRIGHT_RESULT = (
    "### Result\n- [Screenshot of Постер](./shkatulka-poster.png)\n### Ran Playwright code\n```js\n"
    "await page.screenshot({\n  path: './shkatulka-poster.png',\n  type: 'png'\n});\n```\n"
    "- New console entries: .playwright-mcp\\console.log#L7\n- [Missing](./never-saved.png)"
)


def test_a_saved_file_gets_its_full_path_once(tmp_path):
    (tmp_path / "shkatulka-poster.png").write_bytes(b"png")
    note = _server_saved_files(PLAYWRIGHT_RESULT, str(tmp_path))
    full = str((tmp_path / "shkatulka-poster.png").resolve())
    assert note.count(full) == 1
    assert "./shkatulka-poster.png = " + full in note
    assert "never-saved" not in note  # only files that exist


def test_nothing_is_added_without_files_or_a_folder(tmp_path):
    assert _server_saved_files(PLAYWRIGHT_RESULT, None) == ""
    assert _server_saved_files("no paths here", str(tmp_path)) == ""
    outside = tmp_path / "outside.txt"
    outside.write_text("x", encoding="utf-8")
    server = tmp_path / "server"
    server.mkdir()
    assert _server_saved_files("see ../outside.txt", str(server)) == ""  # never leaves the folder


def test_dispatch_appends_the_note_for_a_stdio_server(tmp_path, monkeypatch):
    (tmp_path / "shot.png").write_bytes(b"png")

    class Client:
        cwd = str(tmp_path)

        def call_tool(self, name, args):
            return {"content": [{"type": "text", "text": "- [Screenshot](./shot.png)"}]}

    monkeypatch.setattr(mcp_provider, "get_live_client", lambda server_id: Client())
    provider = mcp_provider.McpToolProvider("playwright")
    monkeypatch.setattr(provider, "_qualified_to_original", {"playwright__browser_take_screenshot": "browser_take_screenshot"}, raising=False)
    monkeypatch.setattr(provider, "_owned", {"playwright__browser_take_screenshot"}, raising=False)
    monkeypatch.setattr(provider, "_populated", True, raising=False)
    result = provider.dispatch("playwright__browser_take_screenshot", {})
    assert result["ok"] is True
    assert str((tmp_path / "shot.png").resolve()) in result["text"]
