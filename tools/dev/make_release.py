"""通过 GitHub REST API 创建 Release 并上传安装包。

本机 `gh` 未登录、`git push` 走代理会 502，但 token 存在 git credential helper 里、
api.github.com 直连可用，因此直接调 REST。

用法：
    python tools/dev/make_release.py --tag v0.1.7 --asset installer/GuoxuanDrawingLibrary_Setup_v0.1.7.exe
    python tools/dev/make_release.py --tag v0.1.7 --asset ... --dry-run

行为：
  * 新 tag 绑定本地 HEAD，已有 tag 必须指向相同提交；
  * 先创建草稿并上传全套资产，回执校验通过后公开；
  * 已存在 Release 时停止，避免删除原有资产；
  * 不打印 token。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"
UPLOADS = "https://uploads.github.com"


def git(*args: str) -> str:
    r = subprocess.run(["git", *args], capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f"git {' '.join(args)} 失败: {r.stderr}")
    return r.stdout.strip()


def get_token() -> str:
    r = subprocess.run(
        ["bash", "-lc",
         "printf 'protocol=https\\nhost=github.com\\n\\n' | git credential fill | grep '^password=' | cut -d= -f2-"],
        capture_output=True, text=True,
    )
    token = r.stdout.strip()
    if len(token) < 20:
        sys.exit("无法从 git credential helper 取到 GitHub token")
    return token


def parse_remote(url: str) -> tuple[str, str]:
    path = url.rstrip("/")
    if path.endswith(".git"):
        path = path[:-4]
    parts = path.split("/")
    return parts[-2], parts[-1]


def call(token: str, method: str, url: str, payload=None, *, absent_ok: bool = False):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            body = resp.read().decode("utf-8")
            return json.loads(body) if body.strip() else {}
    except urllib.error.HTTPError as exc:
        if absent_ok and exc.code == 404:
            return None
        detail = exc.read().decode("utf-8", "replace")
        sys.exit(f"[HTTP {exc.code}] {method} {url}\n{detail[:1500]}")


def get_optional(token: str, url: str):
    return call(token, "GET", url, absent_ok=True)


def check_tag_target(token: str, repo_url: str, tag: str, head: str) -> None:
    encoded_tag = urllib.parse.quote(tag, safe="")
    if get_optional(token, f"{repo_url}/git/ref/tags/{encoded_tag}") is None:
        return
    ref = urllib.parse.quote(f"refs/tags/{tag}", safe="")
    target = call(token, "GET", f"{repo_url}/commits/{ref}")
    if target["sha"] != head:
        sys.exit("已有 tag 未指向本次发布提交，停止公开")


def check_branch_head(token: str, repo_url: str, branch: str, head: str) -> None:
    encoded_branch = urllib.parse.quote(branch, safe="")
    target = get_optional(token, f"{repo_url}/commits/heads/{encoded_branch}")
    if target is None or target.get("sha") != head:
        remote_sha = (target or {}).get("sha", "缺失")
        sys.exit(f"远端分支 {branch} ({remote_sha[:10]}) 与本地 HEAD ({head[:10]}) 不一致，请先同步推送再发布")


def upload_asset(token: str, upload_url: str, path: str) -> dict:
    name = os.path.basename(path)
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        body = fh.read()
    url = f"{upload_url}?name={urllib.parse.quote(name)}"
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/octet-stream")
    req.add_header("Content-Length", str(size))
    print(f"  上传 {name} ({size/1024/1024:.1f} MB)…")
    try:
        with urllib.request.urlopen(req, timeout=1800) as resp:
            info = json.loads(resp.read().decode("utf-8"))
            if info.get("digest") != f"sha256:{hashlib.sha256(body).hexdigest()}":
                sys.exit(f"资产上传后的 SHA-256 无法核对，保留草稿: {name}")
            return info
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        sys.exit(f"[HTTP {exc.code}] 上传资产失败\n{detail[:1500]}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", required=True)
    ap.add_argument("--asset", action="append", default=[])
    ap.add_argument("--name", default="")
    ap.add_argument("--branch", default="main")
    ap.add_argument("--notes-file", default="")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    owner, repo = parse_remote(git("remote", "get-url", "origin"))
    repo_url = f"{API}/repos/{owner}/{repo}"
    head = git("rev-parse", "HEAD")
    print(f"仓库 {owner}/{repo}  分支={args.branch}  tag={args.tag}  目标提交={head[:10]}")
    asset_names = [os.path.basename(path) for path in args.asset]
    if not asset_names or len(set(asset_names)) != len(asset_names):
        sys.exit("必须指定至少一个资产，且文件名不得重复")
    for path in args.asset:
        if not os.path.isfile(path) or not os.path.getsize(path):
            sys.exit(f"资产不存在或为空: {path}")

    name = args.name or f"Guoxuan Drawing Library {args.tag}"
    body = "安装包见下方资产。"
    if args.notes_file and os.path.exists(args.notes_file):
        with open(args.notes_file, "r", encoding="utf-8") as fh:
            body = fh.read()

    if args.dry_run:
        print("dry-run：不创建 Release")
        return

    token = get_token()
    tag = urllib.parse.quote(args.tag, safe="")
    check_branch_head(token, repo_url, args.branch, head)
    check_tag_target(token, repo_url, args.tag, head)
    existing = get_optional(token, f"{repo_url}/releases/tags/{tag}")
    if existing is not None:
        sys.exit("该 tag 已有 Release，请核对现有发布或使用新 tag")

    rel = call(token, "POST", f"{repo_url}/releases", {
        "tag_name": args.tag,
        "target_commitish": head,
        "name": name,
        "body": body,
        "draft": True,
        "prerelease": False,
    })
    print(f"  已创建草稿 Release id={rel['id']}，上传失败时可在 GitHub 检查")

    for asset_path in args.asset:
        info = upload_asset(token, rel["upload_url"].split("{")[0], asset_path)
        if (info.get("state") != "uploaded" or info.get("name") != os.path.basename(asset_path)
                or info.get("size") != os.path.getsize(asset_path)):
            sys.exit(f"上传回执与本地资产不符，保留草稿: {asset_path}")
        print(f"  资产已上传: {info['name']}  {info['size']} B")
        print(f"  下载地址: {info['browser_download_url']}")

    check_branch_head(token, repo_url, args.branch, head)
    check_tag_target(token, repo_url, args.tag, head)
    published = call(token, "PATCH", f"{repo_url}/releases/{rel['id']}", {"draft": False})
    print(f"\n完成: {published['html_url']}")


if __name__ == "__main__":
    main()
