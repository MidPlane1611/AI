from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

import torch
import torch.nn as nn
import torch.nn.functional as F

PAD_ID = 0
BOS_ID = 1
EOS_ID = 2
UNK_ID = 3
BYTE_OFFSET = 4
BYTE_COUNT = 256
CHAR_OFFSET = BYTE_OFFSET + BYTE_COUNT
INITIAL_VOCAB_SIZE = 4096
FORMAT_VERSION = "project-ai-scratch-v1"
TOKENIZER_FORMAT = "project-ai-char-byte-v1"


class CharacterByteTokenizer:
    """Local corpus-derived character tokenizer with UTF-8 byte fallback."""

    def __init__(self, char_to_id: dict[str, int]) -> None:
        self.char_to_id = {str(char): int(token_id) for char, token_id in char_to_id.items()}
        self.id_to_char = {token_id: char for char, token_id in self.char_to_id.items()}
        self.vocab_size = max(CHAR_OFFSET, max(self.id_to_char.keys(), default=CHAR_OFFSET - 1) + 1)

    def get_vocab_size(self) -> int:
        return self.vocab_size

    def encode(self, text: str) -> list[int]:
        ids: list[int] = []
        for char in text:
            token_id = self.char_to_id.get(char)
            if token_id is not None:
                ids.append(token_id)
            else:
                ids.extend(BYTE_OFFSET + byte for byte in char.encode("utf-8", errors="replace"))
        return ids

    def decode(self, ids: list[int], skip_special_tokens: bool = True) -> str:
        parts: list[str] = []
        pending_bytes = bytearray()

        def flush_bytes() -> None:
            if pending_bytes:
                parts.append(pending_bytes.decode("utf-8", errors="replace"))
                pending_bytes.clear()

        for raw_id in ids:
            token_id = int(raw_id)
            if BYTE_OFFSET <= token_id < CHAR_OFFSET:
                pending_bytes.append(token_id - BYTE_OFFSET)
                continue
            flush_bytes()
            if token_id >= CHAR_OFFSET:
                char = self.id_to_char.get(token_id)
                if char is not None:
                    parts.append(char)
            elif not skip_special_tokens and token_id == UNK_ID:
                parts.append("�")
        flush_bytes()
        return "".join(parts)

    def save(self, path: Path) -> None:
        path.write_text(json.dumps({
            "format": TOKENIZER_FORMAT,
            "char_to_id": self.char_to_id,
            "vocab_size": self.vocab_size,
        }, ensure_ascii=False, separators=(",", ":")), "utf-8")


def _text_from_jsonl_line(line: str) -> str:
    try:
        item = json.loads(line)
    except json.JSONDecodeError:
        return line
    if not isinstance(item, dict):
        return line
    prompt = item.get("prompt", item.get("instruction", item.get("input", "")))
    answer = item.get("completion", item.get("output", item.get("response", "")))
    if isinstance(prompt, str) or isinstance(answer, str):
        return f"Пользователь: {prompt}\nАссистент: {answer}"
    return line


def train_character_tokenizer(files: list[Path], destination: Path, max_vocab_size: int = INITIAL_VOCAB_SIZE, stop_check=None):
    """Build a compact alphabet from local text files; no external tokenizer package is used."""
    counts: Counter[str] = Counter()
    usable = [path for path in files if path.is_file() and path.stat().st_size > 0]
    if not usable:
        raise ValueError("Нет непустых файлов для обучения токенизатора")
    for path in usable:
        if path.suffix.lower() == ".jsonl":
            with path.open("r", encoding="utf-8-sig", errors="replace") as handle:
                for line in handle:
                    if stop_check and stop_check():
                        raise InterruptedError("Построение токенизатора остановлено пользователем")
                    if line.strip():
                        counts.update(_text_from_jsonl_line(line.strip()))
        else:
            with path.open("r", encoding="utf-8-sig", errors="replace") as handle:
                while True:
                    if stop_check and stop_check():
                        raise InterruptedError("Построение токенизатора остановлено пользователем")
                    chunk = handle.read(256 * 1024)
                    if not chunk:
                        break
                    counts.update(chunk)
    max_chars = max(1, int(max_vocab_size) - CHAR_OFFSET)
    most_common = counts.most_common(max_chars)
    # Keep a deterministic order after frequency selection to make tokenizer files reproducible.
    chars = [char for char, _count in most_common]
    char_to_id = {char: CHAR_OFFSET + index for index, char in enumerate(chars)}
    tokenizer = CharacterByteTokenizer(char_to_id)
    destination.parent.mkdir(parents=True, exist_ok=True)
    tokenizer.save(destination)
    return tokenizer


def load_tokenizer(path: Path) -> CharacterByteTokenizer:
    if not path.is_file():
        raise FileNotFoundError("Токенизатор ещё не создан. Сначала запусти предобучение на текстах.")
    payload = json.loads(path.read_text("utf-8"))
    if not isinstance(payload, dict) or payload.get("format") != TOKENIZER_FORMAT or not isinstance(payload.get("char_to_id"), dict):
        raise ValueError("Файл токенизатора Project AI повреждён или имеет неизвестный формат")
    tokenizer = CharacterByteTokenizer(payload["char_to_id"])
    if tokenizer.vocab_size < CHAR_OFFSET:
        raise ValueError("В словаре токенизатора отсутствует байтовый резерв")
    return tokenizer


def encode_text(tokenizer: CharacterByteTokenizer, text: str) -> list[int]:
    return tokenizer.encode(text)


def decode_tokens(tokenizer: CharacterByteTokenizer, ids: list[int]) -> str:
    return tokenizer.decode(ids, skip_special_tokens=True)


DEFAULT_CONFIGS = {
    "5M": {"name": "Компактная · около 6 млн", "d_model": 256, "n_layers": 6, "n_heads": 4, "block_size": 512},
    "10M": {"name": "Средняя · около 10,8 млн", "d_model": 384, "n_layers": 5, "n_heads": 6, "block_size": 512},
    "20M": {"name": "Большая · около 20 млн", "d_model": 432, "n_layers": 8, "n_heads": 6, "block_size": 512},
}


def count_parameters(config: dict[str, Any]) -> int:
    d = int(config["d_model"])
    layers = int(config["n_layers"])
    vocab = int(config.get("vocab_size", INITIAL_VOCAB_SIZE))
    block = int(config["block_size"])
    total = vocab * d + block * d + 2 * d
    per_block = (3 * d * d + 3 * d) + (d * d + d) + (8 * d * d + 5 * d) + (4 * d)
    return total + layers * per_block


def make_config(preset: str) -> dict[str, Any]:
    if preset not in DEFAULT_CONFIGS:
        raise ValueError("Неизвестный размер модели")
    config = dict(DEFAULT_CONFIGS[preset])
    config.update({"vocab_size": INITIAL_VOCAB_SIZE, "dropout": 0.0, "format": FORMAT_VERSION})
    config["preset"] = preset
    config["parameter_count"] = count_parameters(config)
    return config


def make_custom_config(target_millions: int, block_size: int = 512,
                       max_parameter_count: int | None = None) -> dict[str, Any]:
    """Choose a valid Transformer architecture close to the requested parameter count.

    Accepted target: 1M–10,000M parameters. The exact count is an architecture-dependent
    approximation and is always returned in ``parameter_count``; no request is silently
    clamped to a preset. Creating/training extremely large models still requires enough RAM.
    """
    target_millions = int(target_millions)
    if not 1 <= target_millions <= 10_000:
        raise ValueError("Пользовательский размер должен быть от 1 до 10 000 млн параметров")
    if not 128 <= int(block_size) <= 8192:
        raise ValueError("Размер контекста должен быть от 128 до 8192 токенов")

    target = target_millions * 1_000_000
    widths = (
        128, 192, 256, 320, 384, 448, 512, 576, 640, 768, 896, 1024,
        1280, 1536, 1792, 2048, 2304, 2560, 3072, 3584, 4096,
    )
    candidates = []
    for width in widths:
        heads = 4 if width <= 384 else (8 if width <= 1024 else 16)
        if width % heads:
            continue
        for layers in range(2, 97):
            config = {
                "name": f"Пользовательская · цель {target_millions} млн",
                "d_model": width,
                "n_layers": layers,
                "n_heads": heads,
                "block_size": int(block_size),
                "vocab_size": INITIAL_VOCAB_SIZE,
                "dropout": 0.0,
                "format": FORMAT_VERSION,
                "preset": "CUSTOM",
                "requested_parameter_millions": target_millions,
            }
            count = count_parameters(config)
            if max_parameter_count is not None and count > int(max_parameter_count):
                continue
            relative_error = abs(count - target) / target
            # Prefer a balanced depth/width without materially sacrificing requested size.
            depth_penalty = max(0, layers - 32) * 0.0005 + max(0, 8 - layers) * 0.001
            width_penalty = max(0, width - 3072) / 1024 * 0.0004
            candidates.append((relative_error + depth_penalty + width_penalty, count, config))

    if not candidates:
        if max_parameter_count is not None:
            raise ValueError("При текущем лимите памяти не помещается даже минимальная поддерживаемая архитектура")
        raise ValueError("Не удалось подобрать архитектуру для указанного размера")
    _score, count, selected = min(candidates, key=lambda item: item[0])
    selected = dict(selected)
    selected["parameter_count"] = count
    selected["requested_parameter_millions"] = target_millions
    selected["name"] = f"Пользовательская · запрошено {target_millions} млн · фактически {count / 1_000_000:.2f} млн"
    return selected


def make_auto_config(available_ram_bytes: int | None, training_memory_limit_gb: int = 6,
                     block_size: int = 512) -> dict[str, Any]:
    """Select a conservative model size from current free RAM and the trainer budget.

    The estimate reserves host RAM first, then budgets a conservative fraction for
    weights, gradients, optimizer state and CPU-side training overhead. It is an
    initial recommendation, not a guarantee that every training run will fit.
    """
    gib = 1024 ** 3
    free_bytes = int(available_ram_bytes or (4 * gib))
    reserve_bytes = max(2 * gib, int(free_bytes * 0.25))
    usable_now = max(0, free_bytes - reserve_bytes)
    configured_cap = max(1, int(training_memory_limit_gb)) * gib
    effective_budget = min(usable_now, configured_cap)
    # Reserve most of the selected training budget for activations, gradients,
    # AdamW states, temporary tensors and Python/PyTorch overhead. The 24-byte
    # estimate is deliberately conservative for this FP32 CPU trainer.
    parameter_budget = int(effective_budget * 0.40)
    max_parameters = max(1, int(parameter_budget // 24))
    target_millions = max(1, min(10_000, int(max_parameters / 1_000_000)))
    config = make_custom_config(
        target_millions,
        block_size=block_size,
        max_parameter_count=max_parameters,
    )
    config["preset"] = "AUTO"
    config["auto_selected"] = True
    config["available_ram_bytes_at_creation"] = free_bytes
    config["training_memory_limit_gb"] = int(training_memory_limit_gb)
    config["estimated_training_memory_bytes"] = int(config["parameter_count"] * 24)
    config["name"] = (
        f"Автоматически подобранная · {config['parameter_count'] / 1_000_000:.1f} млн параметров"
    )
    return config


class CausalSelfAttention(nn.Module):
    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__()
        d = int(config["d_model"])
        heads = int(config["n_heads"])
        if d % heads:
            raise ValueError("Размер скрытого слоя должен делиться на число голов")
        self.heads = heads
        self.head_dim = d // heads
        self.qkv = nn.Linear(d, 3 * d, bias=True)
        self.proj = nn.Linear(d, d, bias=True)
        block = int(config["block_size"])
        mask = torch.tril(torch.ones(block, block, dtype=torch.bool)).view(1, 1, block, block)
        self.register_buffer("causal_mask", mask, persistent=False)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        batch, seq, width = x.shape
        qkv = self.qkv(x).view(batch, seq, 3, self.heads, self.head_dim)
        q, k, v = qkv.permute(2, 0, 3, 1, 4).unbind(0)
        scores = (q @ k.transpose(-2, -1)) * (self.head_dim ** -0.5)
        mask = self.causal_mask[:, :, :seq, :seq]
        scores = scores.masked_fill(~mask, torch.finfo(scores.dtype).min)
        weights = F.softmax(scores, dim=-1)
        y = weights @ v
        y = y.transpose(1, 2).contiguous().view(batch, seq, width)
        return self.proj(y)


class TransformerBlock(nn.Module):
    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__()
        d = int(config["d_model"])
        self.ln1 = nn.LayerNorm(d)
        self.attn = CausalSelfAttention(config)
        self.ln2 = nn.LayerNorm(d)
        self.mlp = nn.Sequential(nn.Linear(d, 4 * d), nn.GELU(), nn.Linear(4 * d, d))

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        x = x + self.attn(self.ln1(x))
        x = x + self.mlp(self.ln2(x))
        return x


class ScratchGPT(nn.Module):
    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__()
        self.config = dict(config)
        d = int(config["d_model"])
        vocab = int(config.get("vocab_size", INITIAL_VOCAB_SIZE))
        block = int(config["block_size"])
        self.token_embedding = nn.Embedding(vocab, d)
        self.position_embedding = nn.Embedding(block, d)
        self.blocks = nn.ModuleList([TransformerBlock(config) for _ in range(int(config["n_layers"]))])
        self.final_norm = nn.LayerNorm(d)
        self.lm_head = nn.Linear(d, vocab, bias=False)
        self.lm_head.weight = self.token_embedding.weight
        self.apply(self._init_weights)
        for name, parameter in self.named_parameters():
            if name.endswith("attn.proj.weight") or name.endswith("mlp.2.weight"):
                nn.init.normal_(parameter, mean=0.0, std=0.02 / (2 * int(config["n_layers"])) ** 0.5)

    @staticmethod
    def _init_weights(module: nn.Module) -> None:
        if isinstance(module, nn.Linear):
            nn.init.normal_(module.weight, mean=0.0, std=0.02)
            if module.bias is not None:
                nn.init.zeros_(module.bias)
        elif isinstance(module, nn.Embedding):
            nn.init.normal_(module.weight, mean=0.0, std=0.02)

    def forward(self, idx: torch.Tensor) -> torch.Tensor:
        if idx.ndim != 2:
            raise ValueError("Ожидается вход [batch, sequence]")
        _, seq = idx.shape
        if seq > int(self.config["block_size"]):
            idx = idx[:, -int(self.config["block_size"]):]
            seq = idx.shape[1]
        positions = torch.arange(seq, device=idx.device).unsqueeze(0)
        x = self.token_embedding(idx) + self.position_embedding(positions)
        for block in self.blocks:
            x = block(x)
        return self.lm_head(self.final_norm(x))


def resize_model_vocab(model: ScratchGPT, new_vocab_size: int) -> ScratchGPT:
    new_vocab_size = max(CHAR_OFFSET, int(new_vocab_size))
    old_size = model.token_embedding.num_embeddings
    if new_vocab_size == old_size:
        return model
    d = int(model.config["d_model"])
    new_embedding = nn.Embedding(new_vocab_size, d)
    nn.init.normal_(new_embedding.weight, mean=0.0, std=0.02)
    rows = min(old_size, new_vocab_size)
    with torch.no_grad():
        new_embedding.weight[:rows].copy_(model.token_embedding.weight[:rows])
    model.token_embedding = new_embedding
    model.lm_head = nn.Linear(d, new_vocab_size, bias=False)
    model.lm_head.weight = model.token_embedding.weight
    model.config["vocab_size"] = new_vocab_size
    model.config["parameter_count"] = count_parameters(model.config)
    return model


def create_initial_checkpoint(model_dir: Path, config: dict[str, Any], seed: int | None = None) -> Path:
    model_dir.mkdir(parents=True, exist_ok=True)
    if seed is not None:
        torch.manual_seed(int(seed))
    model = ScratchGPT(config)
    path = model_dir / "checkpoint_initial.pt"
    temporary = path.with_suffix(".pt.tmp")
    torch.save({
        "format": FORMAT_VERSION,
        "model_config": config,
        "model_state": model.state_dict(),
        "step": 0,
        "stage": "initial",
        "optimizer_state": None,
    }, temporary)
    temporary.replace(path)
    (model_dir / "config.json").write_text(json.dumps(config, ensure_ascii=False, indent=2), "utf-8")
    del model
    return path


def load_checkpoint(path: Path, map_location: str | torch.device = "cpu") -> dict[str, Any]:
    try:
        payload = torch.load(path, map_location=map_location, weights_only=False)
    except TypeError:
        payload = torch.load(path, map_location=map_location)
    if not isinstance(payload, dict) or payload.get("format") != FORMAT_VERSION:
        raise ValueError("Файл не является моделью Project AI Scratch")
    return payload


def load_model(model_dir: Path, prefer_latest: bool = True, device: str = "cpu"):
    candidates = [model_dir / "checkpoint_latest.pt", model_dir / "checkpoint_initial.pt"] if prefer_latest else [model_dir / "checkpoint_initial.pt", model_dir / "checkpoint_latest.pt"]
    checkpoint_path = next((p for p in candidates if p.is_file()), None)
    if checkpoint_path is None:
        raise FileNotFoundError("В папке модели нет контрольной точки")
    payload = load_checkpoint(checkpoint_path, map_location=device)
    model = ScratchGPT(payload["model_config"])
    model.load_state_dict(payload["model_state"])
    model.to(device)
    model.eval()
    tokenizer = load_tokenizer(model_dir / "tokenizer.json")
    return model, payload, tokenizer


@torch.no_grad()
def generate_text(
    model: ScratchGPT,
    tokenizer: CharacterByteTokenizer,
    prompt: str,
    max_new_tokens: int | None = 256,
    temperature: float = 0.8,
    top_k: int = 40,
    on_update=None,
    stop_check=None,
) -> str:
    """Generate text incrementally; callbacks receive the complete current answer.

    stop_check is polled between decoding steps, so stopping preserves all text
    generated up to that point without interrupting a PyTorch operation.
    """
    model.eval()
    device = next(model.parameters()).device
    context = [BOS_ID] + encode_text(tokenizer, prompt)
    context = context[-int(model.config["block_size"]):]
    generated: list[int] = []
    temperature = max(0.05, float(temperature))
    step = 0
    while max_new_tokens is None or step < max(1, int(max_new_tokens)):
        if stop_check is not None and stop_check():
            break
        idx = torch.tensor([context[-int(model.config["block_size"]):]], dtype=torch.long, device=device)
        logits = model(idx)[:, -1, :] / temperature
        if top_k > 0:
            k = min(int(top_k), logits.shape[-1])
            values, _ = torch.topk(logits, k)
            logits[logits < values[:, [-1]]] = -float("inf")
        probabilities = F.softmax(logits, dim=-1)
        next_id = int(torch.multinomial(probabilities, num_samples=1).item())
        if next_id == EOS_ID:
            break
        step += 1
        context.append(next_id)
        generated.append(next_id)
        if on_update is not None:
            on_update(decode_tokens(tokenizer, generated), step)
    return decode_tokens(tokenizer, generated).strip()
