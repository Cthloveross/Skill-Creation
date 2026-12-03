"""Keep wrapped assistant JSON literal when a Qwen Responses request has no tools."""

import json
from collections.abc import Sequence

from vllm.entrypoints.openai.responses.protocol import ResponsesRequest
from vllm.parser.engine.adapters import make_adapters
from vllm.parser.qwen3 import Qwen3Parser
from vllm.reasoning import ReasoningParserManager
from vllm.tool_parsers import ToolParserManager

PARSER_NAME = "qwen38_plain_responses"


class QwenPlainResponsesParser(Qwen3Parser):
    def parse(
        self,
        model_output,
        request,
        enable_auto_tools=False,
        model_output_token_ids: Sequence[int] = (),
    ):
        result = super().parse(model_output, request, enable_auto_tools, model_output_token_ids)
        reasoning, content, calls = result
        if (
            not isinstance(request, ResponsesRequest)
            or request.stream
            or request.tools
            or request.tool_choice != "none"
            or not reasoning
            or (content and content.strip())
            or calls
        ):
            return result

        # Require an actual reasoning-to-answer boundary before recovering any text.
        end_id = self.vocab.get(self.THINK_END)
        if (
            end_id is None
            or model_output_token_ids.count(end_id) != 1
            or model_output.count(self.THINK_END) != 1
        ):
            return result
        literal = model_output.partition(self.THINK_END)[2].strip()
        if not literal.startswith(self.TOOL_START):
            return result
        payload = literal.removeprefix(self.TOOL_START).removesuffix(self.TOOL_END).strip()
        try:
            valid_object = isinstance(json.loads(payload), dict)
        except (ValueError, RecursionError):
            return result
        if not valid_object:
            return result

        # The normal response parser downstream still owns JSON schema validation.
        previous = self.skip_tool_parsing
        self.skip_tool_parsing = True
        try:
            return super().parse(model_output, request, enable_auto_tools, model_output_token_ids)
        finally:
            self.skip_tool_parsing = previous


ReasoningAdapter, ToolAdapter = make_adapters(QwenPlainResponsesParser)
ReasoningParserManager.register_module(PARSER_NAME, module=ReasoningAdapter)
ToolParserManager.register_module(PARSER_NAME, module=ToolAdapter)
