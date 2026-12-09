"""`python -m netllm_cli` — how the packaged builds launch the CLI.

The .deb/.rpm and the Windows zip ship a standalone CPython and run
`python -I -m netllm_cli` rather than a generated console script, because a
generated script embeds the build machine's interpreter path. `prog_name`
keeps help and usage text reading `netllm` instead of `python -m netllm_cli`.
"""

from netllm_cli.main import app

if __name__ == "__main__":
    app(prog_name="netllm")
