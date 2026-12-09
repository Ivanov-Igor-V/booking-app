# Import commands

`import_remotive` accepts exactly one source: optional positional file path or
`--api`. Preserve both modes and their shared normalization/saving path.

- API failures become CommandError with the original message and chained cause.
- Validate all input records before creating a Source or writing Jobs. Errors
  identify the one-based vacancy number. This does not guarantee transaction
  rollback for database errors during saving; do not claim it does.
- Empty lists create no source. Get/create Remotive once; unpack its tuple.
- Report created/updated counts. Reimport must not create duplicate jobs.
- Command tests patch
  `jobs.management.commands.import_remotive.fetch_remotive_jobs`, use
  `call_command`, and inspect database plus captured output. No live requests.
