import argparse
import csv
import json
import os
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request


API_BASE = "https://dnf-api.qq.com/a20260309dnfsz"
REFERER = "https://dnf.qq.com/act/a20260114cloth/index.html"


PART_ORDER = [
    "hair",
    "cap",
    "face",
    "neck",
    "coat",
    "belt",
    "pants",
    "shoes",
    "skin",
    "weapon",
]


def _sanitize_filename(name: str) -> str:
    name = name.strip()
    name = re.sub(r'[\\/:*?"<>|]+', "_", name)
    name = re.sub(r"\s+", " ", name)
    return name[:120] if len(name) > 120 else name


def _format_grade(num: int) -> str:
    return {
        1: "普通装扮",
        2: "高级装扮",
        3: "稀有装扮",
        4: "神器装扮",
    }.get(num, "无等级装扮")


def _http_json(
    url: str,
    *,
    referer: str,
    timeout: int,
    retries: int,
    backoff_base: float,
    backoff_jitter: float,
) -> dict:
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0",
                    "Referer": referer,
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
            return json.loads(raw.decode("utf-8", "ignore"))
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, ValueError) as e:
            last_err = e
            if attempt >= retries:
                break
            sleep_s = backoff_base * (2**attempt) + random.random() * backoff_jitter
            time.sleep(sleep_s)
    raise RuntimeError(f"请求失败: {url}") from last_err


def _api_url(api_base: str, path: str, params: dict | None = None) -> str:
    base = api_base.rstrip("/")
    if not path.startswith("/"):
        path = "/" + path
    url = base + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    return url


def get_jobs(api_base: str, *, referer: str, timeout: int, retries: int) -> list[dict]:
    url = _api_url(api_base, "/api/getJobs")
    res = _http_json(
        url,
        referer=referer,
        timeout=timeout,
        retries=retries,
        backoff_base=0.6,
        backoff_jitter=0.4,
    )
    if res.get("code") != 0 or not isinstance(res.get("data"), list):
        raise RuntimeError(f"getJobs 返回异常: {res}")
    return res["data"]


def get_parts(api_base: str, *, referer: str, timeout: int, retries: int) -> dict[str, str]:
    url = _api_url(api_base, "/api/getParts")
    res = _http_json(
        url,
        referer=referer,
        timeout=timeout,
        retries=retries,
        backoff_base=0.6,
        backoff_jitter=0.4,
    )
    if res.get("code") != 0 or not isinstance(res.get("data"), list):
        raise RuntimeError(f"getParts 返回异常: {res}")
    return {p["id"]: p["name"] for p in res["data"] if isinstance(p, dict) and "id" in p and "name" in p}


def get_costumes(
    api_base: str,
    *,
    job: int,
    part: str,
    referer: str,
    timeout: int,
    retries: int,
) -> list[dict]:
    url = _api_url(api_base, "/api/getCostume", {"job": job, "part": part})
    res = _http_json(
        url,
        referer=referer,
        timeout=timeout,
        retries=retries,
        backoff_base=0.6,
        backoff_jitter=0.6,
    )
    if res.get("code") != 0 or not isinstance(res.get("data"), dict):
        raise RuntimeError(f"getCostume 返回异常: job={job} part={part} res={res}")
    data = res["data"]
    items = data.get("list")
    if not isinstance(items, list):
        raise RuntimeError(f"getCostume data.list 非数组: job={job} part={part} data={data}")
    return items


def _iter_selected_jobs(jobs: list[dict], allow_job_ids: set[int] | None) -> list[dict]:
    if not allow_job_ids:
        return jobs
    selected: list[dict] = []
    for j in jobs:
        if isinstance(j, dict) and isinstance(j.get("id"), int) and j["id"] in allow_job_ids:
            selected.append(j)
    return selected


def _iter_selected_parts(parts: list[str], allow_parts: set[str] | None) -> list[str]:
    if not allow_parts:
        return parts
    return [p for p in parts if p in allow_parts]


def scrape_to_csv(
    *,
    api_base: str,
    referer: str,
    output_dir: str,
    timeout: int,
    retries: int,
    min_delay_s: float,
    max_delay_s: float,
    allow_job_ids: set[int] | None,
    allow_parts: set[str] | None,
) -> list[str]:
    jobs = get_jobs(api_base, referer=referer, timeout=timeout, retries=retries)
    part_id_to_name = get_parts(api_base, referer=referer, timeout=timeout, retries=retries)
    os.makedirs(output_dir, exist_ok=True)

    written_files: list[str] = []
    jobs = _iter_selected_jobs(jobs, allow_job_ids)
    parts = _iter_selected_parts(PART_ORDER, allow_parts)

    header = ["部位名称", "时装名称", "参数1", "参数2", "参数3", "品质", "来源"]

    for job in jobs:
        job_id = job.get("id")
        job_name = job.get("name") or str(job_id)
        if not isinstance(job_id, int):
            continue

        file_name = f"{job_id:02d}_{_sanitize_filename(str(job_name))}.csv"
        file_path = os.path.join(output_dir, file_name)
        with open(file_path, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(header)

            for part in parts:
                if min_delay_s > 0 or max_delay_s > 0:
                    time.sleep(random.uniform(min_delay_s, max_delay_s))

                items = get_costumes(
                    api_base,
                    job=job_id,
                    part=part,
                    referer=referer,
                    timeout=timeout,
                    retries=retries,
                )
                part_name = part_id_to_name.get(part, part)
                for it in items:
                    if not isinstance(it, dict):
                        continue
                    costume_index = it.get("costumeIndex", "")
                    name = it.get("name", "")
                    icon = it.get("icon", "")
                    grade = it.get("grade")
                    packages = it.get("packages") or []
                    source = ""
                    if isinstance(packages, list) and packages:
                        names = [p.get("name", "") for p in packages if isinstance(p, dict)]
                        names = [n for n in names if n]
                        source = "|".join(names)

                    writer.writerow(
                        [
                            part_name,
                            name,
                            costume_index,
                            part,
                            icon,
                            _format_grade(int(grade)) if isinstance(grade, int) else _format_grade(-1),
                            source,
                        ]
                    )

        written_files.append(file_path)

    return written_files


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", default="fashion_lab_csv")
    parser.add_argument("--api-base", default=API_BASE)
    parser.add_argument("--referer", default=REFERER)
    parser.add_argument("--timeout", type=int, default=30)
    parser.add_argument("--retries", type=int, default=4)
    parser.add_argument("--min-delay", type=float, default=0.05)
    parser.add_argument("--max-delay", type=float, default=0.15)
    parser.add_argument("--jobs", default="", help="只爬指定职业 id，逗号分隔，例如: 0,1,2")
    parser.add_argument("--parts", default="", help="只爬指定部位 id，逗号分隔，例如: hair,cap,weapon")
    args = parser.parse_args()

    allow_job_ids: set[int] | None = None
    if args.jobs.strip():
        allow_job_ids = {int(x.strip()) for x in args.jobs.split(",") if x.strip()}

    allow_parts: set[str] | None = None
    if args.parts.strip():
        allow_parts = {x.strip() for x in args.parts.split(",") if x.strip()}

    written = scrape_to_csv(
        api_base=args.api_base,
        referer=args.referer,
        output_dir=args.output_dir,
        timeout=args.timeout,
        retries=args.retries,
        min_delay_s=max(0.0, args.min_delay),
        max_delay_s=max(0.0, args.max_delay),
        allow_job_ids=allow_job_ids,
        allow_parts=allow_parts,
    )
    print(f"完成: 输出 {len(written)} 个 CSV 到 {os.path.abspath(args.output_dir)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

