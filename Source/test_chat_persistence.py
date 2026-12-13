import importlib.util
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).parent
SPEC = importlib.util.spec_from_file_location("project_ai_chat_test", ROOT / "app.py")
app = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(app)


def test_conversations_are_independent_and_saved_as_json_files():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        db_path = root / "project_ai.sqlite3"
        chats_dir = root / "Chats"
        with patch.object(app, "DB_PATH", db_path), patch.object(app, "CHATS_DIR", chats_dir):
            app.init_db()
            first = app.create_conversation(model_version_id="ver_a", title="Первый чат", model_path="C:/models/a.gguf")
            second = app.create_conversation(model_version_id="ver_b", title="Второй чат", model_path="C:/models/b.gguf")
            app.save_chat_message(first["id"], "user", "Привет")
            app.save_chat_message(first["id"], "assistant", "Здравствуйте")
            app.save_chat_message(second["id"], "user", "Другой вопрос")
            app.set_conversation_model(first["id"], "ver_c", "C:/models/c.gguf")
            app.rename_conversation(first["id"], "Переименованный")

            chats = app.list_conversations()
            assert len(chats) == 2
            stored_first = app.get_conversation(first["id"])
            assert stored_first["title"] == "Переименованный"
            assert stored_first["model_version_id"] == "ver_c"
            assert stored_first["model_path"] == "C:/models/c.gguf"
            assert app.load_chat_messages(first["id"])[-1]["content"] == "Здравствуйте"
            assert len(app.load_chat_messages(second["id"])) == 1

            chat_file = chats_dir / f"{first['id']}.json"
            assert chat_file.is_file()
            payload = json.loads(chat_file.read_text("utf-8"))
            assert payload["title"] == "Переименованный"
            assert payload["model_version_id"] == "ver_c"
            assert [m["role"] for m in payload["messages"]] == ["user", "assistant"]

            app.delete_conversation(first["id"])
            assert app.get_conversation(first["id"]) is None
            assert not chat_file.exists()
            assert len(app.list_conversations()) == 1


if __name__ == "__main__":
    test_conversations_are_independent_and_saved_as_json_files()
    print("Chat persistence tests passed")
