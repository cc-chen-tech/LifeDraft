"""Plain text only. Run as a short-lived process with no application environment."""

import json
import resource
import sys
from io import BytesIO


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
        body = page.extract_text() or ""
        if not body.strip() and page.get("/Contents") is not None:
            # Never silently skip a non-empty scan at the end or in the middle.
            content = page.get_contents()
            if content is not None and content.get_data().strip():
                sys.exit(4)
        remaining -= len(body)
        if remaining < 0:
            sys.exit(3)
        pages.append(body)
    sys.stdout.buffer.write(json.dumps(pages, ensure_ascii=False).encode("utf-8"))


if __name__ == "__main__":
    main()
