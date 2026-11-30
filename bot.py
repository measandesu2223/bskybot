"""Bluesky いいねbot（標準ライブラリのみで動作）

DRY_RUN が "false" のときだけ実際にいいねします。それ以外は候補の一覧表示のみです。
"""
import json
import os
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

JST = timezone(timedelta(hours=9))
ENTRYWAY = "https://bsky.social"


class ApiError(Exception):
    def __init__(self, status, code, message, headers=None):
        super().__init__(f"HTTP {status} {code}: {message}")
        self.status = status
        self.code = code
        self.headers = headers or {}


class Client:
    def __init__(self):
        self.base = ENTRYWAY
        self.session = None

    @property
    def did(self):
        return self.session["did"]

    def _send(self, method, nsid, params=None, body=None, token=None):
        url = f"{self.base}/xrpc/{nsid}"
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)
        headers = {"Accept": "application/json", "User-Agent": "bluesky-like-bot/1.0"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as res:
                raw = res.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            try:
                err = json.loads(e.read())
            except ValueError:
                err = {}
            hdrs = {k.lower(): v for k, v in e.headers.items()}
            raise ApiError(e.code, err.get("error", ""), err.get("message", ""), hdrs) from None

    def login(self, identifier, password):
        self.session = self._send(
            "POST", "com.atproto.server.createSession",
            body={"identifier": identifier, "password": password},
        )
        # アカウントが実際に置かれているサーバー(PDS)に接続先を切り替える
        for svc in (self.session.get("didDoc") or {}).get("service", []):
            if svc.get("id", "").endswith("#atproto_pds"):
                self.base = svc["serviceEndpoint"].rstrip("/")

    def refresh(self):
        new = self._send("POST", "com.atproto.server.refreshSession",
                         token=self.session["refreshJwt"])
        self.session.update(new)

    def call(self, method, nsid, params=None, body=None):
        """認証付き呼び出し。期限切れは更新、429は待機して再試行。

        書き込み(POST)は、二重いいねを避けるため通信エラー時に再送しない。
        """
        for attempt in range(4):
            try:
                return self._send(method, nsid, params, body, self.session["accessJwt"])
            except ApiError as e:
                if attempt == 3:
                    raise
                if e.code == "ExpiredToken":
                    self.refresh()
                elif e.status == 429:
                    reset = float(e.headers.get("ratelimit-reset", 0) or 0)
                    wait = max(reset - time.time(), 60)
                    if wait > 600:
                        raise
                    print(f"レート制限のため {wait:.0f} 秒待機します")
                    time.sleep(wait)
                elif e.status >= 500 and method == "GET":
                    time.sleep(5 * (attempt + 1))
                else:
                    raise
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                if method != "GET" or attempt == 3:
                    raise
                time.sleep(5 * (attempt + 1))

    def get(self, nsid, **params):
        return self.call("GET", nsid, params=params)

    def like(self, post):
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        return self.call("POST", "com.atproto.repo.createRecord", body={
            "repo": self.did,
            "collection": "app.bsky.feed.like",
            "record": {
                "$type": "app.bsky.feed.like",
                "subject": {"uri": post["uri"], "cid": post["cid"]},
                "createdAt": now,
            },
        })


# ---------------------------------------------------------------- 判定

def parse_time(value):
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def has_image(post):
    """画像付き投稿か（動画・リンクカードは対象外）。"""
    embed = post.get("embed") or {}
    if embed.get("$type", "").startswith("app.bsky.embed.recordWithMedia"):
        embed = embed.get("media") or {}
    kind = embed.get("$type", "")
    return kind.startswith(("app.bsky.embed.images", "app.bsky.embed.gallery"))


def post_tags(post):
    record = post.get("record") or {}
    tags = [t for t in record.get("tags") or []]
    for facet in record.get("facets") or []:
        for feature in facet.get("features") or []:
            if feature.get("$type") == "app.bsky.richtext.facet#tag":
                tags.append(feature.get("tag", ""))
    return {t.lstrip("#＃").casefold() for t in tags}


def is_blocked_or_muted(author):
    v = author.get("viewer") or {}
    return any(v.get(k) for k in ("muted", "mutedByList", "blockedBy", "blocking", "blockingByList"))


def is_eligible(post, my_did, cfg, max_age_hours, now):
    """相互・非フォロワー共通の条件。"""
    author = post.get("author") or {}
    record = post.get("record") or {}
    if author.get("did") == my_did or is_blocked_or_muted(author):
        return False
    if (post.get("viewer") or {}).get("like"):
        return False
    if record.get("reply") or not has_image(post):
        return False
    indexed = parse_time(post.get("indexedAt"))
    if not indexed or now - indexed > timedelta(hours=max_age_hours):
        return False
    labels = {l.get("val") for l in (post.get("labels") or []) + (author.get("labels") or [])}
    if labels & set(cfg["exclude_labels"]):
        return False
    return True


def is_non_follower_candidate(post, my_did, cfg, now):
    if not is_eligible(post, my_did, cfg, cfg["non_follower_max_age_hours"], now):
        return False
    if (post["author"].get("viewer") or {}).get("followedBy"):
        return False
    tags = post_tags(post)
    if not tags & {t.casefold() for t in cfg["tags"]}:
        return False
    if tags & {t.casefold() for t in cfg["exclude_tags"]}:
        return False
    return len(tags) <= cfg["max_tags_per_post"]


def is_rapid_poster(feed, did, cfg, now):
    """直近の投稿数が多いアカウントか。リポストは数えない。"""
    times = []
    for item in feed:
        post = item["post"]
        if item.get("reason") or post["author"]["did"] != did:
            continue
        t = parse_time(post.get("indexedAt"))
        if t:
            times.append(t)
    last_hour = sum(now - t <= timedelta(hours=1) for t in times)
    last_day = sum(now - t <= timedelta(hours=24) for t in times)
    return last_hour >= cfg["rapid_posts_per_hour"] or last_day >= cfg["rapid_posts_per_day"]


def liked_recently(feed, did, now):
    """この24時間の投稿のどれかに、すでにいいねしているか。"""
    for item in feed:
        post = item["post"]
        t = parse_time(post.get("indexedAt"))
        if (post["author"]["did"] == did and t and now - t <= timedelta(hours=24)
                and (post.get("viewer") or {}).get("like")):
            return True
    return False


def by_fewest_likes(posts):
    """いいねが少ない順。同数はランダム。"""
    return sorted(posts, key=lambda p: (p.get("likeCount", 0), random.random()))


def pick_per_author(posts, quota, max_per_author):
    """いいねの少ない順に選ぶ。まず1人1件、足りなければ2件目以降。"""
    ordered = by_fewest_likes(posts)
    picked, counts, seen = [], {}, set()
    for limit in range(1, max_per_author + 1):
        for p in ordered:
            if len(picked) >= quota:
                return picked
            did = p["author"]["did"]
            if p["uri"] not in seen and counts.get(did, 0) < limit:
                picked.append(p)
                seen.add(p["uri"])
                counts[did] = counts.get(did, 0) + 1
    return picked


# ---------------------------------------------------------------- 収集

def fetch_mutuals(client):
    mutuals, cursor = [], None
    while True:
        params = {"actor": client.did, "limit": 100}
        if cursor:
            params["cursor"] = cursor
        res = client.get("app.bsky.graph.getFollows", **params)
        for user in res.get("follows", []):
            if (user.get("viewer") or {}).get("followedBy") and not is_blocked_or_muted(user):
                mutuals.append(user["did"])
        cursor = res.get("cursor")
        if not cursor:
            return mutuals


def collect_mutual_posts(client, cfg, quota, now):
    mutuals = fetch_mutuals(client)
    random.shuffle(mutuals)
    print(f"相互フォロー: {len(mutuals)} 人")
    posts, authors = [], 0
    for did in mutuals[:cfg["mutual_max_accounts_to_check"]]:
        try:
            res = client.get("app.bsky.feed.getAuthorFeed", actor=did, limit=20,
                             filter="posts_with_media")
        except ApiError as e:
            if e.status in (401, 429):
                raise
            continue
        found = [
            item["post"] for item in res.get("feed", [])
            if not item.get("reason")
            and item["post"]["author"]["did"] == did
            and is_eligible(item["post"], client.did, cfg, cfg["mutual_max_age_hours"], now)
        ]
        if found:
            posts += found
            authors += 1
        if authors >= quota * 2:  # 少ない順に選べるよう、必要数の2倍まで集める
            break
    return pick_per_author(posts, quota, cfg["mutual_max_per_author"])


def search_tag_posts(client, cfg, now):
    since = (now - timedelta(hours=cfg["non_follower_max_age_hours"])).strftime("%Y-%m-%dT%H:%M:%SZ")
    found = {}
    for tag in cfg["tags"]:
        cursor = None
        for _ in range(cfg["search_pages_per_tag"]):
            params = {"q": f"#{tag}", "sort": "latest", "since": since, "limit": 100}
            if cursor:
                params["cursor"] = cursor
            try:
                res = client.get("app.bsky.feed.searchPosts", **params)
            except ApiError as e:
                if e.status in (401, 429):
                    raise
                print(f"#{tag} の検索に失敗: {e}")
                break
            for post in res.get("posts", []):
                found[post["uri"]] = post
            cursor = res.get("cursor")
            if not cursor:
                break
            time.sleep(0.5)
    return list(found.values())


def collect_non_follower_posts(client, cfg, quota, now):
    posts = search_tag_posts(client, cfg, now)
    candidates = [p for p in posts if is_non_follower_candidate(p, client.did, cfg, now)]
    print(f"タグ検索: {len(posts)} 件 → 条件一致: {len(candidates)} 件")
    picked, checked = [], set()
    for post in by_fewest_likes(candidates):
        if len(picked) >= quota or len(checked) >= cfg["max_author_checks"]:
            break
        did = post["author"]["did"]
        if did in checked:  # 非フォロワーは1回の実行で1人1件まで
            continue
        checked.add(did)
        try:
            feed = client.get("app.bsky.feed.getAuthorFeed", actor=did, limit=40,
                              filter="posts_and_author_threads").get("feed", [])
        except ApiError as e:
            if e.status in (401, 429):
                raise
            continue
        if is_rapid_poster(feed, did, cfg, now) or liked_recently(feed, did, now):
            continue
        picked.append(post)
        time.sleep(0.2)
    return picked


# ---------------------------------------------------------------- 実行

def seconds_until_start(target_hour, now, cfg):
    """開始時刻まで待つ秒数。大幅に遅れた場合は None（今回はスキップ）。"""
    now = now.astimezone(JST)
    target = now.replace(hour=target_hour, minute=0, second=0, microsecond=0)
    if target - now > timedelta(hours=12):  # 日付をまたいで遅延した場合
        target -= timedelta(days=1)
    elif now - target > timedelta(hours=12):
        target += timedelta(days=1)
    if now - target > timedelta(hours=cfg["max_late_hours"]):
        return None
    wait = (target - now).total_seconds()
    if wait > 0:
        wait += random.uniform(0, cfg["start_jitter_minutes"] * 60)
    return max(wait, 0)


def post_url(post):
    return f"https://bsky.app/profile/{post['author']['did']}/post/{post['uri'].rsplit('/', 1)[-1]}"


def write_summary(lines):
    text = "\n".join(lines)
    print(text)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text + "\n")


def run_likes(client, queue, cfg):
    """間隔をあけていいねする。成功数を返す。"""
    done = {"相互": 0, "非フォロワー": 0}
    failures = 0
    deadline = time.monotonic() + cfg["max_run_minutes"] * 60
    for i, (kind, post) in enumerate(queue):
        if i:
            time.sleep(random.uniform(cfg["interval_min_seconds"], cfg["interval_max_seconds"]))
        if time.monotonic() > deadline:
            print("実行時間の上限に達したので終了します")
            break
        try:
            client.like(post)
        except (ApiError, urllib.error.URLError, TimeoutError, ConnectionError) as e:
            failures += 1
            print(f"[{i + 1}/{len(queue)}] 失敗: {e}")
            if isinstance(e, ApiError) and (e.status in (401, 403, 429) or e.code.startswith("Account")):
                print("認証・制限のエラーのため中止します")
                break
            if failures >= 3:
                print("エラーが3回続いたため中止します")
                break
            continue
        failures = 0
        done[kind] += 1
        print(f"[{i + 1}/{len(queue)}] いいねしました（{kind}）")
    return done


def main():
    cfg = json.loads(Path(__file__).with_name("config.json").read_text(encoding="utf-8"))
    handle = os.environ.get("BSKY_HANDLE", "").strip().lstrip("@")
    password = os.environ.get("BSKY_APP_PASSWORD", "").strip()
    if not handle or not password:
        sys.exit("BSKY_HANDLE と BSKY_APP_PASSWORD を設定してください")
    dry_run = os.environ.get("DRY_RUN", "").strip().lower() != "false"

    target_hour = os.environ.get("TARGET_HOUR", "").strip()
    if target_hour:
        wait = seconds_until_start(int(target_hour), datetime.now(timezone.utc), cfg)
        if wait is None:
            write_summary([f"{target_hour}時の回は遅れが大きいためスキップしました"])
            return
        if wait:
            print(f"{target_hour}時台の開始まで {wait / 60:.0f} 分待機します", flush=True)
            time.sleep(wait)

    client = Client()
    client.login(handle, password)
    now = datetime.now(timezone.utc)

    total = cfg["likes_per_run"]
    mutual_quota = round(total * cfg["mutual_ratio"])
    mutual = collect_mutual_posts(client, cfg, mutual_quota, now)
    other_quota = total - mutual_quota
    if cfg["fill_shortfall_with_non_followers"]:
        other_quota = total - len(mutual)
    others = collect_non_follower_posts(client, cfg, other_quota, now)

    queue = [("相互", p) for p in mutual] + [("非フォロワー", p) for p in others]
    random.shuffle(queue)
    lines = [f"## 実行結果（{datetime.now(JST):%m/%d %H:%M} JST）",
             f"候補: 相互 {len(mutual)}/{mutual_quota} 件、非フォロワー {len(others)}/{other_quota} 件"]

    if dry_run:
        lines += ["", "**お試しモード: いいねはしていません。**", "",
                  "| 区分 | いいね数 | 投稿 |", "|---|---|---|"]
        lines += [f"| {k} | {p.get('likeCount', 0)} | {post_url(p)} |" for k, p in queue]
        write_summary(lines)
        return

    sys.stdout.reconfigure(line_buffering=True)
    done = run_likes(client, queue, cfg)
    lines.append(f"いいね完了: 相互 {done['相互']} 件、非フォロワー {done['非フォロワー']} 件")
    write_summary(lines)
    if queue and sum(done.values()) == 0:
        sys.exit("1件もいいねできませんでした")


if __name__ == "__main__":
    main()
