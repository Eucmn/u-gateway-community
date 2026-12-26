"""The single-school library contains only explicitly imported text."""

DEFAULT_ORDER = ("regular",)
DEFAULT_PERCENTAGES = {"regular": 100}


def category(value):
    return "regular"


def local_source_allowed(value, circle):
    """Only the currently bound school's explicitly imported anonymous text."""
    return (
        bool(circle)
        and isinstance(value, dict)
        and value.get("source_type") == "manual"
        and str(value.get("source_circle_id")) == str(circle)
        and value.get("source_anonymous") is True
        and value.get("suggested_kind") == "anonymous"
        and not value.get("images")
        and not value.get("url")
    )
