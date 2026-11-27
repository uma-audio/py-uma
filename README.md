# py-uma

Python 3.12+ library for local control of Uma speakers. This development
revision establishes the public async API and its data model. Speaker control
is added by the transport, discovery, player and media tasks in the release plan.

`python -m pip install -r requirements-dev.txt` installs the pinned host tools.
Run `make validate` for lint, type and host tests.

The optional operator console has separate packaging. Canonical protocol
schemas and the native interoperability fixture live in the source repositories
recorded in `py_uma/_generated/source-pins.toml`.
