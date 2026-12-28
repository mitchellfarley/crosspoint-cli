# Troubleshooting

`crosspoint-cli` is an unofficial community tool for readers running the
[CrossPoint Reader](https://github.com/crosspoint-reader/crosspoint-reader)
firmware. Its automated tests use a simulated device, and it has been run by
hand on one real reader (an Xteink X4, firmware 2.0.0, on Wi-Fi). Much of
the advice here still comes from reading the firmware source, not from
experience with hardware. If something behaves differently on your reader, please
[open an issue](https://github.com/mitchellfarley/crosspoint-cli/issues).

Add `-v` to any command to see the requests it makes.

## "Could not reach the reader"

Exit code 3. By far the most common cause: **the reader's web server only runs
while the File Transfer screen is open.** When the reader is asleep, showing a
book, or on any other screen, nothing answers.

1. Wake the reader.
2. Open **File Transfer** and choose *Join a Network* or *Create Hotspot*.
3. Wait until the screen shows an address.
4. Run the command again, for example `xpoint info --host 192.168.1.50`.

If it still fails:

- Check that the computer and the reader are on the same network. Guest
  networks and "client isolation" on some routers stop devices from talking
  to each other.
- A VPN on the computer can route traffic away from the local network. Turn
  it off for the test.
- If the reader loses Wi-Fi for more than a short time it leaves File
  Transfer on its own and has to be reopened.

## The reader cannot join my Wi-Fi

The Xteink X4 and similar readers are built on ESP32 chips whose Wi-Fi is
2.4 GHz only. A network that is 5 GHz only will not appear in the reader's
list. If your router uses one name for both bands this normally
works without changes; otherwise connect the reader to the 2.4 GHz name. The
computer can be on either band as long as both are the same network.

This is a property of the hardware and firmware, not of this tool. See the
[upstream project](https://github.com/crosspoint-reader/crosspoint-reader)
for Wi-Fi help.

## `xpoint find` finds nothing, but the reader is on

Discovery tries three things in order: a UDP broadcast on port 8134, the name
`crosspoint.local`, and the hotspot address `192.168.4.1`. Any of them can be
blocked:

- **Firewall.** The reply to the broadcast arrives on UDP from port 8134. A
  strict firewall on the computer may drop it. Allow incoming UDP for Python,
  or skip discovery by giving the address.
- **Router.** Some routers and mesh systems do not forward broadcasts between
  Wi-Fi and wired clients.
- **`crosspoint.local` does not resolve.** That name needs mDNS. macOS has it
  built in. On Linux it needs Avahi with `nss-mdns` (often installed, not
  always). On Windows it depends on the version and on what else is
  installed.

Discovery is a convenience. The address printed on the reader's screen always
works:

```sh
xpoint info --host 192.168.1.50
```

To avoid typing it each time, set `XPOINT_HOST` or put it in the config file
(see the README). Home routers usually let you reserve a fixed address for a
device.

## Several readers were found

When more than one reader answers, `xpoint` refuses to guess and lists them
(exit code 3). Pick one with `--host`. Note that every reader claims the name
`crosspoint.local`, so with two readers on one network that name is
ambiguous; use IP addresses.

## Hotspot mode

When the reader creates its own hotspot:

1. Join the Wi-Fi network named `CrossPoint-Reader` from the computer. It is
   an open network with no password.
2. The reader is normally at `192.168.4.1`. The real address is shown on its
   screen.
3. `xpoint info --host 192.168.4.1`

While the computer is on the reader's hotspot it has no internet access.
Download anything you need (a firmware image, a web page) before you switch
networks.

The hotspot accepts at most four clients.

## "Upload already in progress", or commands hang when run together

The reader handles **one request at a time**, and one upload at a time for the
whole device. Do not run two `xpoint` commands against the same reader at
once, and close the reader's web page in your browser while uploading from
the command line. `xpoint` itself never sends requests in parallel.

## Timeouts and slow transfers

The reader is a small microcontroller writing to an SD card over Wi-Fi.
Transfers are slow compared with a computer, and the reader can pause for
several seconds while it writes or lists a large folder.

- Small requests time out after 10 seconds by default. Raise it with
  `--timeout 30`.
- Listings allow 30 seconds; transfers allow 60 seconds of silence per
  network operation. There is no overall limit on how long a transfer may
  take.
- Move the reader closer to the router. `xpoint info` shows signal strength
  (closer to 0 dBm is better; below about -75 dBm expect trouble).
- A failed upload or download is never retried automatically. Run the command
  again; `--skip-existing` avoids resending what already arrived.
- Downloads cannot resume. An interrupted download starts again from the
  beginning.

## "The outcome is unknown"

Error code `outcome_unknown`, exit code 5. `xpoint` sent a request that
changes something (a delete, move, new folder or setting) and the connection
dropped before the reader replied, so the change may or may not have
happened. `xpoint` does not repeat it for you. Look first, with `xpoint ls`
or `xpoint settings get`, and run the command again only if it did not take
effect.

## Limits built into `xpoint`

To stay safe against a device that misbehaves, a single download is capped
at 4 GiB (the largest file the SD card can hold anyway), and recursive
listings stop at 32 folder levels or 100,000 entries (error code
`device_error`). A real card should never reach these.

## A transfer stopped with "connection lost"

Exit code 5. Pressing Back on the reader during an upload cancels it, and the
reader removes the partial file. The same message appears if the reader went
to sleep or dropped off Wi-Fi mid-transfer. An interrupted download leaves no
half-written file under the final name on the computer.

## "File already exists"

Exit code 4. Nothing is overwritten unless you ask. Use `--overwrite` to
replace the file or `--skip-existing` to leave it. Names on the SD card are
not case-sensitive, so `Book.epub` and `book.epub` are the same file.

## "Disk may be full"

The firmware does not report free space, so `xpoint` cannot warn you in
advance. Replacing a file with `--overwrite` needs room for both the old and
the new copy until the upload finishes.

## A folder cannot be deleted: "not empty"

The reader hides files and folders whose names start with a dot unless its
**Show Hidden Files** setting is on. A folder that looks empty may still
contain hidden items, and the reader will not delete a folder that is not
empty. To see them:

```sh
xpoint settings set showHiddenFiles=on
xpoint ls -l /Folder
```

Turn the setting off again afterwards if you prefer.

## A file was skipped

`send` skips, and reports, the following:

- Local files and folders whose names start with a dot.
- Names the SD card cannot store: those containing `\ / : * ? " < > |` or
  control characters, starting with a space, or ending with a dot or a space.
- The system folders `System Volume Information` and `XTCache`.

`pull` cannot fetch hidden files or the reader's saved passwords; the
firmware refuses to hand them out.

## Telling whether a file changed

The reader reports names and sizes only, with no dates or checksums. A script
or agent that mirrors a folder can compare sizes, and nothing else. An edit
that keeps the size identical cannot be detected; send the file again with
`--overwrite` when in doubt.

## A setting did not change

The firmware silently ignores values it does not accept. `xpoint settings set`
checks the value against the allowed range before sending and reads the
setting back afterwards, and reports a failure (exit code 4) if it did not
stick. Some settings may only take visible effect after you leave the File
Transfer screen.

Setting names and option labels come from the reader in its own display
language. Run `xpoint settings list` to see the exact keys and labels.

## Firmware

`xpoint` has no firmware command. The [firmware recipe](recipes.md#stage-a-firmware-update)
shows how to download an official image, check it, and copy it to the SD
card with `xpoint send`. Nothing is installed until you go to **Settings →
System → SD Card Firmware Update** on the reader, choose `firmware.bin`, and
confirm.

## Warnings about the firmware version

`xpoint` prints a warning, and carries on, when the reader reports a version older than
2.0.0 or a firmware family other than `crosspoint` (a fork). The tool was
written against 2.1.0 and checked on a real reader running 2.0.0 and 2.1.0; other
versions may work but have not been checked. Reports either way are welcome.

## Fonts

- **"it does not start with the CPFONT marker" or "this reader only takes
  .cpfont files".** Readers without extra memory, the X3 and X4 among them,
  load only CrossPoint's own `.cpfont` format. `xpoint` does not convert
  fonts. Ready-made families are in the firmware project's
  [font releases](https://github.com/crosspoint-reader/crosspoint-fonts);
  see [recipes.md](recipes.md#install-an-official-font).
- **"Cannot tell which font family ... belongs to".** Pass `--family NAME`,
  put the files in a folder named after the family and send the folder, or
  name the files `Family_SIZE.cpfont`.
- **The font is installed but the book looks the same.** Installing does
  not select a font. Run `xpoint settings set fontFamily=NAME`, or choose it
  on the reader under **Settings → Reader → Font Family**.
- **The reader answered "Invalid font file".** The reader gives one answer
  for every kind of refusal. Check the family and file names (letters,
  digits, `-` and `_` only) and that the file is complete.

## Sleep images

- **The picture never appears.** The reader shows custom pictures only when
  its Sleep Screen setting is **Custom** or **Cover + Custom**;
  `xpoint sleep list` tells you. Turn it on with
  `xpoint settings set "sleepScreen=Custom"`.
- **Only one picture ever appears.** A file `/sleep.bmp` in the top folder
  overrides the sleep folders. Remove it with `xpoint rm --yes /sleep.bmp`.
- **"it is not a BMP image" or "it is a compressed BMP".** The reader reads
  uncompressed `.bmp` files only. Convert the picture with an image tool
  first. A picture the size of the reader's screen (480 x 800 on the X4)
  needs no scaling on the reader.
- **A picture is listed but `sleep rm` refuses it.** It is in the hidden
  `/.sleep` folder, which `xpoint` does not change. Remove it on the reader
  or from the SD card.

## Reporting a problem

Please include:

- `xpoint --version`, your operating system and Python version
- the output of `xpoint info --json` (remove the serial number if you prefer)
- the command you ran with `-v` added, and everything it printed
- whether the reader was on your Wi-Fi or in hotspot mode
