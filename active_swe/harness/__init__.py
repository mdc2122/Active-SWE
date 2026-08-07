"""Evaluation utilities for the Active-SWE harness.

Modules:
  log_parsers.py     Test-framework output parsing
  f2p_p2p.py         Test-suite expansion and file-level noise removal
  grading.py         F2P/P2P evaluation from parsed logs
  test_match.py      Test extraction, matching, and eval-script rendering for Potential evaluation.
  eval_command_utils.py  Framework metadata and test extraction
  container.py       Container evaluation helpers and build-failure detection
  prompts_paper_aligned.py  Prompts for the three evaluation stages
"""

from .container import (
    eval_with_retry_bash, detect_build_failure, is_synthetic_status,
    get_thinking_tokens, REINIT_ENV_BASH, SANITIZE_GIT_BASH,
)
from .grading import (
    evaluate_patch_against_gt, evaluate_patch_against_gt_parsed,
    parse_and_prepare, parse_and_prepare_after_only,
    derive_f2p_p2p_from_maps, classify_all_tests,
)
from .test_match import (
    extract_test_functions_from_patch, match_expected_funcs,
    render_eval_script, FRAMEWORK_PARSER_MAP, _get_log_parser,
    _dedup_status_maps, _dedup_parametrized_tests,
)
from .log_parsers import parse_test_output

__all__ = [
    "eval_with_retry_bash", "detect_build_failure", "is_synthetic_status",
    "evaluate_patch_against_gt", "evaluate_patch_against_gt_parsed",
    "parse_and_prepare", "parse_and_prepare_after_only",
    "derive_f2p_p2p_from_maps", "classify_all_tests",
    "extract_test_functions_from_patch", "match_expected_funcs",
    "render_eval_script", "FRAMEWORK_PARSER_MAP", "_get_log_parser",
    "_dedup_status_maps", "_dedup_parametrized_tests",
    "parse_test_output", "SANITIZE_GIT_BASH",
]
