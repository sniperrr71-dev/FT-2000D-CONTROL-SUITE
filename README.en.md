# FT-2000D Control

*[Leggi in italiano](README.md)*

A Python program to control the **Yaesu FT-2000 / FT-2000D** from your PC, with SDR panadapter, DX cluster, map and QSO log in a single window.

Runs on **Windows** and **Linux** (tested on Ubuntu and Linux Mint).

> **Note:** the program's interface is currently in **Italian**. Button and menu names in this guide are given in Italian with the English meaning in brackets.

## Features

- **CAT control**: frequency, mode, S-meter, VFO-A and VFO-B, bands, ATT/IPO/NB/DNR/AGC, antenna, tuner, split, RIT/XIT
- **Front panel** with VFO-A and VFO-B knobs, UTC/local clock and quick QSO logging
- **Panadapter and waterfall** from an SDR:
  - RTL-SDR (V3, V4) via `rtl_tcp`
  - FUNcube Dongle Pro / Pro+ (direct; no extra libraries needed on Linux)
- **DX cluster** with colour-coded spots (new country, new band, already worked) and spots shown on the spectrum
- **Map** of spots and QSOs, with day/night terminator and Maidenhead grid
- **QSO log** (SQLite) with ADIF import/export
- **rigctl bridge** (Hamlib NET, 127.0.0.1:4533) for WSJT-X, SDR++ and logging programs
- **Virtual COM port** for programs that need a serial port (e.g. World Radio League)
- Transmit safety: **TX EN** required, external PTT must be allowed by hand, MOX switches off automatically after 60 s

## Installation

### Linux (Mint / Ubuntu)

1. Download `ft2000d_gui.py` and `installa_ft2000d.sh` into the same folder.
2. Optional: add `cty.dat` (or the **Big CTY** zip from [country-files.com](https://www.country-files.com)).
3. In a terminal, inside that folder:
   ```
   bash installa_ft2000d.sh
   ```
4. Reboot and open **FT-2000D** from the menu.
5. In **Impostazioni → Radio (CAT)** (*Settings → Radio (CAT)*): port `/dev/ttyUSB0`, 4800 baud, 2 stop bits.

### Windows

1. Install **Python 3.12 or 3.13** from [python.org](https://www.python.org), ticking *Add python.exe to PATH*.
2. In a Command Prompt:
   ```
   py -m pip install -r requirements.txt
   ```
3. Double-click `ft2000d_gui.py`.
4. In **Impostazioni → Radio (CAT)**: the COM port of your CAT cable, 4800 baud, 2 stop bits.

Or download the **.exe** from the *Releases* page, when available.

## Quick start

1. Turn on the radio, open the program, click **Connetti** (*Connect*).
2. Start the **spectrum** (rtl_tcp or FUNcube) and the **cluster**.
3. Double-click a spot or the map to tune the radio.
4. To transmit from the program, **TX EN** must be on.

### FT8 with WSJT-X

- In the program: **Connetti**, **TX EN**, tab *SDR++ / rigctl* → **Avvia ponte** (*Start bridge*) and tick **Consenti PTT dai programmi collegati** (*Allow PTT from connected programs*).
- WSJT-X → Radio: **Hamlib NET rigctl**, `127.0.0.1:4533`, PTT = **CAT**, Mode = **Data/Pkt**.
- Radio in **PKT-U** with the audio interface on the rear **PACKET** jack.

## Linux notes

- The FUNcube and USB audio interfaces may be held by PipeWire: in `pavucontrol` → *Configuration* set them to **Off**.
- RTL-SDR: if you get `usb_open error -3`, add the udev rule for `0bda:2838` (see `installa_ft2000d.sh`).

## Files created by the program

The log (`qsolog.db`), settings (`.json`) and the land outline file for the map are created in the program folder. They are personal and are excluded by `.gitignore`.

## Warnings

- CAT commands are tested on an FT-2000D. Some commands (antenna, tuner, split, RIT/XIT) should be checked on your own radio.
- If an SDR shares the antenna with the transmitter, protect it with a TX/RX switch and/or an RF limiter.
- The software is provided as is, without warranty (see `LICENSE`).

## Libraries

| Library | Used for | License |
| --- | --- | --- |
| [Python](https://www.python.org) and Tkinter | Language and user interface | PSF License |
| [pyserial](https://github.com/pyserial/pyserial) | Serial port (CAT) | BSD 3-Clause |
| [NumPy](https://numpy.org) | Spectrum computation | BSD 3-Clause |
| [sounddevice](https://github.com/spatialaudio/python-sounddevice) | FUNcube audio on Windows | MIT |
| [PortAudio](http://www.portaudio.com) (via sounddevice) | Audio | MIT |
| [PyInstaller](https://pyinstaller.org) (only to build the .exe) | Windows package | GPL with an exception for generated programs |

Data downloaded or read from the user's folder, not included in this project:

- `cty.dat` / Big CTY – [country-files.com](https://www.country-files.com) (AD1C)
- Land outlines for the map – [Natural Earth](https://www.naturalearthdata.com), public domain

## Trademarks

Independent project, **not affiliated with or endorsed by Yaesu Musen Co., Ltd.**
"Yaesu" and "FT-2000" are trademarks of their respective owners and are used only to say which radio the program works with.
Likewise, the program is not affiliated with FUNcube, RTL-SDR Blog, WSJT-X, SDR++ or World Radio League.

## Feedback

Questions, ideas and reports are welcome in **Discussions** and **Issues**. If you use the program, a ⭐ and your callsign in Discussions are much appreciated. 73!

## License

MIT – see [LICENSE](LICENSE).
