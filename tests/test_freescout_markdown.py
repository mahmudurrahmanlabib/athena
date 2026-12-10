"""A draft's Markdown reaches a FreeScout customer as HTML, never as `**`; markup in the text stays text."""
from __future__ import annotations

from athena.connectors.freescout import as_html, same_words


def test_plain_text_is_unchanged():
    assert as_html("Hi Rafi,\r\n\r\nThanks.\nBest regards,") == "Hi Rafi,<br><br>Thanks.<br>Best regards,"
    assert as_html("2 * 3 = 6, a ** b") == "2 * 3 = 6, a ** b"


def test_the_markdown_a_draft_uses_becomes_html():
    html = as_html("**Cause:** keys\n\n- run `fly wp`\n- read [the docs](https://flywp.com/docs?a=1&b=2)\n\n"
                   "1. one\n2. two\n### Next\n```\ncd site && docker compose exec php wp\n```\nBest regards,")
    assert html == ("<strong>Cause:</strong> keys<br>"
                    "<ul><li>run <code>fly wp</code></li><li>read <a href=\"https://flywp.com/docs?a=1&amp;b=2\">the docs</a></li></ul>"
                    "<ol><li>one</li><li>two</li></ol><strong>Next</strong>"
                    "<pre><code>cd site &amp;&amp; docker compose exec php wp</code></pre>Best regards,")
    assert "**" not in same_words(html)


def test_markup_and_unsafe_links_stay_text():
    html = as_html('<script>alert(1)</script> [x](javascript:alert(1)) [y](https://e.com"onmouseover=x) `**a**` **<b>**')
    assert "<script" not in html and "href" not in html
    assert "&lt;script&gt;" in html and "<code>**a**</code>" in html and "<strong>&lt;b&gt;</strong>" in html


def test_nothing_is_lost_to_a_stray_fence_or_a_bold_link():
    assert as_html("```fly wp``` then run\nnext") == "``<code>fly wp</code>`` then run<br>next"
    assert as_html("```\nunclosed\nrest") == "```<br>unclosed<br>rest"
    assert as_html("```bash\nls\n```") == "<pre><code>ls</code></pre>"
    assert "href" not in as_html("**[x](https://e.com/a**)b**")  # no half-made link
    assert as_html("**see [docs](https://a.b/c)**") == '<strong>see <a href="https://a.b/c">docs</a></strong>'
