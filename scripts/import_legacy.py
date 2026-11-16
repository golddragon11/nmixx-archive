"""Convert the legacy data arrays into the data/ format and check the round trip.

Usage:
  python3 scripts/import_legacy.py --html path/to/upstream/index.html [--page]
  python3 scripts/import_legacy.py --js data/albums.js data/playlists/live.js ...

The result is written to data/ (replacing it); review it with `git diff data/`.
--page also replaces index.html and site.css with upstream's page code.
Env: NODE_CMD (default "node"), PRETTIER_CMD (default "npx --yes prettier@3.9.10 --write").
"""

import argparse
import json
import os
import re
import shlex
import subprocess
import sys

import nmixx_data as nd

KO_TO_CODE = {"해원": "HAEWON", "릴리": "LILY", "설윤": "SULLYOON", "배이": "BAE",
              "지우": "JIWOO", "규진": "KYUJIN", "NMIXX": "NMIXX"}
VIA_TO_SOURCE = {label: source for source, label in nd.SOURCE_LABELS.items()}
NAMES = ("ALBUMS", "PLAYLISTS", "FAN_LIVES", "TIKTOKS", "TIKTOK_SERIES")

# Classify the anonymous arrays of a minified page by shape.
CLASSIFY = """
const kinds = {
  ALBUMS: (a) => a.every((x) => "name" in x && "date" in x && !("id" in x)),
  PLAYLISTS: (a) => a.every((x) => "kind" in x && Array.isArray(x.eps)),
  FAN_LIVES: (a) => a.every((x) => "only" in x),
  TIKTOKS: (a) => a.every((x) => "era" in x && !("eps" in x) && "id" in x),
  TIKTOK_SERIES: (a) => a.every((x) => "tag" in x && Array.isArray(x.eps)),
};
const out = {};
for (const [name, test] of Object.entries(kinds)) {
  const hits = Object.keys(globalThis.__vars).filter((k) => {
    const v = globalThis.__vars[k];
    return Array.isArray(v) && v.length && test(v);
  });
  if (hits.length !== 1) throw new Error(name + ": found " + hits.length + " candidate arrays");
  out[name] = globalThis.__vars[hits[0]];
  out.__var_names = { ...(out.__var_names || {}), [hits[0]]: name };
}
process.stdout.write(JSON.stringify(out));
"""


def run_node(js):
    node = shlex.split(os.environ.get("NODE_CMD", "node"))
    r = subprocess.run(node + ["-"], input=js, capture_output=True, text=True, encoding="utf-8")
    if r.returncode:
        sys.exit("node failed:\n" + r.stderr[-3000:])
    return json.loads(r.stdout)


def data_block(html):
    """Start and end of the minified page's data declarations (`e=[{name:…}],t=[…],…`)."""
    m = re.search(r"const (\w+)=\[\{name:", html)
    end = re.search(r",\w+=\w+=>document\.querySelector\(\w+\)", html[m.start():]) if m else None
    if not m or not end:
        sys.exit("could not find the data block in the page")
    return m.start() + len("const "), m.start() + end.start()


def read_from_html(path):
    html = open(path, encoding="utf-8").read()
    start, end = data_block(html)
    block = html[start:end]
    js = ("const vm = require('vm'); const ctx = {}; vm.createContext(ctx);"
          f"vm.runInContext({json.dumps('var ' + block + ';')}, ctx);"
          "globalThis.__vars = ctx;" + CLASSIFY)
    return run_node(js)


def read_from_js(paths):
    body = "const PLAYLISTS = [];\n" + "\n".join(open(p, encoding="utf-8").read() for p in paths)
    return run_node(body + "\nprocess.stdout.write(JSON.stringify({" + ",".join(NAMES) + "}));")


def stable_id(playlist):
    """Upstream numbers era playlists from the newest album (shorts-era00); use the album name."""
    if "era" not in playlist:
        return playlist["id"]
    return re.sub(r"era\d+", nd.era_slug(playlist["era"]), playlist["id"])


def codes(member_string):
    return [KO_TO_CODE[n] for n in re.split(r"·|, ", member_string)] if member_string else []


def convert(legacy):
    videos = {}

    def put(vid, fields):
        v = videos.setdefault(vid, {})
        for k, val in fields.items():
            if k in v and v[k] != val:
                raise ValueError(f"video {vid}: conflicting {k}: {v[k]!r} vs {val!r}")
            v[k] = val

    tiers = {}
    for f in legacy["FAN_LIVES"]:
        check_fields(f, {"id", "title", "date", "at", "member", "only", "thumb"}, "fan live")
        put(f["id"], {"source": "fans", "title": f["title"], "date": f["date"],
                      **({"time": f["at"]} if "at" in f else {}),
                      "members": codes(f["member"]), "thumb": f["thumb"]})
        tiers.setdefault(f["only"], []).append(f["id"])
    for t in legacy["TIKTOKS"]:
        check_fields(t, {"id", "title", "date", "era"}, "tiktok")
        put(t["id"], {"source": "tiktok", "title": t["title"], "date": t["date"]})

    playlists = []
    for p in legacy["PLAYLISTS"]:
        check_fields(p, {"id", "kind", "title", "channel", "desc", "era", "prog", "ftype",
                         "coverFirst", "diary", "eps", *nd.DROPPED_PLAYLIST_FIELDS}, "playlist")
        q = {"id": stable_id(p), "kind": p["kind"]}
        for old, new in (("title", "title"), ("channel", "channel"), ("desc", "desc"),
                         ("era", "era"), ("prog", "show"), ("ftype", "format")):
            if old in p:
                q[new] = p[old]
        if p.get("coverFirst"):
            q["cover"] = "first"
        if p.get("diary"):
            q["diary"] = True
        for e in p["eps"]:
            check_fields(e, {"id", "title", "date", "ch", "v", "x", "link", "img", "via"}, "episode")
            source = VIA_TO_SOURCE[e["via"]] if "via" in e else "youtube"
            fields = {"source": source, "title": e["title"], "date": e["date"]}
            if "ch" in e:
                fields["channel"] = e["ch"]
            if e.get("v"):
                fields["vertical"] = True
            if e.get("x"):
                fields["embeddable"] = False
            if "link" in e:
                fields.update(url=e["link"], thumb=e["img"])
            put(e["id"], fields)
        q["videos"] = [e["id"] for e in p["eps"]]
        playlists.append(q)

    for s in legacy["TIKTOK_SERIES"]:
        check_fields(s, {"id", "tag", "title", "member", "unit", "chal", "solo", "eps"}, "series")
        q = {"id": s["id"], "kind": nd.SERIES, "tag": s["tag"], "title": s["title"],
             "members": codes(s["member"])}
        for flag in ("unit", "chal", "solo"):
            if s.get(flag):
                q[flag] = True
        for e in s["eps"]:
            check_fields(e, {"id", "title", "date", "tt", "m"}, "series episode")
            fields = {"source": "tiktok" if e.get("tt") else "youtube",
                      "title": e["title"], "date": e["date"]}
            if "m" in e:
                fields["members"] = [e["m"]]
            put(e["id"], fields)
        q["videos"] = [e["id"] for e in s["eps"]]
        playlists.append(q)

    # standalone TikToks live in their era's Shorts playlist (the page merges them there too)
    shorts = {p["era"]: p for p in playlists if p["kind"] == "shorts"}
    for t in sorted(legacy["TIKTOKS"], key=lambda t: t["date"]):
        if t["era"] not in shorts:
            raise ValueError(f"tiktok {t['id']}: no Shorts playlist for era {t['era']!r}")
        lst = shorts[t["era"]]["videos"]
        pos = max((n + 1 for n, i in enumerate(lst) if videos[i]["date"] <= t["date"]), default=0)
        lst.insert(pos, t["id"])

    for tier, ids in tiers.items():  # FAN_LIVES is newest first; playlists are stored oldest first
        playlists.append({"id": nd.fans_id(tier), "kind": nd.FANS, "title": nd.fans_title(tier),
                          "tier": tier, "videos": ids[::-1]})

    for a in legacy["ALBUMS"]:
        check_fields(a, {"name", "date", "jp"}, "album")
    albums = [{"name": a["name"], "date": a["date"], **({"japan": True} if a.get("jp") else {})}
              for a in reversed(legacy["ALBUMS"])]  # oldest first
    ids = [p["id"] for p in playlists]
    if len(set(ids)) != len(ids):
        raise ValueError("playlist ids collide after renaming era ids")
    members = {code: ko for ko, code in KO_TO_CODE.items()}
    return albums, members, videos, playlists


def check_fields(item, allowed, what):
    extra = set(item) - allowed
    if extra:
        raise ValueError(f"{what} {item.get('id', item.get('name'))}: unknown fields {sorted(extra)}")


def split_top_level(code):
    """Split `a=[…],b={…}` at the commas outside brackets and strings."""
    parts, depth, quote, start, i = [], 0, None, 0, 0
    while i < len(code):
        c = code[i]
        if quote:
            if c == "\\":
                i += 1
            elif c == quote:
                quote = None
        elif c in "\"'`":
            quote = c
        elif c in "[{(":
            depth += 1
        elif c in "]})":
            depth -= 1
        elif c == "," and depth == 0:
            parts.append(code[start:i])
            start = i + 1
        i += 1
    return parts + [code[start:]]


def write_page(path, var_names):
    """Upstream's page in our layout: styles in site.css, data arrays loaded from data/bundle.js."""
    html = open(path, encoding="utf-8").read()
    style = re.search(r"<style>(.*?)</style>", html, re.S)
    css = style.group(1)
    html = html[:style.start()] + '<link rel="stylesheet" href="site.css" />' + html[style.end():]
    start, end = data_block(html)
    decls = [d.split("=", 1) for d in split_top_level(html[start:end])]
    block = ",".join(f"{var}={var_names[var]}" if var in var_names else f"{var}={value}" for var, value in decls)
    html = html[:start] + block + html[end:]
    script = html.index("<script>", html.index('href="site.css"'))
    html = html[:script] + '<script src="data/bundle.js"></script>' + html[script:]
    (nd.ROOT / "index.html").write_text(html, encoding="utf-8")
    (nd.ROOT / "site.css").write_text(css, encoding="utf-8")
    prettier = shlex.split(os.environ.get("PRETTIER_CMD", "npx --yes prettier@3.9.10 --write"))
    subprocess.run(prettier + ["index.html", "site.css"], cwd=nd.ROOT, check=True, stdout=subprocess.DEVNULL)


def comparable(legacy):
    out = json.loads(json.dumps({k: legacy[k] for k in NAMES}))
    for p in out["PLAYLISTS"]:
        p["id"] = stable_id(p)
        for f in nd.DROPPED_PLAYLIST_FIELDS:
            p.pop(f, None)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--html")
    src.add_argument("--js", nargs="+")
    ap.add_argument("--page", action="store_true",
                    help="with --html: also replace index.html and site.css with upstream's page (needs Prettier)")
    args = ap.parse_args()
    if args.page and not args.html:
        ap.error("--page needs --html")

    legacy = read_from_html(args.html) if args.html else read_from_js(args.js)
    var_names = legacy.pop("__var_names", {})
    data = convert(legacy)
    rebuilt = nd.build_legacy(*data)
    if comparable(rebuilt) != comparable(legacy):
        for name in NAMES:
            if comparable(rebuilt)[name] != comparable(legacy)[name]:
                print(f"round trip differs in {name}", file=sys.stderr)
        sys.exit(1)
    nd.save(*data)
    if args.page:
        write_page(args.html, var_names)
    albums, members, videos, playlists = data
    print(f"imported {len(albums)} albums, {len(playlists)} playlists, {len(videos)} videos; round trip exact")


if __name__ == "__main__":
    main()
