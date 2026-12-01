"""Offline parser regression; run with the prepared vLLM Python, without a GPU."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path


def main():
    from transformers import AutoTokenizer
    from vllm.entrypoints.openai.responses.protocol import ResponsesRequest
    from vllm.parser.qwen3 import Qwen3Parser

    runtime = Path(__file__).resolve().parents[1] / "runtime"
    spec = importlib.util.spec_from_file_location(
        "qwen_parser_regression", runtime / "qwen_plain_responses_parser.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    hf_home = Path(os.environ.get("HF_HOME", Path.home() / ".cache/huggingface"))
    hub = Path(os.environ.get("HF_HUB_CACHE", hf_home / "hub"))
    tokenizer = AutoTokenizer.from_pretrained(
        str(
            hub / "models--Qwen--Qwen3.8-27B" / "snapshots/1d4bf0f2ff6012fd82039f2fa52739d0dd7c60c0"
        ),
        local_files_only=True,
    )
    request = ResponsesRequest(
        model="Qwen/Qwen3.8-27B", input="fixture", tools=[], tool_choice="none", stream=False
    )
    body = '{"action":"submit"}'
    wrapped = "<tool_call>" + body + "</tool_call>"
    repaired = []
    for label, output in (
        ("closed_wrapper", "analysis</think>" + wrapped),
        ("open_wrapper", "analysis</think><tool_call>" + body),
    ):
        token_ids = tokenizer.encode(output, add_special_tokens=False)
        before = Qwen3Parser(tokenizer).parse(output, request, False, token_ids)
        parser = module.QwenPlainResponsesParser(tokenizer)
        previous_skip = parser.skip_tool_parsing
        after = parser.parse(output, request, False, token_ids)
        assert before[0] and not before[1] and not before[2], label
        assert after == (before[0], output.partition("</think>")[2], None), label
        assert parser.skip_tool_parsing == previous_skip, label
        repaired.append(label)
    controls = (
        ("ordinary_json", "analysis</think>" + body, request, None),
        ("reasoning_only", "analysis", request, None),
        ("missing_boundary", "analysis" + wrapped, request, None),
        ("invalid_json", "analysis</think><tool_call>invalid</tool_call>", request, None),
        ("array", "analysis</think><tool_call>[]</tool_call>", request, None),
        (
            "streaming",
            "analysis</think>" + wrapped,
            request.model_copy(update={"stream": True}),
            None,
        ),
        (
            "auto_tool_choice",
            "analysis</think>" + wrapped,
            request.model_copy(update={"tool_choice": "auto"}),
            None,
        ),
        ("missing_boundary_token", "analysis</think>" + wrapped, request, []),
        ("duplicate_boundary", "analysis</think></think>" + wrapped, request, None),
    )
    unchanged = []
    for label, output, control_request, explicit_ids in controls:
        token_ids = (
            tokenizer.encode(output, add_special_tokens=False)
            if explicit_ids is None
            else explicit_ids
        )
        before = Qwen3Parser(tokenizer).parse(output, control_request, False, token_ids)
        after = module.QwenPlainResponsesParser(tokenizer).parse(
            output, control_request, False, token_ids
        )
        assert before == after, label
        unchanged.append(label)
    print(json.dumps({"status": "PASSED", "repaired": repaired, "unchanged": unchanged}))


if __name__ == "__main__":
    main()
