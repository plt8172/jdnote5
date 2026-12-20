#!/usr/bin/env python3
"""외국계 회사 채용 사이트에서 한국 근무 공고를 모아 candidates.json을 만든다.

    python3 scripts/fetch_jobs.py                 # 전체 회사, 새 공고만
    python3 scripts/fetch_jobs.py --company lam   # 한 회사만
    python3 scripts/fetch_jobs.py --include-seen  # 이미 다룬 공고도 포함

회사별 방식 (각 사이트 robots.txt가 허용하는 경로만 쓴다):
    lam, infineon      Eightfold 공개 JSON  /api/pcsx/search, /api/pcsx/position_details
    amat, synopsys     /sitemap.xml의 한국 도시 /job/ URL → 상세 페이지 JSON-LD(JobPosting)
    nvidia, cadence    Workday 공개 JSON  POST /wday/cxs/<회사>/<사이트>/jobs (한국 필터) → 상세 GET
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
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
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
    if NON_ENGINEERING.search(department or ""):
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


# ── Eightfold (Lam Research, Infineon) ───────────────────────

LAM = "https://careers.lamresearch.com"
INFINEON = "https://jobs.infineon.com"


def fetch_eightfold(company: str, base: str, domain: str, korea_locations) -> list[dict]:
    """korea_locations(position) → 한국 근무지 이름 목록. 비면 그 공고는 뺀다."""
    positions, start = [], 0
    while True:
        query = urllib.parse.urlencode({"domain": domain, "location": "South Korea", "start": start})
        data = json.loads(fetch(f"{base}/api/pcsx/search?{query}"))["data"]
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
        detail = json.loads(fetch(f"{base}/api/pcsx/position_details?{query}"))["data"]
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


def fetch_infineon() -> list[dict]:
    # Infineon은 locations가 도시 이름뿐이라 standardizedLocations("…, KR")로 나라를 확인한다.
    def korea(position: dict) -> list[str]:
        if not any(re.search(r",\s*KR$", str(loc)) for loc in position.get("standardizedLocations") or []):
            return []
        return list(position.get("locations") or ["South Korea"])
    return fetch_eightfold("infineon", INFINEON, "infineon.com", korea)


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
WORKDAY_PAUSE = 8
WORKDAY_DETAIL_LIMIT = 15


def fetch_json(url: str, body: dict | None = None, timeout: int = 30, retries: int = 3):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json", "Content-Type": "application/json"}
    for attempt in range(retries + 1):
        time.sleep(WORKDAY_PAUSE)
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers), timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8", errors="replace"))
        except (urllib.error.URLError, TimeoutError) as error:
            if attempt == retries:
                raise RuntimeError(f"{url}: {error}") from error
            # 429(요청 과다)는 길게 쉬었다가 다시 한다.
            time.sleep((60 if getattr(error, "code", None) == 429 else 3) * (attempt + 1))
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
    return [j for j in map(detail, todo[:WORKDAY_DETAIL_LIMIT]) if j]


def seen_ids() -> set[str]:
    return set(json.loads(SEEN_PATH.read_text(encoding="utf-8")).get("ids", {})) if SEEN_PATH.exists() else set()


def fetch_nvidia() -> list[dict]:
    return fetch_workday("nvidia", "nvidia.wd5.myworkdayjobs.com", "nvidia", "NVIDIAExternalCareerSite",
                         "locationHierarchy1", "2fcb99c455831013ea52c61ded6e327e", seen_ids())


def fetch_cadence() -> list[dict]:
    return fetch_workday("cadence", "cadence.wd1.myworkdayjobs.com", "cadence", "External_Careers",
                         "Location_Country", KOREA_WORKDAY_ID, seen_ids())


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
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--company", choices=sorted(COMPANIES), action="append", help="이 회사만 (여러 번 지정 가능)")
    parser.add_argument("--include-seen", action="store_true")
    parser.add_argument("--out", type=Path, default=OUT_PATH)
    args = parser.parse_args()

    seen = json.loads(SEEN_PATH.read_text(encoding="utf-8")).get("ids", {}) if SEEN_PATH.exists() else {}
    jobs, failed = [], 0
    for name in args.company or sorted(COMPANIES):
        started = time.time()
        try:
            found = COMPANIES[name]()
        except Exception as error:  # 한 회사가 실패해도 나머지는 계속한다.
            failed += 1
            print(f"[FAIL] {name}: {error}", file=sys.stderr)
            continue
        fresh = [j for j in found if args.include_seen or j["id"] not in seen]
        print(f"[ok  ] {name}: 한국 공고 {len(found)}건, 새 공고 {len(fresh)}건 ({time.time() - started:.0f}s)", file=sys.stderr)
        jobs += fresh

    jobs.sort(key=lambda j: j["posted"], reverse=True)
    jobs.sort(key=lambda j: not j["engineering"])
    args.out.write_text(json.dumps({"fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "jobs": jobs},
                                   ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{len(jobs)}건 → {args.out}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
