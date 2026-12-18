# PiSignage

A small, reliable digital-signage player for the **Raspberry Pi Zero 2 W**.
It loops images, videos and text slides on a 720p/1080p monitor. A web page (shown only in "edit mode")
handles uploads and setup, and GPIO buttons can skip, pause, switch playlists, show specific media or power the Pi off.

| Mode | When | What happens |
|---|---|---|
| **Play** (default) | Edit pin *not* grounded at boot | Plays the active playlist forever. GPIO buttons work. |
| **Edit** | Edit pin (default **GPIO17**) connected to **GND** at boot | No playback. The screen shows the web address; you manage everything from a phone or PC. If no Wi-Fi is found, the Pi opens its own setup hotspot. |

Under the hood: Raspberry Pi OS **Lite** (no desktop) + `mpv` on the DRM/KMS display + a compact Python
program (Flask for the web UI).

---

## 1. What you need
- Raspberry Pi Zero 2 W with a **5 V / 2.5 A** power supply, microSD card (16 GB+)
- **Mini-HDMI to HDMI** cable/adapter and a monitor/TV (720p or 1080p)
- Header pins soldered on (the Zero 2 W usually ships without them)
- Jumper wire for edit mode; momentary push buttons for the power button / triggers (optional)
- Wi-Fi network (2.4 GHz)

## 2. Prepare the SD card
1. **Raspberry Pi Imager** → *Raspberry Pi Zero 2 W* → **Raspberry Pi OS Lite (32-bit)**.
2. In "Edit settings" set hostname (e.g. `signage`), username/password, Wi-Fi and country, and **enable SSH**.
3. Write the card, boot the Pi with the monitor connected (first boot takes a few minutes).

## 3. Install
```bash
ssh YOURUSER@signage.local
sudo apt update && sudo apt install -y git
git clone https://github.com/avirathmagoo/ZeroSignage
cd ZeroSignage
sudo bash install.sh
```
The installer adds mpv, Flask, Pillow, gpiozero (and ffmpeg for video checks) **without** desktop extras, copies the
program to `/opt/pisignage`, enables the hardware watchdog, and starts the service (it starts on every boot).
Options: `--no-ffprobe`, `--no-boot-tweaks`, `--no-watchdog`.
Your media and settings in `/opt/pisignage/data` are never touched by re-running it.

## 4. Edit mode: add media
1. Power off. Connect **GPIO17 (pin 11)** to **GND (pin 9)** with the jumper. Power on.
2. After about a minute the monitor shows **EDIT MODE** and the address (e.g. `http://192.168.1.50`).
3. Open it on a phone/PC on the same Wi-Fi, upload files, set up playlists and buttons.
4. Remove the jumper, then **System → Start playback now** (or reboot).

### No Wi-Fi? Setup hotspot
If edit mode can't join a network within ~45 s, the Pi creates its own Wi-Fi (default name `PiSignage-Setup`;
the password is generated for you and **shown on the monitor**). Join it with your phone, open
`http://10.42.0.1/wifi`, pick your Wi-Fi, type its password and press **Connect**. The hotspot then switches off;
reconnect your phone to your normal Wi-Fi and open the address now shown on the monitor. If the password was wrong
the hotspot comes back after about a minute. (You can also upload media over the hotspot at `http://10.42.0.1`.)
The hotspot only ever runs in edit mode; in play mode the Pi never opens a network.

### Playlists tab
- Create several playlists (**+ New**, Rename, Delete). The one marked *active* plays at boot.
- **Upload** files by drag and drop; they join the playlist you are viewing. All files live in one shared **media library**
  (bottom of the page), so one file can be in several playlists. ✕ removes an item from a playlist only; **Clear playlist** empties the
  current playlist (files stay). In the **Media library** you can tick files and press **Delete selected**, or use **Delete ALL files**
  (you must type DELETE to confirm). Deleting a file removes it from every playlist and trigger; text slides are not files and are kept.
- **Images**: per-item duration (blank = default). **Videos**: play them **N times** and/or tick **Mute**. Each switch has its own text label; **Enabled** unticks an item to skip it without deleting it.
- **Text slides**: *+ Text slide*, type an announcement and pick colours. The text is auto-sized to fill the screen.
- ▲▼ reorder, the switch skips an item without deleting it, 👁 previews on the real monitor for 20 s.
- Changes to playlists save automatically.

### GPIO triggers tab
Connect a button between a GPIO and any GND pin (no resistor needed). For each pin choose what happens when it is grounded:

| Action | Behaviour |
|---|---|
| **Show media** | Plays a specific image/video. *While grounded*: stays until you release (videos loop). *Timed*: image for N seconds / video once. Playback then resumes. |
| **Next item** / **Previous item** | Skips through the playlist (a video is cut short). |
| **Pause / resume** | Freezes the slideshow on the current item (also pauses a video). Next/Previous still work while paused for manual browsing. |
| **Switch playlist** | Makes another playlist the one that plays (until the next reboot). |

Use **Detect**, then touch the wire to GND, to fill in the pin for you.

### Power button (always on in both modes)
Wire a push button between **GPIO3 (pin 5)** and **GND (pin 6)**.
**Hold it for 3 seconds** to shut the Pi down: the screen shows "Hold to power off… 3, 2, 1", then "Shutting down…
safe to unplug when the green LED stops blinking". Releasing early cancels. On GPIO3, a **short press switches a
shut-down Pi back on** (a built-in Raspberry Pi feature). The pin and hold time are in Settings (applied on next boot;
another pin works too, but then it can't power the Pi on again).

### Settings tab
Default image time, shuffle, fit/fill/stretch, rotation, resolution (auto follows the monitor, max 1080p), background colour,
mute, image optimisation, edit pin, power button, hotspot name/password, web port, and an optional **web password**.

## 5. Header wiring
```
 pin 5  = GPIO3  \  power button (hold = off, tap = on)
 pin 6  = GND    /
 pin 9  = GND    \  edit-mode jumper (connected at boot = edit mode)
 pin 11 = GPIO17 /
 triggers: GPIO27 = pin 13, GPIO22 = 15, GPIO23 = 16, GPIO24 = 18, GPIO25 = 22, GPIO5 = 29, GPIO6 = 31,
           GPIO12 = 32, GPIO13 = 33, GPIO19 = 35, GPIO16 = 36, GPIO26 = 37, GPIO20 = 38, GPIO21 = 40
 GND pins: 6, 9, 14, 20, 25, 30, 34, 39
```

## 6. Preparing videos
The Zero 2 W hardware-decodes **H.264 only, up to 1080p at 30 fps**. Anything else uses the CPU and may stutter.
The web UI warns you per file. Convert on your PC before uploading:
```bash
ffmpeg -i input.mov -vf "scale=-2:'min(1080,ih)'" -c:v libx264 -profile:v high -level 4.1 \
       -pix_fmt yuv420p -r 30 -b:v 6M -c:a aac -movflags +faststart output.mp4
```
Animated GIFs aren't supported (convert to MP4). Images: JPG, PNG, WebP, BMP.

## 7. Everyday use
| Task | How |
|---|---|
| Change content | Jumper on → reboot → web page → jumper off → *Start playback* |
| Live log | `journalctl -u pisignage -f` |
| Restart the player | `sudo systemctl restart pisignage` |
| Debug run | `sudo systemctl stop pisignage && sudo python3 /opt/pisignage/signage.py --debug` |
| Force a mode | `... signage.py --mode edit` or `--mode play` |
| Update | `cd ~/ZeroSignage && git pull && sudo bash install.sh` |
| Uninstall | `sudo systemctl disable --now pisignage; sudo rm -rf /opt/pisignage /etc/systemd/system/pisignage.service /etc/systemd/system.conf.d/10-pisignage-watchdog.conf` |

Files: program `/opt/pisignage/signage.py`, UI `/opt/pisignage/web/`, settings `/opt/pisignage/data/config.json`, media `/opt/pisignage/data/media/`.

## 8. Reliability
- Starts on boot; systemd restarts it if it crashes.
- **Watchdogs**: the program reports to systemd every few seconds (restarted if it hangs), and the Pi's **hardware watchdog**
  reboots the whole board if the system freezes.
- If `mpv` dies or the monitor is off at boot it keeps retrying; unsupported display modes fall back automatically.
- Broken files are skipped, stuck videos time out; config is written atomically (a damaged config is set aside).
- Upgrading from an older version keeps your playlist (it becomes the playlist "Main").

## 9. Troubleshooting
| Symptom | Fix |
|---|---|
| Black screen / login prompt stays | `journalctl -u pisignage -n 50 -l` and `cat /run/pisignage/mpv.log` (mpv's real error is logged there). Check the mini-HDMI cable. |
| Edit mode doesn't start | The jumper is only checked at boot; check it joins pins 9 and 11. |
| Can't open the web page | Use the IP shown on screen; phone and Pi on the same Wi-Fi. No Wi-Fi at all → use the setup hotspot. |
| Video stutters | Re-encode as in section 6; try 720p; use a good power supply. |
| Power button does nothing | Needs a *momentary* button between pin 5 and pin 6; check `journalctl -u pisignage` for "power button on GPIO 3". |
| Trigger does nothing | Press **Save** in the triggers tab (it only saves when you press the button); the pin must go to GND. |
| Hotspot never appears | Needs NetworkManager (`nmcli`); it only starts in edit mode, 45 s after boot with no Wi-Fi. |
| Locked out by the web password | Set `"web_password": ""` in `/opt/pisignage/data/config.json`, then boot in edit mode. |
| Short black flash between items | Normal when mpv switches files. |

## 10. Advanced / security
`config.json` also has `extra_mpv_args` (extra mpv options, file-edit only). The service runs as root and the web page is
unencrypted: use it on a trusted network and set a web password. The page only exists in edit mode; in play mode the Pi serves nothing.
