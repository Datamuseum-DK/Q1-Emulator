# q1emu — Q1 Microlite emulator in Python

An emulator for the Q1 Microlite, built from the analysis of its 8 KB system ROM
(IC25–IC32). Pure Python 3, no dependencies apart from `curses` for the
interactive screen.

```
q1emu.py      the machine: memory, I/O devices, timer interrupt, terminal UI
z80.py        Z80 CPU core (full documented instruction set + IXH/IXL forms)
q1disk.py     disk images (.q1d), floppy controller model, image tool
test_z80.py   CPU self-tests, including ROM routines as a cross-check
q1rom.bin     the ROM image (IC25..IC32 concatenated)
disks/        disk images: f1615.q1d is the system/diagnostics disk 50001615
disk/         loose program files for the no-disk mode (HELLO.Q1 is a test program)
```

## Running

```
python3 q1emu.py --drive 1=disks/f1615.q1d   # boot with the system disk in drive 1
python3 q1emu.py                          # no disk: programs come from the disk/ folder
python3 q1emu.py --width 80 --rows 25    # wider display (default 47 x 12)
python3 q1emu.py --width 40 --magnus      # 40-column display, "Q1-Magnus" banner
python3 q1emu.py --no-printer             # output goes to the serial port instead
python3 test_z80.py                       # CPU self-test
```

On Windows install curses first: `pip install windows-curses`.

At the prompt, type a program name and press Enter.

* With a disk image attached, the ROM loads it from the disk exactly as on
  the real machine. On f1615.q1d try `DINDEX` then `1` (directory of drive 1),
  `PRINT` then `INDEX` (prints the directory), `DISK`, `COPY` or `SCR`.

  In DINDEX, Enter shows the next file's details and F3 lists the options:
  F1 read index, F2 choose drive, F4 search for a name, F5 print the index,
  F6 previous record, F7 quit, F8 first record, F9 list of names.
* Without a disk image, the program is looked up in the `disk` folder
  (`--disk-dir` to change). Try `HELLO`: it writes a line on the display,
  prints five lines (more than the 127-character print buffer) and returns
  to the prompt.

Printed output appears in a sidebar to the right of the display (the newest lines of the
paper) and is written to `printer.txt`. Make the terminal at least about 60 columns wide to see it.

### Keys

| Host key | Q1 code | Meaning |
|---|---|---|
| Enter | 0Dh | end of line; also acknowledges error messages (0Eh) |
| Backspace | 04h + 1Dh | cursor left, delete |
| ← / → | 04h / 1Ch | cursor left / right |
| ↑ / ↓ | 9Ah / 9Eh | move one display width back / forward |
| Tab / Shift-Tab | 09h / 10h | tab / back tab |
| Esc | 1Bh | clear the line |
| Insert / Delete | 1Eh / 1Dh | insert mode / delete character |
| F1–F9 | 11h–19h | function keys (end the line) |
| Ctrl-F then 1–9 | 11h–19h | function keys, for terminals that keep F-keys for themselves |
| F11 / F12 | 03h / 02h | set / clear tab stop |
| Ctrl-X | 1Ah | enter a character as two hex digits |
| Ctrl-G | 0Eh | GO key: continue after STOP, acknowledge messages |
| Ctrl-S / Ctrl-Q | 0Fh / 0Eh | hold / release |
| Ctrl-R | | reset button: CPU restarts at 0000h; RAM, paper and disks are kept |
| F10 or Ctrl-C | | quit the emulator |

`--upper` turns typed letters into capitals.

### Scripted runs

```
python3 q1emu.py --headless --type 'HELLO\r' --seconds 4
```

This prints the display, printer, serial output and disk activity at the end.
In `--type`, `{NAME}` inserts a special key (`{F1}`–`{F9}`, `{LEFT}`, `{ESC}`, `{GO}`, `{ACK}`
and so on), `{xx}` a hex code, and `{WAIT}` waits until the program asks for
the next line, for example:

```
python3 q1emu.py --headless --drive 1=disks/f1615.q1d --type 'DINDEX\r{WAIT}1\r' --seconds 10
```

## Disk images

`q1disk.py` handles disk images:

```
python3 q1disk.py convert f1615.py disks/f1615.q1d   # Python track dump -> .q1d
python3 q1disk.py list disks/f1615.q1d               # directory
python3 q1disk.py extract disks/f1615.q1d files/     # every file as NAME.bin
python3 q1disk.py dump disks/f1615.q1d 1 0           # hex dump of track 1, sector 0
```

The emulator also accepts the Python track dump directly
(`--drive 1=f1615.py`). It is read as data and never executed. Changes are then
saved to a `.q1d` file next to it.

A `.q1d` file is JSON. Each track lists its sectors in the order they pass the
head, with the header's track and sector numbers and the data in hex. A track
that has been formatted but not completely written is stored as raw bytes plus
the positions of its marks.

Drives 1–4 and 7 are on controller B (ports 09h–0Bh), drives 5 and 6 on
controller A (ports 19h–1Bh), as in the ROM. Writes go back into the image when
the emulator exits. Use `--readonly-disks` to keep images unchanged.

## Program files (no-disk mode)

Files in the disk folder are matched by name, ignoring case:

* `NAME` or `NAME.Q1`: Q1 load records, the format the ROM loader uses:
  `[flag≠0][address lo][address hi][count][count bytes]…`, ended by a `00`
  flag. A record that writes 4081h–4082h sets the start address, as on the
  real machine.
* `NAME@ADDR.BIN`: a raw binary loaded at hex ADDR and started there, e.g.
  `GAME@4400.BIN`.

`python3 q1emu.py --make-prog code.bin 4400 disk/NAME.Q1` converts a raw
binary to a `.Q1` file.

A program starts with the monitor's stack and interrupts running. It can use
the ROM API (0003h–004Fh) and return to the prompt with `JP 0018h`.

## Hardware model

| Part | Emulation |
|---|---|
| Memory | ROM 0000–1FFF (read only), nothing at 2000–3FFF, RAM 4000–FFFF (`--ram-kb`) |
| Timer | maskable interrupt (IM 1, RST 38h) every `--irq-every` instructions (default 2000) |
| Keyboard, port 01h | key queue; one code per read, 0 when empty |
| Display, ports 03h/04h | 2048-character memory shown as 12 lines of 47 characters by default (`--width`, `--rows`); 05h = home, 08h = step; 00h is drawn as the cursor |
| Printer, ports 05h–07h | head and paper movement decoded into a text page; busy for `--printer-busy` instructions per character |
| Serial, port 0Ch | output only; bytes with bit 7 set are logged as commands |
| Disk, ports 09h–0Bh, 19h–1Bh | byte-level floppy controller with timed rotation, see below |

### Interrupts and background printing

The ROM only reads the keyboard and sends printer or serial output from the
interrupt handler. Printing in the background therefore needs a regular timer
interrupt. Each interrupt sends at most one printable character, and nothing
is sent while the printer reports busy. Without the timer the keyboard is
never read and printing stops once the program stops printing. The emulator
raises the interrupt every `--irq-every` instructions and clears it when the
CPU accepts it.

### Disk

With an image attached, the ROM's own disk drivers run against an emulated
controller:

* **Format:** each track is a ring of 10,416 bytes (8-inch double density,
  500 kbit/s, 360 rpm). Headers are `9Eh track sector check 10h` and data
  fields `9Bh data check 10h`.
* **Timing:** the disk turns one byte every `--disk-byte-t` CPU cycles
  (default 64, which is 500 kbit/s at an assumed 4 MHz). A read or write of
  the data port waits for the next byte, as the hardware does.
* **Status port:** bit 7 is set while a mark passes the head, bit 6 means a
  disk is present, bit 5 is the index pulse, bit 4 is track 0 and bit 1
  means the head has settled.
* **Command port:** bit 5 steps the head (bit 6 = inwards) and bit 7 is the
  write gate. The first byte written after the gate turns on is recorded as a
  mark. This is enough for the DISK program to format tracks.

Without an image, the driver entry points at 0800h and 1000h are intercepted
instead:

* **LOADPRG (080Fh):** loads the named program from the disk folder. If it
  isn't there, the ROM shows "NOT FOUND" as on the real machine.
* **RESET and EXIT:** do nothing.
* **ERRMSG:** runs the ROM code.
* **All other calls (file read/write and so on):** return error 5, NO DISK.
  With `--trace-disk` (always on in headless mode) each call is listed with
  its registers, which shows what a program expects from the disk.

`--no-hle-disk` runs the real drivers with no disk in any drive. They end in
"NOT FOUND".

## Known guesses

These come from reading the ROM, not from documentation, and may be wrong:
RAM size, timer rate, printer speed, the printer's "present" status value
(01h), the display's row layout, the meaning of serial commands 81h/C0h, the
CPU clock relative to the disk (`--disk-byte-t`) and the length of the gaps
between sectors on emulated tracks. All except the display layout, the serial
commands and the gaps can be changed with the options above.
