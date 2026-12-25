#!/usr/bin/env python3

import argparse
import sys
import shutil
import tempfile
import stat
import time
from pathlib import Path
import os
import re
import glob
import subprocess
import posixpath
import zipfile
import xml.etree.ElementTree as ET
from urllib.parse import quote, unquote, urlsplit

from daily_tools_lib.publication import move_without_overwrite


EXTRA_CONVERSION_CSS = (
    "* { "
    "font-variant-ligatures: none !important; "
    'font-feature-settings: "liga" 0, "clig" 0, "dlig" 0 !important; '
    '-webkit-font-feature-settings: "liga" 0, "clig" 0, "dlig" 0 !important; '
    "text-rendering: optimizeSpeed !important; "
    "}"
)

EPUB_NS = {
    "container": "urn:oasis:names:tc:opendocument:xmlns:container",
    "opf": "http://www.idpf.org/2007/opf",
    "ncx": "http://www.daisy.org/z3986/2005/ncx/",
    "h": "http://www.w3.org/1999/xhtml",
}


def clean_author(author):
    parts = [part.strip() for part in author.split(",")]
    parts = [
        part
        for part in parts
        if part
        and not re.search(r"\b(author|editor|translator|contributor)\b", part, flags=re.IGNORECASE)
        and not re.fullmatch(r"\d{3,4}(?:-\d{0,4})?", part)
    ]
    return " ".join(parts).strip()


def find_year(parts):
    for part in parts:
        if re.search(r"^(?:isbn\d*|[0-9a-f]{32,}|Anna['’]s Archive)", part, flags=re.IGNORECASE):
            break

        match = re.search(r"\b(1[5-9]\d{2}|20\d{2})\b", part)
        if match:
            return match.group(1)

    return ""


def clean_ebook_filename(ebook_path, preserve_unicode=False):
    """
    Clean ebook filename by:
    1. Keeping title, author, and year for Anna's Archive filename exports
    2. Removing ISBN part (e.g., "isbn13 9780307377906")
    3. Removing hash and everything after it (e.g., " -- 0a0f25abf0c76a9162411698d795c7e0")
    4. Replacing remaining invalid characters
    """
    directory = os.path.dirname(ebook_path)
    filename = os.path.basename(ebook_path)
    
    # Split into name and extension
    name, ext = os.path.splitext(filename)

    # Anna's Archive names are usually "Title -- author -- edition -- ... -- isbn -- hash -- Anna's Archive".
    if re.search(r"\s*--\s*Anna['’]s Archive\s*$", name, flags=re.IGNORECASE):
        parts = [part.strip() for part in name.split(" -- ")]
        title = parts[0] if parts else ""
        author = clean_author(parts[1]) if len(parts) > 1 else ""
        year = find_year(parts[2:]) if len(parts) > 2 else ""
        name = "_".join(part for part in (title, author, year) if part)
    
    # Remove ISBN part (e.g., "isbn13 9780307377906")
    name = re.sub(r'\s*--\s*isbn\d*\s*[\d\-]+', '', name, flags=re.IGNORECASE)
    
    # Remove hash part (32 or more hex characters) and everything after it
    # This matches " -- " followed by hex characters and removes everything from there onwards
    name = re.sub(r'\s*--\s*[0-9a-f]{32,}(\s*--.*)?$', '', name, flags=re.IGNORECASE)
    
    # Strip trailing whitespace and dashes
    name = name.rstrip(' -')
    
    # Replace remaining invalid characters with underscores
    allowed = r"[^\w.-]" if preserve_unicode else r"[^A-Za-z0-9._-]"
    name_cleaned = re.sub(allowed, "_", name)
    
    return os.path.join(directory, name_cleaned + ext)


def epub_target(document, href):
    """Resolve an EPUB link into an archive path and fragment."""
    try:
        link = urlsplit(href)
    except ValueError:
        return None
    if link.scheme or link.netloc:
        return None
    path = (posixpath.normpath(posixpath.join(posixpath.dirname(document), unquote(link.path)))
            if link.path else document)
    return path, unquote(link.fragment)


def epub_package(archive):
    container = ET.fromstring(archive.read("META-INF/container.xml"))
    rootfile = container.find("container:rootfiles/container:rootfile", EPUB_NS)
    if rootfile is None:
        raise ValueError("EPUB has no package reference")
    opf_path = rootfile.attrib["full-path"]
    package = ET.fromstring(archive.read(opf_path))
    return (
        opf_path,
        package.findall("opf:manifest/opf:item", EPUB_NS),
        package.find("opf:spine", EPUB_NS),
    )


def spine_documents(archive, opf_path, items, spine):
    by_id = {item.get("id"): item for item in items}
    for ref in spine if spine is not None else []:
        item = by_id.get(ref.get("idref"))
        if item is None or ref.get("linear") == "no":
            continue
        target = epub_target(opf_path, item.get("href", ""))
        if target is None:
            continue
        path, _ = target
        try:
            document = ET.fromstring(archive.read(path))
        except (KeyError, ET.ParseError):
            continue
        yield path, document


def spine_headings(archive, opf_path, items, spine, ns):
    headings = []
    tags = {f"{{{ns['h']}}}h{rank}": rank for rank in (1, 2, 3)}
    for path, document in spine_documents(archive, opf_path, items, spine):
        for element in document.iter():
            rank = tags.get(element.tag)
            if rank is not None:
                title = " ".join("".join(element.itertext()).split())
                if title:
                    headings.append((rank, title, (path, element.get("id", ""))))
    return headings


def navigation_documents(archive, opf_path, items, spine):
    ncx_id = spine.get("toc") if spine is not None else None
    for item in items:
        is_nav = "nav" in item.get("properties", "").split()
        is_ncx = (item.get("id") == ncx_id or
                  item.get("media-type") == "application/x-dtbncx+xml")
        if not (is_nav or is_ncx):
            continue
        target = epub_target(opf_path, item.attrib["href"])
        if target is None:
            continue
        path, _ = target
        try:
            document = ET.fromstring(archive.read(path))
        except (KeyError, ET.ParseError):
            continue
        links = []
        if is_nav:
            for nav in document.findall(".//h:nav", EPUB_NS):
                kind = nav.get("{http://www.idpf.org/2007/ops}type", "")
                if "toc" in kind.split():
                    links.extend((a, a, "href") for a in nav.findall(".//h:a[@href]", EPUB_NS))
        else:
            for point in document.findall(".//ncx:navMap//ncx:navPoint", EPUB_NS):
                label = point.find("ncx:navLabel", EPUB_NS)
                content = point.find("ncx:content[@src]", EPUB_NS)
                if label is not None and content is not None:
                    links.append((label, content, "src"))
        yield path, document, links


def numbered_chapter(label):
    match = re.match(r"\s*(?:chapter\s+)?([0-9]+)[\s.:–—-]+(.+)", label, re.I | re.S)
    if match:
        title = "".join(c for c in match[2].casefold() if c.isalnum())
        if title:
            return int(match[1]), title
    return None


def chapter_locations(documents, wanted):
    """Locate anchored headings and numbered chapter title blocks in spine order."""
    html = f"{{{EPUB_NS['h']}}}"
    heading_tags = {f"{html}h{rank}" for rank in range(1, 7)}
    openings = {}
    positions = {}
    for reading_index, (path, document) in enumerate(documents):
        nodes = {node: i for i, node in enumerate(document.iter())}
        positions[path, ""] = reading_index, 0
        for node, index in nodes.items():
            anchor = node.get("id")
            if anchor:
                positions[path, anchor] = reading_index, index
            if anchor and node.tag in heading_tags:
                key = numbered_chapter("".join(node.itertext()))
                if key in wanted:
                    end = max(nodes[child] for child in node.iter())
                    openings.setdefault(key, []).append(((path, anchor), (reading_index, end)))

            # Some books use paragraphs for a chapter number and title,
            # with a horizontal rule between them and an optional subtitle.
            children = list(node)
            for i, number in enumerate(children[:-2]):
                rule, title = children[i + 1:i + 3]
                number_id = number.get("id")
                if not number_id or number.tag != f"{html}p" or rule.tag != f"{html}hr" or title.tag != f"{html}p":
                    continue
                digits = "".join(number.itertext()).strip()
                if not re.fullmatch(r"[0-9]+", digits):
                    continue
                label = f"{digits}. " + "".join(title.itertext())
                labels = [label]
                end = title
                if i + 3 < len(children):
                    subtitle = children[i + 3]
                    if subtitle.tag == title.tag and subtitle.get("class") == title.get("class"):
                        labels.append(label + " " + "".join(subtitle.itertext()))
                        end = subtitle
                last = max(nodes[child] for child in end.iter())
                for key in {numbered_chapter(label) for label in labels} & wanted:
                    openings.setdefault(key, []).append(((path, number_id), (reading_index, last)))
    return openings, positions


def repair_epub_toc(ebook, output):
    """Write a temporary EPUB if any chapter links demonstrably overshoot their title."""
    if not ebook.lower().endswith(".epub"):
        return False
    try:
        with zipfile.ZipFile(ebook) as archive:
            opf_path, items, spine = epub_package(archive)
            navigation = list(navigation_documents(archive, opf_path, items, spine))
            wanted = {
                key for _, _, links in navigation for label, _, _ in links
                if (key := numbered_chapter("".join(label.itertext()))) is not None
            }
            if not wanted:
                return False
            documents = list(spine_documents(archive, opf_path, items, spine))
            openings, positions = chapter_locations(documents, wanted)
            replacements = {}
            mirrors = {}
            for path, document, links in navigation:
                for label, link, attr in links:
                    key = numbered_chapter("".join(label.itertext()))
                    candidates = openings.get(key, [])
                    if len(candidates) != 1:
                        continue
                    old = epub_target(path, link.attrib[attr])
                    new, title_end = candidates[0]
                    if old not in positions or positions[old] <= title_end:
                        continue
                    mirrors[key, old] = new
                    link.set(attr, relative_epub_link(path, new))
                    replacements[path] = document
            if not mirrors:
                return False
            for path, document in documents:
                if path in replacements:
                    continue  # Already handled the EPUB 3 navigation document.
                for link in document.findall(".//h:a[@href]", EPUB_NS):
                    key = numbered_chapter("".join(link.itertext()))
                    old = epub_target(path, link.attrib["href"])
                    if (key, old) in mirrors:
                        link.set("href", relative_epub_link(path, mirrors[key, old]))
                        replacements[path] = document
            with zipfile.ZipFile(output, "w") as staged:
                for member in archive.infolist():
                    document = replacements.get(member.filename)
                    data = (archive.read(member) if document is None else
                            ET.tostring(document, encoding="utf-8", xml_declaration=True))
                    staged.writestr(member, data)
    except (FileNotFoundError, KeyError, ValueError, ET.ParseError, zipfile.BadZipFile):
        return False  # Leave unreadable books to Calibre's existing error handling.
    print(f"Corrected {len(mirrors)} chapter TOC destinations.")
    return True


def relative_epub_link(document, target):
    path, fragment = target
    relative = "" if path == document else posixpath.relpath(path, posixpath.dirname(document) or ".")
    return quote(relative) + "#" + quote(fragment, safe="")


def heading_matches_label(heading, label):
    heading = heading.casefold()
    label = label.casefold()
    if label == heading:
        return True
    return label.startswith(heading) and not label[len(heading)].isalnum()


def incomplete_toc(headings, entries):
    """Check chapter-level coverage, allowing the publisher to omit subheadings."""
    targets = {target for _, target in entries}
    labels_by_path = {}
    for title, (path, _) in entries:
        labels_by_path.setdefault(path, []).append(title)
    headings_by_path = {}
    for _, title, (path, fragment) in headings:
        headings_by_path.setdefault(path, []).append((title, fragment))
    file_targets = {
        path for entry_title, (path, fragment) in entries
        if not fragment or not any(
            (bool(h_frag) and h_frag == fragment) or heading_matches_label(h_title, entry_title)
            for h_title, h_frag in headings_by_path.get(path, ())
        )
    }
    coverage = {}
    seen_paths = set()
    for rank, title, (path, fragment) in headings:
        present = (
            (bool(fragment) and (path, fragment) in targets)
            or any(heading_matches_label(title, label) for label in labels_by_path.get(path, ()))
            or (path not in seen_paths and path in file_targets)
        )
        if title.casefold() not in {"contents", "table of contents"}:
            coverage.setdefault(rank, []).append(present)
        seen_paths.add(path)

    # Derive the chapter rank from the TOC itself. Ignore front matter before
    # the first covered chapter and preserve TOCs with no reliable comparison.
    for _, chapters in sorted(coverage.items()):
        if any(chapters):
            return not all(chapters[chapters.index(True):])
    return False


def heading_toc_options(headings):
    """Map heading ranks to TOC levels, ignoring headings before the first root."""
    ranks = sorted({rank for rank, _, _ in headings}) or [1, 2, 3]
    excluded = []
    for rank, text, _ in headings:
        if rank == ranks[0]:
            break
        excluded.append(text)

    def xpath_literal(text):
        if "'" not in text:
            return "'" + text + "'"
        return "concat(" + ", \"'\", ".join("'" + part + "'" for part in text.split("'")) + ")"

    predicate = "".join(
        "[normalize-space(.) != " + xpath_literal(text) + "]" for text in excluded)
    options = ["--use-auto-toc"]
    for level, rank in enumerate(ranks, 1):
        heading = f"//h:h{rank}[normalize-space()]{predicate}"
        # Some converted EPUBs wrap body paragraphs inside a heading. Keep
        # the leading title span without using the body text as a bookmark.
        has_title_span = "h:p and *[1][self::h:span] and not(text()[normalize-space()])"
        options.append(f"--level{level}-toc={heading}[not({has_title_span})]"
                       f" | {heading}[{has_title_span}]/h:span[1]")
    return options


def epub_toc_options(ebook):
    """Rebuild missing or incomplete EPUB navigation."""
    if not ebook.lower().endswith(".epub"):
        return []

    try:
        with zipfile.ZipFile(ebook) as archive:
            opf_path, items, spine = epub_package(archive)
            entries = []
            for path, _, links in navigation_documents(archive, opf_path, items, spine):
                for label, link, attr in links:
                    title = " ".join("".join(label.itertext()).split())
                    href = link.get(attr)
                    if title and title.casefold() != "start" and href:
                        destination = epub_target(path, href)
                        if destination is not None:
                            entries.append((title, destination))
            headings = spine_headings(archive, opf_path, items, spine, EPUB_NS)
            if entries and not incomplete_toc(headings, entries):
                return []
            options = heading_toc_options(headings)
    except (OSError, zipfile.BadZipFile, KeyError, ValueError, ET.ParseError) as error:
        # Let Calibre handle inputs we cannot inspect; never override unknown navigation.
        print(f"Could not inspect EPUB navigation: {error}", file=sys.stderr)
        return []

    reason = "incomplete" if entries else "missing or only Start"
    print(f"EPUB navigation is {reason}; generating TOC from headings.")
    return options


def render_pdf(ebook, pdf_name):
    """Run Calibre with repaired navigation when a chapter anchor is misplaced."""
    with tempfile.TemporaryDirectory(prefix="ebook-toc-") as directory:
        staged = str(Path(directory) / Path(ebook).name)
        if repair_epub_toc(ebook, staged):
            ebook = staged
        subprocess.run(
            [
                "ebook-convert",
                ebook,
                pdf_name,
                *epub_toc_options(ebook),
                "--output-profile=tablet",
                "--minimum-line-height=1.5",
                "--change-justification=justify",
                "--filter-css=background-color,background",
                f"--extra-css={EXTRA_CONVERSION_CSS}",
                "--pdf-page-margin-left=72",
                "--pdf-page-margin-right=72",
                "--pdf-page-margin-top=72",
                "--pdf-page-margin-bottom=72",
            ],
            check=True,
        )


def file_revision(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def convert_book(ebook, output_dir=None, dry_run=False):
    """Publish a complete PDF without clobbering an existing destination."""
    source = Path(ebook)
    revision = file_revision(source.stat())
    cleaned = Path(clean_ebook_filename(str(source), preserve_unicode=output_dir is not None))
    rename = output_dir is None and cleaned != source
    destination = (Path(output_dir) / cleaned.name if output_dir is not None else cleaned).with_suffix(".pdf")
    is_pdf = source.suffix.lower() == ".pdf"
    if is_pdf and output_dir is None:
        destination = cleaned
    if rename and os.path.lexists(cleaned):
        if not cleaned.samefile(source):
            raise FileExistsError(f"Normalized name already in use: {cleaned}")
        rename = False
    if os.path.lexists(destination):
        if is_pdf and destination.samefile(source):
            print(f"Already a PDF: {source}")
            return
        raise FileExistsError(f"Output already exists: {destination}")
    if dry_run:
        print(f"{source} -> {destination}")
        return
    if output_dir is not None:
        destination.parent.mkdir(parents=True, exist_ok=True)
    if not (is_pdf and output_dir is None):
        with tempfile.TemporaryDirectory(prefix=".ebook-pdf-", dir=destination.parent) as tmp:
            staged = Path(tmp) / "output.pdf"
            if is_pdf:
                shutil.copy2(source, staged)
            else:
                render_pdf(str(source), str(staged))
            if not staged.is_file() or staged.stat().st_size == 0:
                raise OSError(f"Converter produced an empty PDF for {source}")
            if file_revision(source.stat()) != revision:
                raise OSError(f"Input changed during conversion: {source}")
            move_without_overwrite(staged, destination)
    if rename:
        # Preserve legacy normalized names without replacing another input.
        move_without_overwrite(source, cleaned)
    print(f"Ready: {destination}")


# Restrict unattended intake to Calibre book and document formats. Explicit
# file arguments still go directly to the installed converter.
WATCH_EXTENSIONS = frozenset("""
    azw azw1 azw3 azw4 cb7 cbr cbz chm djvu docx epub fb2 fbz html htm htmlz
    kepub lit lrf mobi odt pdb pml pmlz prc rb rtf snb tcr txt txtz xhtml
""".split())


def incoming_books(folder):
    revisions = {}
    with os.scandir(folder) as entries:
        for entry in entries:
            ext = Path(entry.name).suffix.lower().lstrip(".")
            if entry.name.startswith(".") or ext not in WATCH_EXTENSIONS:
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode):
                revisions[Path(entry.path)] = file_revision(info)
    return revisions


class BookInbox:
    """Track arrivals by revision and wait for two matching observations."""

    def __init__(self, folder):
        self.folder = folder
        self.previous = incoming_books(folder)
        self.handled = set(self.previous.values())

    def ready(self):
        current = incoming_books(self.folder)
        self.handled.intersection_update(current.values())
        ready = []
        for path, revision in sorted(current.items()):
            if revision[2] and self.previous.get(path) == revision and revision not in self.handled:
                ready.append((path, revision))
                self.handled.add(revision)
        self.previous = current
        return ready


def watch_books(folder, output_dir=None, dry_run=False):
    inbox = BookInbox(folder)
    print(f"Watching {folder} for new ebooks. Press Ctrl-C to stop.", flush=True)
    try:
        while True:
            time.sleep(2)
            for path, revision in inbox.ready():
                try:
                    if file_revision(path.lstat()) == revision:
                        convert_book(path, output_dir, dry_run)
                except (OSError, subprocess.CalledProcessError) as error:
                    print(f"Skipped {path}: {error}", file=sys.stderr)
    except KeyboardInterrupt:
        return 0


def main():
    parser = argparse.ArgumentParser(
        description="Convert ebooks with Calibre, preserving useful EPUB navigation.",
        epilog="Example: ebook_to_pdf.py --watch-dir incoming --output-dir PDFs. "
               "Existing books form the starting baseline. New and changed files "
               "are queued after two matching checks. An occupied output is skipped.",
    )
    parser.add_argument("--output-dir", type=Path, help="write PDFs here and keep source files in place")
    parser.add_argument("--watch-dir", type=Path, help="watch a folder for new or changed ebooks after startup")
    parser.add_argument("--dry-run", action="store_true", help="show output paths without writing or converting")
    parser.add_argument("books", nargs="*", help="files or quoted glob patterns; no arguments watches the current directory")
    args = parser.parse_args()
    if args.watch_dir is not None:
        if args.books:
            parser.error("--watch-dir cannot be combined with explicit files")
        if not args.watch_dir.is_dir():
            parser.error("--watch-dir must be an existing folder")
        return watch_books(args.watch_dir.resolve(), args.output_dir, args.dry_run)
    if args.books:
        failures = 0
        seen = set()
        for pattern in args.books:
            matches = [pattern] if os.path.isfile(pattern) else sorted(glob.glob(pattern))
            files = [path for path in matches if os.path.isfile(path)]
            if not files:
                print(f"No matching file: {pattern}", file=sys.stderr)
                failures += 1
            for path in files:
                key = os.path.abspath(path)
                if key in seen:
                    continue
                seen.add(key)
                try:
                    convert_book(path, args.output_dir, args.dry_run)
                except (OSError, subprocess.CalledProcessError) as error:
                    print(f"Skipped {path}: {error}", file=sys.stderr)
                    failures += 1
        return int(failures > 0)
    elif args.output_dir is not None or args.dry_run:
        parser.error("specify at least one input file or pattern")
    return watch_books(Path.cwd())


if __name__ == "__main__":
    sys.exit(main())
