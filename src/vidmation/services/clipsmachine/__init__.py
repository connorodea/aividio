"""clipsmachine clip-generation engine (source video -> vertical captioned clips).

Kept import-light on purpose: this sub-package is NOT re-exported from
``vidmation.services.__init__`` so it can be used (and tested) without pulling in
the heavy provider stack. clipsmachine itself is imported lazily at call time.
"""

from vidmation.services.clipsmachine.engine import (
    ClipRequest,
    ClipResult,
    ClipsMachineError,
    generate_clips,
)

__all__ = ["ClipRequest", "ClipResult", "ClipsMachineError", "generate_clips"]
