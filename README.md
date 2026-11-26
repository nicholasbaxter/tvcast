<div align="center">

<img src="docs/icon.png" width="128" alt="tvcast icon">

# tvcast

**Play videos from your Mac on your TV, no AirPlay needed.**<br>
One Python file. Standard library only. No transcoding. No media server.

[**⬇ Download tvcast.dmg**](https://github.com/nicholasbaxter/tvcast/releases/latest/download/tvcast.dmg) &nbsp;·&nbsp; macOS 11+ &nbsp;·&nbsp; Apple Silicon & Intel &nbsp;·&nbsp; MIT

</div>

---

My Hisense TV doesn't support AirPlay, so I built a Mac app to send videos to it.

Like most smart TVs from the last decade, it does speak **DLNA/UPnP**, an old and widely supported (if clunky) protocol for telling a TV to play a URL. The usual ways to use it are a media server that wants to index your whole library, or an app built around someone else's ecosystem. I wanted something simpler: drop a file on an icon and have it play on the TV a second later, at full quality, with my Mac's fans staying quiet.

tvcast is that tool. It's a single ~1,700-line Python file with no dependencies. It finds the TV, serves the file over HTTP and drives playback with hand-written SOAP calls. A small AppleScript applet makes it behave like a normal Mac app.

## What it does

- **Drag and drop to play.** Drop a video on the Dock icon or the browser page and it plays on the TV. Drop several videos, or a folder, and the rest go into an _Up next_ queue, sorted in natural order (`E2` before `E10`).
- **Remembers where you stopped.** Positions are saved as you watch. Reopen a video and you're asked whether to resume. _Continue watching_ lists recent videos.
- **A real control page.** Browse folders and external drives, with thumbnails and running times (if `ffmpeg` is installed), plus play/pause, seek, volume and the queue. Light and dark mode.
- **Wakes the TV.** If the TV is in standby, the _Wake TV_ button sends a Wake-on-LAN packet to the MAC addresses the TV advertises about itself.
- **Works from the terminal too.** `python3 tvcast.py movie.mkv` casts straight away. Space, the arrow keys, `s` and `q` control playback from the terminal.

**What it isn't:** screen mirroring. tvcast sends video _files_ that are on your Mac. It doesn't stream your desktop or apps like Netflix.

## Install

1. [Download `tvcast.dmg`](https://github.com/nicholasbaxter/tvcast/releases/latest/download/tvcast.dmg), open it and drag **tvcast** into **Applications**.
2. **First launch:** the app is open source and not notarized by Apple, so macOS blocks it the first time. Open it once, click **Done**, then go to **System Settings → Privacy & Security** and click **Open Anyway**. You only have to do this once.
   <sub>Prefer the terminal? `xattr -dr com.apple.quarantine /Applications/tvcast.app`</sub>
3. When macOS asks whether tvcast may **find devices on your local network**, click **Allow**. tvcast can't find the TV without this.

**Requirements:** macOS 11 or later, with a `python3` installed: Homebrew's, or Apple's from the Command Line Tools (`xcode-select --install`). `ffmpeg` is optional (`brew install ffmpeg`) and adds thumbnails and running times.

Your Mac and TV need to be on the same network. Guest Wi-Fi and networks with "client isolation" turned on block discovery.

## Usage

| Do this                                    | What happens                                                                   |
| ------------------------------------------ | ------------------------------------------------------------------------------ |
| Open tvcast                                | Starts in the background and opens the control page at `http://127.0.0.1:8099` |
| Drop videos or a folder on the Dock icon   | The first video plays and the rest are queued                                  |
| _Open With → tvcast_ in Finder             | Same as dropping                                                               |
| Quit from the Dock, or press ⏻ on the page | Stops playback, saves your place and shuts down                                |

From the terminal:

```sh
python3 tvcast.py                 # control page, browsing ~/Movies
python3 tvcast.py ~/Videos        # control page, browsing that folder
python3 tvcast.py movie.mp4       # cast now (resumes if you've watched part of it)
python3 tvcast.py --list          # list every DLNA renderer on the network
python3 tvcast.py --tv bedroom    # choose a TV by part of its name, or by IP address
```

## How it works

```mermaid
sequenceDiagram
    autonumber
    participant M as tvcast (Mac)
    participant T as TV (DLNA renderer)
    M->>T: SSDP M-SEARCH (UDP multicast 239.255.255.250:1900)
    T-->>M: LOCATION: http://tv/description.xml
    M->>T: GET description.xml → control URLs for AVTransport & RenderingControl
    M->>T: SOAP SetAVTransportURI(http://mac:8099/media/<token>/file.mkv, DIDL-Lite)
    M->>T: SOAP Play
    T->>M: GET /media/<token>/file.mkv  (Range: bytes=…)
    M-->>T: 206 Partial Content, streamed in 512 KB chunks
    loop every few seconds
        M->>T: GetTransportInfo / GetPositionInfo / GetVolume
    end
```

**Discovery.** tvcast sends a UDP multicast `M-SEARCH` for `urn:schemas-upnp-org:device:MediaRenderer:1`. It reads each device description that comes back, keeps only devices that have an `AVTransport` service, and lists TVs first. Devices are identified by their UDN rather than their IP address, so a TV that gets a new DHCP lease stays selected.

**Control.** SOAP envelopes are built by hand and sent with `urllib`. There's no UPnP library. The `SetAVTransportURI` call carries a DIDL-Lite metadata block with DLNA `protocolInfo` flags and the video's size and duration. Some renderers won't start, or won't let you seek, without these.

**Serving.** A `ThreadingHTTPServer` serves the file with full support for HTTP `Range` requests (`206`/`416`). That support is what makes seeking work, because the TV seeks by asking for byte ranges. Responses include the `transferMode.dlna.org` and `contentFeatures.dlna.org` headers that DLNA clients expect.

**No transcoding.** The TV decodes the original file, so quality is never reduced and the Mac does almost no work. The trade-off is that the TV must support the codec. See [Troubleshooting](#troubleshooting).

**State.** Playback is followed by polling the TV. Resume positions are written to `~/Library/Application Support/tvcast/state.json`. Writes are atomic (temp file + `rename`), and each instance merges only the entries it changed, so two copies running at once don't overwrite each other's progress. A video counts as finished once you're within the last 5% of it (capped at 45 s), and its saved position is then cleared.

**Finding dropped files.** Browsers never reveal the path of a file dropped on a page. The page sends the file's name, size and modification time instead, and the server finds the file with Spotlight (`mdfind`). If Spotlight doesn't find it, a limited search of the usual folders and mounted drives runs instead. Only if both fail does the browser upload a temporary copy.

**The Mac app** is an AppleScript applet with no Xcode project, built by [`build_app.sh`](build_app.sh). It looks after the Python process: it starts the server if it isn't running, sends dropped files to it with `curl`, and quits itself when the server goes away.

### Hisense quirks it works around

Most of the work was not the protocol itself but how real TVs behave:

- **`Play` straight after `SetAVTransportURI` is often rejected.** tvcast sends `Stop` first, then retries `Play` with a short pause between attempts.
- **The network goes quiet in standby.** SOAP calls retry on socket errors before reporting the TV as asleep. After repeated failures, tvcast searches the network again in the background.
- **Seeking before playback starts is ignored.** To resume, tvcast waits until the transport state is `PLAYING` and only then seeks. It tries `REL_TIME` first and falls back to `ABS_TIME`.
- **The TV still reports the old position after `Stop`.** tvcast ignores it, so a stale position can't overwrite your saved place.
- **Other apps can take over the TV.** tvcast compares the `dc:title` the TV reports with what it sent. If they differ, it stops tracking rather than saving someone else's position as yours.
- **Hisense lists its MAC addresses in `modelDescription`.** That's what makes Wake-on-LAN possible without any setup.

## Security model

tvcast runs an HTTP server on your network, so here is exactly what it exposes:

- **The control page and API answer only this Mac.** Requests must come from a loopback address _and_ carry a loopback `Host` header. Checking the `Host` header blocks DNS-rebinding attacks.
- **Other websites can't drive it.** A page open in your browser also connects from this Mac, so API requests whose `Origin` or `Sec-Fetch-Site` header says they came from another site are refused. That means a site you visit can't change the volume, stop playback, quit tvcast or cast files from your disk.
- **The TV can only reach `/media/<token>/…`.** Each cast gets a new random 72-bit token, mapped to the one file you chose, and the previous token stops working. Nothing else on your disk can be listed or fetched over the network.
- **Media is served over plain HTTP,** because DLNA renderers don't support TLS. While a video is playing, anyone on your network who has its token URL can download that file.
- **No telemetry and no internet access.** All traffic stays between your Mac and devices on your local network.

## Compatibility

Built and tested on **Hisense VIDAA** TVs. Nothing in it is Hisense-specific apart from Wake-on-LAN, so it should work with any UPnP `MediaRenderer` that implements `AVTransport`. That includes many LG, Samsung, Sony and Philips TVs, as well as Kodi acting as a renderer. Run `python3 tvcast.py --list` to see what's on your network. If you get it working on another TV, please open an issue or PR so it can be added here.

## Troubleshooting

**"No TV found."** Check that the TV is on and on the same network and subnet as the Mac. Make sure **System Settings → Privacy & Security → Local Network** allows tvcast (or your terminal app, if you run the script directly). VPNs and guest networks commonly block multicast.

**The TV says the format isn't supported.** If the TV supports the codec but not the container, remuxing is lossless and takes seconds:

```sh
ffmpeg -i in.mkv -c copy out.mp4
```

If the codec itself isn't supported, re-encode it to H.264/AAC:

```sh
ffmpeg -i in.mkv -c:v libx264 -crf 18 -c:a aac out.mp4
```

**Logs.** When started from the app, tvcast logs to `~/Library/Logs/tvcast.log`. Add `--verbose` to log every HTTP request, including the TV's range requests.

## Building from source

```sh
git clone https://github.com/nicholasbaxter/tvcast.git && cd tvcast
python3 tvcast.py          # run it directly, no build step
./build_app.sh             # build tvcast.app
./make_dmg.sh              # build tvcast.app and package dist/tvcast.dmg
```

Everything uses tools that ship with macOS: `osacompile`, `plutil`, `codesign`, `hdiutil`. The Xcode Command Line Tools add `vtool`, which the build uses to lower the applet's minimum macOS version. The icon is drawn by a [pure-Python rasterizer](app/make_icon.py) that writes the PNG by hand with `zlib`.

To ship a build that opens with no Gatekeeper warning, sign it with a Developer ID and notarize it:

```sh
SIGN_IDENTITY="Developer ID Application: Your Name (TEAMID)" \
NOTARY_PROFILE=your-notarytool-profile \
./make_dmg.sh
```

| Path                                                   | What it is                                                                                                      |
| ------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------- |
| [`tvcast.py`](tvcast.py)                               | The whole program: discovery, SOAP control, HTTP media server, resume state, the embedded control page, the CLI |
| [`app/launcher.applescript`](app/launcher.applescript) | The Mac app: supervises the server, handles dropped files and Dock quit                                         |
| [`app/make_icon.py`](app/make_icon.py)                 | Draws the icon using only the standard library                                                                  |
| [`build_app.sh`](build_app.sh)                         | Builds `tvcast.app`                                                                                             |
| [`make_dmg.sh`](make_dmg.sh)                           | Builds and packages `dist/tvcast.dmg`, optionally signed and notarized                                          |

### Design choices

- **One file, standard library only.** You can read the whole thing in one sitting and run it on the `python3` that comes with Apple's Command Line Tools. There's no virtualenv and nothing to keep updated.
- **The UI is a web page served by the same process.** There's no Electron and no front-end build step. The page is about 650 lines of HTML, CSS and JavaScript embedded in `tvcast.py`.
- **Polling, not UPnP event subscriptions.** `GENA` subscriptions would mean running a callback server, and many TVs implement them unreliably. Polling every few seconds is simple, survives the TV dropping off the network, and costs almost nothing.

## License

[MIT](LICENSE) © 2026 Nick Baxter
