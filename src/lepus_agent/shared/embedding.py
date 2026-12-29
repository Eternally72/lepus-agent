"""Pinned, local multilingual embeddings shared by memory and skill retrieval."""

import hashlib
from functools import lru_cache

MODEL = "Xenova/paraphrase-multilingual-MiniLM-L12-v2"
REVISION = "2c4055b12046f11709e9df2c122e59ffbdc2f900"
FILES = {
    "onnx/model_quantized.onnx": "66fc00f5f29afcaff34092e1bdd20008ca3918265a82fb9695a551e510cc4ebc",
    "tokenizer.json": "b60b6b43406a48bf3638526314f3d232d97058bc93472ff2de930d43686fa441",
}
WINDOW, STRIDE, BATCH = 128, 24, 16


@lru_cache(maxsize=2)
def encoder(directory):
    return Encoder(directory)


class Encoder:
    def __init__(self, directory):
        for name, expected in FILES.items():
            with (directory / name).open("rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() != expected:
                    raise ValueError("MiniLM 权重校验失败")
        import onnxruntime as ort
        from tokenizers import Tokenizer

        ort.disable_telemetry_events()

        self.tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
        self.tokenizer.no_padding()
        self.tokenizer.enable_truncation(max_length=WINDOW, stride=STRIDE)
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        self.model = ort.InferenceSession(
            str(directory / "onnx/model_quantized.onnx"),
            options,
            providers=["CPUExecutionProvider"],
        )
        self.keys = {v.name for v in self.model.get_inputs()}

    def encode(self, texts):
        import numpy as np

        segments, owners = [], []
        for i, text in enumerate(texts):
            row = self.tokenizer.encode(text)
            for part in (row, *row.overflowing):
                segments.append(part.ids)
                owners.append(i)
        # Bucket by length before padding. Keep each segment bound to its input row.
        order = sorted(range(len(segments)), key=lambda i: len(segments[i]))
        segments = [segments[i] for i in order]
        owners = [owners[i] for i in order]
        outputs = []
        for j in range(0, len(segments), BATCH):
            batch = segments[j : j + BATCH]
            ids = np.zeros((len(batch), max(map(len, batch))), dtype=np.int64)
            mask = np.zeros_like(ids)
            for i, seq in enumerate(batch):
                ids[i, : len(seq)] = seq
                mask[i, : len(seq)] = 1
            inputs = {
                "input_ids": ids,
                "attention_mask": mask,
                "token_type_ids": np.zeros_like(ids),
            }
            hidden = self.model.run(None, {k: inputs[k] for k in self.keys})[0]
            pooled = (hidden * mask[..., None]).sum(axis=1) / mask.sum(
                axis=1, keepdims=True
            )
            outputs.append(
                pooled
                / np.maximum(np.linalg.norm(pooled, axis=1, keepdims=True), 1e-12)
            )
        return np.concatenate(outputs), owners
