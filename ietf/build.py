#!/usr/bin/env python3
"""Build the kvsig Internet-Draft from SPEC.md.

    python3 ietf/build.py [SPEC.md] [--out DIR]

Writes DIR/<docname>.md (kramdown-rfc source). The Makefile then runs
kramdown-rfc and xml2rfc on it. SPEC.md stays the single source of the text:
this script only adapts it to the Internet-Draft format.

- The title, author and docname come from ietf/draft.yaml, the abstract from
  ietf/abstract.md.
- The preamble of SPEC.md (everything before the first `## ` heading: status,
  licence, BCP 14 paragraph) is dropped. The draft gets its own
  "Conventions and Definitions" section with the standard BCP 14 boilerplate.
- Headings move up one level, and their "N." / "N.M" numbers are removed
  (xml2rfc numbers sections itself).
- `[RFCnnnn]` and other `[TAG]` citations that appear in the References
  section become kramdown-rfc citations `{{TAG}}`.
- `[text](#anchor)` links inside SPEC.md become section references.
- Relative links to files in the repository become absolute GitHub URLs.
- The References section (with "Normative references" and "Informative
  references" sub-lists, entries starting with `[TAG]`) becomes the draft's
  front-matter reference lists. RFCs are looked up by number; any other entry
  must carry a URL.
"""
import argparse
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
REPO_URL = "https://github.com/Podwarden/kvsig/blob/main/"


def github_slug(text):
    s = text.strip().lower()
    s = re.sub(r"[^\w\- ]", "", s)
    return s.replace(" ", "-")


def strip_number(title):
    return re.sub(r"^(?:\d+(?:\.\d+)*\.?|Annex [A-Z]\.?)\s+", "", title.strip())


def kramdown_id(title):
    s = title.lower()
    s = re.sub(r"[^a-z0-9\- ]", "", s)
    s = re.sub(r"\s+", "-", s.strip())
    return s


def split_sections(text):
    """Return (preamble, [(level, title, body_lines)])."""
    lines = text.splitlines()
    pre, sections, cur, in_code = [], [], None, False
    for ln in lines:
        if ln.startswith("```") or ln.startswith("~~~"):
            in_code = not in_code
        m = None if in_code else re.match(r"^(#{1,6})\s+(.*)$", ln)
        if m:
            level = len(m.group(1))
            if level == 1:
                continue  # the document title: comes from draft.yaml
            cur = [level, m.group(2).strip(), []]
            sections.append(cur)
        elif cur is None:
            pre.append(ln)
        else:
            cur[2].append(ln)
    return pre, sections


def parse_references(sections):
    """Find the References section; return (normative, informative, rest)."""
    norm, info, rest = {}, {}, []
    mode = None
    in_refs = False
    ref_level = None
    for level, title, body in sections:
        t = strip_number(title).lower()
        if t == "references":
            in_refs, ref_level, mode = True, level, None
            continue
        if in_refs and level <= ref_level and "references" not in t:
            in_refs = False
        if in_refs:
            mode = "norm" if "normative" in t else "info" if "informative" in t else mode
            last = None
            for ln in body:
                m = re.match(r"^\s*(?:[-*]\s*)?\[([A-Za-z0-9._\-]+)\]\s*(.*)$", ln)
                if m and mode:
                    last = (norm if mode == "norm" else info, m.group(1))
                    last[0][last[1]] = m.group(2).strip()
                elif last and ln.startswith((" ", "\t")) and ln.strip():
                    last[0][last[1]] += " " + ln.strip()  # continuation line
                else:
                    last = None
            continue
        rest.append((level, title, body))
    return norm, info, rest


def ref_yaml(tag, text):
    if re.fullmatch(r"RFC\d+", tag) or re.fullmatch(r"BCP\d+", tag):
        return f"  {tag}:\n"
    url = re.search(r"<?(https?://[^\s>]+)>?", text)
    if not url:
        sys.exit(f"reference [{tag}] has no URL and is not an RFC: {text!r}")
    title = re.sub(r"<?https?://[^\s>]+>?", "", text)
    title = title.strip(" ,.;")
    title = title.replace('"', "'")
    return f'  {tag}:\n    title: "{title}"\n    target: {url.group(1)}\n'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("spec", nargs="?", default=str(ROOT / "SPEC.md"))
    ap.add_argument("--out", default=str(ROOT / "ietf" / "build"))
    a = ap.parse_args()

    front = (ROOT / "ietf" / "draft.yaml").read_text()
    docname = re.search(r"^docname:\s*(\S+)", front, re.M).group(1)
    abstract = (ROOT / "ietf" / "abstract.md").read_text().strip()

    _pre, sections = split_sections(pathlib.Path(a.spec).read_text())
    norm, info, sections = parse_references(sections)
    # The BCP 14 boilerplate cites RFC 2119 and RFC 8174 itself.
    norm.pop("RFC2119", None)
    norm.pop("RFC8174", None)
    tags = set(norm) | set(info)

    # Map GitHub anchors (from the original headings) to draft section ids.
    anchors = {}
    for _level, title, _body in sections:
        anchors[github_slug(title)] = kramdown_id(strip_number(title))

    # The text refers to sections by number ("Section 9"), so the draft must
    # number them the same way: the BCP 14 boilerplate goes inside the
    # Terminology section rather than into a section of its own, and the
    # annexes go to the back matter as appendices.
    middle, back = [], []
    in_back = False
    for level, title, body in sections:
        new_title = strip_number(title)
        if level == 2:
            in_back = new_title.lower().startswith("annex")
        target = back if in_back else middle
        lines = list(body)
        # drop the "Section N." lead-in that SPEC.md puts under each top heading
        for i, l in enumerate(lines):
            if not l.strip():
                continue
            m = re.match(r"^Section \d+\.\s*(.*)$", l)
            if m:
                lines[i] = m.group(1)
            break
        target.append("#" * max(1, level - (2 if in_back else 1)) + " " + new_title + "\n")
        if level == 2 and new_title.lower() == "terminology":
            target.append("\n{::boilerplate bcp14-tagged}\n")
        target.extend(l + "\n" for l in lines)

    body = "".join(middle)
    backbody = "".join(back)

    def fix_links(m):
        text, target = m.group(1), m.group(2)
        if target.startswith("#"):
            sid = anchors.get(target[1:])
            if sid is None:
                sys.exit(f"link to unknown section {target!r} ({text!r})")
            return f"{text} ({{{{{sid}}}}})"
        if re.match(r"^[a-z]+:", target):
            return m.group(0)
        return f"[{text}]({REPO_URL}{target.lstrip('./')})"

    body = re.sub(r"(?<!\!)\[([^\]]+)\]\(([^)\s]+)\)", fix_links, body)
    backbody = re.sub(r"(?<!\!)\[([^\]]+)\]\(([^)\s]+)\)", fix_links, backbody)

    def fix_cite(m):
        tag = m.group(1)
        return "{{" + tag + "}}" if tag in tags else m.group(0)

    body = re.sub(r"\[([A-Za-z0-9._\-]+)\](?!\()", fix_cite, body)
    backbody = re.sub(r"\[([A-Za-z0-9._\-]+)\](?!\()", fix_cite, backbody)

    refs = "normative:\n" + "".join(ref_yaml(t, norm[t]) for t in sorted(norm))
    refs += "informative:\n" + ("".join(ref_yaml(t, info[t]) for t in sorted(info)) if info else "")
    if not info:
        refs = refs.replace("informative:\n", "")

    doc = (
        "---\n" + front.split("\n", 0)[0].rstrip() + "\n" + refs + "--- abstract\n\n" + abstract
        + "\n\n--- middle\n\n"
        + body.rstrip() + "\n\n--- back\n\n" + backbody.rstrip() + "\n"
    )
    outdir = pathlib.Path(a.out)
    outdir.mkdir(parents=True, exist_ok=True)
    path = outdir / f"{docname}.md"
    path.write_text(doc)
    print(path)


if __name__ == "__main__":
    main()
