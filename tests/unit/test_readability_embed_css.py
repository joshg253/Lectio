"""Readability mode injects the article into .entry-readability-content, so embeds need the same sizing rules as .entry-content.

Without them a publisher's width="1200" iframe rendered at 1200px, past the column.
"""

import re
from pathlib import Path

STYLE = (Path(__file__).resolve().parents[2] / "static" / "style.css").read_text()


def test_every_article_iframe_rule_also_covers_readability_mode():
    css = re.sub(r"/\*.*?\*/", "", STYLE, flags=re.DOTALL)
    checked = 0
    for selector_list in re.findall(r"([^{}]+)\{", css):
        selectors = [s.strip() for s in selector_list.split(",")]
        for selector in selectors:
            if re.match(r"\.entry-content(?![\w-])", selector) and re.search(r"\biframe\b", selector):
                assert selector.replace(".entry-content", ".entry-readability-content", 1) in selectors, selector
                checked += 1
    assert checked >= 10
