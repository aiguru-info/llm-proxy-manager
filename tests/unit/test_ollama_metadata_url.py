"""Exercise the installed provider adapter without making network requests."""

import subprocess
import sys
from textwrap import dedent


def test_ollama_metadata_preserves_prefix_and_strips_inference_route():
    # Other tests install LiteLLM stubs. The cost logger passes the complete
    # inference URL, while ordinary lookups can receive a server base.
    code = dedent(
        """
        import os
        from unittest.mock import patch

        os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
        import httpx
        import litellm

        base = "http://127.0.0.1:11434/proxy"
        expected = base + "/api/show"
        request = httpx.Request("POST", expected)
        reply = httpx.Response(200, json={"model_info": {}}, request=request)
        with patch.object(litellm.module_level_client, "post", return_value=reply) as post:
            for suffix in ("", "/api/generate", "/api/chat", "/"):
                post.reset_mock()
                litellm.OllamaConfig().get_model_info("fixture-local", api_base=base + suffix)
                post.assert_called_once()
                assert post.call_args.kwargs["url"] == expected, suffix
        """
    )
    subprocess.run([sys.executable, "-c", code], timeout=60, check=True)
