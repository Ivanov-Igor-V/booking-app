# Django templates

Extend `jobs/base.html` for shared layout. Match view context and named routes.
Preserve search query parameters across pagination and retain empty-state output.
Descriptions are normalized plain text: preserve line breaks while keeping HTML
escaping. Do not add `safe` to externally supplied vacancy content.
Use existing Django templates and styles for incremental UI changes.
