"""通过 GitHub Git Data API 推送本地提交，绕过 git 传输层（HTTPS 代理 502）。

本机 git push 经过环境代理时经常出现
`schannel: server closed abruptly` / `CONNECT tunnel failed, response 502`，
但 api.github.com 是通的，因此改用 REST API 直接构造提交。

用法：
    python tools/dev/api_push.py                # 推送当前分支到同名远端分支
    python tools/dev/api_push.py --dry-run      # 只看会推哪些文件

行为：
  * 以远端分支当前的 commit 作为 parent / base_tree（保证快进）；
  * 只提交 `远端 -> 本地 HEAD` 之间变动的文件，内容取 `git show HEAD:<path>` 的原始字节；
  * 支持新增 / 修改 / 删除（删除用 sha=null 表达）；
  * 推送后本地分支会被 align 到远端新提交的 sha（本地重建 commit 对象），
    避免历史分叉——否则下一次 push 会一直 non-fast-forward。

凭据从 git credential helper 读取，不落盘、不打印。
"""
from __future__ import annotations

import argparse
import base64
import json
import subprocess
import sys
import urllib.error
import urllib.request


def git(*args: str, check: bool = True) -> str:
    r = subprocess.run(["git", *args], capture_output=True)
    if check and r.returncode != 0:
        sys.exit(f"git {' '.join(args)} 失败: {r.stderr.decode('utf-8', 'replace')}")
    return r.stdout.decode("utf-8", "replace")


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
    # https://github.com/<owner>/<repo>.git
    path = url.rstrip("/")
    if path.endswith(".git"):
        path = path[:-4]
    parts = path.split("/")
    return parts[-2], parts[-1]


class Api:
    def __init__(self, token: str, owner: str, repo: str) -> None:
        self.token = token
        self.base = f"https://api.github.com/repos/{owner}/{repo}"

    def __call__(self, method: str, path: str, payload=None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.token}")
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
            sys.exit(f"[HTTP {exc.code}] {method} {path}\n{detail[:1500]}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--branch", default=None, help="远端分支名，默认与当前本地分支同名")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    branch = args.branch or git("rev-parse", "--abbrev-ref", "HEAD").strip()
    remote_url = git("remote", "get-url", "origin").strip()
    owner, repo = parse_remote(remote_url)
    local_head = git("rev-parse", "HEAD").strip()
    message = git("log", "-1", "--format=%B", local_head).rstrip("\n")

    api = Api(get_token(), owner, repo)

    try:
        remote = api("GET", f"/git/ref/heads/{branch}")
    except SystemExit as exc:
        sys.exit(f"取远端分支 {branch} 失败：{exc}")

    remote_sha = remote["object"]["sha"]
    print(f"local  HEAD = {local_head[:10]}")
    print(f"remote {branch} = {remote_sha[:10]}")

    if remote_sha == local_head:
        print("已同步，无需推送")
        return 0

    # 远端 -> 本地 的差异；只取 A/M/D
    out = git("diff", "--no-renames", "--name-status", "-z", remote_sha, local_head)
    parts = [p for p in out.split("\0") if p]
    changes: list[tuple[str, str]] = []
    for i in range(0, len(parts) - 1, 2):
        status, path = parts[i], parts[i + 1]
        if status not in ("A", "M", "D"):
            sys.exit(f"无法安全处理 Git 文件状态: {status!r}")
        changes.append((status, path))

    if not changes:
        print("无文件差异（可能是空提交），仅更新提交对象")
    for st, p in changes:
        print(f"  {st} {p}")

    if args.dry_run:
        print("dry-run，未写入")
        return 0

    base_commit = api("GET", f"/git/commits/{remote_sha}")
    base_tree = base_commit["tree"]["sha"]

    entries = []
    for st, path in changes:
        posix = path.replace("\\", "/")
        if st == "D":
            entries.append({"path": posix, "mode": "100644", "type": "blob", "sha": None})
            continue
        raw = subprocess.run(["git", "show", f"{local_head}:{posix}"], capture_output=True, check=True).stdout
        blob = api("POST", "/git/blobs", {
            "content": base64.b64encode(raw).decode("ascii"),
            "encoding": "base64",
        })
        print(f"    blob {posix} -> {blob['sha'][:10]} ({len(raw)} B)")
        entries.append({"path": posix, "mode": "100644", "type": "blob", "sha": blob["sha"]})

    tree = api("POST", "/git/trees", {"base_tree": base_tree, "tree": entries})
    expected_tree = git("rev-parse", f"{local_head}^{{tree}}").strip()
    if tree["sha"] != expected_tree:
        sys.exit("远端构造的文件树与本地 HEAD 不一致，未更新远端分支")
    commit = api("POST", "/git/commits", {
        "message": message,
        "tree": tree["sha"],
        "parents": [remote_sha],
    })
    print(f"new commit = {commit['sha']}")

    api("PATCH", f"/git/refs/heads/{branch}", {"sha": commit["sha"], "force": False})
    print(f"远端 {branch} 已更新")

    align_local(api, branch, commit["sha"])
    return 0


def align_local(api, branch: str, remote_commit: str) -> None:
    """让本地分支指向远端那个 commit 对象。

    远端对象本地没有，但 commit 对象的字节是可重现的：tree、parent、身份、时间戳、
    message。逐个试时区偏移与末尾换行，命中 sha 就把对象写进本地库再 update-ref。
    全部试不通就明确提示，绝不 force。
    """
    if git("cat-file", "-t", remote_commit, check=False).strip():
        git("update-ref", f"refs/heads/{branch}", remote_commit)
        print("本地分支已对齐到远端提交")
        return

    meta = api("GET", f"/git/commits/{remote_commit}")
    tree = meta["tree"]["sha"]
    parents = [p["sha"] for p in meta["parents"]]
    message = meta["message"]
    author = meta["author"]
    committer = meta["committer"]

    import datetime
    iso = committer["date"].replace("Z", "+00:00")
    ts = int(datetime.datetime.fromisoformat(iso).timestamp())

    ident_a = f"{author['name']} <{author['email']}>"
    ident_c = f"{committer['name']} <{committer['email']}>"
    candidates = []
    for off in ("+0000", "+0800", "-0000"):
        for tail in ("\n", ""):
            body = f"tree {tree}\n"
            for p in parents:
                body += f"parent {p}\n"
            body += f"author {ident_a} {ts} {off}\n"
            body += f"committer {ident_c} {ts} {off}\n\n{message}{tail}"
            candidates.append(body)

    for body in candidates:
        r = subprocess.run(["git", "hash-object", "-t", "commit", "-w", "--stdin"],
                           input=body.encode("utf-8"), capture_output=True)
        if r.stdout.decode().strip() == remote_commit:
            git("update-ref", f"refs/heads/{branch}", remote_commit)
            print("本地分支已对齐到远端提交")
            return

    print("提示：本地无法逐字重建该 commit 对象，历史与远端内容一致但 sha 不同。")
    print("      下次推送请继续用本脚本（脚本以远端分支为基准，不会产生冲突）。")


if __name__ == "__main__":
    raise SystemExit(main())
