# Installing TAK Video Restreamer on a Raspberry Pi (or other Debian-based Linux)

Made for a **Raspberry Pi 4 or 5 running Raspberry Pi OS (64-bit)**, Lite or Desktop.
Also works on a Pi 3 / Zero 2 W, 32-bit Raspberry Pi OS, Debian 11+ and Ubuntu 20.04+.
Not on a Pi 1 or the original Pi Zero.
Everything runs inside Docker Engine on the Pi (installed for you); Docker Desktop is not used.

Pi tips:
- Use a good SD card (or a USB SSD) with at least 3 GB free; 16 GB or more if you record.
- Wired Ethernet is best for multicast feeds.
- The Pi passes video through without re-encoding, so several feeds are fine. The
  browser-compatibility (`_hls`) and multi-quality options re-encode video and are
  heavy on a Pi; avoid them for more than one feed at a time.

There are two ways to set up a Pi:
- **Flash the ready-made image** (recommended): build it once on the Windows PC and
  write it to SD cards with Raspberry Pi Imager. See
  [Ready-to-flash Pi image](#ready-to-flash-pi-image) below.
- **Install on a Pi that already runs Raspberry Pi OS**: see [Install](#install).

## Ready-to-flash Pi image

The image is Raspberry Pi OS Lite (64-bit) with Docker and TAK Video Restreamer
already on it. A flashed Pi needs no internet and no setup commands.

### Making the image on Windows (once per version)

Build the image on the Windows PC, in the `Program` folder inside `TAK Video Restreamer`. That folder is hidden:
in File Explorer, open `TAK Video Restreamer` and add `\Program` to the end of the address bar. You need:
- **Docker Desktop**, running with Linux containers. It is only used to run the Linux tools
  that put the image together; the Pis don't use it.
- internet access
- about 20 GB free disk space

Right-click `build-pi-image.ps1` and choose **Run with PowerShell**, or run:

```powershell
powershell -ExecutionPolicy Bypass -File .\build-pi-image.ps1
```

It builds the restreamer for the Pi's 64-bit ARM processor, downloads the latest
Raspberry Pi OS Lite (64-bit) and installs Docker and the restreamer into it. The
result is in `pi-image-output`:
- `tak-restreamer-pi-YYYYMMDD.img.xz`: the image, about 1.2 GB, plus its `.sha256` checksum file.
- `tak-restreamer-pi-YYYYMMDD.rpi-imager-manifest`: lists the image in Raspberry Pi Imager
  so Imager's customisation settings work (see below). It points to the image by its full
  path, so keep the two together; if you move them, run the script again.

Expect roughly 15–60 minutes, as ARM is emulated on the PC.

Options:
- `-Hostname tak-pi`: the default name the Pis use on the network.
- `-Base C:\path\raspios-lite-arm64.img.xz`: start from a Raspberry Pi OS image you already downloaded.
- `-Out D:\images`: where to put the finished image.

(On a Linux PC or a Pi, `sudo bash pi-image/build-pi-image.sh` in the unpacked package does the same.)

### Flashing a Pi

Raspberry Pi Imager 2.0 and newer greys out **Customisation** for images picked with
**Use custom**, so load the manifest instead. You only do this once per new image:

1. Open **Raspberry Pi Imager**, click **APP OPTIONS**, then **EDIT** next to
   **Content Repository**. Choose **Use custom file**, pick the `.rpi-imager-manifest`
   file, and click **APPLY & RESTART**.
   (To go back to the normal Raspberry Pi list later, choose **Raspberry Pi (default)** there.)
2. Choose your Pi model, then the OS **TAK Video Restreamer**, then the SD card.
3. On the **Customisation** step, set:
   - a user name and password (needed for SSH and the keyboard login)
   - the host name (give every Pi its own)
   - Wi-Fi, if used
   - the time zone
   - **SSH** turned on
4. Write the card, put it in the Pi, and power it on.

On the first start the Pi expands to fill the card and loads the restreamer, which
takes about 5 minutes. After that, open `https://<pi-address>:3000` or
`https://<hostname>.local:3000`. The browser warns about the
certificate; choose **Advanced**, then **Continue**. Sign in with `admin` / `changeme`; you'll be asked to
choose a new password and then for the upstream server. Add feeds under
**Settings** and a VPN under **VPN**.

Every flashed Pi makes its own secret key, SSH keys and HTTPS certificate on first start,
so no two units share them. On a monitor, the Pi's login screen shows the web address,
and signing in over SSH shows it too. If the page isn't up after 10 minutes, see
`/var/log/tak-restreamer-firstboot.log` on the Pi.

## Install

1. On the Windows PC, in the hidden `Program` folder, run `make-pi-package.ps1`
   (right-click > Run with PowerShell). It creates `tak-video-restreamer-linux.tar.gz`,
   about 1 MB.
2. Copy it to the Pi, for example from PowerShell (replace the address and user name):

   ```powershell
   scp .\tak-video-restreamer-linux.tar.gz pi@192.168.1.50:~
   ```

   or with a USB stick.
3. On the Pi (over SSH or in a terminal), run:

   ```bash
   tar xzf tak-video-restreamer-linux.tar.gz
   cd tak-video-restreamer
   sudo bash install.sh
   ```

   The first install takes about 5–15 minutes on a Pi (it downloads and builds the program).

4. Answer the questions. The installer asks for:
   - **Install folder** (default `/opt/tak-video-restreamer`)
   - **Web page port** (default 3000)
   - **VPN network** (default `100.96.0.0/16`), used to show the address to open
   - **Admin password**. You can skip it and set it at first sign-in instead.
   - **Video feeds**: name, multicast address:port, and network adapter. These can also be added later under Settings.
   - **Upstream server and group** for the automatic push to `rtsp://SERVER/FEEDNAME/group/GROUP`
   - **Time zone**, and whether to open firewall ports (only if `ufw` is on)

It installs Docker if needed, builds the program, starts it, and sets it to
start at boot. At the end it shows the address to open, VPN address first.

The first install needs internet access to download Docker and the program's
parts. For a machine without internet:

1. Install on a Pi that has internet, as above.
2. On it, run `sudo tak-restreamer export-image`.
3. Put the resulting `tak-video-restreamer-image.tar.gz` next to `install.sh` on the offline Pi. Docker itself must already be installed there.
   The image only works on the same kind of system: 64-bit to 64-bit, 32-bit to 32-bit.

To update to a newer version, make a new package, unpack it on the Pi, run
`sudo bash install.sh` from it, and answer "yes" to keeping the current settings.

## Connecting a VPN (VPN page)

Open the web page and choose **VPN** in the top menu. Paste one of these, then press
**Save and connect** (or use **Load from file…**):

| VPN | What to paste |
|---|---|
| WireGuard | The `.conf` file (starts with `[Interface]`) |
| OpenVPN | The `.ovpn` profile, with everything inside it (`<ca>…</ca>` sections). Add the user name and password if the VPN needs them. |
| ZeroTier | The 16-character network ID. Then approve the device (the "This device" ID shown) in ZeroTier Central. |
| Cloudflare WARP | The Zero Trust `mdm.xml` file. It must include a service token (`auth_client_id` and `auth_client_secret`) so the Pi can sign in without a browser. Needs **64-bit** Raspberry Pi OS (Cloudflare makes no 32-bit version). |

- Each one shows whether it's connected, its VPN address, and a log under **Show details**.
- It reconnects by itself and comes back after a reboot. Several can be on at once.
- For safety, lines that would run commands on the Pi are removed: WireGuard `PostUp`/`PostDown` and OpenVPN `up`/`down`/scripts/plugins. WireGuard `DNS` lines are also removed, so the Pi keeps its own DNS. The page lists anything it removed.
- If a VPN sends *all* traffic through it, the Pi stays reachable on its own local network.
- The VPN connections are made by a second, small container (`tak-video-restreamer-vpn`) that is allowed to create network adapters. The web server itself doesn't get those rights.
- Cloudflare WARP keeps its enrollment in `data/vpn/warp/`, so it stays the same device after restarts. Pasting a file for a different organization enrolls again.
- With WARP on, the Pi uses its own DNS servers, so Zero Trust DNS filtering doesn't apply to the Pi itself.

## CoT (CoT page, port 8087)

The restreamer listens for CoT (Cursor-on-Target map markers) on **port 8087**, TCP
and UDP, and forwards every message unchanged to a TAK Server. Point ATAK/WinTAK (as a
TCP server connection), drones or gateways at `<this Pi>:8087`.

### Watching CoT come in

Choose **CoT** in the top menu. Messages appear as they arrive, newest first. Press
**View** on one to see its XML next to its marker on the map. **Pause**, **Clear list**
and the filter box only change what you see; forwarding carries on. The latest 1,000
messages are kept in memory (fewer if they are very large) and are gone after a restart.

### Limiting who may send CoT

Anyone who can reach port 8087 can send CoT, and it is forwarded with your other CoT. To
accept only your own devices, open the CoT page, switch on **Only accept CoT from these
addresses** under **Who may send CoT**, and enter one on each line:

- one address: `10.1.2.3`
- a network: `10.1.2.0/24`
- a range: `10.1.2.10-10.1.2.20`

Senders that were refused are listed there with an **Add to the list** button. The limit
goes by network address, so it doesn't stop somebody who can fake one on the same network.

### Forwarding to a TAK Server, in a specific group

TAK Server decides the group from the **client certificate** the sender connects with,
not from the CoT itself. On the CoT page, under **Forward to a TAK Server**:

1. Enter the TAK Server address (leave it empty to use the same server as the video) and
   turn on **Secure connection (TLS)**. The port is usually 8089.
2. Upload the **CA certificate**: the server's truststore, e.g. `truststore-intermediate-CA.p12`.
3. Upload the **client certificate**: the `.p12` made for this restreamer's user. Enter the
   file's password with each upload. PEM files work too; `.jks` files don't.
4. Press **Save**. The line at the top says when it is connected, and as which user.

On the TAK Server, give that user the group(s) the CoT should go to, with write (IN) access.
To use another group, change the user's groups there or upload another user's certificate.

- With TLS on, CoT is never sent unencrypted. If a certificate is missing or refused, the
  page says why and up to 5,000 messages wait until the connection works.
- The server must have a certificate signed by the uploaded CA. Like ATAK, the restreamer
  does not compare the server's name with its address, unless you switch on **Check the
  server's name**. That is safer, but only works when the server's certificate contains the
  address you entered.
- Certificates and the private key are stored in `data/cot_tls/`. Passwords are not stored.
- Without TLS, CoT goes over plain TCP, usually to port 8087.
- CoT must be XML. TAK protocol (protobuf) messages are not forwarded.
- Everything received is forwarded as this certificate's user. See *Limiting who may send CoT*.

## HTTPS and the browser warning

The web page only works over `https`. A self-signed certificate is made the first time it starts.

**The browser warning.** Browsers warn about every self-signed certificate. The connection is still encrypted. Choose **Advanced**, then **Continue**, or stop the warning on a Windows computer:

1. On the web page, go to **Settings**, click **Show advanced settings** and scroll to **HTTPS and Certificates**.
2. Click **Download certificate** and copy the file to that computer.
3. Double-click it and choose **Install Certificate**, **Current User**, **Place all certificates in the following store**, **Browse**, **Trusted Root Certification Authorities**.
4. Finish, then restart the browser. Firefox may still ask once.

**If this restreamer's address changes,** open the same card, check **Addresses people use to open this page**, click **Make Self-Signed Certificate**, and install the new certificate on those computers. To use a certificate from your organization, use **Upload Custom Certificate**. The web page uses a new certificate right away.

HTTPS covers the web page only. Video sent over RTSP, SRT, RTMP or HLS on port 8888 is not affected. Encrypted RTSP is at `rtsps://<pi-address>:8555/feed-name`. SRT can be encrypted with a passphrase under **Settings**, **Show advanced settings**, **SRT Settings**; every SRT sender and viewer then needs it.

## Day to day

```bash
tak-restreamer status          # is it running?
tak-restreamer logs            # live log (Ctrl+C to leave)
tak-restreamer restart | stop | start
tak-restreamer url             # addresses to open
tak-restreamer update          # after copying a newer version into the install folder
tak-restreamer reset-password  # forgot the password: back to admin / changeme, then choose a new one
tak-restreamer uninstall
```

To change settings, run `sudo bash install.sh` again. Say "no" to keeping
the current settings to answer the questions again.

## Where things are

| Path (in the install folder) | What |
|---|---|
| `.env` | Port, time zone, VPN network, session secret |
| `config/mediaMTX.yml` | Video server settings and the feed list (Settings edits this) |
| `data/` | Password, push outputs, upstream server, settings, logs |
| `data/streams/` | Recordings |
| `data/certs/` | RTSPS certificate (self-signed on first start) |
| `data/vpn/` | Saved VPN configurations (readable by root only) and their status |

## Differences from the Windows version

- There is no tray icon or **Stop app** button. Use `tak-restreamer stop`.
- The container uses the host's network directly (needed for multicast). It uses ports
  3000 (or your choice), 8554, 8555, 8888, 8890/udp, 1935 and 8087 (CoT) on the machine
  itself. The video server's control API (8889) only listens on 127.0.0.1.
- Network adapters have Linux names (`eth0`, `ens18`, `wlan0`, ...).
