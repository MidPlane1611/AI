import importlib.util
import os
import tempfile
from pathlib import Path

with tempfile.TemporaryDirectory() as tmp:
    os.environ['LOCALAPPDATA'] = tmp
    ROOT = Path(__file__).parent
    SPEC = importlib.util.spec_from_file_location('project_ai_ui_smoke', ROOT / 'app.py')
    app = importlib.util.module_from_spec(SPEC)
    SPEC.loader.exec_module(app)
    app.init_db()
    root = app.Tk()
    root.withdraw()
    window = app.ProjectAIApp(root)
    root.update_idletasks()
    assert window.chat_view.cget('state') == 'disabled'
    assert window.chat_input.cget('state') == 'normal'
    assert window.chat_selector is not None
    assert window.chat_model_selector is not None
    assert window.current_chat_id
    assert len(app.list_conversations()) == 1
    assert app.conversation_file_path(window.current_chat_id).is_file()
    root.destroy()
print('Tkinter UI smoke test passed')
