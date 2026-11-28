# Python binding check

From the py-uma checkout, run the schema check against the canonical
Conductor and firmware checkouts.

```sh
make validate-schemas \
  CONDUCTOR_SOURCE=/path/to/conductor FIRMWARE_SOURCE=/path/to/firmware \
  PROTOC=/path/to/protoc-33.5/bin/protoc
```

Both upstream checkouts need the historical revisions in their local Git
object stores. Fetch those revisions if the clones are shallow. The check
verifies the canonical schemas and nanopb options at the pinned revisions,
at each checkout's HEAD and in its working tree. It regenerates the Python
bindings in a temporary directory and compares them with the checked-in
bindings. [Schema and compiler pins](../src/py_uma/_generated/source-pins.toml)

For release checks and evidence, see the [release validation guide](../validation/README.md).
