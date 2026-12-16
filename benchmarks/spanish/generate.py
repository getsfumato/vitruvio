"""Generate only synthetic originals and independent source-level gold labels."""

import json
import subprocess
import sys
import tempfile
import wave
from contextlib import closing
from pathlib import Path

import pypdfium2 as pdfium
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

# Topic, independent English query, spoken statement, written statement
ROWS = [
    (
        "glaciar",
        "What stores ice in mountains?",
        "El glaciar retrocede cuando sube la temperatura.",
        "El glaciar acumula hielo en la montaña.",
    ),
    (
        "faro",
        "What lights the harbour?",
        "El faro avisa a los barcos durante la noche.",
        "El faro ilumina la entrada al puerto.",
    ),
    (
        "colmena",
        "Where is the honey kept?",
        "La colmena tiene una reina y muchas obreras.",
        "La colmena almacena la miel de las abejas.",
    ),
    (
        "telescopio",
        "What instrument shows distant galaxies?",
        "El telescopio necesita un cielo oscuro.",
        "El telescopio permite observar galaxias lejanas.",
    ),
    (
        "volcán",
        "Where does molten rock come out?",
        "El volcán cubre la isla de ceniza.",
        "El volcán expulsa lava durante la erupción.",
    ),
    ("brújula", "What points north?", "La brújula funciona sin pilas.", "La brújula indica el norte magnético."),
    (
        "ballena",
        "Which marine mammal sings?",
        "La ballena respira aire en la superficie.",
        "La ballena canta bajo el agua.",
    ),
    (
        "molino",
        "How is wheat ground into flour?",
        "El molino gira gracias al viento.",
        "El molino convierte el trigo en harina.",
    ),
    (
        "puente",
        "What lets trains cross the river?",
        "El puente conecta dos ciudades.",
        "El puente permite al tren cruzar el río.",
    ),
    (
        "batería",
        "What powers a mobile phone?",
        "La batería pierde capacidad con el tiempo.",
        "La batería suministra energía al teléfono móvil.",
    ),
    (
        "huerta",
        "Where are vegetables grown?",
        "La huerta recibe agua de lluvia.",
        "La huerta produce verduras frescas.",
    ),
    (
        "guitarra",
        "Which instrument has six strings?",
        "La guitarra acompaña la canción.",
        "La guitarra tiene seis cuerdas.",
    ),
    (
        "semáforo",
        "What controls road traffic?",
        "El semáforo cambia de color.",
        "El semáforo regula el tránsito en la calle.",
    ),
    (
        "biblioteca",
        "Where can I borrow novels?",
        "La biblioteca abre después del desayuno.",
        "La biblioteca ofrece novelas en préstamo.",
    ),
    (
        "satélite",
        "What orbits Earth?",
        "El satélite envía señales de radio.",
        "El satélite gira alrededor de la Tierra.",
    ),
    (
        "termómetro",
        "How do we measure fever?",
        "El termómetro digital emite un sonido.",
        "El termómetro mide la fiebre.",
    ),
    (
        "viñedo",
        "Where are grapes grown?",
        "El viñedo está cerca de la costa.",
        "El viñedo produce uvas para hacer vino.",
    ),
    ("reloj", "What tells us the time?", "El reloj se detiene a medianoche.", "El reloj muestra la hora exacta."),
    ("coral", "What forms reefs?", "El coral necesita agua limpia.", "El coral forma arrecifes tropicales."),
    ("horno", "Where is bread baked?", "El horno se calienta con leña.", "El horno sirve para cocinar pan."),
]


def page(canvas, text):
    canvas.setFont("Helvetica", 20)
    canvas.drawString(20, 140, text)
    canvas.showPage()


def generate(dest):
    dest.mkdir()
    gold = []
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for i, (topic, question, _, written) in enumerate(ROWS):
            name = f"book{i:02d}.pdf"
            c = Canvas(str(dest / name), pagesize=(620, 280), invariant=1)
            target = 1 + i % 2
            for n in (1, 2):
                text = written if n == target else f"Cuaderno de prácticas número {i + 1}. Índice general."
                if i % 3 == 0 or (i % 3 == 1 and n != target):
                    page(c, text)
                else:
                    pdf = root / "page.pdf"
                    scan = Canvas(str(pdf), pagesize=(620, 280))
                    page(scan, text)
                    scan.save()
                    with closing(pdfium.PdfDocument(pdf)) as doc:
                        image = doc[0].render(scale=3).to_pil()
                        c.drawImage(ImageReader(image), 0, 0, 620, 280)
                        c.showPage()
            c.save()
            gold.append({"file": name, "page": target, "es": topic, "en": question, "reference": written})
        for part, voice in enumerate(("Mónica", "Paulina")):
            name = f"talk{part}.mp3"
            with wave.open(str(root / "talk.wav"), "wb") as out:
                out.setparams((1, 2, 16000, 0, "NONE", ""))
                for j, (topic, _, spoken, _) in enumerate(ROWS[10 * part : 10 * part + 10]):
                    clip = root / "clip.aiff"
                    subprocess.run(["say", "-v", voice, "-r", "140", "-o", str(clip), spoken], check=True)
                    raw = subprocess.check_output(
                        ["ffmpeg", "-v", "error", "-i", str(clip), "-ar", "16000", "-ac", "1", "-f", "s16le", "-"]
                    )
                    if not 0 < len(raw) < 6 * 32000:
                        raise ValueError("unexpected utterance duration")
                    out.writeframes(raw.ljust(15 * 32000, b"\0"))
                    gold.append(
                        {
                            "file": name,
                            "start": 15 * j,
                            "end": 15 * j + len(raw) / 32000,
                            "es": topic,
                            "reference": spoken,
                        }
                    )
            subprocess.run(["ffmpeg", "-v", "error", "-i", str(root / "talk.wav"), str(dest / name)], check=True)
    (dest / "gold.json").write_text(json.dumps(gold, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    generate(Path(sys.argv[1]))
