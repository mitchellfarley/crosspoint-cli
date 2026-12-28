# Recipes

`xpoint` is eleven small commands. It has no `sync`, `backup`, `convert` or
`firmware` command on purpose: each of those is a few lines built from the
eleven commands and ordinary tools. This page shows how. It is written for
people and for AI agents alike; the short versions are in
[AGENTS.md](../AGENTS.md).

Everything here assumes the reader is awake, on its File Transfer screen,
and that `xpoint` knows its address (`--host`, or `XPOINT_HOST`).

The scripts on this page were run against the simulated reader in
`tests/mock_device.py`, and the firmware download against the real upstream
2.1.0 release. Two were also done by hand on a physical Xteink X4 running
firmware 2.0.0: installing an official font, and staging a firmware image
to the card (the copy was read back and matched, and the person then
installed it on the reader, which came up on 2.1.0). The others have not been run against a physical
reader. They
need Python 3.9 or newer and, where shown, `curl`. They are examples to copy
and adapt, not part of the installed tool.

## Send a book

```sh
xpoint send --to /Books "My Book.epub"
```

A file that is already on the reader is left alone and reported as an error.
Add `--overwrite` to replace it or `--skip-existing` to move on.

## Send a note

The firmware opens `.txt` and `.md` files directly, so a note is just a text
file:

```sh
printf '# Shopping list\n\n- tea\n- paper\n' > "Shopping list.md"
xpoint send --to /Notes "Shopping list.md"
```

## Send a web page

Save the page, reduce it to readable text, and send the text file.

```sh
curl -fsSL "https://example.org/article" -o page.html
python3 page2txt.py page.html > "Article.txt"
xpoint send --to /Articles "Article.txt"
```

`page2txt.py`, standard library only:

```python
#!/usr/bin/env python3
"""Turn a saved web page into plain text. Usage: page2txt.py page.html > page.txt"""
import html.parser, re, sys


class Text(html.parser.HTMLParser):
    SKIP = {"script", "style", "head", "nav", "footer", "aside", "form", "svg"}
    BREAK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre", "section", "article"}

    def __init__(self):
        super().__init__()
        self.parts, self.skipping = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skipping += 1
        elif tag in self.BREAK:
            self.parts.append("\n\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skipping:
            self.skipping -= 1
        elif tag in self.BREAK:
            self.parts.append("\n\n")

    def handle_data(self, data):
        if not self.skipping:
            self.parts.append(re.sub(r"\s+", " ", data))


parser = Text()
parser.feed(open(sys.argv[1], encoding="utf-8", errors="replace").read())
text = re.sub(r" *\n[ \n]*", "\n\n", "".join(parser.parts)).strip()
print(text)
```

This keeps the words and drops everything else, including images and
navigation. It is crude: pages that build their content with JavaScript come
out empty. For a properly formatted book, convert with a dedicated tool and
send the result. For example, if [Pandoc](https://pandoc.org/) is installed:

```sh
pandoc page.html -o "Article.epub" --metadata title="Article"
xpoint send --to /Articles "Article.epub"
```

(The Pandoc line is shown for convenience and was not run as part of this
project's checks.)

## Add what is missing from a folder

```sh
xpoint send --to /Books --skip-existing ~/Books/*
```

Sends every file and sub-folder that is not on the reader yet and leaves the
rest untouched. It does not notice files that changed.

## Mirror a folder

The reader reports names and sizes only: no dates, no checksums. So "changed"
can only mean "the size is different". An edit that leaves the size the same
cannot be detected; send that file again with `--overwrite`.

`mirror.py` makes a folder on the reader match the contents of a local
folder. Without `--apply` it only prints the `xpoint` commands it would run.
With `--delete` it also removes what is on the reader but not on the
computer.

Because `--delete` removes whatever is missing locally, a wrong local path
would empty the folder on the reader. The script therefore stops, changing
nothing, when `LOCAL_DIR` is not an existing folder, and when `--delete` is
given but `LOCAL_DIR` holds no files (a mistyped path, or a drive that is not
connected). If you really mean to empty the remote folder, add
`--allow-empty`. A mistyped option such as `--aply` is an error, not a
silent plan.

The printed plan is for reading. File names in it come from the reader and
from your disk, so each command is printed with shell quoting, and a name
containing spaces or shell syntax cannot turn into something else. To carry
the plan out, run the script again with `--apply`, which passes every name to
`xpoint` as a single argument; do not paste or pipe the plan into a shell.

```sh
python3 mirror.py ~/Books /Books                    # show the plan
python3 mirror.py ~/Books /Books --apply            # upload new and changed files
python3 mirror.py ~/Books /Books --delete           # show the plan, including deletions
python3 mirror.py ~/Books /Books --delete --apply   # exact mirror
```

```python
#!/usr/bin/env python3
"""Mirror a local folder's contents into a folder on the reader.

Without --apply it only prints the plan. With --delete it also removes
what is on the reader but not in LOCAL_DIR.
"""
import argparse, json, os, shlex, subprocess, sys

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("local_dir", metavar="LOCAL_DIR")
parser.add_argument("remote_dir", metavar="REMOTE_DIR")
parser.add_argument("--delete", action="store_true", help="also delete what is only on the reader")
parser.add_argument("--apply", action="store_true", help="run the plan instead of printing it")
parser.add_argument("--allow-empty", action="store_true",
                    help="with --delete, accept a LOCAL_DIR that holds no files (this empties REMOTE_DIR)")
args = parser.parse_args()  # an unknown or mistyped option is an error
local_dir, remote_dir = args.local_dir, "/" + args.remote_dir.strip("/")

if not os.path.isdir(local_dir):
    sys.exit("Stopping: %r is not a folder on this computer. Nothing was changed." % local_dir)


def xpoint(*argv):
    done = subprocess.run(["xpoint", "--json", *argv], capture_output=True, text=True)
    return json.loads(done.stdout)


listing = xpoint("ls", "-R", remote_dir)
if not listing["ok"] and listing["error"] != "not_found":
    sys.exit(listing["message"] + " " + listing["hint"])
remote = {e["path"].lower(): e for e in listing.get("entries", [])}

commands, wanted, local_files = [], set(), 0
for folder, subdirs, files in os.walk(local_dir):
    subdirs[:] = sorted(d for d in subdirs if not d.startswith("."))
    rel = os.path.relpath(folder, local_dir)
    target = remote_dir if rel == "." else (remote_dir.rstrip("/") + "/" + rel.replace(os.sep, "/"))
    wanted.add(target.lower())
    for name in sorted(f for f in files if not f.startswith(".")):
        path = os.path.join(folder, name)
        local_files += 1
        there = remote.get((target.rstrip("/") + "/" + name).lower())
        wanted.add((target.rstrip("/") + "/" + name).lower())
        if there is None:
            commands.append(["send", "--to", target, path])
        elif there["size"] != os.path.getsize(path):  # sizes are all the reader reports
            commands.append(["send", "--to", target, "--overwrite", path])
if args.delete:
    if local_files == 0 and not args.allow_empty:
        sys.exit("Stopping: %r holds no files, so --delete would remove everything under %s. "
                 "Check the path (is a drive missing?). Nothing was changed. "
                 "Pass --allow-empty if that really is what you want." % (local_dir, remote_dir))
    extra = [e for key, e in remote.items() if key not in wanted]
    # files first, then folders, deepest first
    extra.sort(key=lambda e: (e["is_dir"], -e["path"].count("/")))
    commands += [["rm", "--yes", e["path"]] for e in extra]

for command in commands:
    print(shlex.join(["xpoint", *command]))  # quoted, so odd file names stay harmless
    if args.apply:
        result = xpoint(*command)
        if not result["ok"]:
            sys.exit("%s: %s %s" % (result["error"], result["message"], result["hint"]))
print("%d command(s) %s." % (len(commands), "run" if args.apply else "planned; add --apply to run them"),
      file=sys.stderr)
```

Notes:

- Local names starting with a dot are skipped. Hidden files on the reader
  are invisible to `ls` and are never deleted.
- Names are compared without regard to case, because the SD card does not
  distinguish them.
- It stops at the first command that fails and prints the error and hint.
- Look at the plan before using `--delete --apply`. Deleted files are gone.

## Back up the SD card

```sh
set -eu   # stop at the first command that fails
B="crosspoint-backup-$(date +%Y%m%d-%H%M%S)"
mkdir "$B"   # a new, empty folder; fails if it already exists
xpoint pull --to "$B/sdcard" /
xpoint info --json > "$B/info.json"
xpoint settings list --json > "$B/settings.json"
```

Always pull into a new, empty folder like this one, never into your home or
a project folder: `pull` writes whatever file names the reader reports.

This gives you the files under `sdcard/`, the firmware version and model in
`info.json`, and every setting in `settings.json`.

It is not a complete image of the card. Hidden files, saved Wi-Fi and OPDS
passwords, and reading caches are not included, because the firmware does not
hand them out. `pull` also leaves behind, and lists as `skipped`, any file
whose name is not safe to create on a computer (for example `CON`); the
backup still finishes with exit code 0, so read the output. A large library takes a long time over the reader's Wi-Fi.

To put files back:

```sh
xpoint send --to / --skip-existing "$B"/sdcard/*
```

Settings are restored one at a time with `xpoint settings set KEY=VALUE`,
using the values in `settings.json`.

## Install an official font

The X3 and X4 load fonts in CrossPoint's own `.cpfont` format only, and
`xpoint` does not convert fonts. The firmware project publishes ready-made
families, the same ones the reader offers under **Settings → Reader →
Manage Fonts**. Each release has a `fonts.json` that lists every family and
its files, with the size and CRC-32 of each.

The release name carries the font format version: `b4` is the format of
firmware 2.0.0 and 2.1.0. A later firmware may need a later release.

```sh
set -eu
FAMILY=Literata
BASE=https://github.com/crosspoint-reader/crosspoint-fonts/releases/download/sd-fonts-m1-b4

xpoint fonts list                       # what is installed already
curl -fsSL "$BASE/fonts.json" -o fonts.json
mkdir "$FAMILY"

# 1. Download every file of the family, and check size and CRC-32.
python3 - "$FAMILY" "$BASE" <<'PY'
import json, sys, urllib.request, zlib
family, base = sys.argv[1], sys.argv[2]
entry = next(f for f in json.load(open("fonts.json"))["families"] if f["name"] == family)
for item in entry["files"]:
    name = item["name"]
    if "/" in name or not name.endswith(".cpfont"):
        sys.exit("unexpected file name in fonts.json: %r" % name)
    data = urllib.request.urlopen("%s/%s" % (base, name)).read()
    if len(data) != item["size"] or zlib.crc32(data) != item["crc32"]:
        sys.exit("%s does not match fonts.json" % name)
    open("%s/%s" % (family, name), "wb").write(data)
    print("ok", name)
PY

# 2. Send the folder: the folder name is the family name.
xpoint fonts add "./$FAMILY"

# 3. Optional: make it the reading font.
xpoint settings set "fontFamily=$FAMILY"
```

To see the family names, read `fonts.json`
(`python3 -c 'import json; print(*[f["name"] for f in json.load(open("fonts.json"))["families"]], sep="\n")'`).
A Latin family is a few megabytes; Chinese, Japanese and Korean families
are much larger. Remove one with `xpoint fonts rm --yes NAME`; choose
another reading font first if it is the one in use.

## Add a sleep screen image

```sh
xpoint sleep add beach.bmp
xpoint sleep list
xpoint settings set "sleepScreen=Custom"     # only if `sleep list` says the pictures are not shown
```

The picture must be an uncompressed `.bmp`; convert other formats with an
image tool first. One the size of the reader's screen (480 x 800 on the X4)
needs no scaling on the reader. Remove it again with
`xpoint sleep rm --yes beach.bmp`.

## Stage a firmware update

**Nothing can install firmware over the network, and so `xpoint` cannot
start an update.** The firmware has no such request. What it does support is installing a `.bin` file from the SD card,
started and confirmed by a person on the reader. So the job here is to fetch
an official image, check it carefully, and copy it to the card.

Read the upstream
[release notes](https://github.com/crosspoint-reader/crosspoint-reader/releases)
first. A wrong or damaged image can leave a reader unusable, which is why
every check below matters. Use images from the upstream release page only.

Pick the board:

| Reader | `BOARD` | `TAG_FOR_BOARD` |
|---|---|---|
| Xteink X3, X4 (`xpoint info` shows model `X3` or `X4`) | `x3-x4` | `x4` |
| Any other board with a CrossPoint build | the board name in the release file, for example `x4pro` | the same name |

For boards other than the X3 and X4 this project does not know what
`xpoint info` reports as the model, so choose the board yourself from what
you own. The BOOX Picco build cannot update from the SD card at all.

```sh
set -eu
BOARD=x3-x4          # X3 and X4 readers; see the table above for others
TAG_FOR_BOARD=x4     # the tag inside the image: x4 for x3-x4, otherwise the board name
API=https://api.github.com/repos/crosspoint-reader/crosspoint-reader/releases/latest

# 1. What is installed, and what is the newest release?
xpoint info --json | python3 -c 'import json,sys; s=json.load(sys.stdin)["status"]; print("installed:", s["version"], "model:", s["device"])'
curl -fsSL -H "Accept: application/vnd.github+json" "$API" -o release.json
python3 - "$BOARD" <<'PY' > asset.txt
import json, sys
release = json.load(open("release.json"))
name = "crosspoint-%s-%s.bin" % (release["tag_name"], sys.argv[1])
asset = next(a for a in release["assets"] if a["name"] == name)
print(release["tag_name"], asset["browser_download_url"], asset["size"], asset["digest"].split(":", 1)[1])
PY
read -r TAG URL SIZE SHA < asset.txt
echo "latest: $TAG"

# 2. Download from the upstream release only, and check it.
case "$URL" in
  https://github.com/crosspoint-reader/crosspoint-reader/releases/download/*) ;;
  *) echo "unexpected download address: $URL" >&2; exit 1 ;;
esac
curl -fsSL "$URL" -o firmware.bin
[ "$(wc -c < firmware.bin)" -eq "$SIZE" ] || { echo "size mismatch" >&2; exit 1; }
echo "$SHA  firmware.bin" | sha256sum -c -
grep -a -q "CROSSPOINT-BOARD-V1:$TAG_FOR_BOARD;" firmware.bin || { echo "image is not for board $BOARD" >&2; exit 1; }

# 3. Copy it to the SD card and confirm the size on the reader.
xpoint send --to / --overwrite firmware.bin
xpoint ls -l /firmware.bin
```

On macOS replace the `sha256sum -c -` line with
`echo "$SHA  firmware.bin" | shasum -a 256 -c -`.

Then finish **on the reader**:

1. Leave File Transfer and open **Settings → System → SD Card Firmware
   Update**.
2. Choose `firmware.bin` and confirm.
3. Keep the reader charged and do not power it off until it has restarted.

The reader checks the image again before it installs anything.

If you are on the reader's own hotspot you have no internet connection: run
steps 1 and 2 on your normal network first, then switch and run step 3.
GitHub limits anonymous API requests per hour; if `curl` reports a 403, wait
and try again.

## Tidy up

```sh
xpoint ls -R /Books                          # look first
xpoint mkdir -p /Books/Fiction
xpoint mv "/Books/Dracula.epub" /Books/Fiction
xpoint rm --dry-run -r /Old                  # see what would go
xpoint rm --yes -r /Old                      # delete it; there is no undo
```

## In scripts

Use `--json` and the exit code. For example, do something only when the
reader happens to be on File Transfer:

```sh
if xpoint info --json > /dev/null; then
  xpoint send --json --to /Books --skip-existing ~/Books/to-reader/*
fi
```

`xpoint info` exits with 3 when the reader is not reachable. All exit codes
and error codes are listed in [AGENTS.md](../AGENTS.md#failure-output).
