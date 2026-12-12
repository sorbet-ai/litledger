"""Projects: listing them and moving works between them with what the project added (tags, notes, read state)."""
import pytest
from fastapi.testclient import TestClient

from litledger.db import Actor
from litledger.server.app import create_app

from conftest import call, make_ledger, wid

PAPERS = ["1706.03762", "10.18653/v1/N19-1423", "2412.06464"]


def _in(lg, project):
    return Actor(principal_id=None, name="tester", kind="agent", project=project)


def _setup(lg, actor):
    call(lg, actor, "resolve", items=PAPERS[:2], add=True, tags=["nlp", "phase:baselines"], why="transformer baselines")
    call(lg, actor, "resolve", items=PAPERS[2:], add=True, tags=["delta"], why="delta rule")
    call(lg, actor, "note", items=[{"work": "vaswani2017attention", "text": "self-attention replaces recurrence", "tags": ["key"]}])
    call(lg, actor, "update_work", items=[{"work": "vaswani2017attention", "read": "skimmed"}])
    call(lg, actor, "tag", action="define", tags=["nlp"], description="language models")


def test_list_projects(lg, actor):
    _setup(lg, actor)
    call(lg, _in(lg, "other"), "resolve", items=PAPERS[:1], add=True)
    out = call(lg, actor, "project")
    assert out.splitlines()[0] == "2 projects · current=t"
    assert "t · 3 works" in out and "other · 1 works" in out
    limited = Actor(principal_id=None, name="tester", kind="agent", project="t", projects=("t",))
    assert "other" not in call(lg, limited, "project")


def test_move_by_tag_takes_tags_notes_and_read_state(lg, actor):
    _setup(lg, actor)
    dry = call(lg, actor, "project", action="move", tags=["nlp"], to="nlp-proj", dry_run=True)
    assert dry.startswith("would move 2 works t → nlp-proj") and "1 notes" in dry
    assert call(lg, actor, "find").startswith("3 works")
    out = call(lg, actor, "project", action="move", tags=["nlp"], to="nlp-proj")
    assert out.startswith("ok moved 2 works t → nlp-proj") and "1 notes" in out, out
    assert call(lg, actor, "find").startswith("1 work")
    there = _in(lg, "nlp-proj")
    listing = call(lg, there, "find")
    assert listing.startswith("2 works") and "why: transformer baselines" in listing and "read: skimmed" in listing
    assert call(lg, there, "find", tags=["phase:*"]).startswith("2 works")
    tags = call(lg, there, "tag", action="list")
    assert "nlp · 2 · language models" in tags and "key · 1" in tags and "delta" not in tags
    assert "self-attention replaces recurrence" in call(lg, there, "work", work="vaswani2017attention", include=["notes"])
    assert "self-attention" in call(lg, there, "find", query="recurrence", kind="notes")
    assert "self-attention" not in call(lg, actor, "find", query="recurrence", kind="notes")
    left = call(lg, actor, "tag", action="list")  # the tags stay defined in the old project, with nothing on them
    assert "nlp · 0" in left and "delta · 1" in left
    with lg.db.read() as conn:
        ops = [(r["project"], r["op"]) for r in conn.execute("SELECT project, op FROM journal WHERE op='project.move'")]
    assert sorted(ops) == [("nlp-proj", "project.move"), ("t", "project.move")]


def test_move_by_citekey_and_into_a_project_that_has_the_work(lg, actor):
    _setup(lg, actor)
    there = _in(lg, "other")
    call(lg, there, "resolve", items=PAPERS[:1], add=True, why="kept")
    out = call(lg, actor, "project", action="move", works=["vaswani2017attention", "yang2024gated"], to="other")
    assert out.startswith("ok moved 2 works t → other · 1 already there"), out
    listing = call(lg, there, "find")
    assert listing.startswith("2 works") and "why: kept" in listing and "read: skimmed" in listing and "why: delta rule" in listing
    assert call(lg, actor, "find").startswith("1 work")
    # moving back restores the removed rows rather than failing on them
    assert call(lg, there, "project", action="move", works=["yang2024gated"], to="t").startswith("ok moved 1 works other → t")
    assert "delta" in call(lg, actor, "find", tags=["delta"])


def test_move_takes_knowledge_that_only_concerns_the_moved_works(lg, actor):
    _setup(lg, actor)
    call(lg, actor, "entity", items=[{"kind": "idea", "title": "Attention as memory", "from": "vaswani2017attention", "rel": "about"},
                                     {"kind": "idea", "title": "Shared idea", "from": "devlin2019bert", "rel": "about"}])
    call(lg, actor, "link", items=[{"source": "idea:shared-idea", "target": "yang2024gated", "relation": "about"},
                                   {"source": "vaswani2017attention", "target": "devlin2019bert", "relation": "extends"}])
    out = call(lg, actor, "project", action="move", works=["vaswani2017attention", "devlin2019bert"], to="nlp-proj")
    assert "1 entities" in out and "left there" in out, out
    assert "Attention as memory" in call(lg, _in(lg, "nlp-proj"), "entity", action="list")
    assert "Shared idea" in call(lg, actor, "entity", action="list")  # still linked to a work that stayed
    with lg.db.read() as conn:
        a, b = wid(lg, "vaswani2017attention"), wid(lg, "devlin2019bert")
        assert conn.execute("SELECT project FROM links WHERE source=? AND target=?", (a, b)).fetchone()[0] == ""  # library-wide
        assert {tuple(r) for r in conn.execute("SELECT id, project FROM entities WHERE kind='idea'")} == {
            ("idea:attention-as-memory", "nlp-proj"), ("idea:shared-idea", "t")}
        scopes = {r[0] for r in conn.execute("SELECT project FROM links WHERE source LIKE 'idea:%' OR target LIKE 'idea:%'")}
        assert scopes == {"nlp-proj", "t"}  # each idea's links went where the idea is


def test_move_errors(lg, actor):
    _setup(lg, actor)
    assert call(lg, actor, "project", action="move", tags=["nlp"]).startswith("error: `to` required")
    assert call(lg, actor, "project", action="move", tags=["nlp"], to="t").startswith("error: the works are already in t")
    assert call(lg, actor, "project", action="move", to="x").startswith("error: say which works")
    assert call(lg, actor, "project", action="move", to="x", works=["yang2024gated"], tags=["nlp"]).startswith("error: say which works")
    assert call(lg, actor, "project", action="move", to="x", tags=["nope"]).startswith("no_match")
    assert call(lg, _in(lg, "empty"), "project", action="move", to="x", works=["yang2024gated"]).startswith("no_match")
    limited = Actor(principal_id=None, name="tester", kind="agent", project="t", projects=("t",))
    assert call(lg, limited, "project", action="move", to="x", tags=["nlp"]).startswith("error: this sign-in may only use: t")
    assert call(lg, actor, "find").startswith("3 works")


def test_writes_need_a_named_project(lg, actor):
    _setup(lg, actor)
    nobody = Actor(principal_id=None, name="tester", kind="agent", unset=True)  # as a request without a project arrives
    out = call(lg, nobody, "resolve", items=PAPERS[:1], add=True)
    assert out.startswith("error: no project named") and "Existing: t." in out, out
    for name, args in [("note", {"items": [{"work": "vaswani2017attention", "text": "x"}]}),
                       ("tag", {"action": "apply", "tags": ["a"], "works": ["vaswani2017attention"]}),
                       ("entity", {"items": [{"kind": "idea", "title": "X"}]}),
                       ("curriculum", {"title": "C", "ops": []}),
                       ("update_work", {"items": [{"work": "vaswani2017attention", "read": "full"}]})]:
        nobody = Actor(principal_id=None, name="tester", kind="agent", unset=True)
        assert call(lg, nobody, name, **args).startswith("error: no project named"), name
    with lg.db.read() as conn:
        assert not conn.execute("SELECT 1 FROM projects WHERE id='default'").fetchone()
    # reading needs no project, and naming one on the call is enough to write
    nobody = Actor(principal_id=None, name="tester", kind="agent", unset=True)
    assert call(lg, nobody, "find", scope="library").startswith("3 works")
    assert call(lg, nobody, "resolve", items=PAPERS[:1]).startswith("ok")
    assert call(lg, nobody, "tag").startswith("no tags")
    assert call(lg, nobody, "resolve", items=PAPERS[:1], add=True, project="fresh").startswith("ok 1/1")


@pytest.fixture
def client(tmp_path):
    lg = make_ledger(tmp_path)
    with TestClient(create_app(ledger=lg)) as c:
        c.headers.update({"Authorization": f"Bearer {(lg.settings.token_dir / 'admin').read_text().strip()}"})
        yield c


def test_a_request_without_a_project_is_unset(client):
    r = client.post("/api/v1/tools/resolve", json={"items": ["2412.06464"], "add": True})
    assert "no project named" in r.text
    r = client.post("/api/v1/tools/resolve", json={"items": ["2412.06464"], "add": True}, headers={"X-Litledger-Project": "t"})
    assert "ok 1/1" in r.text
