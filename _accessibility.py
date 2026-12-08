"""Give the rendered navigation a named logo link and a keyboard route to the content."""
import os
import re
from pathlib import Path

LOGO = re.compile(r'<a\b(?=[^>]*\bclass="[^"]*\bnavbar-brand-logo\b)[^>]*>')
SKIP = re.compile(r'<a\b(?=[^>]*\bid="quarto-skip-link")[^>]*>.*?</a>', re.DOTALL)


def update_page(path):
    html = path.read_text(encoding="utf-8")
    logo = LOGO.search(html)
    if not logo:
        return
    named = re.sub(r' aria-label="[^"]*"', '', logo.group())[:-1] + ' aria-label="Data Science Services">'
    page = html[:logo.start()] + named + html[logo.end():]
    main = re.search(r'<main\b[^>]*>', page)
    if not main:
        # The custom home pages put the reading content directly in this container.
        main = re.search(r'<div\b(?=[^>]*\bid="quarto-content")[^>]*>', page)
    if not main:
        raise ValueError(f"No main content in {path}")
    tag = main.group()
    target = re.search(r'\bid="([^"]+)"', tag)
    target_id = target[1] if target else "dss-main-content"
    if not target:
        tag = tag[:-1] + f' id="{target_id}">'
    if ' tabindex=' not in tag:
        tag = tag[:-1] + ' tabindex="-1">'
    page = page[:main.start()] + tag + page[main.end():]
    page = SKIP.sub('', page)
    link = (f'<a id="quarto-skip-link" class="visually-hidden-focusable no-external" '
            f'href="#{target_id}">Skip to main content</a>')
    page, count = re.subn(r'(<body\b[^>]*>)', lambda m: m[0] + link, page, count=1)
    if not count:
        raise ValueError(f"No page body in {path}")
    if page != html:
        path.write_text(page, encoding="utf-8")


if __name__ == "__main__":
    output = Path(os.environ.get("QUARTO_PROJECT_OUTPUT_DIR") or "_site")
    for file in output.rglob("*.html"):
        update_page(file)
