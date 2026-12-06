"""ATV XML document helpers.

The Apple TV 3 renders a proprietary XML UI (see atv_6.0.xsd). Every page is
one <atv><body>… document with a single root element. All strings that end up
in XML must go through esc().
"""

from html import escape


def esc(s):
    """XML-escape a value (also collapses newlines for attribute safety)."""
    if s is None:
        return ""
    return escape(str(s), quote=True)


def attr(s):
    """Escape for use inside a double-quoted XML attribute containing JS."""
    return esc(s)


def doc(body, head_scripts=()):
    head = ""
    if head_scripts:
        scripts = "".join(f'<script src="{esc(u)}"/>' for u in head_scripts)
        head = f"<head>{scripts}</head>"
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<atv>{head}<body>{body}</body></atv>'


def dialog(title, description, dialog_id="com.atvbridge.dialog"):
    return (
        f'<dialog id="{dialog_id}">'
        f"<title>{esc(title)}</title>"
        f"<description>{esc(description)}</description>"
        f"</dialog>"
    )


def simple_header(title, image=None):
    img = f"<image>{esc(image)}</image>" if image else ""
    return f"<simpleHeader><title>{esc(title)}</title>{img}</simpleHeader>"


def divider(title, alignment="left"):
    return (
        f'<horizontalDivider alignment="{alignment}"><title>{esc(title)}</title></horizontalDivider>'
    )


def section(header_xml, items_xml):
    return f"<menuSection><header>{header_xml}</header><items>{''.join(items_xml)}</items></menuSection>"


def js_load(url):
    """JS snippet that navigates to a URL (used inside onSelect/onPlay attrs)."""
    return "atvutils.loadURL('" + url + "')"


def raw_item(label, js, label2=None, image=None):
    """Menu item whose onSelect is arbitrary JS (not a URL navigation)."""
    l2 = f"<label2>{esc(label2)}</label2>" if label2 else ""
    img = f"<image>{esc(image)}</image>" if image else ""
    tag = "twoLineMenuItem" if (label2 or image) else "oneLineMenuItem"
    return (
        f'<{tag} id="i{abs(hash(label + js)) % 100000}" accessibilityLabel="{attr(label)}" '
        f'onSelect="{attr(js)}">'
        f"<label>{esc(label)}</label>{l2}{img}</{tag}>"
    )


def menu_item(label, url, on_play=None, label2=None, image=None):
    """Generic clickable menu row (twoLine when label2 present, else oneLine)."""
    l2 = f"<label2>{esc(label2)}</label2>" if label2 else ""
    img = f"<image>{esc(image)}</image>" if image else ""
    play_attr = f' onPlay="{attr(js_load(on_play))}"' if on_play else ""
    tag = "twoLineMenuItem" if (label2 or image) else "oneLineMenuItem"
    return (
        f'<{tag} id="i{abs(hash(label + url)) % 100000}" accessibilityLabel="{attr(label)}" '
        f'onSelect="{attr(js_load(url))}"{play_attr}>'
        f"<label>{esc(label)}</label>{l2}{img}</{tag}>"
    )


def poster_item(label, url, image, label2=None, on_play=None):
    img = f"<image>{esc(image)}</image>" if image else "<defaultImage>resource://Poster.png</defaultImage>"
    l2 = f"<label2>{esc(label2)}</label2>" if label2 else ""
    play_attr = f' onPlay="{attr(js_load(on_play))}"' if on_play else ""
    return (
        f'<posterMenuItem id="i{abs(hash(label + url)) % 100000}" accessibilityLabel="{attr(label)}" '
        f'onSelect="{attr(js_load(url))}"{play_attr}>'
        f"<label>{esc(label)}</label>{l2}{img}</posterMenuItem>"
    )


def list_page(title, sections_xml, header_image=None):
    header = f"<header>{simple_header(title, header_image)}</header>"
    return f'<listWithPreview id="com.atvbridge.list">{header}<menu><sections>{"".join(sections_xml)}</sections></menu></listWithPreview>'


def search_page(title, base_url, header_image=None):
    header = f"<header>{simple_header(title, header_image)}</header>"
    return f'<search id="com.atvbridge.search">{header}<baseURL>{esc(base_url)}</baseURL></search>'


def search_results(sections_xml):
    return f'<searchResults id="com.atvbridge.results"><menu><sections>{"".join(sections_xml)}</sections></menu></searchResults>'


def scrolling_text(page_id, title, text, buttons=()):
    btns = ""
    if buttons:
        items = "".join(
            f'<actionButton id="b{i}" onSelect="{attr(js_load(b["url"]))}">'
            f"<title>{esc(b['title'])}</title></actionButton>"
            for i, b in enumerate(buttons)
        )
        btns = f"<buttons>{items}</buttons>"
    return (
        f'<scrollingText id="{esc(page_id)}"><title>{esc(title)}</title>'
        f"<text>{esc(text)}</text>{btns}</scrollingText>"
    )


def item_detail(page_id, title, summary, image=None, subtitle=None, play_url=None,
                footnote=None, bottom="", extra_buttons=()):
    sub = f"<subtitle>{esc(subtitle)}</subtitle>" if subtitle else ""
    img = f'<image style="moviePoster">{esc(image)}</image>' if image else ""
    fn = f"<footnote>{esc(footnote)}</footnote>" if footnote else ""
    buttons = ""
    all_btns = []
    if play_url:
        all_btns.append(("play", "Play", play_url))
    for bid, btitle, burl in extra_buttons:
        all_btns.append((bid, btitle, burl))
    if all_btns:
        items = "".join(
            f'<actionButton id="{esc(bid)}" onSelect="{attr(js_load(burl))}">'
            f"<title>{esc(btitle)}</title></actionButton>"
            for bid, btitle, burl in all_btns
        )
        buttons = (
            f'<centerShelf><shelf id="centerShelf" columnCount="{len(all_btns)}" center="true"><sections><shelfSection><items>'
            f"{items}"
            "</items></shelfSection></sections></shelf></centerShelf>"
        )
    return (
        f'<itemDetail id="{esc(page_id)}"><title>{esc(title)}</title>{sub}'
        f"<summary>{esc(summary)}</summary>{img}{buttons}{fn}{bottom}</itemDetail>"
    )


def shelf_video(label, url, image, subtitle=None, on_play=None):
    """16:9 poster for a shelf (used by the related-videos bottomShelf)."""
    sub = f"<subtitle>{esc(subtitle)}</subtitle>" if subtitle else ""
    img = f"<image>{esc(image)}</image>" if image else ""
    play = f' onPlay="{attr(js_load(on_play))}"' if on_play else ""
    return (
        f'<sixteenByNinePoster id="i{abs(hash(label + url)) % 100000}" '
        f'accessibilityLabel="{attr(label)}" alwaysShowTitles="true" '
        f'onSelect="{attr(js_load(url))}"{play}>'
        f"<title>{esc(label)}</title>{sub}{img}"
        "<defaultImage>resource://16x9.png</defaultImage></sixteenByNinePoster>"
    )


def bottom_shelf(shelf_id, items_xml):
    """itemDetail bottomShelf holding shelf_video() items."""
    return (
        f'<bottomShelf><shelf id="{shelf_id}" columnCount="6">'
        f"<sections><shelfSection><items>{items_xml}</items>"
        "</shelfSection></sections></shelf></bottomShelf>"
    )


def video_player(asset_kind, media_url, title, description="", image=None, indefinite=False):
    """asset_kind: 'file' -> httpFileVideoAsset, 'hls' -> httpLiveStreamingVideoAsset."""
    desc = f"<description>{esc(description)}</description>" if description else ""
    img = f"<image>{esc(image)}</image>" if image else ""
    t = f"<title>{esc(title)}</title>"
    if asset_kind == "hls":
        indef = "true" if indefinite else "false"
        asset = (
            f'<httpLiveStreamingVideoAsset id="atvbridge" indefiniteDuration="{indef}">'
            f"<mediaURL>{esc(media_url)}</mediaURL>{t}{desc}{img}</httpLiveStreamingVideoAsset>"
        )
    else:
        asset = (
            f'<httpFileVideoAsset id="atvbridge"><mediaURL>{esc(media_url)}</mediaURL>'
            f"{t}{desc}{img}</httpFileVideoAsset>"
        )
    return f'<videoPlayer id="com.atvbridge.player">{asset}</videoPlayer>'
