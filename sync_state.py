#!/usr/bin/env python3
"""每轮开始前把远端 main 上的状态与台账同步到本地，避免"段启动快照滞后"造成重复通知。

背景：workflow_dispatch 排队期间 head_sha 被固定在派发时刻，job 真正启动时
检出的还是几十分钟前的仓库快照；前一段在这段时间里已经提交(并通知)过的问卷，
在新段首轮会被再当一次"新增"重发。

策略：
- notified_ids.txt（append-only 台账）：远端 + 本地取并集，按 id 去重。台账只增不减，合并永远安全。
- monitor_state.json（known 快照）：只有当远端 known 集合包含本地全部 id 时，才采用远端；
  否则说明本地有尚未推送成功的新增，保留本地（判重仍由台账兜住）。
"""
import argparse
import json
import subprocess
import sys


def sh(*args):
    return subprocess.run(args, capture_output=True, text=True)


def remote_file(path, branch):
    r = sh("git", "show", f"origin/{branch}:{path}")
    if r.returncode != 0:
        return None
    return r.stdout


def load_ids(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return set((data.get("known") or {}).keys())
    except Exception:
        return set()


def load_ledger(path):
    rows = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    rows.append(line)
    except FileNotFoundError:
        pass
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", default="monitor_state.json")
    ap.add_argument("--ledger", default="notified_ids.txt")
    ap.add_argument("--branch", default="main")
    args = ap.parse_args()

    if sh("git", "fetch", "-q", "origin", args.branch).returncode != 0:
        print("同步：fetch 失败，沿用本地状态")
        return 0

    changed = []

    # 1) 台账并集
    remote_ledger_raw = remote_file(args.ledger, args.branch)
    if remote_ledger_raw is not None:
        remote_rows = [l.strip() for l in remote_ledger_raw.splitlines() if l.strip()]
        local_rows = load_ledger(args.ledger)
        seen = set()
        merged = []
        for row in remote_rows + local_rows:
            key = row.split()[0]
            if key in seen:
                continue
            seen.add(key)
            merged.append(row)
        if len(merged) > len(local_rows) or (merged and merged != local_rows):
            with open(args.ledger, "w", encoding="utf-8") as f:
                f.write("\n".join(merged) + "\n")
            changed.append(f"台账 {len(local_rows)}→{len(merged)}")

    # 2) 状态：远端是超集才采用
    remote_state_raw = remote_file(args.state, args.branch)
    if remote_state_raw:
        try:
            remote_ids = set(
                (json.loads(remote_state_raw).get("known") or {}).keys()
            )
        except Exception:
            remote_ids = set()
        local_ids = load_ids(args.state)
        if remote_ids and local_ids <= remote_ids:
            with open(args.state, "w", encoding="utf-8") as f:
                f.write(remote_state_raw)
            changed.append(f"状态 {len(local_ids)}→{len(remote_ids)}")
        elif local_ids - remote_ids:
            changed.append(f"状态保留本地（本地多 {len(local_ids - remote_ids)} 条待推）")

    print("同步：" + ("；".join(changed) if changed else "远端无更新，沿用本地"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
