"""Cloud runner for Sara Publisher (GitHub Actions).

Publishes the jobs in jobs/*.json whose time has come, so the PC can be off:
Instagram reels, Instagram carousels, Instagram stories and Facebook stories.
Media lives in draft GitHub releases; a draft is made public only for the few
minutes Meta needs to fetch it, then deleted.
Results go to jobs/done/<id>.json. Tokens come from repository secrets only.
"""
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

GRAPH = "https://graph.facebook.com/v27.0"
ROOT = Path(__file__).resolve().parent.parent
JOBS = ROOT / "jobs"
DONE = JOBS / "done"
WINDOW_MIN = int(os.environ.get("WINDOW_MIN", "50"))
REPO = os.environ.get("GITHUB_REPOSITORY", "")
ONLY = os.environ.get("ONLY_JOB", "").strip()


class JobError(Exception):
    pass


def now():
    return datetime.now(timezone.utc)


def log(msg):
    print(f"{now():%Y-%m-%d %H:%M:%S}Z {msg}", flush=True)


def token_for(brand):
    key = "META_PAGE_TOKEN__" + brand.upper().replace("-", "_")
    tok = os.environ.get(key)
    if not tok:
        raise JobError(f"missing secret {key}")
    return tok


def graph(method, path, tok, **params):
    params["access_token"] = tok
    url = f"{GRAPH}/{path}"
    for attempt in range(3):
        try:
            r = (requests.get(url, params=params, timeout=60) if method == "GET"
                 else requests.post(url, data=params, timeout=120))
            break
        except requests.RequestException as e:
            if attempt == 2:
                raise JobError(f"Meta connection: {type(e).__name__}")
            time.sleep(5)
    try:
        j = r.json()
    except ValueError:
        j = {}
    if r.status_code >= 400 or "error" in j:
        raise JobError(f"Meta {r.status_code}: {j.get('error', {}).get('message', r.text[:200])}")
    return j


def gh(*args):
    return subprocess.run(["gh", *args, "-R", REPO], capture_output=True, text=True)


def release_public(tag):
    r = gh("release", "edit", tag, "--draft=false")
    if r.returncode != 0:
        raise JobError(f"release {tag}: {r.stderr.strip()[:200]}")
    time.sleep(3)


def release_delete(tag):
    gh("release", "delete", tag, "--yes", "--cleanup-tag")


def asset_url(tag, name):
    return f"https://github.com/{REPO}/releases/download/{tag}/{name}"


def wait_container(cid, tok, minutes):
    deadline = time.time() + minutes * 60
    while True:
        s = graph("GET", cid, tok, fields="status_code,status")
        code = s.get("status_code")
        if code == "FINISHED":
            return
        if code in ("ERROR", "EXPIRED") or time.time() > deadline:
            raise JobError(f"Instagram container {code}: {s.get('status')}")
        time.sleep(10)


def sleep_until(when):
    wait = (when - now()).total_seconds()
    if wait > 0:
        log(f"waiting {int(wait)}s until {when:%H:%M:%S}Z")
        time.sleep(wait)
        return 0
    return int(-wait / 60) if wait < -120 else 0


def ig_publish(ig, tok, cid):
    mid = graph("POST", f"{ig}/media_publish", tok, creation_id=cid)["id"]
    try:
        link = graph("GET", mid, tok, fields="permalink").get("permalink", "")
    except JobError:
        link = ""
    return mid, link


def run_ig_reel(job, tok, when, test):
    ig, tag = job["ig_user_id"], job["tag"]
    params = {"media_type": "REELS", "video_url": asset_url(tag, job["video"]),
              "caption": job.get("caption", ""),
              "share_to_feed": "true" if job.get("share_to_feed", True) else "false"}
    if job.get("cover"):
        params["cover_url"] = asset_url(tag, job["cover"])
    if job.get("ai"):
        params["is_ai_generated"] = "true"
    cid = graph("POST", f"{ig}/media", tok, **params)["id"]
    wait_container(cid, tok, 30)
    if test:
        return {"container_id": cid, "note": "test: processed, not published"}
    late = sleep_until(when)
    mid, link = ig_publish(ig, tok, cid)
    return {"media_id": mid, "url": link, "late_minutes": late}


def run_ig_carousel(job, tok, when, test):
    ig, tag = job["ig_user_id"], job["tag"]
    children = [graph("POST", f"{ig}/media", tok, image_url=asset_url(tag, n), is_carousel_item="true")["id"]
                for n in job["images"]]
    params = {"media_type": "CAROUSEL", "children": ",".join(children), "caption": job.get("caption", "")}
    if job.get("ai"):
        params["is_ai_generated"] = "true"
    try:
        cid = graph("POST", f"{ig}/media", tok, **params)["id"]
    except JobError as e:
        if "is_ai_generated" not in params or "is_ai_generated" not in str(e):
            raise
        params.pop("is_ai_generated")
        cid = graph("POST", f"{ig}/media", tok, **params)["id"]
    wait_container(cid, tok, 10)
    if test:
        return {"container_id": cid, "note": f"test: {len(children)} images ready, not published"}
    late = sleep_until(when)
    mid, link = ig_publish(ig, tok, cid)
    return {"media_id": mid, "url": link, "late_minutes": late}


def run_ig_story(job, tok, when, test):
    ig, tag = job["ig_user_id"], job["tag"]
    cid = graph("POST", f"{ig}/media", tok, media_type="STORIES", image_url=asset_url(tag, job["image"]))["id"]
    wait_container(cid, tok, 10)
    if test:
        return {"container_id": cid, "note": "test: story ready, not published"}
    late = sleep_until(when)
    mid, _ = ig_publish(ig, tok, cid)
    return {"media_id": mid, "late_minutes": late}


def run_fb_story(job, tok, when, test):
    page, tag = job["page_id"], job["tag"]
    ph = graph("POST", f"{page}/photos", tok, url=asset_url(tag, job["image"]), published="false")["id"]
    if test:
        requests.delete(f"{GRAPH}/{ph}", params={"access_token": tok}, timeout=60)
        return {"note": "test: photo uploaded and deleted, not published"}
    late = sleep_until(when)
    r = graph("POST", f"{page}/photo_stories", tok, photo_id=ph)
    return {"post_id": r.get("post_id"), "late_minutes": late}


BROWSER = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/131 Safari/537.36", "Accept-Language": "en-US"}


def visible(check):
    """Opens the post the way a stranger would: no login, no token."""
    kind, vid = check["kind"], check["id"]
    for attempt in range(3):
        try:
            if kind == "fb_video":
                href = requests.utils.quote(f"https://www.facebook.com/reel/{vid}", safe="")
                t = requests.get(f"https://www.facebook.com/plugins/video.php?href={href}&show_text=false",
                                 headers=BROWSER, timeout=60).text
                if "may no longer exist" in t or "permission to view" in t:
                    return False
                return ".mp4" in t
            if kind == "youtube":
                r = requests.get("https://www.youtube.com/oembed", timeout=60,
                                 params={"url": f"https://youtu.be/{vid}", "format": "json"})
                return r.status_code == 200
            return True
        except requests.RequestException:
            time.sleep(10)
    raise JobError(f"could not open {kind} {vid}")


def run_visibility(job, tok, when, test):
    sleep_until(when)
    hidden = []
    for c in job["checks"]:
        ok = visible(c)
        if not ok:   # one more try after a few minutes before raising the alarm
            time.sleep(300)
            ok = visible(c)
        log(f"visibility {c['kind']} {c['id']}: {'public' if ok else 'HIDDEN'}")
        if not ok:
            hidden.append(c.get("label", c["kind"]))
    if hidden:
        raise JobError("مش ظاهر للعامة: " + "، ".join(hidden))
    return {"note": "اتأكدنا إنه ظاهر للعامة: " + "، ".join(c.get("label", c["kind"]) for c in job["checks"])}


RUNNERS = {"ig_reel": run_ig_reel, "ig_carousel": run_ig_carousel,
           "ig_story": run_ig_story, "fb_story": run_fb_story, "visibility": run_visibility}


def git_commit(msg):
    cmds = [["git", "config", "user.name", "sara-publisher-bot"],
            ["git", "config", "user.email", "actions@users.noreply.github.com"],
            ["git", "add", "-A", "jobs"],
            ["git", "commit", "-m", msg]]
    for c in cmds:
        subprocess.run(c, cwd=ROOT, capture_output=True, text=True)
    for _ in range(3):
        subprocess.run(["git", "pull", "--rebase", "-q"], cwd=ROOT, capture_output=True, text=True)
        if subprocess.run(["git", "push", "-q"], cwd=ROOT, capture_output=True, text=True).returncode == 0:
            return
        time.sleep(5)
    log("! push failed")


def main():
    DONE.mkdir(parents=True, exist_ok=True)
    jobs = []
    for p in sorted(JOBS.glob("*.json")):
        job = json.loads(p.read_text(encoding="utf-8"))
        if ONLY and not job["id"].startswith(ONLY):
            continue
        when = datetime.fromisoformat(job["run_at"].replace("Z", "+00:00"))
        if ONLY or when <= now() + timedelta(minutes=WINDOW_MIN):
            jobs.append((when, p, job))
    if not jobs:
        log("no jobs due")
        return 0
    failed = 0
    for when, path, job in sorted(jobs, key=lambda x: x[0]):
        test = bool(job.get("test"))
        log(f"job {job['id']} ({job['type']}) at {when:%Y-%m-%d %H:%M}Z test={test}")
        result = {"id": job["id"], "type": job["type"], "pid": job.get("pid"), "run_at": job["run_at"]}
        made_public = False
        try:
            tok = token_for(job["brand"])
            # make the media public only a few minutes before it is needed
            if job.get("tag"):
                sleep_until(when - timedelta(minutes=int(job.get("lead_min", 8))))
                release_public(job["tag"])
                made_public = True
            result.update(RUNNERS[job["type"]](job, tok, when, test))
            result["done"] = True
            log(f"OK {job['id']}: {result}")
        except Exception as e:      # noqa: BLE001 — record any failure for the PC side
            failed += 1
            result.update({"done": False, "error": str(e)[:500]})
            log(f"FAILED {job['id']}: {e}")
        finally:
            if job.get("tag") and (made_public or job.get("test")):
                release_delete(job["tag"])
        result["finished_at"] = now().isoformat()
        (DONE / f"{job['id']}.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
        path.unlink()
        git_commit(f"job {job['id']}: {'ok' if result['done'] else 'failed'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
