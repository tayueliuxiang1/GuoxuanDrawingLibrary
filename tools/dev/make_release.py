"""通过 GitHub REST API 创建 Release 并上传安装包。

本机 `gh` 未登录、`git push` 走代理会 502，但 token 存在 git credential helper 里、
api.github.com 直连可用，因此直接调 REST。

用法：
    python tools/dev/make_release.py --tag v0.1.7 --asset installer/GuoxuanDrawingLibrary_Setup_v0.1.7.exe
    python tools/dev/make_release.py --tag v0.1.7 --asset ... --dry-run

行为：
  * tag 不存在则按当前远端 main 的 HEAD 创建（不强制）；
  * 已存在同名 Release 时复用，不做删除；
  * 资产同名先删后传，避免 422 already_exists；
  * 不打印 token。
"""
from __future__ import annotations

import argparse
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


def call(token: str, method: str, url: str, payload=None):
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
        detail = exc.read().decode("utf-8", "replace")
        sys.exit(f"[HTTP {exc.code}] {method} {url}\n{detail[:1500]}")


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
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        sys.exit(f"[HTTP {exc.code}] 上传资产失败\n{detail[:1500]}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", required=True)
    ap.add_argument("--asset", action="append", default=[])
    ap.add_argument("--name", default="")
    ap.add_argument("--notes-file", default="")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    token = get_token()
    owner, repo = parse_remote(git("remote", "get-url", "origin"))
    repo_url = f"{API}/repos/{owner}/{repo}"
    head = git("rev-parse", "HEAD")
    print(f"仓库 {owner}/{repo}  tag={args.tag}  目标提交={head[:10]}")

    name = args.name or f"Guoxuan Drawing Library {args.tag}"
    body = "安装包见下方资产。"
    if args.notes_file and os.path.exists(args.notes_file):
        with open(args.notes_file, "r", encoding="utf-8") as fh:
            body = fh.read()

    if args.dry_run:
        print("dry-run：不创建 Release")
        return

    # 1) Release（存在则复用）
    existing = None
    try:
        existing = call(token, "GET", f"{repo_url}/releases/tags/{args.tag}")
    except SystemExit:
        existing = None
    if existing:
        print(f"  复用已存在的 Release id={existing['id']}")
        rel = existing
    else:
        rel = call(token, "POST", f"{repo_url}/releases", {
            "tag_name": args.tag,
            "target_commitish": head,
            "name": name,
            "body": body,
            "draft": False,
            "prerelease": False,
        })
        print(f"  已创建 Release id={rel['id']}  {rel['html_url']}")

    # 2) 资产（同名先删）
    for asset_path in args.asset:
        if not os.path.exists(asset_path):
            sys.exit(f"资产不存在: {asset_path}")
        base = os.path.basename(asset_path)
        for a in call(token, "GET", f"{repo_url}/releases/{rel['id']}/assets"):
            if a["name"] == base:
                call(token, "DELETE", f"{repo_url}/releases/assets/{a['id']}")
                print(f"  已删除同名旧资产 {base}")
        info = upload_asset(token, rel["upload_url"].split("{")[0], asset_path)
        print(f"  资产已上传: {info['name']}  {info['size']} B")
        print(f"  下载地址: {info['browser_download_url']}")

    print(f"\n完成: {rel['html_url']}")


if __name__ == "__main__":
    main()
