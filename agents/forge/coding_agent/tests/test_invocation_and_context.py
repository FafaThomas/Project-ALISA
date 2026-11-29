import pytest
from conftest import ScriptedLLM

from coding_agent import CodingAgent
from coding_agent.core.context import ForgeRAGContextProvider, MarkdownContextProvider, build_context_provider
from coding_agent.core.models import CodingRequest, InvocationContext, InvocationSource
from coding_agent.core.registry import get_role
from coding_agent.core.workspace import Workspace

UI = InvocationContext(source=InvocationSource.UI)


class FakeRetriever:
    def __init__(self, hits=None, fail=False):
        self.hits = hits or []
        self.fail = fail
        self.calls = []

    def search(self, query, faction_ids, top_k=5, source_id=None):
        self.calls.append({"query": query, "factions": faction_ids, "top_k": top_k, "source_id": source_id})
        if self.fail:
            raise ConnectionError("qdrant down")
        return self.hits


# ------------------------------------------------------------- invocation rules
@pytest.mark.parametrize("source", [InvocationSource.API, InvocationSource.UI, InvocationSource.CLI])
def test_only_forge_may_attach_rag(source):
    with pytest.raises(ValueError, match="Only a Forge invocation"):
        InvocationContext(source=source, knowledge=FakeRetriever())
    assert not InvocationContext(source=source).rag_enabled


def test_forge_without_retriever_uses_markdown(tmp_path):
    invocation = InvocationContext(source=InvocationSource.FORGE)
    assert not invocation.rag_enabled
    assert isinstance(build_context_provider(Workspace(tmp_path), invocation), MarkdownContextProvider)


def test_forge_with_retriever_uses_rag(tmp_path):
    invocation = InvocationContext(source=InvocationSource.FORGE, knowledge=FakeRetriever(),
                                   knowledge_factions=("forge", "pentagram"), knowledge_source_id="src-1")
    provider = build_context_provider(Workspace(tmp_path), invocation)
    assert isinstance(provider, ForgeRAGContextProvider)
    assert provider.factions == ["forge", "pentagram"] and provider.source_id == "src-1"


def test_request_payload_validation():
    request = CodingRequest.from_payload({"task": "x", "workspace": "w", "constraints": ["a"]})
    assert request.constraints == ["a"] and request.mode == "apply"
    with pytest.raises(ValueError, match="unknown request fields"):
        CodingRequest.from_payload({"task": "x", "workspace": "w", "knowledge": "sneaky"})
    with pytest.raises(ValueError):
        CodingRequest.from_payload({"task": " ", "workspace": "w"})
    with pytest.raises(ValueError):
        CodingRequest.from_payload({"task": "x", "workspace": "w", "constraints": "not a list"})


# ------------------------------------------------------------ markdown context
def _workspace(tmp_path):
    (tmp_path / "README.md").write_text("# Billing service\nUses SQLite.", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "invoice.py").write_text("def total_invoice(items):\n    return sum(items)\n", encoding="utf-8")
    (tmp_path / "src" / "unrelated.py").write_text("def hello():\n    pass\n", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
    memory = tmp_path / ".coding-agent" / "memory"
    memory.mkdir(parents=True)
    (memory / "CONVENTIONS.md").write_text("Use snake_case everywhere.", encoding="utf-8")
    return Workspace(tmp_path)


def test_markdown_context_includes_docs_memory_and_ranked_source(tmp_path):
    provider = MarkdownContextProvider(_workspace(tmp_path))
    provider.remember("Task: earlier run\n- Decided to keep SQLite")
    text = provider.gather("fix the invoice total", get_role("requirements_analyst")).render(20000)
    assert "Billing service" in text
    assert "snake_case" in text
    assert "Decided to keep SQLite" in text
    assert "Related source src/invoice.py" in text
    assert "unrelated.py" not in text.split("Workspace file map")[0]
    assert ".env" not in text


def test_related_source_shows_this_runs_version_not_the_file_on_disk(tmp_path):
    # A repair of main.py once saw invoice.py as it was before the run and reported the build "not applied".
    provider = MarkdownContextProvider(_workspace(tmp_path))
    changed = {"src/invoice.py": "def total_invoice(items):\n    return round(sum(items), 2)  # RUN VERSION\n"}
    reader = lambda path: changed.get(path, provider.workspace.read_text(path))  # noqa: E731
    text = provider.gather("fix the invoice total", get_role("debugging_specialist"), focus_files=["src/unrelated.py"],
                           reader=reader).render(20000)
    assert "Related source src/invoice.py" in text
    assert "RUN VERSION" in text and "return sum(items)" not in text
    on_disk = provider.gather("fix the invoice total", get_role("debugging_specialist")).render(20000)
    assert "return sum(items)" in on_disk  # without a reader: the workspace as it is


def test_markdown_context_shows_assigned_files_through_reader(tmp_path):
    provider = MarkdownContextProvider(_workspace(tmp_path))
    reader = lambda path: "PROPOSED CONTENT" if path == "src/invoice.py" else None  # noqa: E731
    text = provider.gather("x", get_role("python_developer"), focus_files=["src/invoice.py", "src/new.py"],
                           reader=reader).render(20000)
    assert "PROPOSED CONTENT" in text
    assert "src/new.py" in text and "does not exist yet" in text


def test_memory_is_compacted(tmp_path):
    provider = MarkdownContextProvider(Workspace(tmp_path))
    for i in range(30):
        provider.remember(f"Task: run {i}")
    memory = (tmp_path / ".coding-agent" / "memory" / "PROJECT_MEMORY.md").read_text(encoding="utf-8")
    assert "run 29" in memory and "run 0\n" not in memory
    assert memory.count("\n## ") == 15


def test_render_respects_budget(tmp_path):
    provider = MarkdownContextProvider(_workspace(tmp_path))
    text = provider.gather("invoice", get_role("requirements_analyst")).render(400)
    assert len(text) < 700


# ---------------------------------------------------------------- RAG context
def test_rag_context_adds_forge_knowledge(tmp_path):
    retriever = FakeRetriever([
        {"relative_path": "docs/billing.md", "text": "Invoices are rounded half-even.", "score": 0.91,
         "faction_id": "forge"},
        {"relative_path": "src/invoice.py", "text": "duplicate of focus file", "score": 0.5},
    ])
    invocation = InvocationContext(source=InvocationSource.FORGE, knowledge=retriever)
    provider = build_context_provider(_workspace(tmp_path), invocation)
    text = provider.gather("invoice rounding", get_role("python_developer"),
                           focus_files=["src/invoice.py"]).render(20000)
    assert "Invoices are rounded half-even." in text
    assert "Forge knowledge: docs/billing.md" in text
    assert "duplicate of focus file" not in text
    assert retriever.calls[0]["factions"] == ["forge"]
    assert "Python Developer" in retriever.calls[0]["query"]


def test_rag_failure_falls_back_to_lexical(tmp_path):
    invocation = InvocationContext(source=InvocationSource.FORGE, knowledge=FakeRetriever(fail=True))
    provider = build_context_provider(_workspace(tmp_path), invocation)
    text = provider.gather("invoice total", get_role("python_developer")).render(20000)
    assert "Forge retrieval was unavailable" in text
    assert "Related source src/invoice.py" in text


# ---------------------------------------------------------------- the run's own state, not the disk's
def test_the_file_map_and_related_source_include_what_the_run_created_and_drop_what_it_deleted(tmp_path):
    provider = MarkdownContextProvider(_workspace(tmp_path))
    now = {"src/invoice.py": "def total_invoice(items):\n    return sum(items)\n",
           "src/enemies.py": "def spawn_enemies():\n    return ['BRAND NEW invoice helper']\n"}  # created this run
    files = ["README.md", "src/enemies.py", "src/invoice.py"]  # src/unrelated.py was deleted this run
    text = provider.gather("invoice helper", get_role("debugging_specialist"), reader=now.get, files=files).render(20000)
    file_map = text.split("Workspace file map", 1)[1].split("\n\n", 1)[0]
    assert "src/enemies.py" in file_map and "src/unrelated.py" not in file_map
    assert "Related source src/enemies.py" in text and "BRAND NEW invoice helper" in text
    assert "empty workspace" not in provider.file_map(files=["main.py"])
    assert "empty workspace" in provider.file_map(files=[])


def test_rag_hits_on_files_this_run_changed_show_them_as_they_are_now(tmp_path):
    retriever = FakeRetriever([
        {"relative_path": "src/invoice.py", "text": "INDEXED BEFORE THE RUN", "score": 0.9},
        {"relative_path": "src/unrelated.py", "text": "INDEXED, DELETED THIS RUN", "score": 0.8},
        {"relative_path": "docs/billing.md", "text": "Invoices are rounded half-even.", "score": 0.7},
    ])
    workspace = _workspace(tmp_path)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "billing.md").write_text("Invoices are rounded half-even.", encoding="utf-8")
    provider = build_context_provider(workspace, InvocationContext(source=InvocationSource.FORGE, knowledge=retriever))
    now = {"src/invoice.py": "def total_invoice(items):\n    return round(sum(items), 2)  # RUN VERSION\n",
           "docs/billing.md": workspace.read_text("docs/billing.md")}
    text = provider.gather("invoice rounding", get_role("debugging_specialist"), reader=now.get,
                           files=sorted(now)).render(20000)
    assert "INDEXED BEFORE THE RUN" not in text and "RUN VERSION" in text
    assert "Related source src/invoice.py (changed this run)" in text
    assert "INDEXED, DELETED THIS RUN" not in text
    assert "Forge knowledge: docs/billing.md" in text  # unchanged: the indexed chunk is still right


def test_every_prompt_in_a_run_sees_the_run_not_the_disk(tmp_path, monkeypatch):
    """The Doom test, run 2: the developer rewrote files, then the Debugging Specialist's prompts showed
    the versions from before the run. Here: one file changed and one created by the build, then a test
    run that crashes so a repair round happens. No prompt after the build may show the old version."""
    monkeypatch.setenv("CODING_AGENT_TEST_RUN", "repair")
    monkeypatch.setenv("CODING_AGENT_TEST_TIMEOUT", "5")
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "world.py").write_text('def spawn():\n    return "OLD_SPAWN inside a wall"\n', encoding="utf-8")
    (ws / "main.py").write_text('from world import spawn\nfrom enemies import wave\n\n'
                                'if __name__ == "__main__":\n    print(spawn(), wave())\n', encoding="utf-8")
    built = {"summary": "moved the spawn, added enemies", "files": [
        {"path": "world.py", "action": "modify",
         "content": 'def spawn():\n    raise RuntimeError("NEW_SPAWN blocked")\n'},
        {"path": "enemies.py", "action": "create", "content": 'def wave():\n    return "BRAND_NEW_ENEMY wave"\n'}]}

    def debugger(prompt, schema):
        if "commands" in (schema or {}).get("properties", {}):
            return {"summary": "plan", "commands": [{"command": "python main.py", "purpose": "start"}]}
        return {"summary": "looked", "files": []}

    llm = ScriptedLLM({"python_developer": built, "debugging_specialist": debugger})
    CodingAgent.with_client(llm).unit("python_developer").run(
        CodingRequest(task="Fix the world spawn and add an enemies wave", workspace=str(ws)), UI)
    after_build = [c["prompt"] for c in llm.calls if c["role"] == "debugging_specialist"]
    assert len(after_build) >= 2  # the test plan and at least one repair round
    for prompt in after_build:
        assert "OLD_SPAWN" not in prompt  # the old world.py is gone everywhere
        file_map = prompt.split("Workspace file map", 1)[1].split("\n\n", 1)[0]
        assert "enemies.py" in file_map  # the file the run created is part of the project
    plan = after_build[0]
    assert "NEW_SPAWN" in plan and "BRAND_NEW_ENEMY" in plan  # related source: the run's versions
