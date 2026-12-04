"""Token counts and chained block hashes, as a vLLM prefix cache sees a prompt."""

from __future__ import annotations

import copy
import hashlib
import json
import pickle
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import numpy as np
from jinja2 import TemplateError
from jinja2.ext import loopcontrols
from jinja2.sandbox import ImmutableSandboxedEnvironment
from tokenizers import Tokenizer as HFTokenizer

from kvbench.workload import Session


def _tojson(value, ensure_ascii=False, indent=None, sort_keys=False):
    return json.dumps(value, ensure_ascii=ensure_ascii, indent=indent, sort_keys=sort_keys)


def _raise_exception(message):
    raise TemplateError(message)


def _special_token(value) -> str:
    """A special token in tokenizer_config.json is a string or {"content": ...}."""
    if isinstance(value, dict):
        return value.get("content") or ""
    return value or ""


def _select_template(raw: str | list | None) -> str:
    """`chat_template` in tokenizer_config.json is a string or a list of named templates."""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list) and raw:
        named = {t["name"]: t["template"] for t in raw}
        return named.get("default") or next(iter(named.values()))
    raise ValueError("tokenizer_config.json has no chat_template")


def _parsed_arguments(messages: list[dict]) -> list[dict]:
    """Tool-call arguments reach the template as objects, as vLLM passes them."""
    out = copy.deepcopy(messages)
    for m in out:
        for call in m.get("tool_calls") or []:
            fn = call.get("function", {})
            if isinstance(fn.get("arguments"), str):
                try:
                    fn["arguments"] = json.loads(fn["arguments"])
                except json.JSONDecodeError:
                    pass
    return out


class Tokenizer:
    def __init__(self, model_id: str, revision: str):
        from huggingface_hub import hf_hub_download

        tok_json = Path(hf_hub_download(model_id, "tokenizer.json", revision=revision))
        cfg_path = hf_hub_download(model_id, "tokenizer_config.json", revision=revision)
        cfg = json.loads(Path(cfg_path).read_text())
        self._setup(
            tok_json,
            _select_template(cfg.get("chat_template")),
            _special_token(cfg.get("bos_token")),
            _special_token(cfg.get("eos_token")),
        )

    @classmethod
    def from_files(
        cls,
        tokenizer_json: Path,
        chat_template: str,
        bos_token: str = "",
        eos_token: str = "",
    ) -> Tokenizer:
        self = cls.__new__(cls)
        self._setup(tokenizer_json, chat_template, bos_token, eos_token)
        return self

    def _setup(
        self, tokenizer_json: Path, chat_template: str, bos_token: str, eos_token: str
    ) -> None:
        self._tok = HFTokenizer.from_file(str(tokenizer_json))
        self._bos, self._eos = bos_token, eos_token
        # same environment options and helpers transformers gives chat templates
        env = ImmutableSandboxedEnvironment(
            trim_blocks=True, lstrip_blocks=True, extensions=[loopcontrols]
        )
        env.filters["tojson"] = _tojson
        env.globals["raise_exception"] = _raise_exception
        # the date is pinned when the tokenizer is built, so a template that prints it cannot
        # change every prompt's prefix when a run crosses midnight
        self.pinned_now = datetime.now()
        env.globals["strftime_now"] = self.pinned_now.strftime
        self._template = env.from_string(chat_template)

    def render(self, body: dict, add_generation_prompt: bool = True) -> str:
        return self._template.render(
            messages=_parsed_arguments(body["messages"]),
            tools=body.get("tools") or None,
            add_generation_prompt=add_generation_prompt,
            bos_token=self._bos,
            eos_token=self._eos,
        )

    def prompt_tokens(self, body: dict, add_generation_prompt: bool = True) -> list[int]:
        # the template carries any BOS itself, so no special tokens are added here
        text = self.render(body, add_generation_prompt)
        return self._tok.encode(text, add_special_tokens=False).ids

    def count(self, text: str) -> int:
        return len(self._tok.encode(text, add_special_tokens=False).ids)


def block_hashes(tokens: list[int], block: int = 16) -> list[bytes]:
    """Chained hashes: block i's hash covers blocks 0..i. A trailing partial block is dropped."""
    out: list[bytes] = []
    prev = b""
    for start in range(0, len(tokens) - block + 1, block):
        chunk = b"".join(t.to_bytes(4, "little") for t in tokens[start : start + block])
        prev = hashlib.sha256(prev + chunk).digest()
        out.append(prev)
    return out


def block_hashes64(tokens: list[int], block: int = 16) -> np.ndarray:
    """`block_hashes` truncated to the first 8 bytes of each chained digest, as uint64.

    The chain itself is the full sha256, so equal prefixes give equal values exactly as
    in `block_hashes`; only the stored key is shorter. Two different prefixes collide
    with probability about n^2 / 2^65 for n distinct blocks (n of a few million gives
    roughly 1e-6), negligible for a benchmark.
    """
    arr = np.asarray(tokens, dtype="<u4").tobytes()
    step = block * 4
    out = np.empty(len(tokens) // block, dtype=np.uint64)
    prev = b""
    for i in range(len(out)):
        prev = hashlib.sha256(prev + arr[i * step : (i + 1) * step]).digest()
        out[i] = int.from_bytes(prev[:8], "little")
    return out


class TurnTable:
    """Prompt length and 64-bit block hashes of every turn, keyed by (session id, turn index).

    Built once per sweep so no cell tokenizes or hashes again. The full token list is not
    kept (the simulator and TOK need only the length and the block hashes). Hashes are
    `block_hashes64`, so 64-bit collisions are possible and negligible (see there).
    """

    def __init__(self, block: int, entries: dict[tuple[str, int], tuple[int, np.ndarray]]):
        self.block = block
        self._entries = entries

    @classmethod
    def build(cls, sessions: list[Session], tok, block: int = 16) -> TurnTable:
        entries: dict[tuple[str, int], tuple[int, np.ndarray]] = {}
        for sess in sessions:
            for k, turn in enumerate(sess.turns):
                tokens = tok.prompt_tokens(turn.body)
                entries[(sess.id, k)] = (len(tokens), block_hashes64(tokens, block))
        return cls(block, entries)

    def get(self, session: str, turn: int) -> tuple[int, np.ndarray]:
        return self._entries[(session, turn)]

    def save(self, path: Path) -> None:
        with Path(path).open("wb") as f:
            pickle.dump((self.block, self._entries), f, protocol=pickle.HIGHEST_PROTOCOL)

    @classmethod
    def load(cls, path: Path) -> TurnTable:
        with Path(path).open("rb") as f:
            block, entries = pickle.load(f)  # noqa: S301 - a file this process just wrote
        return cls(block, entries)


def _output_text(msg: dict | None) -> str:
    if not msg:
        return ""
    parts = [msg.get("content") or ""]
    for call in msg.get("tool_calls") or []:
        fn = call.get("function", {})
        parts.append(f"{fn.get('name', '')} {fn.get('arguments', '')}")
    return "\n".join(p for p in parts if p)


def fill_output_tokens(session: Session, tok: Tokenizer) -> Session:
    """Set each turn's `output_tokens` from the assistant message it produced."""
    turns = tuple(
        replace(t, output_tokens=tok.count(_output_text(t.output)) if t.output else 0)
        for t in session.turns
    )
    return replace(session, turns=turns)
