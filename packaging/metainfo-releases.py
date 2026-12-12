#!/usr/bin/env python3
"""Fill the <description> of each <release> in the MetaInfo file from
packaging/changelog/vX.Y.Z.md, so software centres (Flathub, GNOME Software,
KDE Discover) show what changed in each version.

Headings (###) become paragraphs, list items become <ul>; issue references
"(#123)" and Markdown markup are dropped. Releases without a changelog file are
left as they are. Run it after adding a <release> entry for a new version.
Usage: packaging/metainfo-releases.py [metainfo file]
"""
import pathlib
import re
import sys
from xml.sax.saxutils import escape

SRC = pathlib.Path(__file__).resolve().parent.parent
METAINFO = SRC / "data" / "io.github.thommy87.LinDVB.metainfo.xml"
CHANGELOG = SRC / "packaging" / "changelog"


def plain(text):
    """Markdown inline markup to plain text."""
    text = re.sub(r"\s*\(#\d+[^()]*\)", "", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\*\*([^*]*)\*\*", r"\1", text)
    text = text.replace("`", "")
    return escape(text.strip())


def description(md, indent):
    """The <description> element for a changelog in Markdown."""
    pad = indent + "  "
    out, items = [], []

    def flush():
        if items:
            out.append(pad + "<ul>")
            out.extend(f"{pad}  <li>{i}</li>" for i in items)
            out.append(pad + "</ul>")
            items.clear()

    for line in md.splitlines():
        line = line.rstrip()
        if line.startswith("## ") or not line.strip():
            continue
        if line.startswith("#"):
            flush()
            out.append(f"{pad}<p>{plain(line.lstrip('#'))}</p>")
        elif line.lstrip().startswith(("- ", "* ")):
            items.append(plain(line.lstrip()[2:]))
        elif items:  # continuation of a list item
            items[-1] += " " + plain(line)
        else:
            out.append(f"{pad}<p>{plain(line)}</p>")
    flush()
    return f"{indent}<description>\n" + "\n".join(out) + f"\n{indent}</description>"


def main():
    path = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else METAINFO
    text = path.read_text(encoding="utf-8")
    release = re.compile(
        r'^(?P<indent>[ \t]*)<release version="(?P<v>[^"]+)"(?P<attrs>[^>]*?)'
        r'(?:/>|>.*?</release>)', re.M | re.S)

    def fill(m):
        md = CHANGELOG / f"v{m['v']}.md"
        if not md.exists():
            return m.group(0)
        indent = m["indent"]
        return (f'{indent}<release version="{m["v"]}"{m["attrs"]}>\n'
                f"{description(md.read_text(encoding='utf-8'), indent + '  ')}\n"
                f"{indent}</release>")

    path.write_text(release.sub(fill, text), encoding="utf-8")


if __name__ == "__main__":
    main()
