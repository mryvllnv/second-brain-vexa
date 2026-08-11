"""Console-script CLI tools -- the Python replacements for the old scripts/*.sh wrappers.

Each module here is a thin argparse front end over VexaClient/RecordingDownloader/etc.; none of
them contain business logic of their own (that all lives in the core vexa_poc package) -- these
just parse argv, call into the library, and print/format for a terminal the same way the old bash
scripts did.

Installed as console scripts by pyproject.toml (vexa-send-bot, vexa-stop-bot, etc.), and also
runnable directly as `python -m vexa_poc.cli.<name>`.
"""
