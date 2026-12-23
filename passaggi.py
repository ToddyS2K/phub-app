"""Archivio dei passaggi bassi e stretti per gli avvisi del camper (Luoghi).

Legge da Overture Maps (dati di OpenStreetMap, un rilascio al mese, archivio pubblico pensato per i programmi) i tratti di
strada con un limite di altezza o di larghezza e li scrive in riquadri di un grado: passaggi/<lat>_<lng>.json. L'app scarica
solo i riquadri del percorso. passaggi/indice.json elenca i riquadri controllati: uno assente non e' coperto.

Uso:  pip install duckdb ; python passaggi.py <cartella passaggi> [--zona sud,ovest,nord,est]

Un'esecuzione interrotta riprende da dove era arrivata; una zona che non si riesce a leggere conserva i dati di prima.
I server Overpass non vanno usati per questo: chiedono di non fare raccolte automatiche.
Dati (c) OpenStreetMap contributors, Overture Maps Foundation, licenza ODbL.
"""
import argparse
import json
import math
import os
import re
import sys
import time
import urllib.request

S3 = "https://overturemaps-us-west-2.s3.amazonaws.com/"
# sud, ovest, nord, est: Europa occidentale e centrale, poi Balcani e Grecia. Una riga = una lettura
ZONE = [(36, 6, 48, 20), (42, -6, 52, 6), (36, -10, 44, 4), (48, 6, 56, 20), (44, -10, 56, -6), (52, -6, 56, 6), (34, 20, 46, 28)]
H_MAX, W_MAX, R_MAX = 4.7, 3.1, 2.9         # oltre, il passaggio non riguarda nessun camper
CLASSI = "motorway trunk primary secondary tertiary unclassified residential living_street".split()
UNITA = {"m": 1, "cm": 0.01, "ft": 0.3048, "in": 0.0254}


def rilascio():
    with urllib.request.urlopen(S3 + "?list-type=2&prefix=release/&delimiter=/", timeout=30) as f:
        return sorted(re.findall(r"<Prefix>release/(\d{4}-\d\d-\d\d\.\d+)/", f.read().decode()))[-1]


def leggi(versione, zona):
    """Righe (nome, limiti, larghezze, linea WKT) dei tratti della zona che hanno un limite o una larghezza ridotta."""
    import duckdb
    s, w, n, e = zona
    c = duckdb.connect()
    c.execute("install httpfs; load httpfs; set s3_region='us-west-2'; set http_retries=5; set preserve_insertion_order=false")
    return c.execute(f"""
        select names.primary, access_restrictions, width_rules, geometry::varchar
        from read_parquet('s3://overturemaps-us-west-2/release/{versione}/theme=transportation/type=segment/*')
        where bbox.xmin < {e} and bbox.xmax >= {w} and bbox.ymin < {n} and bbox.ymax >= {s} and subtype = 'road'
          and class in ({",".join(f"'{x}'" for x in CLASSI)})
          and (access_restrictions::varchar like '%dimension%'
               or len(list_filter(width_rules, lambda x: x.value <= {R_MAX})) > 0)""").fetchall()


def linea(wkt):
    return [tuple(float(v) for v in p.split()[:2]) for p in wkt[wkt.index("(") + 1:wkt.rindex(")")].split(",")]


def tratto(punti, tra):
    """La parte della linea tra due frazioni della lunghezza (between di Overture)."""
    if not tra:
        return punti
    k = math.cos(math.radians(punti[0][1]))
    cum = [0.0]
    for a, b in zip(punti, punti[1:]):
        cum.append(cum[-1] + math.hypot((b[0] - a[0]) * k, b[1] - a[1]))
    da, al = max(0, tra[0]) * cum[-1], min(1, tra[1]) * cum[-1]

    def a_distanza(d):
        for i in range(1, len(cum)):
            if d <= cum[i] or i == len(cum) - 1:
                f = min(1, (d - cum[i - 1]) / ((cum[i] - cum[i - 1]) or 1))
                a, b = punti[i - 1], punti[i]
                return (a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f)
    return [a_distanza(da)] + [p for p, d in zip(punti, cum) if da < d < al] + [a_distanza(al)]


def schede(nome, limiti, larghezze, wkt):
    """[altezza, larghezza, larghezza strada, stretta, nome, [lat, lng, dlat, dlng, ...]] (1e-5 gradi), una per parte."""
    parti = {}
    for r in limiti or []:
        if r.get("access_type") != "denied":
            continue
        for v in (r.get("when") or {}).get("vehicle") or []:
            i = {"height": 0, "width": 1}.get(v["dimension"])
            if i is None or not str(v["comparison"]).startswith("greater") or v["unit"] not in UNITA:
                continue
            m = round(v["value"] * UNITA[v["unit"]], 2)
            if 0 < m <= (H_MAX, W_MAX)[i]:
                p = parti.setdefault(tuple(r.get("between") or ()), [0, 0, 0])
                p[i] = min(p[i] or 99, m)
    for r in larghezze or []:
        if 0 < r["value"] <= R_MAX:
            parti.setdefault(tuple(r.get("between") or ()), [0, 0, 0])[2] = round(r["value"], 2)
    out = []
    for tra, (h, w, s) in sorted(parti.items()):
        g, la, lo = [], 0, 0
        for x, y in tratto(linea(wkt), tra):
            a, o = round(y * 1e5), round(x * 1e5)
            if g and a == la and o == lo:
                continue
            g += [a - la, o - lo]
            la, lo = a, o
        if len(g) >= 4:
            out.append([h, w, s, 0, nome or "", g])
    return out


def riquadri(righe, zona):
    """Divide i tratti nei riquadri di un grado della zona; uno a cavallo sta in tutti quelli che tocca."""
    s, w, n, e = zona
    out = {f"{a}_{o}": {} for a in range(s, n) for o in range(w, e)}
    for r in righe:
        for x in schede(*r):
            la = lo = 0
            chiavi = set()
            for i in range(0, len(x[5]), 2):
                la, lo = la + x[5][i], lo + x[5][i + 1]
                chiavi.add(f"{la // 100000}_{lo // 100000}")
            for k in chiavi & out.keys():
                out[k][json.dumps(x)] = x
    return {k: [v[j] for j in sorted(v)] for k, v in out.items()}


def scrivi(percorso, dati):
    with open(percorso + ".tmp", "w", encoding="utf-8", newline="\n") as f:
        json.dump(dati, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(percorso + ".tmp", percorso)


def aggiorna(cartella, zone, versione, leggi=leggi):
    """Aggiorna le zone non ancora a questa versione; restituisce quelle non riuscite."""
    os.makedirs(cartella, exist_ok=True)
    indice, ind, ko, data = os.path.join(cartella, "indice.json"), {"v": 1, "t": {}}, [], versione.split(".")[0]
    if os.path.exists(indice):
        with open(indice, encoding="utf-8") as f:
            ind = json.load(f)
    for z in zone:
        if all((ind["t"].get(f"{a}_{o}") or [""])[0] == data for a in range(z[0], z[2]) for o in range(z[1], z[3])):
            continue
        t = time.time()
        try:
            r = riquadri(leggi(versione, z), z)
            if len(r) >= 40 and not any(r.values()):
                raise ValueError("zona vuota: formato dei dati cambiato?")     # mai cancellare l'archivio per un errore
        except Exception as e:
            print(f"{z}: {e}", file=sys.stderr, flush=True)
            ko.append(z)
            continue
        for k, lista in r.items():
            p = os.path.join(cartella, k + ".json")
            if lista:
                scrivi(p, lista)
            elif os.path.exists(p):
                os.remove(p)
            ind["t"][k] = [data, len(lista)]
        ind["d"] = data
        scrivi(indice, ind)
        print(f"{z}: {sum(map(len, r.values()))} tratti in {time.time() - t:.0f} s", flush=True)
    print(f"riquadri {len(ind['t'])}, tratti {sum(x[1] for x in ind['t'].values())}, zone non aggiornate {len(ko)}")
    return ko


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("cartella")
    p.add_argument("--zona", help="sud,ovest,nord,est in gradi interi")
    a = p.parse_args(argv)
    if aggiorna(a.cartella, [tuple(int(x) for x in a.zona.split(","))] if a.zona else ZONE, rilascio()):
        sys.exit("qualche zona non e' stata aggiornata")      # l'esecuzione risulta fallita e GitHub avvisa


if __name__ == "__main__":
    main()
