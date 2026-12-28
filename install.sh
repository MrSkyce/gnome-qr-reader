#!/bin/sh
set -e
cd "$(dirname "$0")"
sudo apt install python3-gi python3-gst-1.0 python3-zbar gir1.2-gtk-4.0 gir1.2-adw-1 \
  gir1.2-gst-plugins-base-1.0 gstreamer1.0-plugins-base gstreamer1.0-plugins-good
install -Dm755 lecteur-qr.py "$HOME/.local/bin/lecteur-qr"
mkdir -p "$HOME/.local/share/applications"
sed "s|@BIN@|$HOME/.local/bin/lecteur-qr|" fr.vinzelles.LecteurQR.desktop \
  > "$HOME/.local/share/applications/fr.vinzelles.LecteurQR.desktop"
echo "Installé : cherchez « Lecteur QR » dans GNOME."
