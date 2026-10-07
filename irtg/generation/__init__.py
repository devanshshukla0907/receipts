"""The GENERATIVE role: writes test code and rationale, nothing else."""

from irtg.generation.extract import (
    choose_test_path,
    extract_code_block,
    extract_rationale,
    parse_change_summary,
    sanitise_test_code,
    validate_test_code,
)
from irtg.generation.generator import RegressionTestGenerator
from irtg.generation.llm import (
    BedrockClient,
    GroqClient,
    LLMClient,
    LLMResponse,
    Message,
    NullClient,
    ScriptedClient,
    get_llm_client,
)

__all__ = [
    "BedrockClient",
    "GroqClient",
    "LLMClient",
    "LLMResponse",
    "Message",
    "NullClient",
    "ScriptedClient",
    "RegressionTestGenerator",
    "choose_test_path",
    "extract_code_block",
    "extract_rationale",
    "get_llm_client",
    "parse_change_summary",
    "sanitise_test_code",
    "validate_test_code",
]
