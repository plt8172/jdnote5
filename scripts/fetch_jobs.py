#!/usr/bin/env python3
"""외국계 회사 채용 사이트에서 한국 근무 공고를 모아 candidates.json을 만든다.

    python3 scripts/fetch_jobs.py                 # 전체 회사, 새 공고만
    python3 scripts/fetch_jobs.py --company lam   # 한 회사만
    python3 scripts/fetch_jobs.py --include-seen  # 이미 다룬 공고도 포함

회사별 방식 (각 사이트 robots.txt가 허용하는 경로만 쓴다):
    lam, infineon, micron, qualcomm
                       Eightfold 공개 JSON  /api/pcsx/search, /api/pcsx/position_details
    amat, synopsys     /sitemap.xml의 한국 도시 /job/ URL → 상세 페이지 JSON-LD(JobPosting)
    nvidia, cadence    Workday 공개 JSON  POST /wday/cxs/<회사>/<사이트>/jobs (한국 필터) → 상세 GET
    apple              /en-us/search?location=korea-KOR 와 상세 페이지의 __staticRouterHydrationData
    asml   /en/job_posting-sitemap.xml → 상세 페이지 __NEXT_DATA__ jobData
           (근무지가 상세 페이지에만 있어 처음 한 번은 전체를 읽는다. 결과는
            state/asml_index.json에 남겨 다음부터는 새 URL만 읽는다)

출력 candidates.json (저장소에 커밋하지 않는다):
    {"fetched_at": ..., "jobs": [{id, company, title, location, url, posted,
      department, engineering, description}]}
    description은 HTML을 걷어 낸 원문 JD (최대 8000자). 담당자 이름 같은 개인 정보는 담지 않는다.

state/seen.json에 있는 id는 건너뛴다. 기록은 scripts/mark_seen.py가 한다 (게시물을 만든 공고만).
종료 코드: 0 = 성공, 1 = 한 회사라도 실패 (나머지 회사 결과는 그대로 쓴다).
"""

from __future__ import annotations

import argparse
import html
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import http.cookiejar
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_PATH = ROOT / "candidates.json"
SEEN_PATH = ROOT / "state" / "seen.json"
ASML_INDEX_PATH = ROOT / "state" / "asml_index.json"
USER_AGENT = "Mozilla/5.0 (compatible; jdnote-job-digest/1.0)"
DESCRIPTION_LIMIT = 8000
AMAT_KR_CITIES = ("hwaseong", "pyeongtaek", "icheon", "seongnam", "cheongju", "cheonan", "seoul", "yongin", "suwon", "giheung")
# 엔지니어 직무 추정용. Claude가 최종 선별하므로 넓게 잡는다.
ENGINEERING = re.compile(r"engineer|technician|scientist|developer|architect|specialist|expert|r&d|process|field service|researcher|엔지니어|연구", re.I)
# 위 단어가 들어가도 엔지니어 직무가 아닌 것 (예: "Account Payable Specialist", 부서 "Finance").
NON_ENGINEERING = re.compile(
    r"financ|accounting|account(s)? (payable|receivable)|payroll|tax\b|treasury|controller|audit|"
    r"human resource|\bhr\b|recruit|talent acquisition|legal|counsel|paralegal|"
    r"logistic|procurement|purchas|sourcing|supply chain planning|"
    r"\bsales\b|account manager|account executive|marketing|public relations|communications|"
    r"business development|management support|administrat|assistant|secretary|coordinator|office manager|receptionist", re.I)


def fetch(url: str, timeout: int = 30, retries: int = 2) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "en"})
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read().decode("utf-8", errors="replace")
        except (urllib.error.URLError, TimeoutError) as error:
            if attempt == retries:
                raise RuntimeError(f"{url}: {error}") from error
            time.sleep(2 * (attempt + 1))
    raise AssertionError("unreachable")


def html_to_text(value: str) -> str:
    text = re.sub(r"<(br|/p|/li|/h\d|/div)\s*/?>", "\n", value or "", flags=re.I)
    text = re.sub(r"<li[^>]*>", "• ", text, flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    lines = [re.sub(r"[ \t ]+", " ", line).strip() for line in text.splitlines()]
    text = "\n".join(line for line in lines if line)
    return text[:DESCRIPTION_LIMIT]


def is_engineering(title: str, department: str = "") -> bool:
    """제목·부서로 엔지니어 직무인지 대강 가른다. Claude가 최종 선별하므로 애매하면 True."""
    if NON_ENGINEERING.search(department or "") and not re.search(r"engineer", department or "", re.I):
        return False
    if NON_ENGINEERING.search(title) and not re.search(r"engineer|엔지니어", title, re.I):
        return False
    return bool(ENGINEERING.search(f"{title} {department}"))


def job(company: str, native_id: str, title: str, location: str, url: str, posted: str,
        department: str = "", description: str = "") -> dict:
    slug = re.sub(r"[^a-z0-9]+", "-", str(native_id).lower()).strip("-")
    return {
        "id": f"{company}-{slug}"[:64],
        "company": company,
        "title": title.strip(),
        "location": location,
        "url": url,
        "posted": posted[:10] if posted else "",
        "department": department or "",
        "engineering": is_engineering(title, department),
        "description": description,
    }


# ── Eightfold (Lam Research, Infineon, Micron, Qualcomm) ─────

LAM = "https://careers.lamresearch.com"
INFINEON = "https://jobs.infineon.com"
MICRON = "https://careers.micron.com"
QUALCOMM = "https://careers.qualcomm.com"


def fetch_eightfold(company: str, base: str, domain: str, korea_locations) -> list[dict]:
    """korea_locations(position) → 한국 근무지 이름 목록. 비면 그 공고는 뺀다."""
    # Qualcomm은 /careers 첫 페이지에서 받은 쿠키 없이 API를 부르면 429를 준다.
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    opener.addheaders = [("User-Agent", USER_AGENT), ("Accept-Language", "en")]

    def get(url: str) -> str:
        for attempt in range(3):
            try:
                with opener.open(url, timeout=30) as response:
                    return response.read().decode("utf-8", errors="replace")
            except (urllib.error.URLError, TimeoutError) as error:
                if attempt == 2:
                    raise RuntimeError(f"{url}: {error}") from error
                time.sleep(3 * (attempt + 1))
        raise AssertionError("unreachable")

    try:
        get(f"{base}/careers")
    except RuntimeError as error:  # 쿠키가 없어도 되는 사이트가 많으니 계속한다.
        print(f"  {company} 첫 페이지 실패 (계속): {error}", file=sys.stderr)
    positions, start = [], 0
    while True:
        query = urllib.parse.urlencode({"domain": domain, "location": "South Korea", "start": start})
        data = json.loads(get(f"{base}/api/pcsx/search?{query}"))["data"]
        batch = data.get("positions") or []
        positions += batch
        start += len(batch)
        if not batch or start >= int(data.get("count") or 0):
            break
    jobs = []
    for position in positions:
        locations = korea_locations(position)
        if not locations:
            continue
        query = urllib.parse.urlencode({"position_id": position["id"], "domain": domain})
        detail = json.loads(get(f"{base}/api/pcsx/position_details?{query}"))["data"]
        posted = datetime.fromtimestamp(position.get("postedTs") or 0, timezone.utc).date().isoformat()
        jobs.append(job(
            company, str(position.get("displayJobId") or position["id"]), position["name"],
            ", ".join(locations), f"{base}{position.get('positionUrl', '')}", posted, position.get("department", ""),
            html_to_text(detail.get("jobDescription", "")),
        ))
    return jobs


def fetch_lam() -> list[dict]:
    # standardizedLocations에는 엉뚱한 값이 섞여 있어 locations(KR-도시-번호)만 믿는다.
    def korea(position: dict) -> list[str]:
        return [re.sub(r"^KR-([A-Za-z-]+?)-\d+.*$", r"\1", loc)
                for loc in position.get("locations") or [] if loc.startswith("KR-")]
    return fetch_eightfold("lam", LAM, "lamresearch.com", korea)


def korea_standardized(position: dict) -> list[str]:
    """standardizedLocations 중 한국("Seoul,KR", "Changwon-si, Gyeongsangnam-do, KR", "KR")만 도시 이름으로."""
    names = []
    for loc in position.get("standardizedLocations") or []:
        loc = str(loc).strip()
        if loc == "KR":
            names.append("South Korea")
        elif re.search(r",\s*KR$", loc):
            names.append(loc.split(",")[0].strip())
    return names


def fetch_infineon() -> list[dict]:
    return fetch_eightfold("infineon", INFINEON, "infineon.com", korea_standardized)


def fetch_micron() -> list[dict]:
    return fetch_eightfold("micron", MICRON, "micron.com", korea_standardized)


def fetch_qualcomm() -> list[dict]:
    return fetch_eightfold("qualcomm", QUALCOMM, "qualcomm.com", korea_standardized)


# ── TalentBrew (Applied Materials, Synopsys) ─────────────────

AMAT = "https://jobs.appliedmaterials.com"
SYNOPSYS = "https://careers.synopsys.com"
SYNOPSYS_KR_CITIES = ("seongnam", "seoul", "yongin", "hwaseong", "pyeongtaek", "icheon", "suwon")


def talentbrew_detail(company: str, url: str) -> dict | None:
    page = fetch(url)
    for raw in re.findall(r'<script[^>]*ld\+json[^>]*>(.*?)</script>', page, re.S):
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if data.get("@type") != "JobPosting":
            continue
        place = data.get("jobLocation") or {}
        if isinstance(place, list):
            place = place[0] if place else {}
        address = place.get("address") or {}
        country = str(address.get("addressCountry") or "")
        if country and "korea" not in country.lower() and country.upper() not in ("KR", "KOR"):
            return None  # 도시 이름만 같은 다른 나라 공고
        location = ", ".join(v for v in (address.get("addressLocality"), address.get("addressRegion")) if v)
        native = url.rstrip("/").rsplit("/", 1)[-1]
        return job(company, native, html.unescape(data.get("title", "")), location or "South Korea", url,
                   data.get("datePosted", ""), data.get("occupationalCategory", "") or "",
                   html_to_text(data.get("description", "")))
    return None


def fetch_talentbrew(company: str, base: str, cities: tuple[str, ...]) -> list[dict]:
    sitemap = fetch(f"{base}/sitemap.xml")
    urls = [u for u in re.findall(r"<loc>([^<]+/job/[^<]+)</loc>", sitemap)
            if urllib.parse.urlsplit(u).path.split("/")[2].startswith(cities)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        return [j for j in pool.map(lambda u: talentbrew_detail(company, u), sorted(set(urls))) if j]


def fetch_amat() -> list[dict]:
    return fetch_talentbrew("amat", AMAT, AMAT_KR_CITIES)


def fetch_synopsys() -> list[dict]:
    # Synopsys의 datePosted는 공고를 고친 날짜로 바뀌기도 한다.
    return fetch_talentbrew("synopsys", SYNOPSYS, SYNOPSYS_KR_CITIES)


# ── Workday (NVIDIA, Cadence) ────────────────────────────────

KOREA_WORKDAY_ID = "7a5a2aadf9d34086a2bfbfd408bc28da"  # Workday 공통 국가 id: Korea, Republic of


# Workday는 1분에 10번쯤 부르면 429(요청 과다)를 주고 몇 분 막는다. 요청 사이에 넉넉히 쉬고,
# 상세는 최신 공고 WORKDAY_DETAIL_LIMIT건까지만 읽는다 (목록은 최신순).
# 429가 나면 그 회사는 거기까지 읽은 공고만 쓰고 끝낸다 (전체 실행이 너무 길어지지 않게).
WORKDAY_PAUSE = 8
WORKDAY_DETAIL_LIMIT = 12
WORKDAY_TIME_LIMIT = 240  # 초. 상세를 읽는 데 이 시간을 넘기면 멈춘다.


class RateLimited(RuntimeError):
    pass


def fetch_json(url: str, body: dict | None = None, timeout: int = 30, retries: int = 2):
    # Workday 앞단의 Cloudflare가 Python urllib 연결은 첫 요청부터 429로 막는다 (2026-12 확인).
    # curl은 같은 헤더로도 통과하므로 Workday 요청은 curl로 보낸다.
    command = ["curl", "-sS", "--compressed", "--max-time", str(timeout), "-w", "\n%{http_code}",
               "-H", f"User-Agent: {USER_AGENT}", "-H", "Accept: application/json"]
    if body is not None:
        command += ["-X", "POST", "-H", "Content-Type: application/json", "--data-binary", json.dumps(body)]
    command.append(url)
    for attempt in range(retries + 1):
        time.sleep(WORKDAY_PAUSE)
        result = subprocess.run(command, capture_output=True, text=True)
        text, _, code = result.stdout.rpartition("\n")
        if result.returncode == 0 and code == "200":
            return json.loads(text)
        if code == "429":
            raise RateLimited(f"{url}: HTTP 429")
        error = f"HTTP {code}" if result.returncode == 0 else result.stderr.strip()[:200]
        if attempt == retries:
            raise RuntimeError(f"{url}: {error}")
        time.sleep(3 * (attempt + 1))
    raise AssertionError("unreachable")


def fetch_workday(company: str, host: str, tenant: str, site: str, facet: str, value: str,
                  skip_ids: set[str] = frozenset()) -> list[dict]:
    api = f"https://{host}/wday/cxs/{tenant}/{site}"
    postings, offset = [], 0
    while True:
        data = fetch_json(f"{api}/jobs", {"appliedFacets": {facet: [value]}, "limit": 20, "offset": offset, "searchText": ""})
        batch = data.get("jobPostings") or []
        postings += batch
        offset += len(batch)
        if not batch or offset >= int(data.get("total") or 0):
            break

    def detail(posting: dict) -> dict | None:
        info = fetch_json(f"{api}{posting['externalPath']}").get("jobPostingInfo") or {}
        country = (info.get("country") or {}).get("id") or ((info.get("jobRequisitionLocation") or {}).get("country") or {}).get("id")
        if country and country != KOREA_WORKDAY_ID:
            return None
        # postedOn은 "30+ Days Ago" 같은 상대 표기라 startDate(게시 시작일)를 쓴다.
        return job(company, info.get("jobReqId") or native_id(posting), info.get("title", ""),
                   info.get("location") or posting.get("locationsText", ""),
                   info.get("externalUrl") or f"https://{host}/{site}{posting['externalPath']}",
                   info.get("startDate", ""), "", html_to_text(info.get("jobDescription", "")))

    def native_id(posting: dict) -> str:
        return (posting.get("bulletFields") or [posting["externalPath"].rsplit("_", 1)[-1]])[0]

    todo = [p for p in postings if job(company, native_id(p), "", "", "", "")["id"] not in skip_ids]
    started, jobs = time.time(), []
    for posting in todo[:WORKDAY_DETAIL_LIMIT]:
        if time.time() - started > WORKDAY_TIME_LIMIT:
            print(f"  {company}: 시간 상한, {len(jobs)}건까지만 읽음", file=sys.stderr)
            break
        try:
            found = detail(posting)
        except RateLimited as error:
            if not jobs:
                raise
            print(f"  {company}: 요청 제한(429), {len(jobs)}건까지만 읽음 ({error})", file=sys.stderr)
            break
        if found:
            jobs.append(found)
    return jobs


def seen_ids() -> set[str]:
    return set(json.loads(SEEN_PATH.read_text(encoding="utf-8")).get("ids", {})) if SEEN_PATH.exists() else set()


def fetch_nvidia() -> list[dict]:
    return fetch_workday("nvidia", "nvidia.wd5.myworkdayjobs.com", "nvidia", "NVIDIAExternalCareerSite",
                         "locationHierarchy1", "2fcb99c455831013ea52c61ded6e327e", seen_ids())


def fetch_cadence() -> list[dict]:
    return fetch_workday("cadence", "cadence.wd1.myworkdayjobs.com", "cadence", "External_Careers",
                         "Location_Country", KOREA_WORKDAY_ID, seen_ids())


# ── Apple ────────────────────────────────────────────────────

APPLE = "https://jobs.apple.com"


def apple_page_data(url: str) -> dict:
    page = fetch(url)
    match = re.search(r"window\.__staticRouterHydrationData\s*=\s*JSON\.parse\((\".*?\")\);", page, re.S)
    if not match:
        raise RuntimeError(f"{url}: 페이지 데이터 없음")
    return json.loads(json.loads(match.group(1))).get("loaderData") or {}


def fetch_apple() -> list[dict]:
    results, page_no = {}, 1
    while True:
        data = apple_page_data(f"{APPLE}/en-us/search?location=korea-KOR&page={page_no}").get("search") or {}
        batch = data.get("searchResults") or []
        for item in batch:
            results.setdefault(str(item["positionId"]), item)  # 같은 공고가 두 번 나오기도 한다
        if not batch or page_no * 20 >= int(data.get("totalRecords") or 0) or page_no >= 10:
            break
        page_no += 1

    def detail(item: dict) -> dict | None:
        url = f"{APPLE}/en-us/details/{item['positionId']}/{item.get('transformedPostingTitle') or 'job'}"
        info = (apple_page_data(url).get("jobDetails") or {}).get("jobsData") or {}
        if not info:
            return None
        sections = [("", info.get("jobSummary")), ("Description", info.get("description")),
                    ("Responsibilities", info.get("responsibilities")),
                    ("Minimum Qualifications", info.get("minimumQualifications")),
                    ("Preferred Qualifications", info.get("preferredQualifications"))]
        text = "\n\n".join(f"{title}\n{body}".strip() for title, body in sections if body and body != "None")
        locations = ", ".join(loc.get("name", "") for loc in item.get("locations") or []) or "Seoul"
        return job("apple", str(item["positionId"]), item.get("postingTitle", ""), locations, url,
                   item.get("postDateInGMT", ""), (item.get("team") or {}).get("teamName", ""),
                   text[:DESCRIPTION_LIMIT])

    with ThreadPoolExecutor(max_workers=3) as pool:
        return [j for j in pool.map(detail, results.values()) if j]


# ── ASML ─────────────────────────────────────────────────────

ASML = "https://www.asml.com"


def asml_job_data(url: str) -> dict | None:
    page = fetch(url)
    match = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    if not match:
        return None
    return (json.loads(match.group(1)).get("props", {}).get("pageProps", {}) or {}).get("jobData")


def fetch_asml() -> list[dict]:
    index = json.loads(ASML_INDEX_PATH.read_text(encoding="utf-8")) if ASML_INDEX_PATH.exists() else {}
    sitemap = fetch(f"{ASML}/en/job_posting-sitemap.xml")
    urls = sorted(set(re.findall(r"<loc>([^<]+/careers/find-your-job/[^<]+)</loc>", sitemap)))
    # 사이트맵에서 빠진 URL(마감된 공고)은 색인에서도 지운다.
    index = {u: v for u, v in index.items() if u in urls}
    unknown = [u for u in urls if u not in index]
    korea = [u for u in urls if index.get(u, {}).get("kr")]

    def check(url: str):
        try:
            return url, asml_job_data(url)
        except RuntimeError as error:
            print(f"  asml skip {url}: {error}", file=sys.stderr)
            return url, None

    jobs = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        # 한국 공고는 매번 다시 읽어 본문 변경·마감을 반영한다.
        for url, data in pool.map(check, unknown + korea):
            if data is None:
                continue
            is_kr = "korea" in str(data.get("country", "")).lower()
            index[url] = {"kr": is_kr}
            if not is_kr or str(data.get("status", "Open")).lower() != "open":
                continue
            jobs.append(job("asml", data.get("id") or url.rsplit("-", 1)[-1], data.get("displayJobTitle", ""),
                            data.get("location") or data.get("city", ""), url, data.get("datePosted", ""),
                            ", ".join(data.get("team") or []), html_to_text(data.get("descriptionExternal", ""))))
    ASML_INDEX_PATH.parent.mkdir(parents=True, exist_ok=True)
    ASML_INDEX_PATH.write_text(json.dumps(dict(sorted(index.items())), indent=0) + "\n", encoding="utf-8")
    return jobs


COMPANIES = {
    "lam": fetch_lam, "amat": fetch_amat, "asml": fetch_asml,
    "infineon": fetch_infineon, "synopsys": fetch_synopsys, "nvidia": fetch_nvidia, "cadence": fetch_cadence,
    "micron": fetch_micron, "qualcomm": fetch_qualcomm, "apple": fetch_apple,
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--company", choices=sorted(COMPANIES), action="append", help="이 회사만 (여러 번 지정 가능)")
    parser.add_argument("--include-seen", action="store_true")
    parser.add_argument("--out", type=Path, default=OUT_PATH)
    args = parser.parse_args()

    seen = json.loads(SEEN_PATH.read_text(encoding="utf-8")).get("ids", {}) if SEEN_PATH.exists() else {}
    def run(name: str):
        started = time.time()
        try:
            return name, COMPANIES[name](), time.time() - started, None
        except Exception as error:  # 한 회사가 실패해도 나머지는 계속한다.
            return name, [], time.time() - started, error

    # 회사마다 사이트가 달라 동시에 돌린다 (Workday가 느려서 차례로 돌리면 10분이 넘는다).
    names = args.company or sorted(COMPANIES)
    jobs, failed = [], 0
    with ThreadPoolExecutor(max_workers=len(names)) as pool:
        for name, found, elapsed, error in pool.map(run, names):
            if error is not None:
                failed += 1
                print(f"[FAIL] {name}: {error}", file=sys.stderr)
                continue
            fresh = [j for j in found if args.include_seen or j["id"] not in seen]
            print(f"[ok  ] {name}: 한국 공고 {len(found)}건, 새 공고 {len(fresh)}건 ({elapsed:.0f}s)", file=sys.stderr)
            jobs += fresh

    jobs.sort(key=lambda j: j["posted"], reverse=True)
    jobs.sort(key=lambda j: not j["engineering"])
    args.out.write_text(json.dumps({"fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "jobs": jobs},
                                   ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{len(jobs)}건 → {args.out}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
