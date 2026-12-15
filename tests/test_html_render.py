from __future__ import annotations

import pytest
from textual.color import Color
from textual.content import Content
from textual.style import Style

from ewstui.app import EwstuiApp
from ewstui.config import config_from_args
from ewstui.demo_backend import DemoCalendarClient, DemoMailClient
from ewstui.html_render import (
    adjust_color_for_background,
    compute_contrast,
    parse_color,
    render_html,
)
from ewstui.widgets.preview import PreviewPane

DARK = "#101010"
LIGHT = "#fafafa"


def style_at(content: Content, needle: str) -> Style:
    """Return the combined style over the first character of `needle`.

    Parameters
    ----------
    content : Content
        Rendered content.
    needle : str
        Text to look for.

    Returns
    -------
    Style
        Every span covering that character, added together.
    """
    at = content.plain.index(needle)
    style = Style()
    for span in content.spans:
        if span.start <= at < span.end:
            style += span.style if isinstance(span.style, Style) else Style.parse(span.style)
    return style


def test_bold_italic_underline_strike() -> None:
    content = render_html("<p><b>bold</b> <i>italic</i> <u>under</u> <s>gone</s> plain</p>")
    assert content.plain == "bold italic under gone plain"
    assert style_at(content, "bold").bold
    assert style_at(content, "italic").italic
    assert style_at(content, "under").underline
    assert style_at(content, "gone").strike
    assert not style_at(content, "plain").bold


def test_inline_css_weight_and_style() -> None:
    content = render_html(
        '<span style="font-weight:700">heavy</span> <span style="font-style: italic">lean</span>'
    )
    assert style_at(content, "heavy").bold and style_at(content, "lean").italic


def test_whitespace_collapses_and_entities_decode() -> None:
    content = render_html("<div>  a\n   lot   of\tspace &amp; &lt;tags&gt;  </div>")
    assert content.plain == "a lot of space & <tags>"


def test_paragraphs_and_line_breaks() -> None:
    content = render_html("<p>one</p><p>two<br>three</p><div>four</div><div>five</div>")
    assert content.plain == "one\n\ntwo\nthree\n\nfour\nfive"


def test_outlook_paragraphs_are_single_lines_with_nbsp_blank_lines() -> None:
    html = "<p class=MsoNormal>Hi,</p><p class=MsoNormal>&nbsp;</p><p class=MsoNormal>Text</p>"
    assert render_html(html).plain == "Hi,\n\xa0\nText"


def test_bulleted_and_numbered_lists_nest() -> None:
    html = "<ul><li>a<ul><li>a1</li></ul></li><li>b</li></ul><ol start=3><li>x</li><li>y</li></ol>"
    assert render_html(html).plain.splitlines() == ["• a", "  ◦ a1", "• b", "3. x", "4. y"]


def test_unclosed_list_items() -> None:
    assert render_html("<ul><li>a<li>b</ul>").plain == "• a\n• b"


def test_blockquote_gets_bars() -> None:
    assert (
        render_html("<p>me</p><blockquote>you<br>said</blockquote>").plain == "me\n\n│ you\n│ said"
    )


def test_nested_blockquotes_get_one_bar_per_level() -> None:
    html = '<blockquote type="cite">outer<blockquote type="cite">inner</blockquote></blockquote>'
    assert render_html(html).plain == "│ outer\n\n│ │ inner"


def test_outlook_left_border_div_is_a_quote() -> None:
    html = (
        "<p class=MsoNormal>Sure.</p>"
        "<div style='border:none;border-left:solid #0000FF 1.5pt;padding:0cm 0cm 0cm 4.0pt'>"
        "<p class=MsoNormal>Can we meet?</p><p class=MsoNormal>Thanks</p></div>"
    )
    assert render_html(html).plain == "Sure.\n│ Can we meet?\n│ Thanks"


def test_div_without_visible_left_border_is_not_a_quote() -> None:
    assert (
        render_html('<div style="border-left:none">a</div><div style="border:none">b</div>').plain
        == "a\nb"
    )


def test_head_style_script_and_hidden_are_skipped() -> None:
    html = (
        "<html><head><title>T</title><style>p{color:red}</style></head><body>"
        '<div style="display:none">preheader</div><script>x()</script><p>seen</p></body></html>'
    )
    assert render_html(html).plain == "seen"


def test_table_rows_and_cells() -> None:
    html = "<table><tr><td>a</td><td>b</td></tr><tr><td></td><td>c</td></tr></table>"
    assert render_html(html).plain == "a  b\n   c"


def test_links_are_underlined_and_clickable() -> None:
    content = render_html('see <a href="https://x.example/">here</a>', link_color="#88aaff")
    style = style_at(content, "here")
    assert style.underline and style.link == "https://x.example/"
    assert style.foreground == Color.parse("#88aaff")


def test_space_before_a_link_is_not_underlined() -> None:
    content = render_html('see <a href="https://x.example/">the page</a>')
    assert not style_at(content, " the").underline
    assert style_at(content, " page").underline  # inside the link it is


def test_image_alt_text_shown_and_untitled_images_dropped() -> None:
    assert render_html('<img src="a.png" alt="Logo"> hi <img src="pixel.gif">').plain == "[Logo] hi"


def test_greys_fall_back_to_theme_text_colour() -> None:
    content = render_html(
        '<span style="color:#000000">black</span> <font color="#808080">grey</font>'
    )
    assert style_at(content, "black").foreground is None
    assert style_at(content, "grey").foreground is None


@pytest.mark.parametrize("background", [DARK, LIGHT])
def test_colours_kept_but_made_readable(background: str) -> None:
    content = render_html(
        '<span style="color:#1F497D">navy</span> <font color=red>red</font>', background=background
    )
    for word in ("navy", "red"):
        foreground = style_at(content, word).foreground
        assert foreground is not None
        assert compute_contrast(foreground, Color.parse(background)) >= 3.0


def test_readable_colour_is_left_unchanged() -> None:
    red = Color.parse("#ff4040")
    assert adjust_color_for_background(red, Color.parse(DARK)) == red


def test_inline_highlight_gets_contrasting_text() -> None:
    style = style_at(render_html('<span style="background-color:yellow">note</span>'), "note")
    assert style.background == Color.parse("yellow") and style.foreground == Color(0, 0, 0)


def test_block_backgrounds_ignored() -> None:
    assert (
        style_at(render_html('<td style="background:#336699">cell</td>'), "cell").background is None
    )


def test_parse_color_variants() -> None:
    assert parse_color("CC0000") == Color(204, 0, 0)
    assert parse_color("rgb(0, 128, 0)") == Color(0, 128, 0)
    assert parse_color("windowtext") is None


def test_broken_html_does_not_raise() -> None:
    assert (
        render_html("<b>unclosed <i>tags</b> and </div> strays").plain == "unclosed tags and strays"
    )


OUTLOOK_TABLE = """
<html xmlns:o="urn:schemas-microsoft-com:office:office"><head><style>p{margin:0}</style></head>
<body lang="EN-GB" link="#0563C1"><div class="WordSection1">
<p class="MsoNormal"><span style="font-size:11.0pt">Update of the list:<o:p></o:p></span></p>
<table class="MsoNormalTable" border="0" cellspacing="0" cellpadding="0" width="600"
 style="width:450.0pt;border-collapse:collapse"><tbody>
<tr style="height:15.0pt">
<td width="40" style="width:30pt;padding:0cm 5.4pt"><p class="MsoNormal"><b>#</b><o:p></o:p></p></td>
<td width="120" style="padding:0cm 5.4pt;background:#D9E2F3"><p class="MsoNormal"><b>Date</b><o:p></o:p></p></td>
<td width="200" style="padding:0cm 5.4pt"><p class="MsoNormal"><b>In-focus</b><o:p></o:p></p></td></tr>
<tr><td style="padding:0cm 5.4pt"><p class="MsoNormal">1<o:p></o:p></p></td>
<td style="padding:0cm 5.4pt"><p class="MsoNormal">Mon 11 Jan<o:p></o:p></p></td>
<td style="padding:0cm 5.4pt"><p class="MsoNormal"><a href="mailto:a@x.example">Kasper</a><o:p></o:p></p></td></tr>
<tr><td colspan="2" style="padding:0cm 5.4pt"><p class="MsoNormal">No session<o:p></o:p></p></td>
<td rowspan="1" valign="top"><table><tr><td><p>nested</p></td><td><p>cell</p></td></tr></table></td></tr>
</tbody></table>
<p class="MsoNormal"><o:p>&nbsp;</o:p></p><p class="MsoNormal">Best wishes</p></div></body></html>
"""


def test_outlook_table_lines_up_in_columns() -> None:
    """A table as Outlook writes it: attributes everywhere, <o:p>, <tbody>, colspan, a nested table."""
    lines = render_html(OUTLOOK_TABLE).plain.split("\n")
    assert lines[0] == "Update of the list:"
    assert lines[1].split() == ["#", "Date", "In-focus"]
    assert lines[2].split() == ["1", "Mon", "11", "Jan", "Kasper"]
    assert lines[3].split() == ["No", "session", "nested", "cell"]
    assert lines[-1] == "Best wishes"
    # the third column starts at the same place in every row
    assert lines[1].index("In-focus") == lines[2].index("Kasper")


def test_table_is_bold_in_header_and_links_survive() -> None:
    content = render_html(OUTLOOK_TABLE)
    assert style_at(content, "Date").bold
    assert style_at(content, "Kasper").link == "mailto:a@x.example"


def test_table_never_raises_on_odd_markup() -> None:
    for html in (
        "<table>",
        "<table><tr>",
        "<table><td>x",
        "<table><tr><td>a</td></table></td></tr>",
        "<table><tr><td colspan='x'>a</td><td colspan='0'>b</td></tr></table>",
        "<table><caption>c</caption><tr><th>h</th></tr></table>",
        "</table><table><tr><td>a</td></tr></table></table>",
        "<table style='display:none'><tr><td>hidden</td></tr></table>shown",
    ):
        render_html(html)


# -- in the reading pane ---------------------------------------------------


@pytest.fixture
def app(tmp_path) -> EwstuiApp:
    mail = DemoMailClient()
    m1 = mail.get_message("inbox", "m1")
    m1.body_text = "PLAIN version"
    m1.body_html = "<p><b>FORMATTED</b> version</p>"
    cfg = config_from_args(["--demo", "--priority-file", str(tmp_path / "priorities.todo.txt")])
    return EwstuiApp(mail, DemoCalendarClient(), cfg)


def preview_text(app: EwstuiApp) -> str:
    return str(app.query_one("#preview-body").render())


async def test_preview_shows_html_and_H_toggles_plain_text(app: EwstuiApp) -> None:
    async with app.run_test(size=(120, 30)) as pilot:
        await pilot.pause()
        await pilot.press("l")  # open m1, focus the reading pane
        await pilot.pause()
        assert "FORMATTED version" in preview_text(app) and "PLAIN" not in preview_text(app)
        await pilot.press("H")
        await pilot.pause()
        assert "PLAIN version" in preview_text(app) and "FORMATTED" not in preview_text(app)
        await pilot.press("H")
        await pilot.pause()
        assert "FORMATTED version" in preview_text(app)
        assert app.query_one("#preview", PreviewPane).show_plain_text is False


def test_table_cells_with_paragraphs_stay_in_columns() -> None:
    """Outlook wraps every cell's text in <p>; the cells must still line up."""
    html = (
        "<table><tr><td><p>#</p></td><td><p>Date</p></td></tr>"
        "<tr><td><p>10</p></td><td><p>Mon 11 Jan</p></td></tr></table>"
    )
    assert render_html(html).plain == "#   Date\n10  Mon 11 Jan"


def test_table_header_cells_are_bold_and_text_around_it_is_kept() -> None:
    content = render_html("before<table><tr><th>H</th><td>v</td></tr></table>after")
    assert content.plain == "before\nH  v\nafter"
    assert style_at(content, "H").bold


def test_table_cells_with_attributes_render() -> None:
    """Cells with attributes (class, style, colspan) used to crash the renderer."""
    html = (
        '<table class="x"><tr><td style="color:red" colspan="2">wide</td></tr>'
        '<tr><td class="a">1</td><td align="right">2</td></tr></table>'
    )
    assert render_html(html).plain == "wide\n1  2"


async def test_preview_falls_back_to_plain_text_when_rendering_fails(
    app: EwstuiApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bug in the HTML renderer must not crash the app."""

    def explode(*args: object, **kwargs: object) -> Content:
        raise ValueError("boom")

    monkeypatch.setattr("ewstui.widgets.preview.render_html", explode)
    async with app.run_test(size=(120, 30)) as pilot:
        await pilot.pause()
        await pilot.press("l")
        await pilot.pause()
        assert "PLAIN version" in preview_text(app)
