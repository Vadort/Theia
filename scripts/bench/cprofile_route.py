"""Profil CPU (cProfile) d'une route, appelée directement dans le processus : python /bench/cprofile_route.py <chemin> [n]"""
import cProfile
import pstats
import runpy
import sys

ns = runpy.run_path("/bench/sql_profile.py", run_name="profile_lib")  # client ASGI + jeton (exécute aussi le profil SQL)
client, H = ns["client"], ns["H"]
path, n = sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 20
client.get(path, headers=H)
prof = cProfile.Profile()
prof.enable()
for _ in range(n):
    client.get(path, headers=H)
prof.disable()
st = pstats.Stats(prof)
print(f"\n=== {path} : {st.total_tt / n * 1000:.1f} ms par appel (CPU profilé) ===")
st.sort_stats("cumulative").print_stats(28)
