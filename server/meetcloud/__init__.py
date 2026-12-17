import sys
from pathlib import Path

# host/ (stdlib Mac code: s3, pipeline, sse_to_text, ...) is reused by the server.
# In the container the Dockerfile copies host/ to the same relative place.
_HOST = str(Path(__file__).parents[2] / "host")
if _HOST not in sys.path:
    sys.path.insert(0, _HOST)
