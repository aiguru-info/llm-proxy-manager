"""Initialize the gateway before any submodule imports LiteLLM."""

import os

# The gateway worker owns remote price refresh, including mirrors and opt-out.
# LiteLLM would otherwise contact its own catalog when first imported.
os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
