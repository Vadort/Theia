"""Émetteur SRT en rendez-vous du test de charge (--streams rendezvous) : un clip MPEG-TS déjà encodé, en boucle, au rythme réel.

Lancé dans l'image de Theia, sur ce poste ; FFmpeg ne sait pas appeler dans ce mode depuis une autre adresse que celle du récepteur.
    python srt_rendezvous_send.py CLIP PORT ADRESSE_DE_THEIA PHRASE SECONDES"""
import subprocess
import sys
import time

sys.path.insert(0, "/app")
from mam.ingest import srt_rendezvous as rdv      # noqa: E402

clip, port, peer, phrase, seconds = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4], int(sys.argv[5])
lib, end = rdv.load(), time.monotonic() + seconds
while time.monotonic() < end:
    sock, why = rdv.connect(lib, "0.0.0.0", port, peer, 200, phrase, 16)
    if sock >= 0:
        break
    print(why, file=sys.stderr, flush=True)
    time.sleep(1)
else:
    sys.exit(1)
print("relié", file=sys.stderr, flush=True)
time.sleep(0.3)
src = subprocess.Popen(["ffmpeg", "-nostdin", "-v", "error", "-re", "-stream_loop", "-1", "-i", clip, "-t", str(int(end - time.monotonic())),
                        "-map", "0:v", "-map", "0:a", "-c", "copy", "-f", "mpegts", "-"], stdout=subprocess.PIPE)
code = 0
while data := src.stdout.read(1316):
    if lib.srt_send(sock, data, len(data)) <= 0:
        print("liaison fermée par Theia", file=sys.stderr, flush=True)      # durée maximale atteinte : loadtest.py relance
        code = 1
        break
src.kill()
lib.srt_close(sock)
sys.exit(code)
