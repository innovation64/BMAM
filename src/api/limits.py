"""Locked v1 body-size constants — security pass §3.

Two layers of bounding:

  1. **Global HTTP body cap** (``BMAM_MAX_REQUEST_BYTES``,
     configured on ``APISettings`` and enforced by
     ``BodySizeLimitMiddleware``). Default 25 MB.

  2. **Per-field caps** (this module). Pydantic
     ``Field(max_length=...)`` is a class-definition-time
     literal, so the per-field caps live as module constants
     here rather than as runtime config. Operators wanting
     tighter limits change the constants and rebuild —
     widening them is intentionally a code-review event.

Caps were sized for closed beta:

  - User text (memory content, brain process input, response
    feedback): 10K chars. Generous for short chat / single-
    fact memories; well below anything that risks tarpitting
    the brain pipeline.
  - Query strings (search, retrieval): 2K chars. A search bar
    shouldn't accept a novel.
  - Archive name / output paths: 256–4K (very specific use
    cases; large enough for any legitimate name).
  - WebSocket text frames: 64 KB. Higher than chat because
    voice-control JSON frames can carry small base64 blobs.
"""

from __future__ import annotations


# --------------------------------------------------------------- #
# Per-field text caps (Pydantic max_length=)                     #
# --------------------------------------------------------------- #

MAX_TEXT_FIELD:    int = 10_000   # memory content, brain input, response
MAX_QUERY_FIELD:   int = 2_000    # search / retrieve query strings
MAX_ARCHIVE_NAME:  int = 256
MAX_DESCRIPTION:   int = 2_048
MAX_PATH_FIELD:    int = 4_096    # filesystem paths in archive routes


# --------------------------------------------------------------- #
# WebSocket frame cap                                            #
# --------------------------------------------------------------- #

# Text frame ceiling for /ws. Larger than typical chat (a few
# KB) but bounded so a hostile client can't tarpit the loop.
MAX_WS_MESSAGE_BYTES: int = 64 * 1024


# --------------------------------------------------------------- #
# HTTP body cap default — actual runtime value lives on          #
# APISettings.max_request_bytes (env BMAM_MAX_REQUEST_BYTES).    #
# This constant is the in-code default for documentation +       #
# any test that wants the same number without importing config.  #
# --------------------------------------------------------------- #

DEFAULT_MAX_REQUEST_BYTES: int = 25 * 1024 * 1024  # 25 MB
