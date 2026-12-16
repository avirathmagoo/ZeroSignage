# PiSignage

A small, reliable digital-signage player for the **Raspberry Pi Zero 2 W**.
Loops images and videos on a 720p/1080p monitor, with a web page for uploading
media and a GPIO jumper to enter setup.

| Mode | When | What happens |
|---|---|---|
| **Play** (default) | Edit pin *not* grounded at boot | Plays the playlist forever. GPIO triggers can pop up specific media. |
| **Edit** | Edit pin (default **GPIO17**) connected to **GND** at boot | No playback. The screen shows the web address; you upload media and change settings from any phone or PC on the same network. |

Under the hood: Raspberry Pi OS **Lite** (no desktop) + `mpv` on the DRM/KMS display + a compact Python
program (Flask for the web UI). Idle memory use is low, so most of the 512 MB stays free for video.

---

## 1. What you need

- Raspberry Pi Zero 2 W, good **5 V / 2.5 A** power supply
- microSD card (16 GB or more; media lives on it)
- **Mini-HDMI to HDMI** cable/adapter and a monitor/TV (720p or 1080p)
- A jumper wire (female-to-female, or a switch) for edit mode. The Zero 2 W header is usually
  unsoldered, so solder a 2x20 header first, or at least pins 9 and 11.
- Wi-Fi network (2.4 GHz)

## 2. Prepare the SD card

1. Install **Raspberry Pi Imager** on your PC.
2. Choose *Raspberry Pi Zero 2 W* → **Raspberry Pi OS Lite (32-bit)** (Bookworm).
3. Click the gear / "Edit settings" and set: hostname (e.g. `signage`), username + password,
   your Wi-Fi name/password/country, and **enable SSH**.
4. Write the card, put it in the Pi, connect the monitor and power.
   The first boot takes a couple of minutes.

## 3. Install PiSignage

From your PC (replace `pi` and `signage` with your username/hostname):

```bash
scp pisignage.zip pi@signage.local:~
ssh pi@signage.local
```

On the Pi:

```bash
sudo apt install -y unzip
unzip pisignage.zip && cd pisignage
sudo ./install.sh
```

The installer installs `mpv`, Flask, Pillow, gpiozero (and `ffmpeg` for video checks), copies the program to
`/opt/pisignage`, enables the service so it **starts on every boot**, and starts it now.
Add `--no-ffprobe` to skip ffmpeg (you lose the video-format warnings in the web UI) or `--no-boot-tweaks`
to leave `cmdline.txt` untouched (the installer otherwise adds `consoleblank=0` so the screen never blanks).

With no media yet, the screen shows a "No media to play" card. That is normal.

## 4. Add your media (edit mode)

1. **Power off.** Connect **GPIO17 (pin 11)** to **GND (pin 9)** with the jumper.
2. Power on. After about a minute the monitor shows **EDIT MODE** and the address, e.g. `http://192.168.1.50`
   (also `http://signage.local`).
3. Open that address on your phone/PC (same Wi-Fi). Drag and drop images and videos.
4. Set durations, order and everything else (see below). Changes to the playlist save automatically.
5. Remove the jumper, then press **System → Start playback now** (or just reboot).

```
Header pins :
  pin 9  = GND   <-- jumper -->   pin 11 = GPIO17
```

### Playlist tab
- Plays top to bottom, then loops. Use the ▲▼ buttons to reorder, the switch to skip an item without deleting it.
- **Images**: per-item duration in seconds (blank = default from Settings).
- **Videos**: always play in full.
- 👁 shows the item on the real screen for 20 s so you can check how it looks.
- Images are automatically shrunk to your screen size on upload (saves RAM, faster transitions).
- You can also copy files into `/opt/pisignage/data/media/` yourself; they appear in the list next time edit mode runs.

### GPIO triggers tab
Tie a media file to a GPIO pin. When the pin is connected to **GND** (button, reed switch, relay contact…) the media appears on screen:

- **While grounded**: shown until the pin is released (videos loop). Playback then resumes.
- **Timed**: shown for N seconds (image) or played once (video) after a press, then playback resumes.
- If two pins are grounded, the most recent press wins; when it ends the older one comes back.
- Use **Detect**, then touch the wire to GND, and the pin is filled in for you.

Wiring: one side of the button to the GPIO, the other side to any GND pin. No resistor needed (internal pull-ups are used).

| GPIO | Pin | GPIO | Pin | GPIO | Pin |
|---|---|---|---|---|---|
| 17 *(edit)* | 11 | 22 | 15 | 12 | 32 |
| 27 | 13 | 23 | 16 | 13 | 33 |
| 4 | 7 | 24 | 18 | 19 | 35 |
| 5 | 29 | 25 | 22 | 16 | 36 |
| 6 | 31 | 26 | 37 | 20 / 21 | 38 / 40 |

GND pins: 6, 9, 14, 20, 25, 30, 34, 39.

### Settings tab
Default image time, shuffle, picture fit (fit/fill/stretch), rotation (for portrait signs), output resolution,
background colour, mute, image optimisation, edit pin, web port, and an optional **web password**.

**Resolution:** *Auto* follows the monitor's preferred mode: 720p monitors run at 1280x720, 1080p monitors at
1920x1080, and anything larger (4K) is capped at 1080p. You can force 720p or 1080p instead.

## 5. Preparing videos (important)

The Zero 2 W can hardware-decode **H.264 only, up to 1080p at 30 fps**. Anything else falls back to the CPU and will stutter.
The web UI warns you about such files. Convert on your PC before uploading:

```bash
ffmpeg -i input.mov -vf "scale=-2:'min(1080,ih)'" -c:v libx264 -profile:v high -level 4.1 \
       -pix_fmt yuv420p -r 30 -b:v 6M -c:a aac -movflags +faststart output.mp4
```

Animated GIFs aren't supported; convert them to MP4. Images: JPG, PNG, WebP, BMP.

## 6. Everyday operation

| Task | How |
|---|---|
| Change content | Jumper on → reboot → web page → jumper off → *Start playback* |
| See what it's doing | `journalctl -u pisignage -f` |
| Restart the player | `sudo systemctl restart pisignage` |
| Run manually (debug) | `sudo systemctl stop pisignage && sudo python3 /opt/pisignage/signage.py --debug` |
| Force a mode | `... signage.py --mode edit` or `--mode play` |
| Update the program | Copy the new folder over, run `sudo ./install.sh` again (media and settings are kept) |
| Uninstall | `sudo systemctl disable --now pisignage; sudo rm -rf /opt/pisignage /etc/systemd/system/pisignage.service` |

Files: program `/opt/pisignage/signage.py`, UI `/opt/pisignage/web/index.html`, settings
`/opt/pisignage/data/config.json`, media `/opt/pisignage/data/media/`.

## 7. Reliability features

- Starts automatically on boot and is restarted by systemd if it ever crashes.
- If `mpv` dies or the monitor is off at boot, the player keeps retrying and recovers when the screen appears.
  If the forced video mode isn't supported it automatically falls back to safer settings.
- Broken or unsupported files are skipped (logged), never hang the loop; stuck videos time out.
- Config is written atomically; a damaged config is set aside and defaults are used.
- Uploads check free space and are written safely (a failed upload never leaves a half file in the playlist).

## 8. Troubleshooting

| Symptom | Fix |
|---|---|
| Black screen, nothing happens | `journalctl -u pisignage -n 50`. Check the mini-HDMI cable; make sure the monitor was on, as the player retries every few seconds. |
| Edit mode doesn't start | Check the jumper really joins pin 9 and pin 11 and is firmly seated at boot. Edit mode is only checked at boot. |
| Can't open the web page | Look at the IP on the screen; phone and Pi must be on the same Wi-Fi. If `signage.local` fails, use the IP. If port 80 is taken it falls back to `:8080`. |
| Video stutters | Re-encode as in section 5 (H.264, ≤1080p, 30 fps, yuv420p). Try 720p video. Use a good power supply. |
| Videos fail with memory/allocation errors in the log | Lower the video resolution to 720p. As a last resort, try `dtoverlay=vc4-kms-v3d,cma-256` in `/boot/firmware/config.txt`. |
| No sound | HDMI audio is used. Make sure the video has an audio track and *Mute* is off. |
| Short black flash between items | Normal when mpv switches files. Image-to-image changes are the quickest. |
| Triggers do nothing | Open Triggers tab, press **Save**. The pin must go to GND (not 3.3 V). Test with **Detect**. |
| Locked out by the web password | Edit `/opt/pisignage/data/config.json`, set `"web_password": ""`, then reboot in edit mode. |

## 9. Advanced

`/opt/pisignage/data/config.json` also has `extra_mpv_args` (extra mpv command-line options, e.g.
`"--video-zoom=0.1"`). It can only be changed by editing the file, not from the web page.

**Security note:** the service runs as root (so it can always use the display and GPIO) and the web page has no encryption.
Use it only on a network you trust, and set a web password in Settings. The web page is only reachable in edit mode, so
in normal play mode the Pi serves nothing on the network.
