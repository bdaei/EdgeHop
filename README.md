# EdgeHop

Use one mouse and keyboard for a Windows PC and a Mac sitting side by side.
Push the cursor past the edge of the PC's desktop and it appears on the Mac;
push it back past the Mac's edge to return. The clipboard follows you.

- **No dependencies.** Three Python files, standard library only. Nothing to install or compile on either computer.
- **Clipboard sharing** for text, images, and files and folders.
- **Encrypted.** Everything travels over TLS, authenticated with a pairing key.
- **Starts at login** on both computers, if you want it to.

The mouse and keyboard are plugged into the Windows PC. The Mac is the
computer being controlled.

## Requirements

| | |
| --- | --- |
| Windows PC | Windows 10 or 11, Python 3.8 or newer |
| Mac | macOS with `python3` (ships with the Xcode Command Line Tools) and `openssl` (ships with macOS) |
| Network | Both on the same local network; the PC must reach TCP port 24801 on the Mac |

## Setup

**1. On the Mac**, copy `edgehop_mac.py` and `edgehop_clip.py` over and run:

```sh
python3 edgehop_mac.py
```

- If `python3` is missing, macOS offers to install the Command Line Tools. Accept and run it again.
- macOS asks for the **Accessibility** permission for Terminal (System Settings > Privacy & Security > Accessibility). Enable it; EdgeHop continues by itself.
- It then prints the exact command to run on the PC, including the Mac's IP address and a pairing key.

**2. On the PC**, run the printed command once:

```powershell
python edgehop_windows.py --host 192.168.x.x --key XXXXXXXXXXXXXXXX
```

The settings are remembered, so afterwards `python edgehop_windows.py` (or
double-clicking `start-edgehop.bat`) is enough. It reconnects by itself
whenever the Mac side is running.

By default the Mac is assumed to be to the **right** of the PC's monitors.
Add `--side left` if it is on the left.

## Use

- **Switch computers:** move the cursor off the edge of the PC's outermost monitor. Switching is blocked while a mouse button is held, so drags don't jump screens.
- **Ctrl+Alt+Home:** switch from the keyboard. Also the way back if the cursor ever seems stuck on the Mac.
- **Modifier keys:** Win = Command, Alt = Option, Ctrl = Control. Start the Mac side with `--ctrl-as-cmd` to make Ctrl act as Command instead, so Ctrl+C and Ctrl+V work on both computers.

## Clipboard

Copy on one computer, move the cursor to the other, paste. The clipboard is
sent at the moment you switch, and only if it changed since the last switch.

- Text, images (screenshots, copied pictures), and files and folders all carry across.
- Files are copied into a holding folder on the other side (`clipboard` next to the script on Windows, `~/Library/Caches/EdgeHop` on the Mac) and pasted from there. Each new file copy replaces the previous one.
- File copies over 1 GB are skipped. Change the limit with `--clip-max-mb` on the side you copy from.
- `--no-clipboard` on either side turns sharing off.

## Start at login

Run each computer's script once by hand first (see Setup), then:

**Mac**

```sh
scripts/autostart-mac.sh
```

This opens EdgeHop in a Terminal window titled "EdgeHop" at login and keeps
it running. It goes through Terminal because Terminal holds the Accessibility
permission; a background launchd job counts as a separate app and is not
trusted. Options for `edgehop_mac.py` can be appended, for example
`scripts/autostart-mac.sh --ctrl-as-cmd`. Uninstall with `scripts/autostart-mac.sh --remove`.

**Windows**

```powershell
.\scripts\autostart-windows.ps1
```

This puts a shortcut in the Startup folder that runs EdgeHop without a
window. Output goes to `edgehop.log` next to the script. Uninstall with
`.\scripts\autostart-windows.ps1 -Remove`.

## Options

| Windows (`edgehop_windows.py`) | |
| --- | --- |
| `--host`, `--key`, `--port` | Where the Mac is and the pairing key. Saved after the first run. |
| `--side left\|right` | Which side of the PC's desktop the Mac is on. Default `right`. |
| `--speed 1.0` | Cursor speed on the Mac. Lower is slower. |
| `--no-clipboard`, `--clip-max-mb` | Clipboard sharing. |
| `--no-save` | Don't remember these settings. |

| Mac (`edgehop_mac.py`) | |
| --- | --- |
| `--port`, `--key` | Listening port and pairing key. The key is generated and remembered if omitted. |
| `--ctrl-as-cmd` | The PC's Ctrl acts as Command, and Win as Control. |
| `--scroll 60`, `--invert-scroll` | Pixels per wheel notch, and scroll direction. |
| `--no-clipboard`, `--clip-max-mb` | Clipboard sharing. |
| `--dry-run` | Print events instead of replaying them. Needs no permission. |

## Security

- Every connection is TLS 1.2 or newer. The Mac creates a self-signed certificate on first run (`~/.edgehop-cert.pem`, `~/.edgehop-key.pem`).
- Both sides prove they know the pairing key, and the certificate's fingerprint is mixed into that proof. A machine in the middle cannot substitute its own certificate without knowing the key.
- The pairing key is the secret to protect. It is stored in `~/.edgehop.json` on the Mac and in `%APPDATA%\EdgeHop\config.json` on the PC. Anyone who has it and can reach the Mac's port can control the Mac.
- EdgeHop is meant for a trusted home or office network. Don't expose the port to the internet.

## Limitations

- One PC controlling one Mac. The reverse direction (Mac's keyboard controlling the PC) is not implemented.
- Only the Mac's main display is used.
- Keys are mapped for a US keyboard layout. Media keys are not forwarded.
- Windows hides input from normal programs while an administrator window (Task Manager, an elevated terminal) is focused, so switching won't trigger there unless EdgeHop itself runs as administrator.
- While the Mac is being controlled, EdgeHop holds the PC's keyboard focus in an invisible window and returns it when you come back. The window you were using looks inactive meanwhile, and open menus close. This is what stops apps that grab the keyboard (Parsec, remote desktop clients, some games) from taking the Windows key.
- The Mac's login screen needs its own keyboard unless automatic login is on, because EdgeHop starts after login.

## Troubleshooting

- **"Not connected" on the PC:** check that the Mac side is running, that the IP address is still right (reserve a fixed address for the Mac in your router), and that the macOS firewall allows incoming connections for Python.
- **Cursor moves on the Mac but clicks or keys do nothing:** the Accessibility permission is missing for the app that launched EdgeHop.
- **Nothing happens at Windows sign-in:** with the Microsoft Store build of Python, keep the EdgeHop folder outside `AppData`. That Python cannot read files other programs put there and exits silently.
- **Cursor too fast or slow on the Mac:** change `--speed` on the PC.

## How it works

The Windows side installs low-level mouse and keyboard hooks. When the cursor
is pushed past the chosen edge it parks the real cursor on the edge pixel,
swallows all input, and sends it to the Mac as short text messages. The Mac
side replays them as Quartz events. Both sides call the operating system
directly through `ctypes`.

The PC opens up to four connections to the Mac, each used in one direction:
input, clipboard to the Mac, clipboard to the PC, and screen-size updates
from the Mac (so a resolution change is picked up at once).

## License

MIT. See [LICENSE](LICENSE).
