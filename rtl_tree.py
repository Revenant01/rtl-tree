#!/usr/bin/env python3
"""rtl-tree — lightweight Verilog/SystemVerilog module hierarchy viewer.

Scans a directory (or a single file) for RTL source, extracts every module
definition and instantiation, and prints the design hierarchy as an ASCII
tree. Optional Mermaid / JSON output. Python 3 stdlib only, no dependencies.

Usage:
  rtl-tree [PATH...] [options]

  PATH                One or more directories or files to scan together
                      (default: current directory). Multiple paths are
                      merged into a single hierarchy.

Options:
  --top NAME          Root the tree at NAME (repeatable). Default: every
                      module that is never instantiated (the top levels).
  --where NAME        Print the instance paths leading to instances of NAME
                      (e.g. "soc_top.u_cpu.u_alu").
  --block             Draw a nested block diagram (schematic view) instead
                      of a tree. Boxes are module names; with --depth 1 you
                      get the classic "top block with its sub-blocks".
  --width N           Max diagram width for --block (default 100).
  --mermaid           Print a Mermaid flowchart (paste into Obsidian/VS Code).
  --json              Print the hierarchy as JSON.
  --list              List every module with instance counts and definition.
  --depth N           Levels to show, 0 = unlimited. Default: unlimited for
                      the tree, 2 for --block (1 = flat block diagram).
  --files             Show defining file:line next to each module
                      (on by default in tree output).
  --no-files          Hide the file:line info.
  --rel               Show paths relative to the current directory
                      instead of absolute.
  --ext EXT           Add a file extension to scan (default: .v .sv .vh .svh).
  -q, --quiet         Suppress the summary footer.

Output marks:
  [undefined]         Instantiated, but no definition was found in the scanned
                      files (vendor primitive, missing path, ...).
  [recursive]         The module instantiates itself; not expanded further.
  [+N]                --block only: N instances inside, hidden by --depth.

Notes / limitations:
  - Heuristic parser: nothing is elaborated. Generate loops and instance
    arrays show up once, and parameters are not evaluated.
  - No preprocessor: every `ifdef / `else branch is included, and instances
    created by macros are not expanded.
  - "bind" statements are ignored.
  - If a module is defined more than once, the first definition is used and a
    warning is printed.
  - Directories named build, out, sim_build and hidden ones are skipped unless
    given explicitly.
"""
import argparse
import bisect
import json
import os
import re
import signal
import sys

SV_EXTS = ('.v', '.sv', '.vh', '.svh')

KEYWORDS = {
    'module', 'macromodule', 'endmodule', 'end', 'begin', 'if', 'else',
    'case', 'casex', 'casez', 'endcase', 'for', 'forever', 'while', 'repeat',
    'generate', 'endgenerate', 'initial', 'final', 'always', 'always_ff',
    'always_comb', 'always_latch', 'function', 'endfunction', 'task',
    'endtask', 'localparam', 'parameter', 'input', 'output', 'inout',
    'wire', 'reg', 'logic', 'genvar', 'assign', 'integer', 'real',
    'realtime', 'time', 'shortreal', 'shortint', 'int', 'longint', 'byte',
    'bit', 'void', 'string', 'typedef', 'import', 'export', 'package',
    'endpackage', 'interface', 'endinterface', 'modport', 'property',
    'endproperty', 'class', 'endclass', 'struct', 'enum', 'union',
    'assert', 'assume', 'cover', 'constraint', 'rand', 'randc', 'randcase',
    'randsequence', 'unique', 'unique0', 'matches', 'do', 'wait', 'release',
    'force', 'deassign', 'signed', 'unsigned', 'const', 'static',
    'automatic', 'type', 'this', 'super', 'null', 'extends', 'implements',
    'local', 'protected', 'virtual', 'pure', 'return', 'break', 'continue',
    'disable', 'fork', 'join', 'join_any', 'join_none', 'posedge',
    'negedge', 'or', 'and', 'not', 'xor', 'nand', 'nor', 'buf', 'trior',
    'triand', 'tri', 'tri0', 'tri1', 'wand', 'wor', 'specify', 'endspecify',
    'event', 'new', 'ref', 'context', 'tagged',
    'dist', 'xnor', 'bufif0', 'bufif1', 'notif0', 'notif1', 'nmos', 'pmos',
    'cmos', 'rnmos', 'rpmos', 'rcmos', 'tran', 'tranif0', 'tranif1', 'rtran',
    'rtranif0', 'rtranif1', 'pullup', 'pulldown', 'supply0', 'supply1',
    'trireg', 'uwire', 'var', 'defparam', 'sequence', 'endsequence',
    'covergroup', 'endgroup', 'coverpoint', 'cross', 'clocking',
    'endclocking', 'program', 'endprogram', 'primitive', 'endprimitive',
    'checker', 'endchecker', 'config', 'endconfig', 'table', 'endtable',
    'let', 'default', 'extern', 'bind', 'alias', 'nettype', 'interconnect',
    'foreach', 'restrict', 'expect', 'chandle', 'packed', 'inside',
}

DEF_STARTS = {'module', 'macromodule', 'interface', 'program', 'primitive'}
DEF_ENDS = {'endmodule', 'endinterface', 'endprogram', 'endprimitive'}

# A module-name token immediately preceded by one of these characters is
# almost certainly NOT an instantiation (assignment, expression, selector,
# port connection, ...).
BAD_PREV_CHARS = set('=+-*/%<>!&|^~?:.,[]{}@#')

TOK_RE = re.compile(r"""
    `[A-Za-z_][A-Za-z0-9_$]*       # `backtick tokens (`endif, `cell, ...)
  | \$[A-Za-z_][A-Za-z0-9_$]*      # $system tasks
  | \d*'[sS]?\s*[bodh][\w$]*       # sized literals 8'd255, 16'hDEAD_BEEF
  | \d[\d_.]*                      # plain numbers
  | \\\S+                          # \escaped identifiers
  | [A-Za-z_][A-Za-z0-9_$]*        # identifiers / keywords
  | \S                              # anything else, one char
""", re.X)

# Terminal colors: one per hierarchy level, cycled; red is kept for [undefined].
LEVEL_COLORS = ('36', '33', '35', '32', '34')  # cyan yellow magenta green blue
ANSI_RE = re.compile(r'\033\[[0-9;]*m')
COLOR = False


def paint(text, code):
    return '\033[%sm%s\033[0m' % (code, text) if COLOR and text else text


def level_color(level):
    return LEVEL_COLORS[level % len(LEVEL_COLORS)]


def vlen(text):
    """Visible width, ignoring color codes."""
    return len(ANSI_RE.sub('', text))


def pad(text, width):
    return text + ' ' * (width - vlen(text))


IDENT0 = re.compile(r'[A-Za-z_\\]')


# block comments, line comments, string literals
_STRIP_RE = re.compile(r'/\*.*?\*/|//[^\n]*|"(?:[^"\\]|\\.)*"', re.S)


# Compiler directives, removed so that they cannot be mistaken for code.
_DIRECTIVE_RE = re.compile(r'''
    `define\b(?:\\.|[^\\\n])*
  | `(?:ifdef|ifndef|elsif|undef)\s+\w+
  | `(?:else|endif|resetall|celldefine|endcelldefine)\b
  | `(?:timescale|default_nettype|include|line|pragma)\b[^\n]*
''', re.X | re.S)


def strip_noise(text):
    """Remove comments, strings and directives, preserving line numbers."""
    def blank(m):
        return ' ' + '\n' * m.group(0).count('\n')
    return _DIRECTIVE_RE.sub(blank, _STRIP_RE.sub(blank, text))


def line_starts(text):
    return [0] + [m.end() for m in re.finditer('\n', text)]


def skip_group(toks, i, oc, cc):
    """Given toks[i] == oc, return index of the matching cc."""
    depth = 0
    n = len(toks)
    while i < n:
        t = toks[i]
        if t == oc:
            depth += 1
        elif t == cc:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return n - 1


def prev_ok(toks, i):
    """Is the token at i in a statement position (valid instantiation site)?"""
    if i == 0:
        return True
    p = toks[i - 1]
    if len(p) > 1:
        return True  # identifier / backtick token before: begin, end, ...
    if p in (';', ')', ':'):  # ':' covers case-generate items and pkg::mod
        return True
    return p not in BAD_PREV_CHARS


def is_label(toks, i):
    """Is the token at i a block label: `begin : name` / `end : name`?"""
    return (i >= 2 and toks[i - 1] == ':'
            and (toks[i - 2] in ('begin', 'fork')
                 or toks[i - 2] in KEYWORDS and toks[i - 2].startswith('end')))


def strict_prev_ok(toks, i):
    """Stricter check, for matches that are otherwise weak evidence:
    undefined modules, and legacy port-less instances (`mod u_inst;`)."""
    if i == 0:
        return True
    p = toks[i - 1]
    if p in (';', ')', 'begin', 'else', 'fork', 'generate') or p[0] == '`':
        return True
    if p == ':':
        return toks[i - 2] != ':'  # case-generate item, but not pkg::type
    if p in KEYWORDS and p.startswith('end'):
        return True
    return is_label(toks, i - 1)


def parse_instances(toks, i):
    """Parse `mod [#params] u1 [dims] (...), u2 (...);` starting at toks[i].

    Returns (instance_names, portless, next_index); no names if the tokens do
    not form an instantiation.
    """
    n = len(toks)
    none = [], False, i + 1
    j = i + 1
    if j < n and toks[j] == '#':
        j += 1
        if j < n and toks[j] == '(':
            j = skip_group(toks, j, '(', ')')
        j += 1
    names = []
    while j < n and IDENT0.match(toks[j]) and toks[j] not in KEYWORDS:
        names.append(toks[j])
        j += 1
        while j < n and toks[j] == '[':
            j = skip_group(toks, j, '[', ']') + 1
        if j < n and toks[j] == ';' and len(names) == 1:
            return names, True, j + 1
        if j >= n or toks[j] != '(':
            return none
        j = skip_group(toks, j, '(', ')') + 1
        if j < n and toks[j] == ';':
            return names, False, j + 1
        if j >= n or toks[j] != ',':
            return none
        j += 1
    return none


def scan(tokens):
    """Pass over the token stream of one file.

    tokens: list of (token, char_position)
    Returns (modules, insts) where
      modules: [(name, pos, keyword), ...] in definition order
      insts:   [dict(parent, parent_pos, inst, child, pos, weak), ...]
    "weak" instances only count if the child module is defined somewhere.
    """
    toks = [t for t, _ in tokens]
    pos = [p for _, p in tokens]
    modules = []
    insts = []
    stack = []
    i, n = 0, len(toks)
    while i < n:
        t = toks[i]
        # `virtual interface x` and `(interface x)` ports are not definitions
        if t in DEF_STARTS and (i == 0 or toks[i - 1] not in
                                ('extern', 'virtual', '(', ',')):
            j = i + 1
            while j < n and toks[j] in ('automatic', 'static'):
                j += 1
            if j < n and IDENT0.match(toks[j]) and toks[j] not in KEYWORDS:
                # same name again before the end: alternative `ifdef header
                if not (stack and stack[-1][0] == toks[j]):
                    modules.append((toks[j], pos[j], t))
                    stack.append((toks[j], pos[j]))
            i = j + 1
            continue
        if t in DEF_ENDS:
            if stack:
                stack.pop()
        elif t == 'bind':
            while i < n and toks[i] != ';':
                i += 1
        elif (stack and IDENT0.match(t) and t not in KEYWORDS
              and prev_ok(toks, i) and not is_label(toks, i)):
            names, portless, end = parse_instances(toks, i)
            strict = strict_prev_ok(toks, i)
            if names and (strict or not portless):
                for name in names:
                    insts.append({'parent': stack[-1][0],
                                  'parent_pos': stack[-1][1],
                                  'inst': name, 'child': t, 'pos': pos[i],
                                  'weak': portless or not strict})
                i = end
                continue
        i += 1
    return modules, insts


def collect_files(path, exts):
    if os.path.isfile(path):
        return [path]
    if not os.path.isdir(path):
        return []
    files = []
    skip_dirs = {'build', 'out', 'sim_build', '__pycache__'}
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames[:] = [d for d in dirnames
                       if not d.startswith('.') and d not in skip_dirs]
        for fn in filenames:
            if os.path.splitext(fn)[1].lower() in exts:
                files.append(os.path.join(dirpath, fn))
    return sorted(files)


def describe(mod, definfo, show_files=False, level=0):
    """Module name plus its [file:line] or [undefined] tag."""
    name = paint(mod, '1;' + level_color(level))
    if mod not in definfo:
        return name + '  ' + paint('[undefined]', '1;31')
    if show_files:
        return name + '  ' + paint('[%s]' % definfo[mod], '2')
    return name


def walk_children(mod, prefix, out, children, definfo, show_files, max_depth,
                  trail):
    kids = children.get(mod, [])
    level = len(trail)
    color = level_color(level)
    for idx, it in enumerate(kids):
        last = idx == len(kids) - 1
        child = it['child']
        label = '%s : %s' % (it['inst'],
                             describe(child, definfo, show_files, level))
        recursive = child in trail
        if recursive:
            label += '  ' + paint('[recursive]', '2')
        out.append(prefix + paint('└── ' if last else '├── ', color) + label)
        if not recursive and (max_depth == 0 or level < max_depth):
            walk_children(child, prefix + paint('    ' if last else '│   ',
                                                color),
                          out, children, definfo, show_files, max_depth,
                          trail + (child,))


def render_tree(roots, children, definfo, show_files, max_depth):
    out = []
    for r in roots:
        out.append(describe(r, definfo, show_files))
        walk_children(r, '', out, children, definfo, show_files, max_depth,
                      (r,))
    return out


def join_boxes(boxes):
    """Lay out several boxes (lists of equal-width lines) side by side."""
    h = max(len(b) for b in boxes)
    lines = []
    for i in range(h):
        parts = []
        for b in boxes:
            parts.append(b[i] if i < len(b) else ' ' * vlen(b[0]))
        lines.append(' '.join(parts))
    return lines


def leaf_box(name, color):
    w = vlen(name)
    return [paint('┌' + '─' * (w + 2) + '┐', color),
            paint('│ ', color) + name + paint(' │', color),
            paint('└' + '─' * (w + 2) + '┘', color)]


def render_block_box(mod, children, definfo, max_width, depth, trail=()):
    """Render one module as a box containing boxes of its children."""
    kids = children.get(mod, [])
    level = len(trail)
    color = level_color(level)
    name = describe(mod, definfo, level=level)
    if not kids or mod in trail:
        return leaf_box(name, color)
    if depth <= 0:  # collapsed: say how much is hidden inside
        return leaf_box(name + '  ' + paint('[+%d]' % len(kids), '2'), color)
    subs = [render_block_box(it['child'], children, definfo, max_width,
                             depth - 1, trail + (mod,)) for it in kids]
    # pack child boxes into rows that fit the available width
    rows, cur, cur_w = [], [], 0
    avail = max_width - 4
    for s in subs:
        w = vlen(s[0])
        avail = max(avail, w)  # a child wider than the limit gets its own row
        if cur and cur_w + 1 + w > avail:
            rows.append(cur)
            cur, cur_w = [s], w
        else:
            cur.append(s)
            cur_w += (1 if cur_w else 0) + w
    if cur:
        rows.append(cur)
    row_lines = []
    for r in rows:
        if row_lines:
            row_lines.append('')
        row_lines.extend(join_boxes(r))
    inner_w = max([vlen(name) + 2] + [vlen(l) + 2 for l in row_lines])
    side, blank = paint('│', color), paint('│' + ' ' * inner_w + '│', color)
    lines = [paint('┌' + '─' * inner_w + '┐', color),
             side + ' ' + pad(name, inner_w - 2) + ' ' + side,
             blank]
    for l in row_lines:
        lines.append(side + ' ' + pad(l, inner_w - 2) + ' ' + side)
    lines += [blank, paint('└' + '─' * inner_w + '┘', color)]
    return lines


def render_block(roots, children, definfo, max_width, depth):
    out = []
    for i, r in enumerate(roots):
        if i:
            out.append('')
        out.extend(render_block_box(r, children, definfo, max_width, depth))
    return out


def render_mermaid(roots, children, definfo):
    out = ['flowchart TD']
    counter = [0]

    def nid():
        counter[0] += 1
        return 'n%d' % counter[0]

    def esc(s):
        return s.replace('"', '#quot;')

    def label(mod):
        d = definfo.get(mod)
        if d:
            return '%s<br/>%s' % (mod, d.rsplit('/', 1)[-1])
        return mod + '<br/>undefined'

    def walk(mod, pid, trail):
        for it in children.get(mod, []):
            c = nid()
            out.append('  %s -->|%s| %s["%s"]'
                       % (pid, esc(it['inst']), c, esc(label(it['child']))))
            if it['child'] not in trail:
                walk(it['child'], c, trail + (it['child'],))

    for r in roots:
        p = nid()
        out.append('  %s["%s"]' % (p, esc(label(r))))
        walk(r, p, (r,))
    return out


def render_where(target, roots, children):
    paths = []

    def walk(mod, trail, mods):
        for it in children.get(mod, []):
            t2 = trail + [it['inst']]
            if it['child'] == target:
                paths.append('.'.join(t2))
            if it['child'] not in mods:
                walk(it['child'], t2, mods + (it['child'],))

    for r in roots:
        walk(r, [r], (r,))
    return paths


def to_json(roots, children, definfo):
    def build(mod, seen):
        kids = children.get(mod, [])
        return {
            'module': mod,
            'defined_in': definfo.get(mod),
            'instances': [
                {
                    'instance': it['inst'],
                    'module': it['child'],
                    'file': it.get('file'),
                    'line': it.get('line'),
                    'subtree': (build(it['child'], seen | {it['child']})
                                if it['child'] not in seen else None),
                }
                for it in kids
            ],
        }
    return {r: build(r, {r}) for r in roots}


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog='rtl-tree',
        description='Show the module hierarchy of a Verilog/SystemVerilog '
                    'project as an ASCII tree.',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='examples:\n'
               '  rtl-tree rtl/                     # full tree from top(s)\n'
               '  rtl-tree rtl/ ip/                 # merge several dirs\n'
               '  rtl-tree rtl/ --block --depth 1   # flat block schematic\n'
               '  rtl-tree rtl/ --top soc_top       # specific root\n'
               '  rtl-tree rtl/ --where cpu_core    # where is cpu_core used?\n'
               '  rtl-tree rtl/ --mermaid > d.mmd   # diagram for Obsidian\n'
               '  rtl-tree rtl/ --list --files      # module inventory\n')
    ap.add_argument('paths', nargs='*', default=[],
                    help='folders or files to scan (default: .)')
    ap.add_argument('--top', action='append', default=[], metavar='NAME',
                    help='root the tree at NAME (repeatable)')
    ap.add_argument('--where', metavar='NAME',
                    help='print the path of every instance of NAME')
    ap.add_argument('--block', action='store_true',
                    help='nested block diagram instead of a tree')
    ap.add_argument('--width', type=int, default=100,
                    help='max diagram width for --block (default 100)')
    ap.add_argument('--mermaid', action='store_true',
                    help='print a Mermaid flowchart')
    ap.add_argument('--json', action='store_true',
                    help='print the hierarchy as JSON')
    ap.add_argument('--list', action='store_true',
                    help='list modules with instance count, users, location')
    ap.add_argument('--depth', type=int, default=None,
                    help='levels to show (0 = unlimited; default: '
                         'unlimited for the tree, 2 for --block)')
    fileg = ap.add_mutually_exclusive_group()
    fileg.add_argument('--files', action='store_true', default=True,
                       help='show defining file:line for each module '
                            '(default for tree output)')
    fileg.add_argument('--no-files', action='store_false', dest='files',
                       help='hide the file:line info')
    ap.add_argument('--rel', action='store_true',
                    help='show paths relative to the current directory '
                         'instead of absolute')
    ap.add_argument('--ext', action='append', default=[],
                    help='extra file extension to scan (repeatable)')
    ap.add_argument('--color', choices=('auto', 'always', 'never'),
                    default='auto',
                    help='color the tree and blocks by level (auto: only '
                         'in a terminal; use always with less -R)')
    ap.add_argument('-q', '--quiet', action='store_true',
                    help='hide log lines and the summary')
    args = ap.parse_args(argv)

    # Box-drawing characters cannot be encoded in e.g. cp1252 (Windows pipes).
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding='utf-8')
    if hasattr(signal, 'SIGPIPE'):
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)  # quiet `| head`

    global COLOR
    COLOR = (args.color == 'always' or args.color == 'auto'
             and sys.stdout.isatty() and 'NO_COLOR' not in os.environ
             and os.environ.get('TERM') != 'dumb')
    if args.mermaid or args.json or args.list or args.where:
        COLOR = False

    paths = args.paths or ['.']
    exts = {e.lower() if e.startswith('.') else '.' + e.lower()
            for e in list(SV_EXTS) + args.ext}
    files = []
    for p in paths:
        files.extend(collect_files(p, exts))
    seen, uniq = set(), []
    for f in files:
        r = os.path.realpath(f)
        if r not in seen:
            seen.add(r)
            uniq.append(f)
    files = uniq
    if not files:
        print('error: no RTL files found under %s' % ', '.join(paths),
              file=sys.stderr)
        return 1

    parsed = []
    for f in files:
        try:
            size = os.path.getsize(f)
        except OSError:
            size = 0
        if size > 100 * 1024 * 1024:
            print('warning: skipping %s (%.0f MB, likely a generated '
                  'file with no hierarchy of interest)' % (f, size / 1048576),
                  file=sys.stderr)
            continue
        if not args.quiet:
            print('  parsing %s' % f, file=sys.stderr)
        try:
            with open(f, encoding='utf-8', errors='replace') as fh:
                text = fh.read()
        except OSError as e:
            print('warning: cannot read %s: %s' % (f, e), file=sys.stderr)
            continue
        s = strip_noise(text)
        toks = [(m.group(0), m.start()) for m in TOK_RE.finditer(s)]
        mods, insts = scan(toks)
        parsed.append((f, line_starts(s), mods, insts))

    def fmt_loc(f):
        return (os.path.relpath(f, os.getcwd()) if args.rel
                else os.path.abspath(f))

    # Module definitions. The first one wins if a name is defined repeatedly.
    defs = {}                 # name -> (file, pos)
    all_modules = []          # (name, file, line)
    interfaces = set()
    for f, ls, mods, _ in parsed:
        for name, p, keyword in mods:
            line = bisect.bisect_right(ls, p)
            if name in defs:
                print('warning: %s redefined at %s:%d, using the first '
                      'definition (%s)' % (name, fmt_loc(f), line,
                                           fmt_loc(defs[name][0])),
                      file=sys.stderr)
                continue
            defs[name] = (f, p)
            all_modules.append((name, f, line))
            if keyword == 'interface':
                interfaces.add(name)
    if not all_modules:
        print('error: no module definitions found', file=sys.stderr)
        return 1

    # Instances, from the definitions that are in use.
    all_insts = []
    for f, ls, _, insts in parsed:
        for it in insts:
            if (defs[it['parent']] != (f, it['parent_pos'])
                    or it['weak'] and it['child'] not in defs):
                continue
            it['file'] = fmt_loc(f)
            it['line'] = bisect.bisect_right(ls, it['pos'])
            all_insts.append(it)

    children = {}
    instantiated = set()
    for it in all_insts:
        children.setdefault(it['parent'], []).append(it)
        if it['child'] != it['parent']:
            instantiated.add(it['child'])

    undefined = sorted(instantiated - set(defs))
    definfo = {name: '%s:%d' % (fmt_loc(f), line)
               for name, f, line in all_modules}

    if args.top:
        missing = [t for t in args.top if t not in defs]
        if missing:
            print('error: unknown module(s): %s' % ', '.join(missing),
                  file=sys.stderr)
            return 1
        roots = list(dict.fromkeys(args.top))
    else:
        roots = [name for name, _f, _l in all_modules
                 if name not in instantiated and name not in interfaces]
        if not roots:
            roots = [name for name, _f, _l in all_modules]

    # Output.
    if args.list:
        counts, used_in = {}, {}
        for it in all_insts:
            counts[it['child']] = counts.get(it['child'], 0) + 1
            used_in.setdefault(it['child'], set()).add(it['parent'])
        for name, f, line in all_modules:
            c = counts.get(name, 0)
            u = ', '.join(sorted(used_in.get(name, []))) or '-'
            print('%-28s %4d  %-24s %s:%d'
                  % (name, c, u, fmt_loc(f), line))
        for name in undefined:
            print('%-28s %4d  %-24s [undefined]'
                  % (name, counts[name], ', '.join(sorted(used_in[name]))))
    elif args.where:
        if args.where not in defs and args.where not in instantiated:
            print('error: unknown module: %s' % args.where, file=sys.stderr)
            return 1
        for p in render_where(args.where, roots, children):
            print(p)
    elif args.block:
        bd = 2 if args.depth is None else args.depth or 10 ** 6
        print('\n'.join(render_block(roots, children, definfo,
                                     args.width, bd)))
    elif args.mermaid:
        print('\n'.join(render_mermaid(roots, children, definfo)))
    elif args.json:
        print(json.dumps(to_json(roots, children, definfo), indent=2))
    else:
        print('\n'.join(render_tree(roots, children, definfo,
                                    args.files, args.depth or 0)))

    if not args.quiet:
        n_tops = len(roots)
        print(
            '— %d file(s), %d module(s), %d instance(s), %d top-level, '
            '%d undefined' % (len(parsed), len(all_modules), len(all_insts),
                              n_tops, len(undefined)),
            file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
