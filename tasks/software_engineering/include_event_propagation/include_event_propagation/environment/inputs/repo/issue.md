# Propagate source processing to includes

Run `on_source(name, text)` exactly once whenever a document is expanded,
including nested includes. Resolve include directives produced by the callback.
Raise `IncludeCycle` with the full cycle path and leave missing names as
`KeyError`.
