"""The first pages of a GGUF file: enough to tell how much memory each token of input takes.

The file is a list of named values before the weights. Reading stops where the bytes end, so the first
megabyte of a file that is still on Hugging Face is enough.
"""

from __future__ import annotations

import struct
from typing import Any

# GGUF value types 0-12, and how a KV cache element of each kind is packed (bytes per value).
_PLAIN = {0: "B", 1: "b", 2: "H", 3: "h", 4: "I", 5: "i", 6: "f", 7: "?", 10: "Q", 11: "q", 12: "d"}
_STRING, _ARRAY = 8, 9
CACHE_BYTES = {"f16": 2.0, "q8_0": 34 / 32, "q4_0": 18 / 32}


def read_header(data: bytes) -> dict[str, Any]:
    """The named values that ``data`` holds in full; lists of words are skipped. ``{}`` if it is no GGUF."""
    at = 24
    if data[:4] != b"GGUF" or len(data) < at or struct.unpack_from("<I", data, 4)[0] not in (2, 3):
        return {}

    def take(kind: int) -> Any:
        nonlocal at
        if kind == _STRING:
            size = take(10)
            if at + size > len(data):
                raise EOFError
            at += size
            return data[at - size:at].decode(errors="replace")
        if kind == _ARRAY:
            inner, count = take(4), take(10)
            values = []
            for _ in range(count):  # a word list has 100,000s of entries: walk over it, keep nothing
                value = take(inner)
                if inner != _STRING and len(values) < 4096:
                    values.append(value)
            return values
        value = struct.unpack_from("<" + _PLAIN[kind], data, at)[0]
        at += struct.calcsize("<" + _PLAIN[kind])
        return value

    values: dict[str, Any] = {}
    try:
        for _ in range(struct.unpack_from("<Q", data, 16)[0]):
            name = take(_STRING)
            values[name] = take(take(4))
    except (EOFError, struct.error, KeyError, RecursionError):
        pass
    return values


def cache_bytes_per_token(header: dict[str, Any], cache_type: str) -> float | None:
    """At most this much GPU memory per token of input, or None when the file does not say.

    At most, because models that keep only part of their layers in the cache look the same here.
    """
    about = lambda key: header.get(f"{header.get('general.architecture')}.{key}")  # noqa: E731
    layers, heads = about("block_count"), about("attention.head_count")
    per_layer = about("attention.head_count_kv") or heads
    if type(layers) is not int or not per_layer:
        return None
    total = sum(per_layer) if isinstance(per_layer, list) else per_layer * layers
    size = about("attention.key_length"), about("attention.value_length")
    if None in size:
        width = about("embedding_length")
        if type(width) is not int or type(heads) is not int or not heads:
            return None
        size = (width // heads,) * 2
    return total * sum(size) * CACHE_BYTES[cache_type]
