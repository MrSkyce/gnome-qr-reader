#!/usr/bin/python3
"""Lecteur de QR codes par la webcam ou depuis une image (GTK4, libadwaita, GStreamer, ZBar)."""
import re
import sys
from typing import NamedTuple
from urllib.parse import urlparse

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gst", "1.0")
from gi.repository import (Adw, Gdk, GdkPixbuf, Gio, GLib, GObject, Graphene, Gsk,
                           Gst, Gtk)
import zbar

ANALYSE_L, ANALYSE_H = 1920, 1080
# La détection porte sur l'image non inversée, l'aperçu est en miroir.
# Sans format imposé, v4l2src se contente souvent de 640x480 : on demande la HD
# en MJPEG, avec repli sur ce que la caméra sait fournir.
PIPELINE = (
    "{source} ! capsfilter caps=\"image/jpeg,width=1920,height=1080;"
    "image/jpeg,width=1280,height=720;image/jpeg;video/x-raw\" "
    "! decodebin ! videoconvert ! tee name=t "
    "t. ! queue leaky=downstream max-size-buffers=1 ! videoflip method=horizontal-flip "
    "! videoconvert ! video/x-raw,format=RGBA "
    "! appsink name=apercu drop=true max-buffers=1 sync=false "
    "t. ! queue leaky=downstream max-size-buffers=1 ! videoscale add-borders=true "
    f"! videoconvert ! video/x-raw,format=GRAY8,width={ANALYSE_L},height={ANALYSE_H},"
    "pixel-aspect-ratio=1/1 "
    "! appsink name=analyse drop=true max-buffers=1 sync=false"
)
INVITE = "Présentez un QR code devant la caméra, ou ouvrez, collez ou déposez une image"
COTE_MAX = 4096  # au-delà, une image est réduite avant l'analyse
MARGE = 40       # ZBar a besoin de blanc autour du code, absent des captures rognées


def aplatir(pixbuf, echelle, marge=0):
    """Copie à l'échelle sur fond blanc : supprime la transparence, ajoute une marge."""
    w = max(1, round(pixbuf.get_width() * echelle))
    h = max(1, round(pixbuf.get_height() * echelle))
    fond = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8,
                                w + 2 * marge, h + 2 * marge)
    fond.fill(0xFFFFFFFF)
    pixbuf.composite(fond, marge, marge, w, h, marge, marge,
                     w / pixbuf.get_width(), h / pixbuf.get_height(),
                     GdkPixbuf.InterpType.BILINEAR, 255)
    return fond


def texture_de(pixbuf):
    """Texture d'un pixbuf sans transparence."""
    return Gdk.MemoryTexture.new(pixbuf.get_width(), pixbuf.get_height(),
                                 Gdk.MemoryFormat.R8G8B8,
                                 pixbuf.read_pixel_bytes(), pixbuf.get_rowstride())


def gris_de(texture):
    """Octets de l'image en niveaux de gris, sans bourrage en fin de ligne."""
    w, h = texture.get_width(), texture.get_height()
    lecteur = Gdk.TextureDownloader.new(texture)
    lecteur.set_format(Gdk.MemoryFormat.G8)
    octets, pas = lecteur.download_bytes()
    data = octets.get_data()
    if pas != w:
        data = b"".join(data[y * pas:y * pas + w] for y in range(h))
    return w, h, data


class Wifi(NamedTuple):
    nom: str
    securite: str  # "wpa-psk", "sae" ou "" (réseau ouvert)
    mot_de_passe: str
    masque: bool


def lire_wifi(texte):
    """Réseau décrit par « WIFI:T:WPA;S:nom;P:secret;; », ou None (WEP et entreprise exclus)."""
    if texte[:5].upper() != "WIFI:":
        return None
    champs = {}
    # Un « \ » protège le caractère qui le suit, y compris « ; ».
    for champ in re.findall(r"(?:\\.|[^;\\])+", texte[5:], re.DOTALL):
        cle, _, valeur = champ.partition(":")
        champs.setdefault(cle.strip().upper(),
                          re.sub(r"\\(.)", r"\1", valeur, flags=re.DOTALL))
    nom, secret = champs.get("S", ""), champs.get("P", "")
    genre = champs.get("T", "").upper() or ("WPA" if secret else "NOPASS")
    if genre == "NOPASS":
        securite, secret = "", ""
    elif genre in ("SAE", "WPA3"):
        securite = "sae"
    elif genre in ("WPA", "WPA2", "WPA/WPA2"):
        securite = "wpa-psk"
    else:
        return None
    if not nom or (securite and not secret):
        return None
    return Wifi(nom, securite, secret, champs.get("H", "").lower() == "true")


def lisible(nom):
    """Nom de réseau affichable : un nom piégé ne doit pas maquiller la confirmation."""
    return "".join(c if c.isprintable() else "\ufffd" for c in nom)


class NetworkManager:
    """Le strict nécessaire de NetworkManager, par D-Bus."""
    NOM = "org.freedesktop.NetworkManager"
    REGLAGES = "/org/freedesktop/NetworkManager/Settings"

    def __init__(self):
        self.bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)

    def lire(self, chemin, interface, methode):
        return self.bus.call_sync(self.NOM, chemin, interface, methode, None, None,
                                  Gio.DBusCallFlags.NONE, 3000, None).unpack()[0]

    def connait(self, nom):
        for chemin in self.lire(self.REGLAGES, self.NOM + ".Settings", "ListConnections"):
            try:
                reglages = self.lire(chemin, self.NOM + ".Settings.Connection", "GetSettings")
            except GLib.Error:
                continue  # supprimé entre-temps, ou réservé à un autre compte
            if bytes(reglages.get("802-11-wireless", {}).get("ssid", [])) == nom.encode():
                return True
        return False

    @staticmethod
    def reglages(wifi):
        r = {
            "connection": {"id": GLib.Variant("s", lisible(wifi.nom)),
                           "type": GLib.Variant("s", "802-11-wireless")},
            "802-11-wireless": {"ssid": GLib.Variant("ay", wifi.nom.encode()),
                                "mode": GLib.Variant("s", "infrastructure"),
                                "hidden": GLib.Variant("b", wifi.masque)},
            "ipv4": {"method": GLib.Variant("s", "auto")},
            "ipv6": {"method": GLib.Variant("s", "auto")},
        }
        if wifi.securite:
            r["802-11-wireless-security"] = {
                "key-mgmt": GLib.Variant("s", wifi.securite),
                "psk": GLib.Variant("s", wifi.mot_de_passe)}
        return r

    def ajouter(self, wifi, fini):
        """Enregistre le réseau, puis appelle fini(None) ou fini(message d'erreur)."""
        def reponse(bus, res):
            try:
                bus.call_finish(res)
            except GLib.Error as e:
                fini(re.sub(r"^GDBus\.Error:\S+: ", "", e.message))
            else:
                fini(None)
        # Sans limite de temps : le système peut demander un mot de passe.
        self.bus.call(self.NOM, self.REGLAGES, self.NOM + ".Settings", "AddConnection",
                      GLib.Variant("(a{sa{sv}})", (self.reglages(wifi),)), None,
                      Gio.DBusCallFlags.ALLOW_INTERACTIVE_AUTHORIZATION,
                      GLib.MAXINT, None, reponse)


class Apercu(Gtk.Widget):
    """Image centrée, avec un cadre autour du QR code détecté."""

    def __init__(self):
        super().__init__(hexpand=True, vexpand=True, overflow=Gtk.Overflow.HIDDEN)
        self.texture = None
        self.coins = None  # en pixels de la texture

    def montrer(self, texture):
        self.texture = texture
        self.queue_draw()

    def encadrer(self, coins):
        if coins != self.coins:
            self.coins = coins
            self.queue_draw()

    def do_snapshot(self, snapshot):
        if self.texture is None:
            return
        w, h = self.texture.get_width(), self.texture.get_height()
        e = min(self.get_width() / w, self.get_height() / h)
        dx, dy = (self.get_width() - w * e) / 2, (self.get_height() - h * e) / 2
        snapshot.append_texture(self.texture, Graphene.Rect().init(dx, dy, w * e, h * e))
        if not self.coins:
            return
        trace = Gsk.PathBuilder.new()
        for i, (x, y) in enumerate(self.coins):
            (trace.line_to if i else trace.move_to)(dx + x * e, dy + y * e)
        trace.close()
        trait = Gsk.Stroke.new(4)
        trait.set_line_join(Gsk.LineJoin.ROUND)
        vert = Gdk.RGBA()
        vert.parse("#33d17a")
        snapshot.append_stroke(trace.to_path(), trait, vert)


class Fenetre(Adw.ApplicationWindow):
    def __init__(self, app, source):
        super().__init__(application=app, title="Lecteur QR",
                         default_width=640, default_height=640)
        self.source = source
        self.texte = None
        self.wifi = None
        self.pipeline = None
        self.timers = []
        self.scanner = zbar.ImageScanner()
        self.scanner.parse_config("disable")
        self.scanner.parse_config("qrcode.enable")

        self.apercu = Apercu()
        self.label = Gtk.Label(label=INVITE,
                               wrap=True, wrap_mode=2, selectable=True,
                               lines=6, ellipsize=3, max_width_chars=50)
        self.copier = Gtk.Button(label="Copier", sensitive=False)
        self.copier.connect("clicked", self.on_copier)
        # « Ouvrir le lien », ou « Ajouter le réseau » pour un code Wi-Fi.
        self.agir = Gtk.Button(label="Ouvrir le lien", sensitive=False,
                               css_classes=["suggested-action"])
        self.agir.connect("clicked", self.on_agir)

        boutons = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER)
        boutons.append(self.copier)
        boutons.append(self.agir)
        bas = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=12, margin_bottom=12,
                      margin_start=12, margin_end=12)
        bas.append(self.label)
        bas.append(boutons)

        barre = Adw.HeaderBar()
        barre.pack_start(Gtk.Button(icon_name="document-open-symbolic",
                                    tooltip_text="Ouvrir une image (Ctrl+O)",
                                    action_name="win.ouvrir-image"))
        self.retour = Gtk.Button(label="Caméra", visible=False,
                                 tooltip_text="Revenir à la caméra")
        self.retour.connect("clicked", lambda _: self.demarrer_camera())
        barre.pack_start(self.retour)

        self.toasts = Adw.ToastOverlay(child=self.apercu)
        vue = Adw.ToolbarView(content=self.toasts)
        vue.add_top_bar(barre)
        vue.add_bottom_bar(bas)
        self.set_content(vue)

        for nom, methode in (("ouvrir-image", self.on_ouvrir_image),
                             ("coller", self.on_coller)):
            action = Gio.SimpleAction.new(nom, None)
            action.connect("activate", methode)
            self.add_action(action)
        depot = Gtk.DropTarget.new(GObject.TYPE_NONE, Gdk.DragAction.COPY)
        depot.set_gtypes([Gdk.FileList, Gdk.Texture])
        depot.connect("drop", self.on_depot)
        self.add_controller(depot)

        self.connect("close-request", self.on_fermer)
        self.demarrer_camera()

    # --- Caméra

    def demarrer_camera(self):
        self.arreter_camera()
        self.effacer(INVITE)
        self.apercu.montrer(None)
        self.toasts.set_child(self.apercu)
        self.retour.set_visible(False)
        self.manques = 0
        # Recréé à chaque fois : decodebin ne se relie qu'une fois.
        self.pipeline = Gst.parse_launch(PIPELINE.format(source=self.source))
        self.sortie_apercu = self.pipeline.get_by_name("apercu")
        self.sortie_analyse = self.pipeline.get_by_name("analyse")
        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message::error", self.on_erreur)
        self.pipeline.set_state(Gst.State.PLAYING)
        self.timers = [GLib.timeout_add(33, self.maj_apercu),
                       GLib.timeout_add(150, self.lire_code)]

    def arreter_camera(self):
        for t in self.timers:
            GLib.source_remove(t)
        self.timers = []
        if self.pipeline:
            self.pipeline.get_bus().remove_signal_watch()
            self.pipeline.set_state(Gst.State.NULL)
            self.pipeline = None

    @staticmethod
    def image_de(sink):
        sample = sink.emit("try-pull-sample", 0)
        if sample is None:
            return None
        s = sample.get_caps().get_structure(0)
        buf = sample.get_buffer()
        return (s.get_value("width"), s.get_value("height"),
                buf.extract_dup(0, buf.get_size()))

    def maj_apercu(self):
        img = self.image_de(self.sortie_apercu)
        if img:
            w, h, data = img
            self.apercu.montrer(Gdk.MemoryTexture.new(
                w, h, Gdk.MemoryFormat.R8G8B8A8, GLib.Bytes.new(data), w * 4))
        return GLib.SOURCE_CONTINUE

    def lire_code(self):
        img = self.image_de(self.sortie_analyse)
        if img:
            code = self.detecter(*img)
            if code:
                texte, coins = code
                self.manques = 0
                self.apercu.encadrer(self.vers_apercu(coins))
                if texte != self.texte:
                    self.afficher(texte)
            else:
                # Quelques échecs tolérés, sinon le cadre clignote.
                self.manques += 1
                if self.manques >= 3:
                    self.apercu.encadrer(None)
        return GLib.SOURCE_CONTINUE

    def vers_apercu(self, coins):
        """Coordonnées de l'analyse (bordée) vers celles de l'aperçu (en miroir)."""
        if self.apercu.texture is None:
            return None
        w, h = self.apercu.texture.get_width(), self.apercu.texture.get_height()
        e = min(ANALYSE_L / w, ANALYSE_H / h)
        dx, dy = (ANALYSE_L - w * e) / 2, (ANALYSE_H - h * e) / 2
        return [(w - (x - dx) / e, (y - dy) / e) for x, y in coins]

    # --- Images

    def lire_image(self, octets):
        try:
            chargeur = GdkPixbuf.PixbufLoader()
            try:
                chargeur.write_bytes(octets)
            finally:
                chargeur.close()
            pixbuf = chargeur.get_pixbuf().apply_embedded_orientation()
        except (GLib.Error, AttributeError):
            self.signaler("Image illisible")
            return
        cote = max(pixbuf.get_width(), pixbuf.get_height())
        image = aplatir(pixbuf, min(1, COTE_MAX / cote))
        self.arreter_camera()
        self.effacer("Aucun QR code trouvé dans cette image")
        self.apercu.montrer(texture_de(image))
        self.toasts.set_child(self.apercu)
        self.retour.set_visible(True)
        code = self.chercher(image)
        if code:
            texte, coins = code
            self.apercu.encadrer(coins)
            self.afficher(texte)

    def chercher(self, image):
        """Essaie plusieurs tailles : ZBar rate les codes trop petits ou trop grands."""
        cote = max(image.get_width(), image.get_height())
        echelles = [1] + [c / cote for c in (1600, 800) if c < cote]
        if cote < 1000:
            echelles.append(2)
        for e in echelles:
            code = self.detecter(*gris_de(texture_de(aplatir(image, e, MARGE))))
            if code:
                texte, coins = code
                return texte, [((x - MARGE) / e, (y - MARGE) / e) for x, y in coins]
        return None

    def charger_fichier(self, fichier):
        def fini(f, res):
            try:
                _, contenu, _ = f.load_contents_finish(res)
            except GLib.Error as e:
                self.signaler(e.message)
                return
            self.lire_image(GLib.Bytes.new(contenu))
        fichier.load_contents_async(None, fini)

    def on_ouvrir_image(self, *_):
        def fini(dialogue, res):
            try:
                self.charger_fichier(dialogue.open_finish(res))
            except GLib.Error:
                pass  # sélection annulée
        filtre = Gtk.FileFilter(name="Images")
        filtre.add_mime_type("image/*")
        Gtk.FileDialog(title="Ouvrir une image", default_filter=filtre).open(self, None, fini)

    def on_coller(self, *_):
        def fichiers(presse, res):
            try:
                self.recevoir(presse.read_value_finish(res))
            except GLib.Error as e:
                self.signaler(e.message)

        def texture(presse, res):
            try:
                self.recevoir(presse.read_texture_finish(res))
            except GLib.Error:
                self.signaler("Le presse-papiers ne contient pas d'image")

        presse = self.get_clipboard()
        if presse.get_formats().contain_gtype(Gdk.FileList):
            presse.read_value_async(Gdk.FileList, GLib.PRIORITY_DEFAULT, None, fichiers)
        else:
            presse.read_texture_async(None, texture)

    def on_depot(self, _cible, valeur, _x, _y):
        return self.recevoir(valeur)

    def recevoir(self, valeur):
        if isinstance(valeur, Gdk.Texture):
            self.lire_image(valeur.save_to_png_bytes())
            return True
        fichiers = valeur.get_files() if valeur else []
        if fichiers:
            self.charger_fichier(fichiers[0])
        return bool(fichiers)

    # --- Résultat

    def detecter(self, w, h, data):
        """Premier QR code de l'image grise : (texte, coins), ou None."""
        zimg = zbar.Image(w, h, "Y800", data)
        self.scanner.scan(zimg)
        for symbole in zimg:
            return symbole.data, list(symbole.location)
        return None

    def effacer(self, message):
        self.texte = None
        self.wifi = None
        self.label.set_text(message)
        self.copier.set_sensitive(False)
        self.agir.set_label("Ouvrir le lien")
        self.agir.set_sensitive(False)
        self.apercu.encadrer(None)

    def afficher(self, texte):
        self.texte = texte
        self.label.set_text(texte)
        self.copier.set_sensitive(True)
        # Seuls les liens web sont ouvrables, et jamais automatiquement.
        try:
            web = urlparse(texte).scheme.lower() in ("http", "https")
        except ValueError:
            web = False
        self.wifi = lire_wifi(texte)
        self.agir.set_label("Ajouter le réseau" if self.wifi else "Ouvrir le lien")
        self.agir.set_sensitive(web or self.wifi is not None)

    def signaler(self, message):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(message), timeout=3))

    def on_copier(self, _):
        self.get_clipboard().set(self.texte)
        self.toasts.add_toast(Adw.Toast(title="Copié", timeout=2))

    def on_agir(self, _):
        if self.wifi:
            self.proposer_reseau(self.wifi)
        else:
            Gtk.UriLauncher(uri=self.texte).launch(self, None, None)

    def proposer_reseau(self, wifi):
        # wifi est figé ici : la caméra peut lire un autre code pendant le dialogue.
        nom = lisible(wifi.nom)
        try:
            nm = NetworkManager()
            connu = nm.connait(wifi.nom)
        except GLib.Error as e:
            print(e.message, file=sys.stderr)
            self.signaler("NetworkManager est injoignable")
            return
        if connu:
            self.signaler(f"« {nom} » est déjà enregistré")
            return

        def fini(erreur):
            self.signaler(f"Échec de l'ajout : {erreur}" if erreur
                          else f"« {nom} » est enregistré")

        def reponse(_, choix):
            if choix == "ajouter":
                nm.ajouter(wifi, fini)

        securite = {"wpa-psk": "WPA", "sae": "WPA3"}.get(wifi.securite,
                                                       "aucune, réseau ouvert")
        dialogue = Adw.AlertDialog(
            heading="Ajouter ce réseau Wi-Fi ?",
            body=f"Nom : {nom}\nSécurité : {securite}"
                 + ("\nRéseau masqué" if wifi.masque else "")
                 + "\n\nL'ordinateur pourra s'y connecter automatiquement.")
        dialogue.add_response("annuler", "Annuler")
        dialogue.add_response("ajouter", "Ajouter")
        dialogue.set_response_appearance("ajouter", Adw.ResponseAppearance.SUGGESTED)
        dialogue.set_close_response("annuler")
        dialogue.connect("response", reponse)
        dialogue.present(self)

    def on_erreur(self, _, msg):
        erreur, detail = msg.parse_error()
        print(erreur.message, detail, file=sys.stderr)
        self.arreter_camera()
        self.toasts.set_child(Adw.StatusPage(
            icon_name="camera-disabled-symbolic", title="Caméra indisponible",
            description=GLib.markup_escape_text(erreur.message)))
        self.retour.set_visible(True)

    def on_fermer(self, _):
        self.arreter_camera()
        return False


class Application(Adw.Application):
    def __init__(self, source):
        super().__init__(application_id="fr.vinzelles.LecteurQR",
                         flags=Gio.ApplicationFlags.NON_UNIQUE)
        self.source = source
        self.set_accels_for_action("win.ouvrir-image", ["<Control>o"])
        self.set_accels_for_action("win.coller", ["<Control>v"])

    def do_activate(self):
        Fenetre(self, self.source).present()


if __name__ == "__main__":
    Gst.init(None)
    # Usage : lecteur-qr [/dev/videoN]
    source = "v4l2src"
    if len(sys.argv) > 1:
        source += f' device="{sys.argv[1]}"'
    sys.exit(Application(source).run([sys.argv[0]]))
