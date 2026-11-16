"""Add videos or new playlists from GitHub issue forms, or regenerate those forms.

Usage:
  ISSUE_BODY=... python3 scripts/add_video.py add
  python3 scripts/add_video.py sync-form

Each line of the links field is `link | extra | extra | ...`; extras are recognised
by shape: a date, an image or YouTube link (thumbnail), or anything else (title).
See docs/DATA_REDESIGN.md for the data format.
"""

import datetime
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import unicodedata
import urllib.parse
import urllib.request
import uuid

import nmixx_data as nd
from validate import validate

KST = datetime.timezone(datetime.timedelta(hours=9))
TEMPLATES = nd.ROOT / ".github" / "ISSUE_TEMPLATE"
UA = {"User-Agent": "Mozilla/5.0 (compatible; nmixx-archive)"}

DIARY = "diary"  # new-playlist pseudo-kind: a yearly live diary (kind "live" with diary: true)


def _site_labels():
    (ko, ko_diary), (en, en_diary) = nd.site_text("ko"), nd.site_text("en")
    key = {nd.SERIES: "kind_shortsx", "univx": "stab_univ"}
    kinds = ("live", "tv", "guest", "mv", "nmixxetc", "original", "shorts", "stage", "stagex", "tour",
             "univx", nd.SERIES, nd.FANS)
    labels = {k: (ko[key.get(k, "kind_" + k)], en[key.get(k, "kind_" + k)]) for k in kinds}
    labels[DIARY] = (ko_diary, en_diary)
    return labels


KIND_LABELS = _site_labels()  # exactly what the site shows, read from index.html
# kind -> (id prefix, default channel: None = the first video's YouTube channel, "" = must be typed)
NEW_PLAYLIST_KINDS = {
    "guest": ("g", None), "tv": ("tv", ""), "original": ("orig", "NMIXX"),
    "live": ("live", "NMIXX"), DIARY: ("live-diary", "NMIXX"), "tour": ("tour", "NMIXX"), nd.FANS: (None, None),
}
URL_NAME_PREFIX = {"guest": "g", "tv": "tv", "original": "orig", "live": "", "tour": "tour"}  # upstream style
IMPLIED_CHANNEL = {"shorts": "NMIXX", "mv": "NMIXX", "nmixxetc": "NMIXX"}
SOURCE_NAMES = {"youtube": "YouTube", "tiktok": "TikTok", "wavve": "Wavve", "tving": "TVING",
                "netflix": "Netflix", "fans": "FANS"}
NO_RESPONSE = ("_No response_", "None")


def bi(ko, en):
    return f"{ko} / {en}"


F_TARGET = bi("재생목록", "Playlist")
F_LINKS = bi("링크", "Links")
F_DATE = bi("날짜 (선택)", "Date (optional)")
F_CHANNEL = bi("채널 (선택)", "Channel (optional)")
F_MEMBER = bi("멤버 (선택)", "Member (optional)")
F_OPTIONS = bi("옵션", "Options")
F_KIND = bi("종류", "Kind")
F_NEW_TITLE = bi("제목", "Title")
F_DESC = bi("설명 (선택)", "Description (optional)")
F_URL_NAME = bi("주소 이름 (선택)", "URL name (optional)")
VERTICAL = bi("세로 영상 (쇼츠)", "Vertical video (Shorts)")
NONE_OPTION = bi("없음", "None")

YOUTUBE_ID = re.compile(
    r"(?:youtu\.be/|[?&]v=|/shorts/|/live/|/embed/)([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])")
TIKTOK_ID = re.compile(r"tiktok\.com/.*?/video/(\d+)")
WAVVE_ID = re.compile(r"wavve\.com/.*?contentid=([A-Za-z0-9_.]+)")
TVING_ID = re.compile(r"tving\.com/(?:player|contents)/(E\d+)")
FANS_ID = re.compile(r"app\.fans/.*?/media/([A-Za-z0-9]+)")
NETFLIX_ID = re.compile(r"netflix\.com/(?:[a-z]{2}(?:-[a-z]{2})?/)?(title|watch)/(\d+)")
DATE = re.compile(r"(\d{4})\s*[-./]\s*(\d{1,2})\s*[-./]\s*(\d{1,2})\.?")
TIME = re.compile(r"(?:(.+?)\s+)?(\d{1,2}):(\d{2})")  # "16:22" or "<date> 16:22"; FANS start time


class InputError(Exception):
    def __init__(self, ko, en):
        super().__init__(f"{ko}\n{en}")


# ---------- forms ----------

def both(ko, en):
    return ko if ko == en else f"{ko} · {en}"


def option_label(p):
    ko, en = KIND_LABELS.get(DIARY if p.get("diary") else p["kind"], (p["kind"], p["kind"]))
    era = f" · {p['era']}" if p.get("era") else ""
    return f"[{both(ko, en)}] {p['title']}{era} ({p['id']})"


def targets(playlists):
    """Everything a video can be added to: [(id, label)]."""
    return [(p["id"], option_label(p)) for p in playlists]


def member_options(members):
    return [NONE_OPTION] + [f"{ko} ({code})" for code, ko in members.items() if code != "NMIXX"]


def era_names(albums):
    """Era names as add.html shows them (albums newest first, then pre-debut)."""
    return [{"value": a["name"], "ko": a["name"], "en": a["name"]} for a in reversed(albums)] + [
        {"value": nd.PRE_DEBUT, "ko": nd.PRE_DEBUT, "en": "Pre-debut"}]


def kind_options():
    return [f"{both(*KIND_LABELS[k])} ({k})" for k in NEW_PLAYLIST_KINDS]


def allowed_sources(kind):
    return {nd.SERIES: {"youtube", "tiktok"}, "shorts": {"youtube", "tiktok"}, nd.FANS: {"fans"}}.get(
        kind, {"youtube", *nd.SOURCE_LABELS})


def needs_member(playlist):
    return bool(playlist) and (playlist.get("solo") or playlist["kind"] == nd.FANS)


def form_spec(data):
    """Everything add.html needs to build an issue body this script accepts."""
    albums, members, videos, playlists = data
    ids = list(videos)
    index = {vid: n for n, vid in enumerate(ids)}
    tgs = [{"id": p["id"], "label": option_label(p), "kind": p["kind"], "title": p["title"],
            "era": p.get("era", ""), "solo": bool(p.get("solo")), "unit": bool(p.get("unit")),
            "needsMember": needs_member(p),
            "v": [index[v] for v in p["videos"]]} for p in playlists]
    split = lambda text: dict(zip(("ko", "en"), text.split(" / ", 1)))
    return {
        "labels": {"target": F_TARGET, "links": F_LINKS, "date": F_DATE, "urlName": F_URL_NAME,
                   "channel": F_CHANNEL, "member": F_MEMBER, "options": F_OPTIONS,
                   "kind": F_KIND, "newTitle": F_NEW_TITLE, "desc": F_DESC},
        "vertical": VERTICAL, "noResponse": NO_RESPONSE[0],
        # value = exact text the bot parses; ko/en = what add.html shows
        "memberChoices": [{"value": v, "ko": v.split(" (")[0], "en": v.split(" (")[-1].rstrip(")").title()}
                          if "(" in v else {"value": v, **split(v)} for v in member_options(members)],
        "eraChoices": era_names(albums),
        "kindChoices": [{"value": v, "kind": k, "ko": KIND_LABELS[k][0], "en": KIND_LABELS[k][1],
                         "channel": {None: "youtube", "": "required"}.get(NEW_PLAYLIST_KINDS[k][1], "auto"),
                         "urlName": k in URL_NAME_PREFIX, "desc": k not in (nd.FANS, DIARY),
                         "title": {nd.FANS: "tier", DIARY: "year"}.get(k, "name")}
                        for k, v in zip(NEW_PLAYLIST_KINDS, kind_options())],
        "kindLabels": {k: {"ko": ko, "en": en} for k, (ko, en) in KIND_LABELS.items()},
        "issueTitle": {"video": "[새 영상] ", "playlist": "[새 재생목록] "},
        "series": nd.SERIES,
        "latestShorts": next((p["id"] for p in playlists if p["kind"] == "shorts"
                              and p.get("era") == next(a["name"] for a in reversed(albums) if not a.get("japan"))), ""),
        "allowed": {k: sorted(allowed_sources(k)) for k in (nd.SERIES, "shorts", nd.FANS, "playlist")},
        "fansKind": nd.FANS,
        "needsTitle": ["tiktok", "fans", *nd.SOURCE_LABELS], "needsThumb": ["wavve", "netflix", "fans"],
        "autoDate": ["tiktok"],
        "sourceNames": SOURCE_NAMES,
        "patterns": {"youtube": YOUTUBE_ID.pattern, "tiktok": TIKTOK_ID.pattern, "wavve": WAVVE_ID.pattern,
                     "tving": TVING_ID.pattern, "netflix": NETFLIX_ID.pattern, "fans": FANS_ID.pattern, "time": TIME.pattern,
                     "date": DATE.pattern},
        "videoIds": ids, "targets": tgs,
    }


def normalize(text):
    return re.sub(r"[\s\W_]+", "", unicodedata.normalize("NFKC", text).lower())


def find_target(query, playlists):
    """Resolve the playlist field: a full label, an id, or words from the title/era."""
    query = query.strip()
    if m := re.search(r"\(([^()]+)\)\s*$", query):
        query = m.group(1)
    options = targets(playlists)
    exact = [t for t in options if t[0].lower() == query.lower()]
    if exact:
        return exact[0][0]
    words = [normalize(w) for w in query.split() if normalize(w)]
    hits = [t for t in options if words and all(w in normalize(t[1]) for w in words)]
    if len(hits) == 1:
        return hits[0][0]
    if not hits:
        raise InputError(f"재생목록을 찾을 수 없습니다: `{query}` — 검색 페이지에서 찾아 보세요.",
                         f"No playlist matches `{query}` — try the search page.")
    shown = "\n".join(f"- `{pid}` — {label}" for pid, label in hits[:15])
    more = f"\n- … {len(hits) - 15}개 더 / {len(hits) - 15} more" if len(hits) > 15 else ""
    raise InputError(f"`{query}` 에 맞는 재생목록이 {len(hits)}개입니다. 재생목록 칸에 아래 id 중 하나를 넣어 주세요:",
                     f"{len(hits)} playlists match `{query}`. Put one of these ids in the playlist field:\n{shown}{more}")


def search_page_url():
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not repo:
        try:
            url = subprocess.run(["git", "remote", "get-url", "origin"], cwd=nd.ROOT,
                                 capture_output=True, text=True).stdout.strip()
            repo = re.search(r"github\.com[:/](.+?)(?:\.git)?$", url).group(1)
        except (OSError, AttributeError):
            return ""
    owner, name = repo.split("/", 1)
    return f"https://{owner.lower()}.github.io/{name}/add.html"


def field(ftype, fid, label, ko=None, en=None, required=False, options=None, placeholder=None,
          default=None):
    q = lambda s: json.dumps(s, ensure_ascii=False)
    out = [f"  - type: {ftype}", f"    id: {fid}", "    attributes:", f"      label: {q(label)}"]
    if ko:
        out.append(f"      description: {q(ko + '  ' + chr(10) + en)}")
    if placeholder:
        out.append(f"      placeholder: {q(placeholder)}")
    if options is not None:
        out.append("      options:")
        out += [f"        - {q(o)}" for o in options]
    if default is not None:
        out.append(f"      default: {default}")
    if required:
        out += ["    validations:", "      required: true"]
    return out


COLLAB_KO = "⚠️ 저장소 주인과 협업자(Collaborator)가 만든 이슈만 봇이 처리합니다. 다른 사람의 이슈는 무시됩니다."
COLLAB_EN = "⚠️ The bot only processes issues from the repository owner and collaborators; other issues are ignored."


def header(name, about, title, intro_ko, intro_en):
    q = lambda s: json.dumps(s, ensure_ascii=False)
    return ["# Generated by scripts/add_video.py sync-form — edit the script, not this file.",
            f"name: {q(name)}", f"description: {q(about)}", f"title: {q(title)}", "body:",
            "  - type: markdown", "    attributes:",
            f"      value: {q(intro_ko + chr(10) + chr(10) + intro_en + chr(10) + chr(10) + COLLAB_KO + chr(10) + chr(10) + COLLAB_EN)}"]


LINKS_KO = ("한 줄에 영상 하나: `링크 | 제목 | 날짜 | 썸네일`. 유튜브는 `링크 | 날짜` (제목 자동, 날짜는 한국 시간 업로드 날짜). "
            "틱톡은 `링크 | 제목` (날짜 자동). 티빙은 `링크 | 제목 | 날짜` (썸네일 자동). "
            "웨이브·넷플릭스·팬즈는 `링크 | 제목 | 날짜 | 썸네일` (썸네일은 이미지 주소나 유튜브 링크). "
            "팬즈는 시작 시각도 쓸 수 있습니다 (선택, 예: `2026-11-11 16:22`).")
LINKS_EN = ("One video per line: `link | title | date | thumbnail`. YouTube: `link | date` (title automatic; the upload date in Korea time). "
            "TikTok: `link | title` (date automatic). TVING: `link | title | date` (thumbnail automatic). "
            "Wavve, Netflix, FANS: `link | title | date | thumbnail` (an image URL or a YouTube link). "
            "FANS may also give the start time (optional, e.g. `2026-11-11 16:22`).")
LINKS_EXAMPLE = ("https://youtu.be/abc123def45 | 2026-11-05\n"
                 "https://www.wavve.com/player/vod?contentid=… | 988회 · 특집 | 2026-11-04 | https://image.wavve.com/….jpg")
DATE_KO = "날짜가 없는 링크 모두에 쓰입니다 (한국 시간, 예: 2026-11-05). 비워 두면 링크마다 날짜가 필요합니다 (틱톡은 자동)."
DATE_EN = ("Used for every link without its own date (Korea time, e.g. 2026-11-05). "
           "Blank = each line needs a date (TikTok is automatic).")


def sync_form(data=None):
    albums, members, videos, playlists = data or nd.load()
    search = search_page_url()
    search_ko = f" 목록에서 찾기: {search}" if search else ""
    search_en = f" Search the list: {search}" if search else ""
    member_opts = member_options(members)

    video = header(
        "새 영상 추가 / Add videos",
        "재생목록에 영상을 추가합니다 / Add videos to a playlist (YouTube, TikTok, Wavve, TVING, Netflix)",
        "[새 영상] ",
        "재생목록을 고르고 링크를 붙여 넣은 뒤 제출하세요. 제출하면 자동으로 사이트에 반영됩니다.",
        "Pick a playlist, paste the links and submit. The site updates automatically.")
    video += field("textarea", "playlist", F_TARGET,
                   "재생목록 id나 이름 일부. 여러 재생목록에 넣으려면 한 줄에 하나씩 (예: shorts strange muse / tt-unit-jiwoo-kyujin)." + search_ko,
                   "Playlist id or part of its name. For several playlists, one per line "
                   "(e.g. shorts strange muse / tt-unit-jiwoo-kyujin)." + search_en,
                   required=True)
    video += field("textarea", "links", F_LINKS, LINKS_KO, LINKS_EN, required=True, placeholder=LINKS_EXAMPLE)
    video += field("input", "date", F_DATE, DATE_KO, DATE_EN)
    video += field("dropdown", "member", F_MEMBER,
                   "멤버 솔로 시리즈(tt-solo)와 팬즈 라이브에 넣을 때만 고르세요 (필수). 여러 멤버 영상은 유닛 시리즈에 넣으세요.",
                   "Only for the member-solo series (tt-solo) and FANS lives, where it is required. "
                   "Videos with several members go into a unit series.", options=member_opts, default=0)
    video += ["  - type: checkboxes", "    id: options", "    attributes:",
              f"      label: {json.dumps(F_OPTIONS, ensure_ascii=False)}", "      options:",
              f"        - label: {json.dumps(VERTICAL, ensure_ascii=False)}"]

    kinds = kind_options()
    playlist = header(
        "새 재생목록 추가 / New playlist",
        "새 재생목록을 만들고 영상을 넣습니다 / Create a playlist with its first videos",
        "[새 재생목록] ",
        "이미 있는 재생목록에 넣을 때는 '새 영상 추가'를 쓰세요. 영상이 1개 이상 있어야 사이트에 보입니다.",
        "To add to an existing playlist use 'Add videos'. A playlist needs at least one video to show.")
    playlist += field("dropdown", "kind", F_KIND, required=True, options=kinds)
    playlist += field("input", "title", F_NEW_TITLE,
                      "사이트에 보일 재생목록 이름. 팬즈 라이브는 멤버십 기수 (예: NSWER 5th), 라이브 다이어리는 연도 (예: 2027)",
                      "Playlist name shown on the site. FANS lives: the membership tier (e.g. NSWER 5th); "
                      "live diary: the year (e.g. 2027)",
                      required=True)
    playlist += field("input", "url_name", F_URL_NAME,
                      "영문 주소 이름 (예: salon-de-doll → tv-salon-de-doll). 비우면 자동으로 만듭니다.",
                      "English name for the link (e.g. salon-de-doll → tv-salon-de-doll). Blank = generated.")
    playlist += field("input", "channel", F_CHANNEL,
                      "방송은 방송사 필수 (예: KBS 2TV). 비우면 라이브·NMIXX Original·투어는 NMIXX, 웹예능은 첫 영상의 유튜브 채널.",
                      "TV: the broadcaster, required (e.g. KBS 2TV). Blank = NMIXX for live, original and tour; "
                      "the first video's YouTube channel for web shows.")
    playlist += field("textarea", "desc", F_DESC, "보통 라이브 재생목록에만 씁니다. 한국어로 쓰면 모든 언어에서 한국어로 보입니다.",
                      "Usually only for live playlists. It is shown as written in every language.")
    playlist += field("textarea", "links", F_LINKS, LINKS_KO, LINKS_EN, required=True, placeholder=LINKS_EXAMPLE)
    playlist += field("input", "date", F_DATE, DATE_KO, DATE_EN)
    playlist += field("dropdown", "member", F_MEMBER, "팬즈 라이브에만 (필수).", "Only for FANS lives (required).",
                      options=member_opts, default=0)

    TEMPLATES.mkdir(parents=True, exist_ok=True)
    (TEMPLATES / "add-video.yml").write_text("\n".join(video) + "\n", encoding="utf-8")
    (TEMPLATES / "add-playlist.yml").write_text("\n".join(playlist) + "\n", encoding="utf-8")
    print("issue forms written")


# ---------- parsing ----------

def parse_issue(body):
    sections, cur = {}, None
    for line in body.replace("\r\n", "\n").split("\n"):
        m = re.match(r"^### (.+?)\s*$", line)
        if m:
            cur = m.group(1)
            sections[cur] = []
        elif cur:
            sections[cur].append(line)
    out = {}
    for k, v in sections.items():
        text = "\n".join(v).strip()
        out[k] = "" if text in NO_RESPONSE else text
    return out


def parse_date(text):
    m = DATE.fullmatch(text.strip())
    if not m:
        raise InputError(f"날짜 형식을 알 수 없습니다: `{text}` (예: 2026-11-05)",
                         f"Unrecognised date: `{text}` (e.g. 2026-11-05)")
    try:
        return datetime.date(*map(int, m.groups())).isoformat()
    except ValueError:
        raise InputError(f"존재하지 않는 날짜입니다: `{text}`", f"That date does not exist: `{text}`")


def today():
    return datetime.datetime.now(KST).date().isoformat()


def identify(url):
    """Return (source, video id, canonical url) for a supported link."""
    if m := YOUTUBE_ID.search(url):
        return "youtube", m.group(1), None
    if re.match(r"^[A-Za-z0-9_-]{11}$", url):
        return "youtube", url, None
    if "vt.tiktok.com" in url or "vm.tiktok.com" in url:
        url = resolve_redirect(url)
    if m := TIKTOK_ID.search(url):
        return "tiktok", m.group(1), None
    if m := WAVVE_ID.search(url):
        cid = m.group(1)
        return "wavve", "wv-" + re.sub(r"\.\d+$", "", cid), \
            f"https://www.wavve.com/player/stream/vod?contentid={cid}"
    if m := TVING_ID.search(url):
        return "tving", "tv-" + m.group(1), f"https://www.tving.com/player/{m.group(1)}"
    if m := NETFLIX_ID.search(url):
        return "netflix", "nf-" + m.group(2), f"https://www.netflix.com/{m.group(1)}/{m.group(2)}"
    if m := FANS_ID.search(url):
        return "fans", m.group(1), None
    raise InputError(f"지원하지 않는 링크입니다: `{url}` (유튜브·틱톡·웨이브·티빙·넷플릭스·팬즈만 가능)",
                     f"Unsupported link: `{url}` (YouTube, TikTok, Wavve, TVING, Netflix and FANS only)")


def parse_links(text, fallback_date):
    """Return [{source, id, url, date, title, thumb, short}] in the order given.

    Line format: `link | title | date | thumbnail` (extras in any order, recognised by shape).
    `date` is the line's date, else fallback_date (the form's date field), else None.
    """
    out = []
    for line in filter(None, (l.strip() for l in text.split("\n"))):
        parts = [p.strip() for p in line.split("|")]
        head = parts[0].split()
        link, extras = head[0], [" ".join(head[1:])] + parts[1:]
        source, vid, url = identify(link)
        item = {"source": source, "id": vid, "url": url, "date": fallback_date, "title": "",
                "thumb": "", "short": "/shorts/" in link}
        for extra in filter(None, extras):
            t = TIME.fullmatch(extra)
            if t and (t.group(1) is None or DATE.fullmatch(t.group(1))):
                if int(t.group(2)) > 23 or int(t.group(3)) > 59:
                    raise InputError(f"없는 시각입니다: `{extra}`", f"Invalid time: `{extra}`")
                item["time"] = f"{int(t.group(2)):02}:{t.group(3)}"
                extra = t.group(1)
                if not extra:
                    continue
            if DATE.fullmatch(extra):
                item["date"] = parse_date(extra)
            elif re.match(r"^https?://", extra):
                yt = YOUTUBE_ID.search(extra)
                item["thumb"] = f"https://i.ytimg.com/vi/{yt.group(1)}/mqdefault.jpg" if yt else extra
            else:
                item["title"] = extra
        out.append(item)
    if not out:
        raise InputError("링크를 1개 이상 넣어 주세요.", "Please add at least one link.")
    ids = [i["id"] for i in out]
    if len(set(ids)) != len(ids):
        raise InputError("같은 영상이 두 번 들어 있습니다.", "The same video is listed twice.")
    return out


# ---------- fetching ----------

def fetch(url, timeout=20):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def resolve_redirect(url):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=20) as r:
            return r.geturl()
    except Exception:
        return url


def youtube_info(vid):
    url = "https://www.youtube.com/oembed?format=json&url=" + urllib.parse.quote(
        f"https://www.youtube.com/watch?v={vid}", safe="")
    try:
        d = json.loads(fetch(url))
        return d.get("title", ""), d.get("author_name", "").strip()
    except Exception as e:
        raise InputError(f"유튜브에서 영상 정보를 가져오지 못했습니다: `{vid}` ({e}). 비공개·삭제된 영상인지 확인해 주세요.",
                         f"Could not read video info from YouTube: `{vid}` ({e}). Is it private or deleted?")


def tiktok_date(vid):
    """TikTok ids start with the upload time in seconds (top 32 bits)."""
    return datetime.datetime.fromtimestamp(int(vid) >> 32, KST).date().isoformat()


def tving_thumb(episode):
    try:
        page = fetch(f"https://www.tving.com/contents/{episode}")
    except Exception:
        return ""
    m = re.search(r'"episode_image":\[\{"url":"([^"]+)"', page)
    return "https://image.tving.com" + html.unescape(m.group(1)).replace("\\u002F", "/") if m else ""


# ---------- building records ----------

def resolve_date(item):
    if item["date"]:
        return item["date"]
    name = SOURCE_NAMES[item["source"]]
    if item["source"] == "tiktok":
        return tiktok_date(item["id"])
    # YouTube's publish date cannot be read from GitHub's servers without an API key, so it is typed
    raise InputError(f"{name} 영상은 날짜가 필요합니다 (한국 시간): `{item['id']}` (링크 뒤에 `| 날짜`, 예: 2026-11-04)",
                     f"{name} videos need a date (Korea time): `{item['id']}` (add `| date` after the link, e.g. 2026-11-04)")


def new_video(item, *, playlist_channel, member, vertical):
    source = item["source"]
    name = SOURCE_NAMES[source]
    v = {"source": source, "title": item["title"], "date": resolve_date(item)}
    if item.get("time"):
        if source != "fans":
            raise InputError(f"시각은 팬즈 라이브에만 씁니다: `{item['id']}`",
                             f"A time is only for FANS lives: `{item['id']}`")
        v["time"] = item["time"]
    if source == "youtube":
        yt_title, yt_channel = youtube_info(item["id"])
        v["title"] = v["title"] or yt_title
        if yt_channel and yt_channel != playlist_channel:
            v["channel"] = yt_channel
    elif not v["title"]:
        raise InputError(f"{name} 영상은 제목이 필요합니다: `{item['id']}` (링크 뒤에 `| 제목` 을 붙여 주세요)",
                         f"{name} videos need a title: `{item['id']}` (add `| title` after the link)")
    if source in nd.SOURCE_LABELS:
        v["url"] = item["url"]
        thumb = item["thumb"] or (tving_thumb(item["id"][3:]) if source == "tving" else "")
        if not thumb:
            raise InputError(f"{name} 영상은 썸네일이 필요합니다: `{item['id']}` (이미지 주소나 유튜브 링크를 `|` 뒤에)",
                             f"{name} videos need a thumbnail: `{item['id']}` (an image URL or YouTube link after `|`)")
        v["thumb"] = thumb
    if source == "fans":
        if not item["thumb"]:
            raise InputError(f"팬즈 라이브는 썸네일이 필요합니다: `{item['id']}` (팬즈 앱의 이미지 주소를 `|` 뒤에)",
                             f"FANS lives need a thumbnail: `{item['id']}` (the image address from the FANS app after `|`)")
        v["thumb"] = item["thumb"]
    if vertical or item["short"]:
        v["vertical"] = True
    if member:
        v["members"] = [member]
    return v


def insert_by_date(ids, vid, date, videos):
    pos = max((n + 1 for n, i in enumerate(ids) if videos[i]["date"] <= date), default=0)
    ids.insert(pos, vid)


# ---------- commands ----------

def add_videos(form, data):
    """Add the links to every playlist named in the playlist field (one per line)."""
    albums, members, videos, playlists = data
    lines = [l.strip() for l in form.get(F_TARGET, "").split("\n") if l.strip()]
    if not lines:
        raise InputError("재생목록을 입력해 주세요.", "Please enter a playlist.")
    by_id = {p["id"]: p for p in playlists}
    targets = list(dict.fromkeys(find_target(l, playlists) for l in lines))  # keep order, drop repeats
    chosen = [by_id[t] for t in targets]

    items = parse_links(form.get(F_LINKS, ""), parse_date(form[F_DATE]) if form.get(F_DATE) else None)
    member_m = re.search(r"\(([A-Z]+)\)", form.get(F_MEMBER, ""))
    member = member_m.group(1) if member_m else None
    vertical = f"- [x] {VERTICAL}".lower() in form.get(F_OPTIONS, "").lower()
    solo = any(needs_member(p) for p in chosen)
    if solo and not member:
        raise InputError("멤버 솔로 시리즈와 팬즈 라이브에는 멤버를 골라야 합니다. 여러 멤버 영상은 유닛 시리즈에 넣어 주세요.",
                         "The member-solo series and FANS lives need a member. "
                         "Put videos with several members in a unit series.")

    # check every playlist before changing anything
    for p in chosen:
        for item in items:
            name = SOURCE_NAMES[item["source"]]
            if item["source"] not in allowed_sources(p["kind"]):
                raise InputError(f"{name} 영상은 이 재생목록에 넣을 수 없습니다: `{item['id']}` → {p['title']} (`{p['id']}`)",
                                 f"{name} videos cannot go into this playlist: `{item['id']}` → {p['title']} (`{p['id']}`)")
            if item["id"] in p["videos"]:
                raise InputError(f"이미 이 재생목록에 있는 영상입니다: `{item['id']}` → {p['title']} (`{p['id']}`)",
                                 f"Already in this playlist: `{item['id']}` → {p['title']} (`{p['id']}`)")

    # the channel shown for a YouTube video is compared with a regular playlist's (series show none)
    base = next((p for p in chosen if p["kind"] != nd.SERIES), chosen[0])
    channel = base.get("channel") or IMPLIED_CHANNEL.get(base["kind"], "")
    for item in items:
        vid = item["id"]
        if vid not in videos:
            videos[vid] = new_video(item, playlist_channel=channel, member=member, vertical=vertical)
        elif solo:
            tagged = videos[vid].get("members")
            if tagged and tagged != [member]:
                raise InputError(f"이 영상은 이미 다른 멤버로 표시되어 있습니다: `{vid}` ({', '.join(tagged)})",
                                 f"This video is already tagged with another member: `{vid}` ({', '.join(tagged)})")
            videos[vid]["members"] = [member]
        for p in chosen:
            insert_by_date(p["videos"], vid, videos[vid]["date"], videos)

    summary = []
    for p in chosen:
        summary += [f"✅ **{option_label(p)}** 에 {len(items)}개 추가했습니다. / Added {len(items)}.", ""]
        summary += [video_line(i["id"], videos[i["id"]]) for i in items] + [""]
    return f"새 영상 {len(items)}개 추가 ({today()})", "\n".join(summary).strip()


def slugify(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def make_playlist_id(kind, title, items, url_name, taken):
    """Upstream's id style: a typed English name (tv-weekly-idol), g1-<video> for single-video
    guest appearances, otherwise <prefix>-<slug>-<md5 of the title>[:6] (g-chuu-can-do-it-fd32c9)."""
    prefix = NEW_PLAYLIST_KINDS[kind][0]
    if url_name:
        if not slugify(url_name):
            raise InputError("주소 이름은 영문·숫자로 써 주세요.", "Write the URL name in English letters or digits.")
        pid = "-".join(filter(None, [URL_NAME_PREFIX[kind], slugify(url_name)]))
    elif kind == "guest" and len(items) == 1:
        pid = f"g1-{items[0]['id']}"
    else:
        pid = "-".join(filter(None, [prefix, slugify(title), hashlib.md5(title.encode()).hexdigest()[:6]]))
    if pid in taken:
        raise InputError(f"재생목록 id가 겹칩니다: `{pid}`. 주소 이름이나 제목을 바꿔 주세요.",
                         f"Playlist id already exists: `{pid}`. Change the URL name or the title.")
    return pid


def add_playlist(form, data):
    albums, members, videos, playlists = data
    m = re.search(r"\(([a-z]+)\)\s*$", form.get(F_KIND, ""))
    if not m or m.group(1) not in NEW_PLAYLIST_KINDS:
        raise InputError("재생목록 종류를 선택해 주세요.", "Please choose a playlist kind.")
    kind = m.group(1)
    prefix, default_channel = NEW_PLAYLIST_KINDS[kind]
    title = form.get(F_NEW_TITLE, "").strip()
    if not title:
        raise InputError("재생목록 제목을 입력해 주세요.", "Please enter a playlist title.")
    if kind == nd.FANS:
        return add_fans_tier(form, data, title)
    if kind == DIARY:
        return add_live_diary(form, data, title)
    same = next((p for p in playlists if p["kind"] == kind and p["title"] == title), None)
    if same:
        raise InputError(f"같은 이름의 재생목록이 이미 있습니다: `{same['id']}`. 영상을 넣으려면 '새 영상 추가'를 쓰세요.",
                         f"A playlist with this name exists: `{same['id']}`. Use 'Add videos' to add to it.")
    items = parse_links(form.get(F_LINKS, ""), parse_date(form[F_DATE]) if form.get(F_DATE) else None)
    for item in items:
        if item["source"] not in allowed_sources(kind):
            raise InputError(f"{SOURCE_NAMES[item['source']]} 영상은 이 종류의 재생목록에 넣을 수 없습니다.",
                             f"{SOURCE_NAMES[item['source']]} videos cannot go into this kind of playlist.")

    channel = form.get(F_CHANNEL, "").strip() or default_channel
    if channel == "":
        raise InputError("방송 재생목록은 방송사를 채널 칸에 써 주세요 (예: KBS 2TV, MBC, tvN).",
                         "TV playlists need the broadcaster in the channel field (e.g. KBS 2TV, MBC, tvN).")
    if channel is None:
        first = items[0]
        if first["source"] != "youtube":
            raise InputError("첫 링크가 유튜브가 아니면 채널을 직접 써 주세요.",
                             "When the first link is not YouTube, please type the channel.")
        channel = youtube_info(first["id"])[1]
    pid = make_playlist_id(kind, title, items, form.get(F_URL_NAME, "").strip(), {p["id"] for p in playlists})
    p = {"id": pid, "kind": kind, "title": title, "channel": channel}
    if form.get(F_DESC, "").strip():
        p["desc"] = form[F_DESC].strip()
    p["videos"] = []
    for item in items:
        if item["id"] not in videos:
            videos[item["id"]] = new_video(item, playlist_channel=channel, member=None, vertical=False)
        insert_by_date(p["videos"], item["id"], videos[item["id"]]["date"], videos)
    last_same_kind = max((n for n, q in enumerate(playlists) if q["kind"] == kind), default=len(playlists) - 1)
    playlists.insert(last_same_kind + 1, p)

    summary = [f"✅ 새 재생목록 **{option_label(p)}** 을 만들고 영상 {len(items)}개를 넣었습니다. / "
               f"Created with {len(items)} videos.", ""]
    summary += [video_line(i, videos[i]) for i in p["videos"]]
    summary += ["", "사이트가 갱신되면 검색 페이지(add.html)에도 나타납니다. / It appears on the search page (add.html) once the site updates."]
    return f"새 재생목록 추가: {title} (영상 {len(items)}개)", "\n".join(summary)


def add_live_diary(form, data, year):
    """A yearly live diary: live-diary-YYYY; the page translates its title and description."""
    albums, members, videos, playlists = data
    if not re.fullmatch(r"\d{4}", year):
        raise InputError("라이브 다이어리는 제목 칸에 연도만 써 주세요 (예: 2027).",
                         "For a live diary, put only the year in the title field (e.g. 2027).")
    pid = f"live-diary-{year}"
    if any(p["id"] == pid for p in playlists):
        raise InputError(f"이미 있는 라이브 다이어리입니다: `{pid}`", f"This live diary already exists: `{pid}`")
    items = parse_links(form.get(F_LINKS, ""), parse_date(form[F_DATE]) if form.get(F_DATE) else None)
    p = {"id": pid, "kind": "live", "title": f"{KIND_LABELS[DIARY][0]} {year}", "channel": "NMIXX",
         "desc": f"{year}년에 켠 라이브 모음입니다.", "diary": True, "videos": []}
    for item in items:
        if item["source"] not in allowed_sources("live"):
            raise InputError(f"{SOURCE_NAMES[item['source']]} 영상은 라이브 다이어리에 넣을 수 없습니다.",
                             f"{SOURCE_NAMES[item['source']]} videos cannot go into a live diary.")
        if item["id"] not in videos:
            videos[item["id"]] = new_video(item, playlist_channel="NMIXX", member=None, vertical=False)
        insert_by_date(p["videos"], item["id"], videos[item["id"]]["date"], videos)
    last = max((n for n, q in enumerate(playlists) if q.get("diary")), default=len(playlists) - 1)
    playlists.insert(last + 1, p)
    summary = [f"✅ 새 라이브 다이어리 **{option_label(p)}** 을 만들고 영상 {len(items)}개를 넣었습니다. / "
               f"Created live diary with {len(items)} videos.", ""]
    summary += [video_line(i, videos[i]) for i in p["videos"]]
    return f"새 라이브 다이어리 추가: {year} (영상 {len(items)}개)", "\n".join(summary)


def add_fans_tier(form, data, tier):
    """A FANS membership tier (e.g. 'NSWER 5th') becomes a fan-live playlist; the page titles it itself."""
    albums, members, videos, playlists = data
    pid = nd.fans_id(tier)
    if any(p["id"] == pid for p in playlists):
        raise InputError(f"이미 있는 팬즈 티어입니다: `{pid}`. 영상을 넣으려면 '새 영상 추가'를 쓰세요.",
                         f"This FANS tier already exists: `{pid}`. Use 'Add videos' to add to it.")
    member_m = re.search(r"\(([A-Z]+)\)", form.get(F_MEMBER, ""))
    if not member_m:
        raise InputError("팬즈 라이브는 멤버를 골라야 합니다.", "FANS lives need a member.")
    items = parse_links(form.get(F_LINKS, ""), parse_date(form[F_DATE]) if form.get(F_DATE) else None)
    p = {"id": pid, "kind": nd.FANS, "title": nd.fans_title(tier), "tier": tier, "videos": []}
    for item in items:
        if item["source"] != "fans":
            raise InputError("팬즈 라이브에는 팬즈 링크만 넣을 수 있습니다.", "Only FANS links can go into a FANS tier.")
        if item["id"] in videos:
            raise InputError(f"이미 있는 팬즈 라이브입니다: `{item['id']}`", f"This FANS live already exists: `{item['id']}`")
        videos[item["id"]] = new_video(item, playlist_channel="", member=member_m.group(1), vertical=False)
        insert_by_date(p["videos"], item["id"], videos[item["id"]]["date"], videos)
    last = max((n for n, q in enumerate(playlists) if q["kind"] == nd.FANS), default=len(playlists) - 1)
    playlists.insert(last + 1, p)
    summary = [f"✅ 새 팬즈 티어 **{option_label(p)}** 을 만들고 라이브 {len(items)}개를 넣었습니다. / "
               f"Created FANS tier with {len(items)} lives.", ""]
    summary += [video_line(i, videos[i]) for i in p["videos"]]
    return f"새 팬즈 티어 추가: {tier} (라이브 {len(items)}개)", "\n".join(summary)


def video_line(vid, v):
    link = v.get("url") or {"tiktok": f"https://www.tiktok.com/video/{vid}",
                            "fans": f"https://app.fans/community/nmixx/media/{vid}"}.get(v["source"], f"https://youtu.be/{vid}")
    extras = [v["date"], v["title"], v.get("channel"), "세로" if v.get("vertical") else None,
              ",".join(v.get("members", [])) or None, v.get("era")]
    return "- " + " · ".join(filter(None, extras)) + f" — {link}"


def add():
    form = parse_issue(os.environ["ISSUE_BODY"])
    data = nd.load()
    handler = add_playlist if F_KIND in form else add_videos
    message, summary = handler(form, data)
    errors = validate(*data, check_files=False)
    if errors:
        raise RuntimeError("validation failed:\n" + "\n".join(errors))
    nd.save(*data)
    errors = validate(*nd.load())
    if errors:
        raise RuntimeError("validation failed after saving:\n" + "\n".join(errors))
    write_outputs(commit_message=message, summary=summary)


def write_outputs(**kv):
    eof = f"EOF_{uuid.uuid4().hex}"
    text = "".join(f"{k}<<{eof}\n{v}\n{eof}\n" for k, v in kv.items())
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(text)
    else:
        print(text)


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "sync-form":
        return sync_form()
    if cmd != "add":
        sys.exit(__doc__)
    try:
        add()
    except InputError as e:
        write_outputs(error=f"❌ {e}\n\n이슈 내용을 수정하면 자동으로 다시 시도합니다. / "
                            "Edit the issue to try again automatically.")
        sys.exit(1)


if __name__ == "__main__":
    main()
