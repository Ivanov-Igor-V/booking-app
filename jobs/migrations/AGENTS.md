# Schema history

Keep migrations in version control. Do not delete, renumber, or rewrite applied
migrations for routine model changes; generate a new migration when requested.
Creating migration files and applying them to a database are separate actions.
Do not run `migrate` on the user's database unless the task authorizes it.
Squashing requires a deliberate compatibility plan, not automatic cleanup.
