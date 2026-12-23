# rtl-tree

See the module hierarchy of any Verilog/SystemVerilog project in seconds.

Point it at a folder. You don't need a filelist, include paths or a working
compile, and it is a single Python file with no dependencies.

```console
$ rtl-tree picosoc/ picorv32.v --top icebreaker --rel
icebreaker  [picosoc/icebreaker.v:26]
├── flash_io_buf : SB_IO  [undefined]
└── soc : picosoc  [picosoc/picosoc.v:36]
    ├── cpu : picorv32  [picorv32.v:62]
    │   ├── pcpi_mul : picorv32_pcpi_fast_mul  [picorv32.v:2318]
    │   ├── pcpi_mul : picorv32_pcpi_mul  [picorv32.v:2197]
    │   └── pcpi_div : picorv32_pcpi_div  [picorv32.v:2420]
    ├── spimemio : spimemio  [picosoc/spimemio.v:20]
    │   └── xfer : spimemio_xfer  [picosoc/spimemio.v:378]
    └── simpleuart : simpleuart  [picosoc/simpleuart.v:20]
```

*Output for [PicoRV32](https://github.com/YosysHQ/picorv32); log lines omitted.*

## Install

Requires Python 3.8 or newer.

```sh
pipx install git+https://github.com/Revenant01/rtl-tree
```

Or download [`rtl_tree.py`](rtl_tree.py) and run it with `python3 rtl_tree.py`.

## Usage

```sh
rtl-tree                          # scan the current directory
rtl-tree rtl/ ip/                 # merge several folders or files
rtl-tree rtl/ --top soc_top       # start from a specific module
rtl-tree rtl/ --depth 2           # limit the depth
rtl-tree rtl/ --where fifo        # find every instance of a module
rtl-tree rtl/ --list              # inventory: instance count, users, location
rtl-tree rtl/ --block             # block diagram, 2 levels deep
rtl-tree rtl/ --block --depth 0   # block diagram of everything
rtl-tree rtl/ --mermaid > d.mmd   # Mermaid flowchart
rtl-tree rtl/ --json > d.json     # for scripts
```

In a terminal, each hierarchy level gets its own color, so you can follow a level
down a deep tree. Color is off when the output goes to a file or pipe, or when
`NO_COLOR` is set; use `--color always | less -R` to scroll a big tree in color.

The result goes to stdout and messages go to stderr, so redirecting is safe.
Add `-q` to hide the log lines, or see `rtl-tree --help` for every option.

### Find where a module is used

```console
$ rtl-tree picosoc/ picorv32.v --top icebreaker --where picorv32_pcpi_div
icebreaker.soc.cpu.pcpi_div
```

### Draw a block diagram

```console
$ rtl-tree picosoc/ picorv32.v --top icebreaker --block --width 70
┌──────────────────────────────────────────────┐
│ icebreaker                                   │
│                                              │
│ ┌────────────────────┐                       │
│ │ SB_IO  [undefined] │                       │
│ └────────────────────┘                       │
│                                              │
│ ┌──────────────────────────────────────────┐ │
│ │ picosoc                                  │ │
│ │                                          │ │
│ │ ┌──────────┐ ┌──────────┐ ┌────────────┐ │ │
│ │ │ picorv32 │ │ spimemio │ │ simpleuart │ │ │
│ │ └──────────┘ └──────────┘ └────────────┘ │ │
│ │                                          │ │
│ └──────────────────────────────────────────┘ │
│                                              │
└──────────────────────────────────────────────┘
```

### Output marks

| Mark | Meaning |
|---|---|
| `[undefined]` | Instantiated, but not defined in the scanned files: a vendor primitive, or a path you forgot |
| `[recursive]` | The module instantiates itself, so it is not expanded further |
| `[+N]` | `--block` only: the box has N instances inside that `--depth` hides. Use `--depth 0` to show everything |

## Limitations

rtl-tree reads the source text. It does not preprocess or elaborate the design.

- Every `` `ifdef `` / `` `else `` branch is included, so alternatives appear
  side by side.
- Generate loops and instance arrays appear once. All branches of a
  generate `if` or `case` appear.
- `` `include `` is not followed, although included files are still scanned if
  they are in the folder. Instances created by macros are not shown.
- `bind` statements are ignored.
- If a module is defined more than once, the first definition is used and a
  warning is printed. Scan only the folders you need to avoid this.
- Folders named `build`, `out` or `sim_build`, and hidden folders, are skipped
  unless you pass them explicitly.

If you need the exact elaborated hierarchy, use a full front end such as
[slang](https://sv-lang.com/tools.html) (`slang-hier`) or
[Verilog-Perl](https://metacpan.org/pod/vhier) (`vhier`).

## Tests

```sh
python3 -m unittest
```

Bug reports are welcome. Please include a small piece of RTL that shows the
problem.

## License

[MIT](LICENSE)
