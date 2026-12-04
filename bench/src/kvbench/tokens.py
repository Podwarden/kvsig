"""Token counts and chained block hashes, as a vLLM prefix cache sees a prompt."""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import replace
from datetime import datetime
from pathlib import Path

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


def _strftime_now(fmt: str) -> str:
    return datetime.now().strftime(fmt)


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
        env.globals["strftime_now"] = _strftime_now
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
