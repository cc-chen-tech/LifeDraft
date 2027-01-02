"""Plain text only. Run as a short-lived process with no application environment."""

import json
import resource
import sys
from io import BytesIO


def _display_lines(text: str, fragments: list[tuple[str, float]]) -> list[int]:
    """Lines set entirely larger than the next line on the same page."""
    if "".join(value for value, _ in fragments) != text:
        # The mapping can be ambiguous for forms and rotated text.
        return []
    sizes = (size for value, size in fragments for c in value if not c.isspace())
    previous = 0.0
    display = []
    for index, line in enumerate(text.strip().splitlines()):
        current = [next(sizes) for c in line if not c.isspace()]
        if current and 0 < max(current) * 1.2 <= previous:
            display.append(index - 1)
        previous = min(current, default=0.0)
    return display


def main() -> None:
    resource.setrlimit(resource.RLIMIT_CPU, (15, 15))
    if sys.platform.startswith("linux"):
        memory = 512 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    sys.path.insert(0, sys.argv[1])
    from pypdf import PdfReader

    reader = PdfReader(BytesIO(sys.stdin.buffer.read()))
    if reader.is_encrypted:
        sys.exit(2)
    if len(reader.pages) > int(sys.argv[2]):
        sys.exit(3)
    remaining = int(sys.argv[3])
    pages = []
    for page in reader.pages:
        fragments: list[tuple[str, float]] = []
        body = (
            page.extract_text(
                visitor_text=lambda text, _cm, _tm, _font, size: fragments.append((text, size))
            )
            or ""
        )
        if not body.strip() and page.get("/Contents") is not None:
            # Never silently skip a non-empty scan at the end or in the middle.
            content = page.get_contents()
            if content is not None and content.get_data().strip():
                sys.exit(4)
        remaining -= len(body)
        if remaining < 0:
            sys.exit(3)
        pages.append({"text": body, "display": _display_lines(body, fragments)})
    sys.stdout.buffer.write(json.dumps(pages, ensure_ascii=False).encode("utf-8"))


if __name__ == "__main__":
    main()
