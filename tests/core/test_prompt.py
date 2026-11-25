from changeworks.core.harness import prompt
from changeworks.core.harness.prompt import (
    build_request,
    estimate_tokens,
    load_instructions,
    prefix_hash,
    request_sizes,
)

TASK = {"role": "user", "content": "Add a billing category."}
REPLY = {"role": "assistant", "content": "Reading.", "calls": []}


def test_instructions_come_from_agents_md_and_are_capped(
    tmp_path, monkeypatch
):
    assert load_instructions(tmp_path) == ""
    (tmp_path / "AGENTS.md").write_text("Run the tests.\n", encoding="utf-8")
    assert load_instructions(tmp_path) == "Run the tests.\n"
    monkeypatch.setattr(prompt, "MAX_INSTRUCTION_CHARS", 7)
    assert load_instructions(tmp_path) == "Run the\n[cut: file too long]\n"


def test_request_puts_stable_parts_first_and_copies_the_messages():
    messages = [TASK]
    request = build_request("Run the tests.\n", messages)
    assert request.system.startswith(prompt.SYSTEM)
    assert request.system.endswith("(AGENTS.md)\nRun the tests.\n")
    assert [tool["name"] for tool in request.tools][:2] == [
        "read_file",
        "list_files",
    ]
    messages.append(REPLY)
    assert request.messages == [TASK]


def test_prefix_hash_ignores_the_conversation_but_not_the_instructions():
    first = build_request("Run the tests.\n", [TASK])
    later = build_request("Run the tests.\n", [TASK, REPLY])
    other = build_request("Skip the tests.\n", [TASK])
    assert prefix_hash(first) == prefix_hash(later)
    assert prefix_hash(first) != prefix_hash(other)
    assert len(prefix_hash(first)) == 12


def test_sizes_are_estimated_per_part():
    assert estimate_tokens("12345678") == 2
    sizes = request_sizes(build_request("", [TASK]))
    assert sizes["system"] == len(prompt.SYSTEM) // 4
    assert sizes["total"] == (
        sizes["system"] + sizes["tools"] + sizes["messages"]
    )
