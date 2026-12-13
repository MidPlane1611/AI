import importlib.util
import json
import os
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).parent
SPEC = importlib.util.spec_from_file_location("project_ai_app", ROOT / "app.py")
app = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(app)
app.init_db()


def test_split_chunks():
    chunks = app.split_chunks("A paragraph.\n\n" + ("B" * 4000) + "\n\nLast paragraph.", 900, 80)
    assert len(chunks) >= 5
    assert all(chunks)


def test_zip_path_guard():
    assert app.safe_zip_name("src/main.py") == "src/main.py"
    for name in ("../escape.txt", "..\\escape.txt", "C:/escape.txt", "/absolute.txt"):
        try:
            app.safe_zip_name(name)
        except ValueError:
            pass
        else:
            raise AssertionError(f"Unsafe ZIP path accepted: {name}")


def test_knowledge_and_dataset_and_loss():
    source = ROOT / "_test_knowledge.txt"
    source.write_text("Java is a programming language.\n\nGradle builds Java projects.", "utf-8")
    try:
        doc_id, count = app.add_knowledge_file(source)
        assert doc_id > 0 and count >= 1
        results = app.retrieve_context("How does Gradle build Java projects?")
        assert results
        ds = ROOT / "_test_dataset.jsonl"
        ds.write_text(json.dumps({"instruction": "Say hello", "output": "Hello"}) + "\n", "utf-8")
        assert app.import_dataset_file(ds) == 1
        loss = ROOT / "_test_loss.csv"
        loss.write_text("step,loss\n1,2.1\n2,1.8\n", "utf-8")
        assert app.import_loss_file(loss) == 2
        assert len(app.get_loss_points()) >= 2
    finally:
        for p in (source, ROOT / "_test_dataset.jsonl", ROOT / "_test_loss.csv"):
            try:
                p.unlink()
            except OSError:
                pass
        if 'doc_id' in locals():
            app.delete_knowledge(doc_id)


def test_zip_roundtrip():
    sample = app.SANDBOX_DIR / "test_item.txt"
    sample.write_text("zip check", "utf-8")
    archive = ROOT / "_test_export.zip"
    try:
        assert app.export_sandbox_zip(archive) >= 1
        with zipfile.ZipFile(archive) as zf:
            assert "test_item.txt" in zf.namelist()
            assert zf.read("test_item.txt") == b"zip check"
    finally:
        sample.unlink(missing_ok=True)
        archive.unlink(missing_ok=True)


def test_folder_import_collection():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "guide.txt").write_text("First guide", "utf-8")
        nested = root / "subfolder"
        nested.mkdir()
        (nested / "notes.md").write_text("Nested notes", "utf-8")
        ignored_dir = root / "node_modules"
        ignored_dir.mkdir()
        (ignored_dir / "skip.txt").write_text("Do not import", "utf-8")
        (root / "image.png").write_bytes(b"not text")
        files, ignored = app.collect_knowledge_files(root)
        names = {p.name for p in files}
        assert names == {"guide.txt", "notes.md"}
        assert ignored == 1


def test_groq_model_payload():
    class FakeResponse:
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False
        def read(self, _limit=-1):
            return json.dumps({"choices": [{"message": {"content": "Совет консультанта"}}]}).encode("utf-8")

    captured = {}
    def fake_urlopen(request, timeout=0):
        captured["url"] = request.full_url
        captured["payload"] = json.loads(request.data.decode("utf-8"))
        captured["timeout"] = timeout
        return FakeResponse()

    settings = {"groq_auto_consult": True, "groq_model": "openai/gpt-oss-20b"}
    with patch.object(app, "get_groq_key", return_value="test-key"), patch.object(app.urllib.request, "urlopen", side_effect=fake_urlopen):
        result = app.groq_request(settings, [{"role": "user", "content": "Проверь ответ"}], 0.6)
    assert result == "Совет консультанта"
    assert captured["url"].endswith("/chat/completions")
    assert captured["payload"]["model"] == "openai/gpt-oss-20b"
    assert captured["payload"]["max_completion_tokens"] == 1200
    assert captured["payload"]["reasoning_effort"] == "medium"
    assert "max_tokens" not in captured["payload"]


def test_old_manual_groq_setting_does_not_enable_auto_consult():
    with tempfile.TemporaryDirectory() as tmp:
        settings_path = Path(tmp) / "settings.json"
        settings_path.write_text(json.dumps({
            "groq_enabled": True,
            "groq_model": "llama-3.3-70b-versatile",
        }), "utf-8")
        with patch.object(app, "SETTINGS_PATH", settings_path):
            settings = app.load_settings()
        assert settings["groq_auto_consult"] is False
        assert settings["groq_model"] == "openai/gpt-oss-20b"



def test_persistent_activity_log():
    event = app.add_activity_event("files", "Тестовая запись активности", "Проверка точного времени", "done")
    assert event["id"] > 0
    assert "." in event["occurred_at"]
    rows = app.list_activity_events("files", 10)
    assert rows
    assert rows[0]["id"] == event["id"]
    assert rows[0]["action"] == "Тестовая запись активности"
    assert rows[0]["details"] == "Проверка точного времени"


def test_sandbox_change_summary():
    before = {"old.txt": ("файл", 10, 100), "same.txt": ("файл", 5, 200), "empty": ("папка", 0, 100)}
    after = {"new.txt": ("файл", 20, 300), "same.txt": ("файл", 7, 250), "empty": ("папка", 0, 101)}
    result = app.describe_sandbox_changes(before, after)
    assert "Созданы (1): new.txt [файл]" in result
    assert "Изменены (2): empty [папка], same.txt [файл]" in result
    assert "Удалены (1): old.txt [файл]" in result


if __name__ == "__main__":
    test_split_chunks()
    test_zip_path_guard()
    test_knowledge_and_dataset_and_loss()
    test_zip_roundtrip()
    test_folder_import_collection()
    test_groq_model_payload()
    test_old_manual_groq_setting_does_not_enable_auto_consult()
    test_persistent_activity_log()
    test_sandbox_change_summary()
    print("All Project AI core tests passed")
