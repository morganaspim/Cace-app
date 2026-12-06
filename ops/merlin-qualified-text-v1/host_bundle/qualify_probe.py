#!/usr/bin/env python3
"""Read-only preflight as the existing unprivileged relay account."""
import json
from merlin_bridge import Studio
studio = Studio(18771)
status = studio.status()
qualification = status.get("model_qualification", {})
print(json.dumps({"schema":"merlin-qualified-relay-probe/1",
                  "qualified":qualification.get("qualified") is True,
                  "studio_ready":status.get("studio_ready") is True,
                  "literature_queue_ready":status.get("literature_queue_ready") is True,
                  "model_qualification":qualification}, sort_keys=True))
