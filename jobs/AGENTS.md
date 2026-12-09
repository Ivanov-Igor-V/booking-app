# Application map

Read only the modules needed for the request:
- `models.py`: Job, Source; unique source name and `(source, external_id)` pair.
- `remotive_client.py`: HTTP/JSON retrieval, returns raw job dictionaries;
  expected client failures become `RemotiveAPIError`.
- `adapters.py`: normalization into `(external_id, data)`; invalid input raises
  `ValueError`. Dates require an offset or explicit source timezone. URLs are
  stripped and validated for HTTP/HTTPS; validators do not return the URL.
- `html_utils.py`: description HTML to plain text.
- `services.py`: `save_imported_job` returns `(Job instance, created)` using
  `update_or_create`; access model fields as attributes, not dictionary keys.
- `management/commands/import_remotive.py`: file/API import orchestration.
- `views.py`, `urls.py`, `templates/jobs/`: search, pagination and detail pages.
- `tests.py`: large shared test file. Locate a class/method with `rg -n` before
  reading its surrounding lines. Fixture: `test_data/remotive_job.json`.

## Test conventions
Root execution restrictions apply. Use SimpleTestCase for pure/client behavior,
TestCase for database/command behavior. Mock network access where the imported
name is used, not necessarily its defining module. Use fresh BytesIO per response;
StringIO captures command stdout. Test actual outcomes, not implementation copies.
Cover valid data as well as failures; preserve exception causes with `raise ... from`.
