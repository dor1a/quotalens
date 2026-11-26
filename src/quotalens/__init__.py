"""quotalens: the usage limits of several Claude and Codex accounts on one page."""

import os

# Set from the image's build (the tag, or the commit for a branch build).
__version__ = os.environ.get("QUOTALENS_VERSION", "dev")
