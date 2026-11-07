#!/usr/bin/env python3
"""usage: python3 obsidian-convert.py note.org [more.org ...] [options]
       python3 obsidian-convert.py --all [options]

Reads ~/Notes/denote (never writes there), writes ~/Notes/obsidian.
Names can be bare filenames (looked up in the denote folder) or full paths.

A file only counts if it starts with a :PROPERTIES: drawer containing an :ID:.
Any heading that has its own :ID: drawer becomes a separate note; the parent
gets a link where that heading used to be.

options:
  --depth N    also convert notes linked from the starting notes, N hops out
               (default 0 = only the notes you name)
  --backlinks  while crawling, also follow links *into* each note
               (needed when notes link up to a topic note, not down)
  --all        convert every note in ~/Notes/denote (ignores --depth)
  --max N      never write more than N notes in one run (default 25)
  --dry-run    list what would be converted and exit without writing anything
  --force      overwrite existing files in ~/Notes/obsidian
"""
import json, re, shlex, subprocess, sys
from collections import deque, defaultdict
from pathlib import Path

SRC = Path("~/Notes/denote").expanduser().resolve()
DST = Path("~/Notes/obsidian").expanduser().resolve()
DEFAULT_MAX = 25

# div class -> Obsidian callout type. Anything not listed is used as-is
# (a custom callout type, which Obsidian shows with the default style).
CALLOUTS = {
    "definition": "info",
    "theorem": "success",
    "lemma": "success",
    "proposition": "success",
    "corollary": "success",
    "proof": "quote",
    "example": "example",
    "remark": "note",
    "note": "note",
    "warning": "warning",
    "exercise": "question",
    "problem": "question",
    "solution": "check",
}

BAD = re.compile(r'[\\/:*?"<>|#^\[\]]')
KW = lambda name: re.compile(rf'^#\+{name}:[ \t]*(.*)$', re.I | re.M)
DENOTE_ID = re.compile(r'^(\d{8}T\d{6})')
ID_PROP = re.compile(r'^\s*:ID:\s*(\S+)', re.I | re.M)
ALIASES = re.compile(r'^\s*:ROAM_ALIASES:\s*(.+)$', re.I | re.M)
HEAD = re.compile(r'^(\*+)\s+(?:(?:TODO|DONE|NEXT|WAITING)\s+)?(.*?)(?:\s+(:[\w:@]+:))?\s*$')
PLANNING = re.compile(r'^\s*(SCHEDULED|DEADLINE|CLOSED):', re.I)
LINK = re.compile(r'\[\[(id|denote):([^\]]+?)\](?:\[([^\]]*)\])?\]')
DRAWER = re.compile(r'^[ \t]*:PROPERTIES:.*?^[ \t]*:END:[ \t]*\n', re.M | re.S)
HEADER_KW = re.compile(r'^#\+(title|date|filetags|identifier):.*\n?', re.I | re.M)
DIV = re.compile(r'<div\s+class="?([\w-]+)"?[^>]*>\s*((?:(?!<div).)*?)\s*</div>', re.S)


class Node:
    """One output note: either a whole org file or one heading with its own :ID:"""
    def __init__(self, kind, path, stem, title, org_id, props, start, body_start, end, level):
        self.kind, self.path, self.stem, self.title = kind, path, stem, title
        self.org_id, self.props = org_id, props
        self.start, self.body_start, self.end, self.level = start, body_start, end, level
        self.parent, self.children, self.tags, self.date = None, [], [], None


def die(msg):
    sys.exit(f"error: {msg}")


def kw(text, name):
    m = KW(name).search(text)
    return m.group(1).strip() if m else None


def read(p):
    return p.read_text(encoding="utf-8", errors="replace")


def top_drawer(text):
    """The :PROPERTIES: drawer at the very top of the file (its inner text), or None."""
    m = re.match(r'\s*:PROPERTIES:\n(.*?)^[ \t]*:END:', text, re.M | re.S)
    return m.group(1) if m else None


def clean_title(t):
    t = re.sub(r'\[\[[^\]]*\]\[([^\]]*)\]\]', r'\1', t)   # [[x][desc]] -> desc
    t = re.sub(r'\[\[([^\]]*)\]\]', r'\1', t)              # [[x]] -> x
    return re.sub(r'\s+', ' ', BAD.sub("", t)).strip()


def parse_date(s):
    """'[2026-10-15 Thu 13:41]' or '20261015T134118' -> '2026-10-15T13:41' (or just the date)."""
    if not s:
        return None
    m = re.search(r'(\d{4})-(\d{2})-(\d{2})(?:\D+?(\d{1,2}):(\d{2}))?', s)
    if not m:
        m = re.search(r'(\d{4})(\d{2})(\d{2})T?(?:(\d{2})(\d{2}))?', s)
    if not m:
        return None
    y, mo, d, hh, mi = m.groups()
    return f"{y}-{mo}-{d}" + (f"T{int(hh):02d}:{mi}" if hh else "")


def heading_drawer(lines, i):
    """Drawer right after the heading at lines[i-1] -> (end_index, inner_text) or None."""
    j = i
    if j < len(lines) and PLANNING.match(lines[j]):
        j += 1
    if j < len(lines) and lines[j].strip().upper() == ":PROPERTIES:":
        k = j + 1
        while k < len(lines) and lines[k].strip().upper() != ":END:":
            k += 1
        if k < len(lines):
            return k + 1, "\n".join(lines[j + 1:k])
    return None


def fix_markdown(md):
    """Turn pandoc's GitHub-flavoured output into Obsidian-flavoured markdown."""
    # display math: ``` math ... ```  ->  $$ ... $$
    md = re.sub(r'```[ \t]*math[ \t]*\n(.*?)\n[ \t]*```',
                lambda m: f"$$\n{m.group(1).strip()}\n$$", md, flags=re.S)
    # display math inside a paragraph: $$`...`$$ -> $$...$$
    md = re.sub(r'\$\$`(.+?)`\$\$', r'$$\1$$', md, flags=re.S)
    # inline math: $`...`$ -> $...$
    md = re.sub(r'\$`(.+?)`\$', r'$\1$', md)
    # backticks wrapped around dollar math: `$...$` -> $...$
    md = re.sub(r'`(\$[^`$\n]+\$)`', r'\1', md)

    # <div class="definition"> ... </div>  ->  > [!info] Definition
    def callout(m):
        name = m.group(1)
        kind = CALLOUTS.get(name.lower(), name.lower())
        body = "\n".join(f"> {l}" if l.strip() else ">" for l in m.group(2).split("\n"))
        return f"> [!{kind}] {name.capitalize()}\n{body}\n"

    # pandoc separates adjacent lists with an HTML comment; drop it
    md = re.sub(r'\n<!-- -->\n', '\n', md)

    prev = None
    while prev != md:  # innermost divs first, so nested blocks work
        prev, md = md, DIV.sub(callout, md)
    return md


def add_reference(md, link):
    """Put `- link` under a '# References' heading at the end of the note.
    If the note already has a '# References' section, add to it instead."""
    item = f"- {link}"
    m = re.search(r'^# References[ \t]*$', md, re.M)
    if not m:
        return md.rstrip("\n") + f"\n\n# References\n\n{item}\n"
    nxt = re.compile(r'^# ', re.M).search(md, m.end())
    pos = nxt.start() if nxt else len(md)
    head = md[:pos].rstrip("\n")
    sep = "\n" if re.match(r'\s*[-*+] ', head.rsplit("\n", 1)[-1]) else "\n\n"
    return head + sep + item + "\n" + ("\n" + md[pos:] if nxt else "")


def take_flag(args, flag):
    if flag in args:
        args.remove(flag)
        return True
    return False


def take_int(args, flag, default):
    if flag not in args:
        return default
    i = args.index(flag)
    try:
        val = int(args[i + 1])
    except (IndexError, ValueError):
        die(f"{flag} needs a number")
    del args[i:i + 2]
    return val


def main():
    args = sys.argv[1:]
    force = take_flag(args, "--force")
    dry_run = take_flag(args, "--dry-run")
    backlinks = take_flag(args, "--backlinks")
    all_notes = take_flag(args, "--all")
    depth = take_int(args, "--depth", 0)
    max_writes = take_int(args, "--max", DEFAULT_MAX)
    names = args
    if not names and not all_notes:
        die(__doc__)
    if not SRC.is_dir():
        die(f"{SRC} not found")

    # --- pass 1 (read-only): index every note and every ID'd heading ------
    stems = set()
    nodes = []                 # every Node, in a stable order
    file_node = {}             # path -> its file Node
    lines_of = {}              # path -> list of lines
    ids = {}                   # org :ID: -> Node
    denote_ids = {}            # denote identifier -> Node
    skipped = 0

    def unique_stem(title, fallback):
        stem = clean_title(title) or fallback
        base, n = stem, 2
        while stem.lower() in stems:
            stem, n = f"{base} ({n})", n + 1
        stems.add(stem.lower())
        return stem

    for f in sorted(SRC.rglob("*.org")):
        if f.name.startswith((".", "#")):
            continue
        text = read(f)
        drawer = top_drawer(text)
        idm = ID_PROP.search(drawer) if drawer else None
        if not idm:
            skipped += 1
            continue
        f = f.resolve()
        lines = text.splitlines()
        lines_of[f] = lines

        title = kw(text, "title")
        if not title:  # fall back to the slug in the denote filename
            title = re.sub(r'^\d{8}T\d{6}--', '', f.stem).split("__")[0].replace("-", " ")
        top = Node("file", f, unique_stem(title, f.stem), title, idm.group(1), drawer,
                   0, 0, len(lines), 0)
        filetags = [t for t in (kw(text, "filetags") or "").split(":") if t]
        name_tags = f.stem.split("__", 1)[1].split("_") if "__" in f.stem else []
        top.tags = list(dict.fromkeys(filetags + name_tags))
        top.date = (parse_date(kw(text, "date"))
                    or parse_date(kw(text, "identifier"))
                    or parse_date(DENOTE_ID.match(f.name).group(1) if DENOTE_ID.match(f.name) else None))
        file_node[f] = top
        nodes.append(top)
        ids[top.org_id] = top
        d = kw(text, "identifier") or (DENOTE_ID.match(f.name) or [None, None])[1]
        if d:
            denote_ids[d] = top

        # headings that carry their own :ID: drawer
        heads = []
        for i, line in enumerate(lines):
            h = HEAD.match(line)
            if h:
                heads.append((i, len(h.group(1)), h.group(2), h.group(3)))
        stack = [top]
        for n, (i, level, htitle, htags) in enumerate(heads):
            end = len(lines)
            for (j, lv, _, _) in heads[n + 1:]:
                if lv <= level:
                    end = j
                    break
            dr = heading_drawer(lines, i + 1)
            if not dr:
                continue
            body_start, inner = dr
            hid = ID_PROP.search(inner)
            if not hid:
                continue
            node = Node("heading", f, unique_stem(htitle, "untitled"), htitle, hid.group(1),
                        inner, i, body_start, end, level)
            while stack[-1].kind != "file" and stack[-1].end <= i:
                stack.pop()
            cm = re.search(r'^\s*:CREATED:\s*(.+)$', inner, re.M | re.I)
            node.date = parse_date(cm.group(1)) if cm else None
            node.date = node.date or top.date
            node.parent = stack[-1]
            node.parent.children.append(node)
            own = [t for t in (htags or "").split(":") if t]
            node.tags = list(dict.fromkeys(top.tags + own))
            stack.append(node)
            nodes.append(node)
            ids[node.org_id] = node

    print(f"{len(file_node)} notes have a top :PROPERTIES: drawer ({skipped} files skipped), "
          f"{len(nodes) - len(file_node)} headings with their own :ID: become separate notes")

    def resolve_link(kind, key):
        return (ids if kind == "id" else denote_ids).get(key)

    def out_path_for(node):
        return (DST / f"{node.stem}.md").resolve()

    def body_org(node):
        """Org text for this note, with child notes replaced by a link line."""
        lines = lines_of[node.path]
        out, i = [], node.body_start
        for kid in node.children:
            out += lines[i:kid.start]
            out += ["", f"+ [[id:{kid.org_id}][{kid.title}]]", ""]
            i = kid.end
        out += lines[i:node.end]
        if node.kind == "heading":  # promote sub-headings: they become top level
            strip = re.compile(rf'^\*{{{node.level}}}(?=\** )')
            out = [strip.sub("", l) for l in out]
        return "\n".join(out) + "\n"

    def links_in(node):
        found = []
        for m in LINK.finditer(body_org(node)):
            t = resolve_link(m.group(1), m.group(2))
            if t and t is not node and t not in found:
                found.append(t)
        return found

    # forward and backward link maps, used by the crawl (parent<->child counts)
    out_of = {}
    for n in nodes:
        o = links_in(n)
        if n.parent and n.parent not in o:
            o.append(n.parent)
        out_of[n] = o
    back = defaultdict(list)
    for n, targets in out_of.items():
        for t in targets:
            back[t].append(n)

    def neighbors(n):
        r = list(out_of[n])
        if backlinks:
            r += [b for b in back[n] if b not in r]
        return r

    # --- resolve the starting notes ---------------------------------------
    starts = []
    for name in names:
        p = Path(name).expanduser()
        if not p.exists():
            p = SRC / name
        p = p.resolve()
        if p not in file_node:
            print(f"skip {name}: not a note with a :PROPERTIES: drawer + :ID: at the top")
            continue
        if file_node[p] not in starts:
            starts.append(file_node[p])

    if all_notes:
        starts, depth = list(nodes), 0

    # --- plan: breadth-first walk, nearest notes first --------------------
    plan, seen, truncated = [], set(starts), False
    queue = deque((n, 0) for n in starts)
    writes = 0
    while queue:
        n, d = queue.popleft()
        out_path = out_path_for(n)
        if out_path.parent != DST:
            print(f"skip {n.stem}: unsafe output name")
            continue
        will_write = force or not out_path.exists()
        if will_write:
            if writes >= max_writes:
                truncated = True
                continue
            writes += 1
        plan.append((n, d, will_write))
        if d < depth:  # existing notes are still walked through
            for t in neighbors(n):
                if t not in seen:
                    seen.add(t)
                    queue.append((t, d + 1))

    print(f"{writes} to write, {len(plan) - writes} already exist (depth {depth})")
    for n, d, will_write in plan:
        print(f"  {'  ' * d}{'+' if will_write else '='} {n.stem}"
              f"{'  (heading of ' + n.parent.stem + ')' if n.kind == 'heading' else ''}")
    if truncated:
        print(f"stopped at --max {max_writes}; rerun (or raise --max) to get the rest")
    if dry_run:
        print("dry run: nothing written")
        return

    # --- convert ----------------------------------------------------------
    DST.mkdir(parents=True, exist_ok=True)
    for n, d, will_write in plan:
        if not will_write:
            continue
        out_path = out_path_for(n)
        text = body_org(n)

        am = ALIASES.search(n.props or "")
        aliases = shlex.split(am.group(1)) if am else []

        # swap links for placeholders so pandoc can't mangle them
        out = []
        def sub(m):
            desc = m.group(3)
            target = resolve_link(m.group(1), m.group(2))
            if not target:
                return desc or m.group(2)  # dangling: keep plain text
            desc = desc.replace("|", "/") if desc else desc
            out.append(f"[[{target.stem}|{desc}]]" if desc and desc != target.stem
                       else f"[[{target.stem}]]")
            return f"ZZLINK{len(out) - 1}ZZ"

        body = DRAWER.sub("", LINK.sub(sub, text))
        body = HEADER_KW.sub("", body)
        try:
            md = subprocess.run(
                ["pandoc", "-f", "org", "-t", "gfm", "--wrap=none"],
                input=body, capture_output=True, text=True, check=True).stdout
        except subprocess.CalledProcessError as e:
            print(f"FAILED {n.stem}: {e.stderr.strip()[:200]}")
            continue
        md = re.sub(r"ZZLINK(\d+)ZZ", lambda m: out[int(m.group(1))], md)
        md = fix_markdown(md)
        if n.kind == "heading":
            md = add_reference(md, f"[[{n.parent.stem}]]")

        fm = ["---"]
        if n.date:
            fm.append(f"date: {n.date}")
        if n.tags:
            fm.append("tags: [" + ", ".join(json.dumps(t, ensure_ascii=False) for t in n.tags) + "]")
        if aliases:
            fm.append("aliases: [" + ", ".join(json.dumps(a, ensure_ascii=False) for a in aliases) + "]")
        if n.kind == "file":
            did = kw(read(n.path), "identifier") or (DENOTE_ID.match(n.path.name) or [None, None])[1]
            if did:
                fm.append(f"denote_id: {json.dumps(did)}")
        else:
            fm.append(f"org_id: {json.dumps(n.org_id)}")
        fm.append("---\n\n")

        with open(out_path, "w" if force else "x", encoding="utf-8") as fh:
            fh.write("\n".join(fm) + md)
        print(f"wrote {out_path}")


main()
