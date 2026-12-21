# Installing and upgrading

*[&larr; back to the documentation](README.md)*

hamdash keeps **your settings, your log and your board in their own
folder**, separate from the program. Installing a new version replaces the
program and leaves that folder alone, so upgrading never loses a contact, a
radio or a tile. This was tested by starting from versions 0.5, 0.8 and 1.0
and upgrading to the current one: everything came through unchanged.

Where your settings live:

| | |
|---|---|
| Windows | `%APPDATA%\hamdash` (paste that into the File Explorer address bar) |
| macOS | `~/Library/Application Support/hamdash` |
| Linux | `~/.config/hamdash` |

**To back up**, copy that folder somewhere safe. To restore, copy it back
while hamdash is closed.

Every version is on the
[releases page](https://github.com/wizzardsl/hamdash/releases/latest).
Once hamdash is installed, **Settings → Help** says when a newer one is
out, with a button that opens that page.

## Windows

### Installing

1. On the [releases page](https://github.com/wizzardsl/hamdash/releases/latest),
   under **Assets**, download **`hamdash-setup-…exe`**.
2. Open it. Windows will probably say **"Windows protected your PC"**,
   because hamdash is not signed with a paid certificate. Click
   **More info**, then **Run anyway**.
3. Click through the installer. It installs for you only, so it does not
   need an administrator. Tick **Create a desktop shortcut** if you want
   one.
4. hamdash is now in the Start menu.

### Upgrading

Download the newer **`hamdash-setup-…exe`** and run it, exactly as above.
It finds the copy you already have and replaces it: same place, same
shortcuts, and your settings untouched. If hamdash is running, the installer
closes it first.

### Uninstalling

**Settings → Apps → Installed apps → hamdash → Uninstall**. This removes the
program and keeps your settings folder, so reinstalling later picks up where
you left off. To remove everything, delete `%APPDATA%\hamdash` as well.

### Using the zip instead

Versions up to 1.3.1 have no installer, only
`hamdash-windows-x64-….zip`. To use a zip:

1. Close hamdash.
2. Delete the old hamdash folder - only the program folder, not
   `%APPDATA%\hamdash`.
3. Right-click the new zip → **Extract All…**, and extract it to the same
   place the old folder was.
4. Open `hamdash.exe` inside it.

**Do not extract a new version over the top of an old one.** Files the new
version no longer uses would be left behind. Watch for one more thing:
**Extract All** names the folder after the zip, version number included, so a
desktop shortcut made for the old folder goes on opening the old version.
Make the shortcut again after upgrading, or switch to the installer.

## macOS

1. Download **`hamdash-macos-arm64-….zip`** (Apple-silicon Macs) and
   double-click it to unzip. You get **hamdash.app**.
2. Drag **hamdash.app** into your **Applications** folder.
3. Open it. The first time, macOS stops it, because hamdash is not signed
   with a paid Apple developer certificate:
   - **macOS 15 (Sequoia) and later:** it says hamdash "was not opened".
     Click **Done**, open **System Settings → Privacy & Security**, scroll
     down to the message about hamdash and click **Open Anyway**, then
     confirm with your password.
   - **Earlier macOS:** right-click **hamdash.app → Open**, then **Open**.

   After that it opens like any other app.
4. The first time a card listens to your radio's audio, macOS asks whether
   hamdash may use the microphone - that is how it describes any sound
   input, including the radio's sound card. Allow it.

**To upgrade**, close hamdash and drag the new **hamdash.app** into
Applications, replacing the old one. Your settings are elsewhere and stay.
The new version may need the **Open Anyway** step once more.

**Versions up to 1.5.1** came as a folder with a `hamdash` program inside
rather than an app; delete that folder when you move to the app. **1.3.1
only:** that folder's program would not start, because it lost its "may
run" permission on the way through the build. Open **Terminal**, type
`chmod +x ` (with a space after it), drag the `hamdash` file onto the
Terminal window, and press Return.

## Linux

### Ubuntu, Debian and Mint

1. Download **`hamdash_…_amd64.deb`**.
2. Open it - most desktops offer to install it with their software
   centre - or in a terminal, from the folder it is in:

   ```bash
   sudo apt install ./hamdash_1.7.1_amd64.deb
   ```

   with the version you downloaded. apt fetches what it needs (WebKitGTK
   for the window, PortAudio for sound) by itself.
3. hamdash is now in your applications menu, or run `hamdash`.

**One hamdash at a time.** Clicking its icon while it is already running
shows the one that is running rather than starting a second: its window
comes to the front, or - if it is running headless - a window opens onto
it, and closing that window leaves the board running. To run it headless,
for a board you use from a browser or another room:

```bash
hamdash --server --host 0.0.0.0 --port 4444
```

and stop it with `hamdash --stop` (add `--port 4444` if another copy was
started since). `--browser` is the older name for `--server` and still
works.

It needs Ubuntu 24.04, Debian 13, Mint 22 or newer.

**A radio on a serial port** - a USB CAT cable, or flrig or rigctld
talking to one - needs your user in the `dialout` group, once:

```bash
sudo usermod -aG dialout $USER
```

then log out and back in.

**To upgrade**, install the newer `.deb` the same way. It replaces the old
version, files and all, and leaves your settings alone. **To remove it**,
`sudo apt remove hamdash`; your settings in `~/.config/hamdash` stay, as
they do on Windows.

Versions up to 1.7.0 came as a zip only.

### Any other Linux

1. Download **`hamdash-linux-x64-….zip`** and unzip it somewhere
   permanent, for example `~/hamdash`.
2. The window needs WebKitGTK, which a desktop Linux with GNOME or a GTK
   browser already has. If it is missing, hamdash still runs and opens in
   your web browser instead.
3. Run `~/hamdash/hamdash`.

**To upgrade**, close hamdash, delete the old folder, and unzip the new one
in its place.

## Going back to an older version

Install the older one the same way. Your settings folder stays. Older
versions have not been tested against a newer version's settings, so **back
up the folder first**: if anything looks wrong, close hamdash and copy the
backup back.

## Running from source

For anyone who would rather use `git` and Python (3.11 or later):

```bash
git clone https://github.com/wizzardsl/hamdash
cd hamdash
pip install -r requirements.txt
python run.py
```

To upgrade, `git pull` and `pip install -r requirements.txt` again. Your
settings are in the same folder as for the downloads, so you can switch
between the two.
