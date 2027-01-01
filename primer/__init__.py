"""The primer platform."""

import os

# transformers would download compiled kernels from the model hub and run them for every in-process model.
# An operator who wants them sets USE_HUB_KERNELS=YES.
os.environ.setdefault("USE_HUB_KERNELS", "NO")
