"""Allowed dimensions for anonymous story delivery reports."""

MODELS = {"deepseek-v4-flash", "deepseek-v4-pro", "gpt-4", "gpt-4o-mini", "gpt-4o"}
EDITS = {"whole_edit", "selected_edit"}
ENTRIES = {
    *EDITS,
    "opening",
    "daily",
    "first_day",
    "weekly",
    "regeneration",
    "prefetch",
    "demanded_prefetch",
    "scheduled",
    "resume_options",
    "existing",
}
WAIT_SOURCES = {"preview", "generated", "shared", "existing", "prefetch", "replayed", "unresolved"}
