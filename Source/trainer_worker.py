from __future__ import annotations

import argparse
import array
import ctypes
import json
import mmap
import os
import random
import signal
import sys
import time
from pathlib import Path
from typing import Any

# Keep this module free of PyTorch imports until the Windows memory Job Object is active.
PAD_ID = 0
BOS_ID = 1
EOS_ID = 2
FORMAT_VERSION = "project-ai-scratch-v1"

STOP_REQUESTED = False
JOB_HANDLE = None

# The trainer is launched with redirected stdout on Windows. Some Windows
# installations choose a legacy code page (for example cp1250/cp1252) for
# redirected Python streams. Russian progress messages then raise
# UnicodeEncodeError and terminate the worker with exit code 1. Force UTF-8
# for diagnostics, while emit() itself uses ASCII-safe JSON as an extra guard.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="backslashreplace", line_buffering=True)
    except (AttributeError, OSError, ValueError):
        pass


def emit(event: str, message: str, **extra: Any) -> None:
    payload = {"event": event, "message": message, **extra}
    line = json.dumps(payload, ensure_ascii=True, separators=(",", ":")) + "\n"
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is not None:
        buffer.write(line.encode("ascii"))
        buffer.flush()
    else:
        sys.stdout.write(line)
        sys.stdout.flush()


def request_stop(_signum=None, _frame=None) -> None:
    global STOP_REQUESTED
    STOP_REQUESTED = True


def apply_windows_memory_cap(limit_mb: int) -> None:
    """Apply a real Windows Job Object commit-memory cap to this worker process."""
    global JOB_HANDLE
    if os.name != "nt":
        emit("warning", "Жёсткий лимит commit-памяти Windows Job Object доступен только в Windows; включён программный контроль.")
        return

    from ctypes import wintypes

    class LARGE_INTEGER(ctypes.Union):
        _fields_ = [("QuadPart", ctypes.c_longlong)]

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class BASIC_LIMITS(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", LARGE_INTEGER),
            ("PerJobUserTimeLimit", LARGE_INTEGER),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class EXTENDED_LIMITS(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BASIC_LIMITS),
            ("IoInfo", IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.CreateJobObjectW(None, None)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    info = EXTENDED_LIMITS()
    cap_bytes = max(1024, int(limit_mb)) * 1024 * 1024
    # 0x100 = JOB_OBJECT_LIMIT_PROCESS_MEMORY; 0x200 = JOB_OBJECT_LIMIT_JOB_MEMORY.
    info.BasicLimitInformation.LimitFlags = 0x100 | 0x200
    info.ProcessMemoryLimit = cap_bytes
    info.JobMemoryLimit = cap_bytes
    if not kernel32.SetInformationJobObject(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
        error = ctypes.get_last_error()
        kernel32.CloseHandle(handle)
        raise ctypes.WinError(error)
    if not kernel32.AssignProcessToJobObject(handle, kernel32.GetCurrentProcess()):
        error = ctypes.get_last_error()
        kernel32.CloseHandle(handle)
        raise RuntimeError(
            "Windows не разрешила установить лимит памяти для процесса обучения. "
            "Обучение не запущено, чтобы не работать без заданного ограничения. "
            f"Код Windows: {error}."
        )
    JOB_HANDLE = handle  # Keep the handle alive until the worker exits.
    emit("memory", f"Жёсткий лимит commit-памяти процесса установлен: {limit_mb / 1024:.1f} ГБ.", limit_mb=limit_mb)


def private_memory_mb() -> float | None:
    if os.name != "nt":
        return None
    from ctypes import wintypes

    class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
            ("PrivateUsage", ctypes.c_size_t),
        ]

    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESS_MEMORY_COUNTERS_EX), wintypes.DWORD]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    counters = PROCESS_MEMORY_COUNTERS_EX()
    counters.cb = ctypes.sizeof(counters)
    if not psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
        return None
    return counters.PrivateUsage / (1024 * 1024)


def check_stop_file(model_dir: Path) -> bool:
    return STOP_REQUESTED or (model_dir / "stop.flag").exists()


def collect_corpus_files(source: Path) -> list[Path]:
    allowed = {
        ".txt", ".md", ".rst", ".log", ".py", ".gd", ".tscn", ".tres", ".json",
        ".yaml", ".yml", ".lua", ".luau", ".cs", ".cpp", ".h", ".hpp", ".c", ".go",
        ".rs", ".java", ".xml", ".html", ".css", ".sql", ".ps1", ".bat",
    }
    ignored_dirs = {".git", ".venv", "venv", "__pycache__", "node_modules", "build", "dist", ".godot"}
    source = source.expanduser().resolve()
    candidates: list[Path] = []
    dialogue_jsonl: list[Path] = []

    def collect_one(item: Path) -> None:
        item = item.expanduser().resolve()
        if item.is_file():
            if item.suffix.lower() == ".jsonl":
                dialogue_jsonl.append(item)
                return
            if item.suffix.lower() in allowed:
                candidates.append(item)
            return
        if item.is_dir():
            for path in item.rglob("*"):
                if path.is_symlink() or not path.is_file():
                    continue
                if path.suffix.lower() == ".jsonl":
                    dialogue_jsonl.append(path.resolve())
                    continue
                if path.suffix.lower() not in allowed:
                    continue
                try:
                    relative_parts = path.relative_to(item).parts
                except ValueError:
                    continue
                if any(part.lower() in ignored_dirs for part in relative_parts):
                    continue
                candidates.append(path.resolve())
            return
        raise FileNotFoundError(f"Источник корпуса не найден: {item}")

    if source.is_file() and source.suffix.lower() == ".corpuslist":
        try:
            manifest = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"Не удалось прочитать список источников корпуса: {exc}") from exc
        if not isinstance(manifest, list) or not manifest or not all(isinstance(item, str) for item in manifest):
            raise ValueError("Список источников корпуса повреждён или пуст.")
        for entry in manifest:
            collect_one(Path(entry))
    else:
        collect_one(source)

    if dialogue_jsonl:
        names = ", ".join(path.name for path in dialogue_jsonl[:4])
        extra = " и другие" if len(dialogue_jsonl) > 4 else ""
        raise ValueError(
            "Диалоговые JSONL нельзя добавлять в предобучение. "
            "Выбери их в поле «Диалоги JSONL» для SFT. Обнаружено: " + names + extra
        )
    files = sorted(set(candidates), key=lambda path: str(path).lower())
    if not files:
        raise ValueError("В выбранных источниках не найдено поддерживаемых текстовых файлов")
    if len(files) > 20000:
        raise ValueError("В корпусе больше 20 000 файлов. Выбери папку с нужными текстами и исходниками.")
    return files


def write_text_tokens(output, text: str, tokenizer) -> int:
    from model_core import encode_text
    token_ids = encode_text(tokenizer, text)
    ids = array.array("H", [BOS_ID])
    ids.extend(token_ids)
    ids.append(EOS_ID)
    ids.tofile(output)
    return len(ids)


def build_token_file(source: Path, token_file: Path, tokenizer) -> tuple[int, int, int]:
    files = collect_corpus_files(source)
    token_file.parent.mkdir(parents=True, exist_ok=True)
    total_tokens = 0
    total_bytes = 0
    processed = 0
    temp = token_file.with_suffix(".bin.tmp")
    with temp.open("wb") as out:
        for index, path in enumerate(files, 1):
            if check_stop_file(token_file.parent.parent):
                raise InterruptedError("Остановлено пользователем во время подготовки корпуса")
            try:
                if path.suffix.lower() == ".jsonl":
                    with path.open("r", encoding="utf-8-sig", errors="replace") as src:
                        for line in src:
                            if check_stop_file(token_file.parent.parent):
                                raise InterruptedError("Подготовка корпуса остановлена пользователем")
                            line = line.strip()
                            if not line:
                                continue
                            try:
                                item = json.loads(line)
                                if isinstance(item, dict):
                                    prompt = item.get("prompt", item.get("instruction", item.get("input", "")))
                                    answer = item.get("completion", item.get("output", item.get("response", "")))
                                    text = f"Пользователь: {prompt}\nАссистент: {answer}" if prompt or answer else line
                                else:
                                    text = line
                            except json.JSONDecodeError:
                                text = line
                            total_tokens += write_text_tokens(out, text, tokenizer)
                            total_bytes += len(text.encode("utf-8", errors="replace"))
                else:
                    with path.open("r", encoding="utf-8-sig", errors="replace") as src:
                        while True:
                            if check_stop_file(token_file.parent.parent):
                                raise InterruptedError("Подготовка корпуса остановлена пользователем")
                            chunk = src.read(256 * 1024)
                            if not chunk:
                                break
                            total_tokens += write_text_tokens(out, chunk, tokenizer)
                            total_bytes += len(chunk.encode("utf-8", errors="replace"))
                processed += 1
                if index % 20 == 0 or index == len(files):
                    emit("progress", f"Подготовка корпуса: {index}/{len(files)} файлов.", files_done=index, files_total=len(files))
            except OSError as exc:
                emit("warning", f"Пропущен файл {path.name}: {exc}")
        out.flush()
        os.fsync(out.fileno())
    if total_tokens < 1024:
        temp.unlink(missing_ok=True)
        raise ValueError("Корпус слишком маленький. Добавь больше текстов или исходного кода.")
    os.replace(temp, token_file)
    return processed, total_bytes, total_tokens


def append_metric(metrics_path: Path, step: int, loss: float, eval_loss: float | None) -> None:
    exists = metrics_path.exists()
    with metrics_path.open("a", encoding="utf-8", newline="") as handle:
        if not exists or metrics_path.stat().st_size == 0:
            handle.write("step,loss,eval_loss\n")
        value = "" if eval_loss is None else f"{eval_loss:.8f}"
        handle.write(f"{step},{loss:.8f},{value}\n")
        handle.flush()
        os.fsync(handle.fileno())


def checkpoint_due(step: int, interval: int = 10) -> bool:
    """Save at every tenth absolute training step; interval is intentionally fixed."""
    fixed_interval = 10
    return int(step) > 0 and int(step) % fixed_interval == 0


def save_checkpoint(path: Path, model: ScratchGPT, optimizer, config: dict, step: int, stage: str) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    payload = {
        "format": FORMAT_VERSION,
        "model_config": config,
        "model_state": model.state_dict(),
        "optimizer_state": optimizer.state_dict() if optimizer is not None else None,
        "step": int(step),
        "stage": stage,
        "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with temporary.open("wb") as handle:
        import torch
        torch.save(payload, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    checkpoint_info = {
        "step": int(step),
        "stage": stage,
        "saved_at": payload["saved_at"],
        "file_size_bytes": path.stat().st_size,
    }
    info_path = path.parent / "checkpoint_info.json"
    info_temp = info_path.with_suffix(".json.tmp")
    try:
        with info_temp.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(checkpoint_info, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(info_temp, info_path)
    except OSError as error:
        emit("warning", f"Контрольная точка сохранена, но не удалось обновить её краткую информацию: {error}", step=step)
        try:
            info_temp.unlink(missing_ok=True)
        except OSError:
            pass


def torch_save(payload: dict, path: Path) -> None:
    import torch
    torch.save(payload, path)


def load_train_state(model_dir: Path, learning_rate: float, tokenizer=None):
    import torch
    from model_core import ScratchGPT, load_checkpoint, resize_model_vocab
    initial = model_dir / "checkpoint_initial.pt"
    latest = model_dir / "checkpoint_latest.pt"
    source = latest if latest.is_file() else initial
    if not source.is_file():
        raise FileNotFoundError("Сначала создай пустую модель во вкладке «Модель»")
    payload = load_checkpoint(source, map_location="cpu")
    model = ScratchGPT(payload["model_config"])
    model.load_state_dict(payload["model_state"])
    if tokenizer is not None:
        model = resize_model_vocab(model, tokenizer.get_vocab_size())
        (model_dir / "config.json").write_text(json.dumps(model.config, ensure_ascii=False, indent=2), "utf-8")
    model.to("cpu")
    optimizer = torch.optim.AdamW(model.parameters(), lr=learning_rate, betas=(0.9, 0.95), weight_decay=0.1)
    if payload.get("optimizer_state"):
        try:
            optimizer.load_state_dict(payload["optimizer_state"])
            for group in optimizer.param_groups:
                group["lr"] = learning_rate
        except (ValueError, KeyError) as exc:
            emit("warning", f"Состояние оптимизатора не восстановлено; обучение продолжится с новым оптимизатором: {exc}")
    return model, optimizer, payload, int(payload.get("step", 0))


def random_batch(mm: mmap.mmap, total_tokens: int, block: int, batch_size: int, upper_bound: int):
    import torch
    xs, ys = [], []
    for _ in range(batch_size):
        start = random.randrange(0, max(1, upper_bound - block - 1))
        raw = mm[start * 2:(start + block + 1) * 2]
        values = array.array("H")
        values.frombytes(raw)
        seq = values.tolist()
        xs.append(torch.tensor(seq[:-1], dtype=torch.long))
        ys.append(torch.tensor(seq[1:], dtype=torch.long))
    return torch.stack(xs), torch.stack(ys)


def evaluate_pretrain(model, mm, total_tokens: int, train_limit: int, block: int, batches: int = 4) -> float:
    import torch
    model.eval()
    losses = []
    with torch.no_grad():
        for _ in range(batches):
            # Keep evaluation samples in the tail 2% of the corpus.
            max_start = max(train_limit, total_tokens - block - 2)
            start = random.randrange(train_limit, max_start + 1) if max_start > train_limit else train_limit - 1
            raw = mm[start * 2:(start + block + 1) * 2]
            values = array.array("H")
            values.frombytes(raw)
            seq = values.tolist()
            x = torch.tensor([seq[:-1]], dtype=torch.long)
            y = torch.tensor([seq[1:]], dtype=torch.long)
            logits = model(x)
            loss = torch.nn.functional.cross_entropy(logits.reshape(-1, logits.size(-1)), y.reshape(-1))
            losses.append(float(loss.item()))
    model.train()
    return sum(losses) / max(1, len(losses))


def export_inference_model(model_dir: Path, config: dict, model) -> Path:
    import torch
    target = model_dir / "model_for_inference.pt"
    temporary = target.with_suffix(".pt.tmp")
    torch.save({
        "format": FORMAT_VERSION,
        "model_config": config,
        "model_state": model.state_dict(),
        "trained_step": True,
    }, temporary)
    os.replace(temporary, target)
    return target


def run_pretrain(args) -> int:
    import torch
    from model_core import INITIAL_VOCAB_SIZE, load_tokenizer, train_character_tokenizer
    model_dir = Path(args.model_dir).resolve()
    source = Path(args.corpus).expanduser().resolve()
    token_file = model_dir / "data_cache" / "pretrain_tokens.bin"
    tokenizer_path = model_dir / "tokenizer.json"
    emit("status", "Подготовка текстового корпуса и собственного символьного токенизатора. Веса модели пока не меняются.")
    corpus_files = collect_corpus_files(source)
    if tokenizer_path.is_file():
        tokenizer = load_tokenizer(tokenizer_path)
        emit("status", f"Использую ранее созданный токенизатор · словарь {tokenizer.get_vocab_size()} ID.")
    else:
        tokenizer_files = list(corpus_files)
        tokenizer = train_character_tokenizer(tokenizer_files, tokenizer_path, INITIAL_VOCAB_SIZE, stop_check=lambda: check_stop_file(model_dir))
        emit("status", f"Собственный символьный токенизатор создан · словарь {tokenizer.get_vocab_size()} ID.")
    files_done, source_bytes, token_count = build_token_file(source, token_file, tokenizer)
    emit("status", f"Корпус подготовлен: файлов {files_done}, исходный текст {source_bytes / (1024 * 1024):.1f} МБ, токенов {token_count:,}.")
    if token_count < int(args.block_size) * 4:
        raise ValueError("Недостаточно текста для выбранной длины последовательности")

    model, optimizer, payload, previous_step = load_train_state(model_dir, args.learning_rate, tokenizer)
    block = min(int(args.block_size), int(model.config["block_size"]))
    batch = max(1, min(2, int(args.batch_size)))
    split = max(block + 2, int(token_count * 0.98))
    if split >= token_count - block - 1:
        split = token_count - block - 1
    if split <= block + 1:
        raise ValueError("Корпус слишком мал для разделения на обучение и проверку")

    with token_file.open("rb") as handle:
        mm = mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ)
        model.train()
        metrics = model_dir / "training_metrics.csv"
        start_time = time.time()
        completed = 0
        last_saved_step = previous_step if (model_dir / "checkpoint_latest.pt").is_file() else -1
        for local_step in range(1, args.steps + 1):
            if check_stop_file(model_dir):
                emit("status", "Получена команда остановки. Сохраняю контрольную точку…")
                break
            x, y = random_batch(mm, token_count, block, batch, split)
            optimizer.zero_grad(set_to_none=True)
            logits = model(x)
            loss = torch.nn.functional.cross_entropy(logits.reshape(-1, logits.size(-1)), y.reshape(-1))
            if not torch.isfinite(loss):
                raise RuntimeError("Loss стал NaN или бесконечным. Обучение остановлено.")
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            optimizer.step()
            completed += 1
            step = previous_step + local_step
            if local_step == 1 or local_step % args.log_every == 0 or local_step == args.steps:
                eval_loss = evaluate_pretrain(model, mm, token_count, split, block, batches=3)
                append_metric(metrics, step, float(loss.item()), eval_loss)
                elapsed = time.time() - start_time
                emit("progress", f"Предобучение · шаг {local_step}/{args.steps} · Loss {loss.item():.4f} · Val {eval_loss:.4f} · {elapsed:.0f} с", step=step, total_steps=previous_step + args.steps, loss=float(loss.item()), eval_loss=eval_loss)
            used = private_memory_mb()
            if used is not None and used >= args.memory_limit_mb * 0.88:
                emit("warning", f"Private commit достиг {used:.0f} МБ. Сохраняю состояние и приостанавливаю обучение.")
                break
            if checkpoint_due(step, args.save_every):
                save_checkpoint(model_dir / "checkpoint_latest.pt", model, optimizer, model.config, step, "pretrain")
                last_saved_step = step
                emit("checkpoint", f"Контрольная точка сохранена · шаг {step}.", step=step, stage="pretrain")
        last_step = previous_step + completed
        if last_step != last_saved_step:
            save_checkpoint(model_dir / "checkpoint_latest.pt", model, optimizer, model.config, last_step, "pretrain")
            last_saved_step = last_step
        export_inference_model(model_dir, model.config, model)
        mm.close()
    if check_stop_file(model_dir):
        Path(model_dir / "stop.flag").unlink(missing_ok=True)
    emit("finished", f"Предобучение завершено или приостановлено. Последняя сохранённая точка: {last_step}.", step=last_step, completed=completed)
    return 0


def index_jsonl(path: Path) -> list[int]:
    """Index only well-formed JSONL instruction/answer records."""
    offsets: list[int] = []
    skipped = 0
    with path.open("rb") as handle:
        while True:
            offset = handle.tell()
            raw = handle.readline()
            if not raw:
                break
            if not raw.strip():
                continue
            try:
                item = json.loads(raw.decode("utf-8-sig"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                skipped += 1
                continue
            if not isinstance(item, dict):
                skipped += 1
                continue
            prompt = item.get("prompt", item.get("instruction", item.get("input", "")))
            answer = item.get("completion", item.get("output", item.get("response", "")))
            if not isinstance(prompt, str) or not isinstance(answer, str) or not prompt.strip() or not answer.strip():
                skipped += 1
                continue
            offsets.append(offset)
    if skipped:
        emit("warning", f"Пропущено некорректных/неполных строк JSONL: {skipped}.", skipped=skipped)
    return offsets


def read_sft_example(path: Path, offset: int) -> tuple[str, str] | None:
    with path.open("rb") as handle:
        handle.seek(offset)
        raw = handle.readline()
    try:
        item = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(item, dict):
        return None
    prompt = item.get("prompt", item.get("instruction", item.get("input", "")))
    answer = item.get("completion", item.get("output", item.get("response", "")))
    if not isinstance(prompt, str) or not isinstance(answer, str) or not prompt.strip() or not answer.strip():
        return None
    return prompt.strip(), answer.strip()


def make_sft_tensors(prompt: str, answer: str, block: int, tokenizer):
    import torch
    from model_core import encode_text
    prefix = [BOS_ID] + encode_text(tokenizer, "Пользователь: " + prompt + "\nАссистент: ")
    completion = encode_text(tokenizer, answer) + [EOS_ID]
    max_total = block + 1
    if len(completion) >= max_total:
        completion = completion[:max_total - 1]
        if completion:
            completion[-1] = EOS_ID
    prefix_room = max(1, max_total - len(completion))
    prefix = prefix[-prefix_room:]
    sequence = prefix + completion
    x_values = sequence[:-1]
    y_values = sequence[1:]
    mask_count = max(0, len(prefix) - 1)
    y_values = [(-100 if i < mask_count else token) for i, token in enumerate(y_values)]
    x = torch.tensor([x_values], dtype=torch.long)
    y = torch.tensor([y_values], dtype=torch.long)
    return x, y


def evaluate_sft(model, dataset_path: Path, offsets: list[int], block: int, tokenizer, batches: int = 3) -> float:
    import torch
    model.eval()
    losses = []
    candidates = offsets[-min(len(offsets), 30):]
    with torch.no_grad():
        for _ in range(min(batches, len(candidates))):
            offset = random.choice(candidates)
            pair = read_sft_example(dataset_path, offset)
            if pair is None:
                continue
            x, y = make_sft_tensors(pair[0], pair[1], block, tokenizer)
            logits = model(x)
            loss = torch.nn.functional.cross_entropy(logits.reshape(-1, logits.size(-1)), y.reshape(-1), ignore_index=-100)
            losses.append(float(loss.item()))
    model.train()
    return sum(losses) / len(losses) if losses else float("nan")


def run_sft(args) -> int:
    import torch
    from model_core import INITIAL_VOCAB_SIZE, load_tokenizer, train_character_tokenizer
    model_dir = Path(args.model_dir).resolve()
    dataset_path = Path(args.dataset).expanduser().resolve()
    if not dataset_path.is_file() or dataset_path.suffix.lower() != ".jsonl":
        raise ValueError("Выбери JSONL с полями prompt/completion или instruction/output")
    offsets = index_jsonl(dataset_path)
    if len(offsets) < 2:
        raise ValueError("В датасете слишком мало строк")
    tokenizer_path = model_dir / "tokenizer.json"
    if tokenizer_path.is_file():
        tokenizer = load_tokenizer(tokenizer_path)
    else:
        emit("status", "Токенизатор ещё не создан. Создаю словарь символов по выбранным диалогам; полноценное предобучение на корпусе всё равно рекомендуется.")
        tokenizer = train_character_tokenizer([dataset_path], tokenizer_path, INITIAL_VOCAB_SIZE, stop_check=lambda: check_stop_file(model_dir))
    random.shuffle(offsets)
    split = max(1, int(len(offsets) * 0.95))
    train_offsets, eval_offsets = offsets[:split], offsets[split:]
    model, optimizer, payload, previous_step = load_train_state(model_dir, args.learning_rate, tokenizer)
    block = min(int(args.block_size), int(model.config["block_size"]))
    metrics = model_dir / "sft_metrics.csv"
    start_time = time.time()
    completed = 0
    last_saved_step = previous_step if (model_dir / "checkpoint_latest.pt").is_file() else -1
    model.train()
    for local_step in range(1, args.steps + 1):
        if check_stop_file(model_dir):
            emit("status", "Получена команда остановки. Сохраняю контрольную точку…")
            break
        if local_step > 1 and (local_step - 1) % len(train_offsets) == 0:
            random.shuffle(train_offsets)
        offset = train_offsets[(local_step - 1) % len(train_offsets)]
        pair = read_sft_example(dataset_path, offset)
        if pair is None:
            raise ValueError("Не найдено корректных пар prompt/completion в JSONL")
        x, y = make_sft_tensors(pair[0], pair[1], block, tokenizer)
        optimizer.zero_grad(set_to_none=True)
        logits = model(x)
        loss = torch.nn.functional.cross_entropy(logits.reshape(-1, logits.size(-1)), y.reshape(-1), ignore_index=-100)
        if not torch.isfinite(loss):
            raise RuntimeError("Loss стал NaN или бесконечным. Обучение остановлено.")
        loss.backward()
        torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
        optimizer.step()
        completed += 1
        step = previous_step + local_step
        if local_step == 1 or local_step % args.log_every == 0 or local_step == args.steps:
            eval_loss = evaluate_sft(model, dataset_path, eval_offsets or train_offsets, block, tokenizer, batches=3)
            append_metric(metrics, step, float(loss.item()), eval_loss if eval_loss == eval_loss else None)
            elapsed = time.time() - start_time
            emit("progress", f"Обучение ответам · шаг {local_step}/{args.steps} · Loss {loss.item():.4f} · Val {eval_loss:.4f} · {elapsed:.0f} с", step=step, total_steps=previous_step + args.steps, loss=float(loss.item()), eval_loss=eval_loss)
        used = private_memory_mb()
        if used is not None and used >= args.memory_limit_mb * 0.88:
            emit("warning", f"Private commit достиг {used:.0f} МБ. Сохраняю состояние и приостанавливаю обучение.")
            break
        if checkpoint_due(step, args.save_every):
            save_checkpoint(model_dir / "checkpoint_latest.pt", model, optimizer, model.config, step, "sft")
            last_saved_step = step
            emit("checkpoint", f"Контрольная точка сохранена · шаг {step}.", step=step, stage="sft")
    last_step = previous_step + completed
    if last_step != last_saved_step:
        save_checkpoint(model_dir / "checkpoint_latest.pt", model, optimizer, model.config, last_step, "sft")
        last_saved_step = last_step
    export_inference_model(model_dir, model.config, model)
    if check_stop_file(model_dir):
        Path(model_dir / "stop.flag").unlink(missing_ok=True)
    emit("finished", f"Обучение ответам завершено или приостановлено. Последняя сохранённая точка: {last_step}.", step=last_step, completed=completed)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--stage", choices=("pretrain", "sft"), required=True)
    parser.add_argument("--model-dir", required=True)
    parser.add_argument("--corpus", default="")
    parser.add_argument("--dataset", default="")
    parser.add_argument("--steps", type=int, default=1000)
    parser.add_argument("--block-size", type=int, default=256)
    parser.add_argument("--batch-size", type=int, default=1)
    parser.add_argument("--learning-rate", type=float, default=0.0003)
    parser.add_argument("--save-every", type=int, default=10)
    parser.add_argument("--log-every", type=int, default=10)
    parser.add_argument("--memory-limit-mb", type=int, default=6144)
    parser.add_argument("--threads", type=int, default=4)
    args = parser.parse_args()
    args.save_every = 10

    signal.signal(signal.SIGINT, request_stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, request_stop)
    model_dir = Path(args.model_dir).resolve()
    model_dir.mkdir(parents=True, exist_ok=True)
    try:
        apply_windows_memory_cap(args.memory_limit_mb)
        os.environ["OMP_NUM_THREADS"] = str(max(1, min(args.threads, 6)))
        os.environ["MKL_NUM_THREADS"] = str(max(1, min(args.threads, 6)))
        import torch
        torch.set_num_threads(max(1, min(args.threads, 6)))
        try:
            torch.set_num_interop_threads(1)
        except RuntimeError:
            pass
        torch.use_deterministic_algorithms(False)
        torch.manual_seed(20261213)
        emit("status", f"PyTorch {torch.__version__} · CPU · потоков {torch.get_num_threads()} · лимит {args.memory_limit_mb} МБ.")
        if args.stage == "pretrain":
            if not args.corpus:
                raise ValueError("Не выбрана папка или файл текстового корпуса")
            return run_pretrain(args)
        if not args.dataset:
            raise ValueError("Не выбран JSONL-датасет")
        return run_sft(args)
    except MemoryError:
        emit("error", "Недостаточно памяти. Предыдущая контрольная точка сохранена; уменьши размер модели или контекст.")
        return 2
    except Exception as exc:
        emit("error", f"{type(exc).__name__}: {exc}")
        return 1
    finally:
        if JOB_HANDLE is not None and os.name == "nt":
            try:
                ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(JOB_HANDLE)
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
