# Lecteur QR

A simple QR code reader for the GNOME desktop. The user interface is in French.

## Features

- **Webcam scanning** in up to Full HD, with a mirrored live preview
- **Image scanning**: open a file, paste it, or drop it onto the window
- **Visual feedback**: a green frame outlines the detected code
- **Safe links**: only `http` and `https` links can be opened, and never automatically
- **Wi-Fi codes**: save a WPA, WPA3 or open network to NetworkManager, after confirmation
  (WEP and enterprise networks are not supported)

## Requirements

- Linux with GTK 4.14+ and libadwaita 1.5+
- NetworkManager, for the Wi-Fi feature only

## Installation

On Debian or Ubuntu:

```sh
git clone https://github.com/MrSkyce/gnome-qr-reader.git
cd gnome-qr-reader
./install.sh
```

This installs the dependencies with `apt` and adds "Lecteur QR" to your applications menu.

## Usage

Launch "Lecteur QR" from the applications menu, or run the script directly:

```sh
./lecteur-qr.py               # default camera
./lecteur-qr.py /dev/video2   # another camera
```

| Shortcut | Action         |
| -------- | -------------- |
| `Ctrl+O` | Open an image  |
| `Ctrl+V` | Paste an image |

Small codes can look blurry on fixed-focus webcams. Move the code back until the image is
sharp, or take a photo with your phone and open it in the app.

## Built with

Python, GTK4, libadwaita, GStreamer and ZBar.

## License

[GPL-3.0](LICENSE)
