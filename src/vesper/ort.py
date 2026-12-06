"""Shared ONNX Runtime SessionOptions helper (Phase 1 idle-CPU lesson, Phase 2 Guide §9.2).

Every ONNX session in Vesper MUST use this helper:
- `intra_op_num_threads = 1`
- `inter_op_num_threads = 1`
- `session.intra_op.allow_spinning = "0"`
"""

from onnxruntime import SessionOptions


def ort_options() -> SessionOptions:
    """Return low-idle-CPU single-threaded ONNX Runtime SessionOptions."""
    opts = SessionOptions()
    opts.intra_op_num_threads = 1
    opts.inter_op_num_threads = 1
    opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
    return opts
