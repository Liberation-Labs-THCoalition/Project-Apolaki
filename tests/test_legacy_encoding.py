"""Files written before every file call named UTF-8 are in the system's legacy encoding on Windows (often cp1252).
After the upgrade they are still read, and a beliefs file that can't be read is kept, not overwritten."""
import json
import locale

import pytest

from apolaki.agent import config

QUOTED = "Reviewers liked the \u201cseed swap\u201d post \u2014 keep it short"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("APOLAKI_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("APOLAKI_BRAND_FILE", raising=False)
    return tmp_path / "home"


@pytest.fixture
def windows_locale(monkeypatch):
    monkeypatch.setattr(locale, "getpreferredencoding", lambda do_setlocale=True: "cp1252")


def belief_row(content):
    return {"id": "b1", "content": content, "confidence": 0.8, "status": "active", "source": "review",
            "tags": ["social"], "created_at": "2026-11-20T10:00:00+00:00", "evidence": ["20261120_100000"]}


def test_utf8_files_read_as_before(tmp_path):
    p = tmp_path / "f.json"
    p.write_bytes(QUOTED.encode("utf-8"))
    assert config.read_kept_text(p) == QUOTED


def test_a_legacy_windows_file_is_read_in_the_legacy_encoding(tmp_path, windows_locale):
    p = tmp_path / "f.json"
    p.write_bytes(QUOTED.encode("cp1252"))
    assert config.read_kept_text(p) == QUOTED


def test_on_a_utf8_system_a_bad_file_still_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(locale, "getpreferredencoding", lambda do_setlocale=True: "UTF-8")
    p = tmp_path / "f.json"
    p.write_bytes(QUOTED.encode("cp1252"))
    with pytest.raises(UnicodeDecodeError):
        config.read_kept_text(p)


def test_old_beliefs_and_queue_items_survive_the_upgrade(home, windows_locale):
    from apolaki.agent.agent import list_queue
    from apolaki.engine import BELIEFS_FILE, ApolakiEngine
    home.mkdir(parents=True)
    (home / BELIEFS_FILE).write_bytes(json.dumps([belief_row(QUOTED)], ensure_ascii=False).encode("cp1252"))
    queue = home / "approval-queue"
    queue.mkdir()
    item = {"id": "20261120_100000", "content": QUOTED, "content_type": "social", "status": "approved",
            "review_note": "\u201cgood\u201d"}
    (queue / "20261120_100000_social.json").write_bytes(json.dumps(item, ensure_ascii=False).encode("cp1252"))

    class Agent:
        def draft_content(self, *a, **kw):
            return {"draft": "", "status": "queued_for_review", "queue_id": "q"}

    e = ApolakiEngine(Agent())
    assert [b.content for b in e.bdi.list_beliefs()] == [QUOTED]
    assert [i["content"] for i in list_queue()] == [QUOTED]


def test_an_unreadable_beliefs_file_is_kept_before_the_first_save(home, monkeypatch):
    from apolaki.engine import BELIEFS_FILE, ApolakiEngine
    monkeypatch.setattr(locale, "getpreferredencoding", lambda do_setlocale=True: "UTF-8")
    home.mkdir(parents=True)
    raw = json.dumps([belief_row(QUOTED)], ensure_ascii=False).encode("cp1252")
    (home / BELIEFS_FILE).write_bytes(raw)

    class Agent:
        def draft_content(self, *a, **kw):
            return {"draft": "", "status": "queued_for_review", "queue_id": "q"}

    e = ApolakiEngine(Agent())
    assert e.bdi.list_beliefs() == []
    e._save_beliefs()
    assert (home / (BELIEFS_FILE + ".unreadable")).read_bytes() == raw
    assert json.loads((home / BELIEFS_FILE).read_text(encoding="utf-8")) == []


def test_a_second_unreadable_file_is_kept_beside_the_first_and_named_in_a_warning(home, monkeypatch, caplog):
    from apolaki.engine import BELIEFS_FILE, ApolakiEngine
    monkeypatch.setattr(locale, "getpreferredencoding", lambda do_setlocale=True: "UTF-8")
    home.mkdir(parents=True)
    first, second = b"\x93not json one", b"\x93not json two"
    (home / (BELIEFS_FILE + ".unreadable")).write_bytes(first)
    (home / BELIEFS_FILE).write_bytes(second)

    class Agent:
        def draft_content(self, *a, **kw):
            return {"draft": "", "status": "queued_for_review", "queue_id": "q"}

    e = ApolakiEngine(Agent())
    with caplog.at_level("WARNING", logger="apolaki.engine"):
        e._save_beliefs()
    assert (home / (BELIEFS_FILE + ".unreadable")).read_bytes() == first
    assert (home / (BELIEFS_FILE + ".unreadable.2")).read_bytes() == second
    assert any(BELIEFS_FILE + ".unreadable.2" in r.getMessage() for r in caplog.records)
