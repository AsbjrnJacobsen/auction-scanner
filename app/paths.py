"""Limits for the claude_code_cli path. They keep the program well below the
subscription's own usage limit."""

CLAUDE_CODE_CLI_TIMEOUT_SECS = 60
CLAUDE_CODE_MAX_CALLS_PER_CYCLE = 50
CLAUDE_CODE_MAX_CALLS_PER_24H = 200
